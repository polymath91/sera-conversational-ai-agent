from __future__ import annotations
import json,sqlite3,threading,time,uuid,math
from contextlib import contextmanager
from pathlib import Path
from .cancellation import TaskToken
from .security import redact
MAX_STEPS=12
MAX_WORKFLOWS=100
TERMINAL={'completed','failed','cancelled','interrupted','denied'}
ACTION_SCHEMAS={'reminder':{'message':str},'repository_status':{'path':str},'service_health':{'port':int},'launch_app':{'app':str}}
APPROVAL_ACTIONS={'launch_app'}
EVENTS={'app_startup','service_unhealthy','repository_changed'}
ALLOWED_APPS={'notepad','calculator','explorer','vscode'}
def validate_steps(steps):
    if not isinstance(steps,list) or not 1<=len(steps)<=MAX_STEPS:
        raise ValueError('Workflow must contain 1-12 steps')
    clean=[]
    for step in steps:
        if not isinstance(step,dict) or set(step)!={'action','args'}:
            raise ValueError('Invalid step structure')
        action=step['action']
        args=step['args']
        schema=ACTION_SCHEMAS.get(action) if isinstance(action,str) else None
        if schema is None or not isinstance(args,dict) or set(args)!=set(schema):
            raise ValueError('Unsupported action or arguments')
        for key,kind in schema.items():
            value=args[key]
            if type(value) is not kind or (kind is str and (not value.strip() or len(value)>1000 or chr(0) in value)):
                raise ValueError('Invalid argument')
        if action=='service_health' and not 1<=args['port']<=65535:
            raise ValueError('Invalid TCP port')
        if action=='launch_app' and args['app'] not in ALLOWED_APPS:
            raise ValueError('Application is not allowlisted')
        clean.append(dict(action=action,args=dict(args)))
    return clean
class WorkflowStore:
    def __init__(self,path,clock=time.time):
        self.path=Path(path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.clock=clock
        self.lock=threading.RLock()
        with self.db() as db:
            db.executescript('CREATE TABLE IF NOT EXISTS workflows(id TEXT PRIMARY KEY,name TEXT NOT NULL,steps TEXT NOT NULL,trigger TEXT NOT NULL,event TEXT,interval_s REAL,next_due REAL,enabled INTEGER NOT NULL DEFAULT 1); CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,workflow_id TEXT NOT NULL,status TEXT NOT NULL,step INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL,updated REAL NOT NULL,approval TEXT); CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT,ts REAL NOT NULL,run_id TEXT,action TEXT NOT NULL,status TEXT NOT NULL,detail TEXT NOT NULL); CREATE TABLE IF NOT EXISTS control(key TEXT PRIMARY KEY,value TEXT NOT NULL); INSERT OR IGNORE INTO control VALUES ("stopped","0");')
            db.execute('INSERT INTO audit(ts,run_id,action,status,detail) SELECT ?,id,"workflow","interrupted","Recovered after application restart; no automatic replay" FROM runs WHERE status IN ("running","waiting_approval")',(self.clock(),))
            db.execute('UPDATE runs SET status="interrupted",approval=NULL,updated=? WHERE status IN ("running","waiting_approval")',(self.clock(),))
    @contextmanager
    def db(self):
        with self.lock:
            db=sqlite3.connect(str(self.path),timeout=5)
            db.row_factory=sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            try:
                with db:
                    yield db
            finally:
                db.close()
    def audit(self,action,status,run_id=None,detail=str()):
        with self.db() as db:
            db.execute('INSERT INTO audit(ts,run_id,action,status,detail) VALUES(?,?,?,?,?)',(self.clock(),run_id,str(action)[:80],str(status)[:40],redact(detail)[:160]))
            db.execute('DELETE FROM audit WHERE id < (SELECT COALESCE(MAX(id),0)-10000 FROM audit)')
    def stopped(self):
        with self.db() as db:
            return db.execute('SELECT value FROM control WHERE key="stopped"').fetchone()[0]=='1'
    def set_stopped(self,stopped):
        with self.db() as db:
            db.execute('UPDATE control SET value=? WHERE key="stopped"',(str(int(bool(stopped))),))
            if stopped:
                db.execute('UPDATE runs SET status="cancelled",approval=NULL,updated=? WHERE status IN ("queued","running","waiting_approval")',(self.clock(),))
    def create(self,name,steps,trigger='manual',due=None,interval_s=None,event=None):
        steps=validate_steps(steps)
        if not isinstance(name,str) or not 1<=len(name.strip())<=80 or trigger not in ('manual','once','interval','event'):
            raise ValueError('Invalid workflow definition')
        if trigger in ('once','interval') and (type(due) not in (int,float) or not math.isfinite(due)):
            raise ValueError('Scheduled workflows require a finite due timestamp')
        if trigger=='interval' and (type(interval_s) not in (int,float) or not math.isfinite(interval_s) or interval_s<60):
            raise ValueError('Minimum repeat interval is 60 seconds')
        if trigger=='event' and event not in EVENTS:
            raise ValueError('Unsupported event')
        wid=uuid.uuid4().hex
        with self.db() as db:
            if db.execute('SELECT COUNT(*) FROM workflows').fetchone()[0]>=MAX_WORKFLOWS:
                raise ValueError('Workflow capacity reached')
            db.execute('INSERT INTO workflows VALUES(?,?,?,?,?,?,?,1)',(wid,name.strip(),json.dumps(steps),trigger,event,interval_s,due))
        self.audit('workflow','created',detail=wid)
        return wid
    def _enqueue(self,db,wid):
        if db.execute('SELECT value FROM control WHERE key="stopped"').fetchone()[0]=='1':
            return None
        if db.execute('SELECT 1 FROM runs WHERE workflow_id=? AND status IN ("queued","running","waiting_approval")',(wid,)).fetchone():
            return None
        rid=uuid.uuid4().hex
        now=self.clock()
        db.execute('INSERT INTO runs VALUES(?,?,"queued",0,?,?,NULL)',(rid,wid,now,now))
        return rid
    def enqueue(self,wid):
        with self.db() as db:
            if not db.execute('SELECT 1 FROM workflows WHERE id=? AND enabled=1',(wid,)).fetchone():
                return None
            return self._enqueue(db,wid)
    def event(self,event):
        if event not in EVENTS:
            raise ValueError('Unsupported event')
        with self.db() as db:
            rows=db.execute('SELECT id FROM workflows WHERE enabled=1 AND trigger=? AND event=?',('event',event)).fetchall()
            return [rid for row in rows if (rid:=self._enqueue(db,row[0]))]
    def schedule(self):
        now=self.clock()
        with self.db() as db:
            if db.execute('SELECT value FROM control WHERE key="stopped"').fetchone()[0]=='1':
                return []
            rows=db.execute('SELECT * FROM workflows WHERE enabled=1 AND trigger IN ("once","interval") AND next_due<=?',(now,)).fetchall()
            ids=[]
            for row in rows:
                rid=self._enqueue(db,row['id'])
                if rid:
                    ids.append(rid)
                if row['trigger']=='once':
                    db.execute('UPDATE workflows SET next_due=NULL WHERE id=?',(row['id'],))
                else:
                    db.execute('UPDATE workflows SET next_due=? WHERE id=?',(now+row['interval_s'],row['id']))
            return ids
    def disable(self,wid):
        with self.db() as db:
            db.execute('UPDATE workflows SET enabled=0 WHERE id=?',(wid,))
            db.execute('UPDATE runs SET status="cancelled",updated=? WHERE workflow_id=? AND status="queued"',(self.clock(),wid))
        self.audit('workflow','disabled',detail=wid)
    def list_workflows(self):
        with self.db() as db:
            return [dict(row) for row in db.execute('SELECT * FROM workflows ORDER BY name')]
    def list_runs(self):
        with self.db() as db:
            return [dict(row) for row in db.execute('SELECT runs.*,workflows.name FROM runs JOIN workflows ON workflows.id=runs.workflow_id ORDER BY created DESC LIMIT 200')]
    def timeline(self,limit=200):
        with self.db() as db:
            return [dict(row) for row in db.execute('SELECT * FROM audit ORDER BY id DESC LIMIT ?',(min(1000,max(1,int(limit))),))]
    def claim(self):
        with self.db() as db:
            if db.execute('SELECT value FROM control WHERE key="stopped"').fetchone()[0]=='1':
                return None
            row=db.execute('SELECT runs.*,workflows.steps FROM runs JOIN workflows ON workflows.id=runs.workflow_id WHERE status="queued" ORDER BY created LIMIT 1').fetchone()
            if row is None:
                return None
            db.execute('UPDATE runs SET status="running",updated=? WHERE id=?',(self.clock(),row['id']))
            return dict(row)
    def transition(self,rid,status,step,approval=None):
        with self.db() as db:
            cursor=db.execute('UPDATE runs SET status=?,step=?,approval=?,updated=? WHERE id=? AND status IN ("running","waiting_approval")',(status,step,approval,self.clock(),rid))
            return cursor.rowcount==1

class WorkflowEngine:
    def __init__(self,store,handler,notify=lambda event:None,poll_s=2.0,approval_timeout=120):
        self.store=store
        self.handler=handler
        self.notify=notify
        self.poll_s=max(0.05,float(poll_s))
        self.approval_timeout=max(0.1,min(600,float(approval_timeout)))
        self.lock=threading.RLock()
        self.wake=threading.Event()
        self.shutdown_flag=threading.Event()
        self.thread=None
        self.token=None
        self.pending=None
        self.decision=None
        self.stopped=threading.Event()
        if store.stopped():
            self.stopped.set()
    def _notify(self,event):
        try:
            self.notify(dict(event))
        except Exception:
            pass
    def _audit(self,action,status,rid=None,detail=str()):
        self.store.audit(action,status,rid,detail)
        self._notify(dict(kind='activity',action=action,status=status,run_id=rid,detail=detail))
    def start(self):
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                return
            self.shutdown_flag.clear()
            self.thread=threading.Thread(target=self._loop,name='cera-workflows',daemon=True)
            self.thread.start()
    def shutdown(self,timeout=3):
        self.shutdown_flag.set()
        with self.lock:
            if self.token:
                self.token.cancel('Application shutting down')
            self.pending=None
            self.decision=False
        self.wake.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout)
    def emergency_stop(self):
        self.stopped.set()
        with self.lock:
            if self.token:
                self.token.cancel('Emergency stop')
            self.pending=None
            self.decision=False
        self.wake.set()
        self.store.set_stopped(True)
        self._audit('emergency_stop','cancelled',detail='Scheduler paused; active and queued workflows cancelled')
    def resume(self):
        with self.lock:
            if self.token is not None:
                return False
            self.store.set_stopped(False)
            self.stopped.clear()
        self._audit('scheduler','resumed')
        self.wake.set()
        return True
    def submit(self,wid):
        if self.stopped.is_set():
            return None
        rid=self.store.enqueue(wid)
        if rid:
            self._audit('workflow','queued',rid)
            self.wake.set()
        return rid
    def emit_event(self,event):
        if self.stopped.is_set():
            return []
        ids=self.store.event(event)
        for rid in ids:
            self._audit(event,'queued',rid)
        self.wake.set()
        return ids
    def pending_approval(self):
        with self.lock:
            return dict(self.pending) if self.pending else None
    def approve(self,approval_id,granted):
        with self.lock:
            if not self.pending or self.pending['id']!=approval_id or self.decision is not None or self.stopped.is_set() or self.shutdown_flag.is_set():
                return False
            if time.monotonic()>=self.pending['expires_monotonic']:
                return False
            self.decision=bool(granted)
        self.wake.set()
        return True
    def _approval(self,rid,index,step,token):
        aid=uuid.uuid4().hex
        with self.lock:
            token.check()
            if self.stopped.is_set() or self.shutdown_flag.is_set():
                return False
            self.pending=dict(id=aid,run_id=rid,step=index,action=step['action'],app=step['args'].get('app',str()),expires_monotonic=time.monotonic()+self.approval_timeout)
            self.decision=None
            if not self.store.transition(rid,'waiting_approval',index,aid):
                self.pending=None
                return False
            notice=dict(self.pending)
        self._audit(step['action'],'approval_required',rid,detail='Step '+str(index+1))
        self._notify(dict(kind='approval',**notice))
        granted=False
        try:
            while not token.cancelled and not self.stopped.is_set() and not self.shutdown_flag.is_set():
                with self.lock:
                    if self.decision is not None:
                        granted=self.decision and time.monotonic()<notice['expires_monotonic']
                        break
                if time.monotonic()>=notice['expires_monotonic']:
                    break
                self.wake.wait(0.1)
                self.wake.clear()
        finally:
            with self.lock:
                self.pending=None
                self.decision=None
            self._notify(dict(kind='approval_resolved',id=aid))
        self._audit(step['action'],'approved' if granted else 'denied',rid)
        return granted and not token.cancelled and not self.stopped.is_set() and not self.shutdown_flag.is_set()
    def _loop(self):
        while not self.shutdown_flag.is_set():
            try:
                if not self.stopped.is_set():
                    for rid in self.store.schedule():
                        self._audit('schedule','queued',rid)
                    ownership=getattr(self,'background_ownership',None)
                    idle_check=getattr(self,'background_idle_check',lambda:True)
                    acquired=ownership is None or ownership.acquire(blocking=False)
                    if acquired:
                        try:
                            if idle_check() and not self.stopped.is_set() and not self.shutdown_flag.is_set():
                                row=self.store.claim()
                                if row:
                                    self._execute(row)
                                    continue
                        finally:
                            if ownership is not None: ownership.release()
            except Exception as exc:
                self._notify(dict(kind='worker_error',detail=type(exc).__name__))
            self.wake.wait(self.poll_s)
            self.wake.clear()
    def _execute(self,row):
        rid=row['id']
        token=TaskToken(rid)
        index=0
        with self.lock:
            self.token=token
            if self.stopped.is_set() or self.shutdown_flag.is_set():
                token.cancel('Scheduler stopped')
        try:
            steps=validate_steps(json.loads(row['steps']))
            self._audit('workflow','running',rid)
            for index,step in enumerate(steps):
                token.check()
                action=step['action']
                if action in APPROVAL_ACTIONS and not self._approval(rid,index,step,token):
                    token.check()
                    self.store.transition(rid,'denied',index)
                    return
                token.check()
                if not self.store.transition(rid,'running',index):
                    return
                self._audit(action,'running',rid,detail='Step '+str(index+1))
                token.check()
                result=self.handler(action,dict(step['args']),token)
                if token.cancelled:
                    self._audit(action,'cancelled',rid,detail='In-flight action returned after cancellation; effects may already have occurred')
                    token.check()
                if not isinstance(result,dict) or not result.get('ok'):
                    self.store.transition(rid,'failed',index)
                    self._audit(action,'failed',rid,detail='Step did not succeed')
                    return
                token.note_completed(action)
                self._audit(action,'completed',rid,detail='Step '+str(index+1))
            if self.store.transition(rid,'completed',len(steps)):
                self._audit('workflow','completed',rid)
        except Exception as exc:
            status='cancelled' if token.cancelled else 'failed'
            self.store.transition(rid,status,index)
            self._audit('workflow',status,rid,detail=type(exc).__name__)
        finally:
            with self.lock:
                self.token=None
                self.pending=None
                self.decision=None
