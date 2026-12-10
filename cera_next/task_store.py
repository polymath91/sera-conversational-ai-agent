import json,sqlite3,time,uuid
from contextlib import contextmanager
from pathlib import Path
from .task_planning import validate_plan

TERMINAL=frozenset({'completed','failed','cancelled','needs_review','approval_required'})
MAX_TASKS=200
MAX_RECEIPTS=256
PERSISTABLE_TOOLS=frozenset({'system_stats','browser_session','browser_tabs','desktop_window_targets','developer_git_status','read_file','desktop_create_folder','desktop_create_text_file','desktop_copy_file','desktop_move_path','desktop_rename_path','run_command'})

def normalize_plan(raw,registry):
    plan=validate_plan(raw,registry)
    return dict(goal=plan.goal,steps=[dict(id=s.id,description=s.description,depends_on=list(s.depends_on),candidates=[dict(tool=c.tool,args=dict(c.args)) for c in s.candidates]) for s in plan.steps])

class TaskStore:
    def __init__(self,path,registry,*,clock=time.time):
        self.path=Path(path)
        self.registry=registry
        self.clock=clock
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, plan TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, due REAL NOT NULL, cursor INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL, error TEXT NOT NULL DEFAULT '+chr(34)+chr(34)+')')
            db.execute('CREATE TABLE IF NOT EXISTS receipts (task_id TEXT NOT NULL, execution_id TEXT NOT NULL, payload TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(task_id,execution_id), FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE)')
            db.execute('CREATE INDEX IF NOT EXISTS tasks_due ON tasks(status,due,created)')
            db.execute('PRAGMA user_version=1')

    @contextmanager
    def db(self):
        db=sqlite3.connect(str(self.path),timeout=5,isolation_level=None)
        db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally: db.close()

    def recover_startup(self):
        # Never silently replay a task whose last effect may have been interrupted.
        now=self.clock()
        with self.db() as db:
            running=db.execute('UPDATE tasks SET status=?,error=?,updated=? WHERE status=?',('needs_review','Interrupted by restart; inspect execution receipts before creating a replacement task',now,'running')).rowcount
            queued=db.execute('UPDATE tasks SET status=?,updated=? WHERE status=?',('paused',now,'queued')).rowcount
        return dict(interrupted=running,paused=queued)

    def enqueue(self,raw,policy,*,due=None):
        if policy.stopped or not policy.autopilot_enabled: raise ValueError('Enable Trusted Autopilot before queuing routines')
        plan=normalize_plan(raw,self.registry)
        # Persistent routines are deliberately narrower than live interactive plans.
        from .security import redact
        for step in plan['steps']:
            for candidate in step['candidates']:
                name=candidate['tool']
                args=candidate['args']
                if name not in PERSISTABLE_TOOLS: raise ValueError('Capability is not approved for persistent background execution: '+name)
                decision=policy.autopilot_decide(self.registry.get(name),args)
                if not decision.allowed: raise ValueError(decision.reason)
                if name=='desktop_create_text_file' and args.get('content'): raise ValueError('Persisted routines cannot store arbitrary file contents; use live task planning')
        payload=json.dumps(plan,ensure_ascii=False,allow_nan=False,separators=(',',':'))
        if redact(payload)!=payload: raise ValueError('Potential sensitive content cannot be persisted in task plans')
        now=float(self.clock())
        due=now if due is None else float(due)
        if not now-60<=due<=now+30*86400: raise ValueError('Schedule must be within the next 30 days')
        tid=uuid.uuid4().hex
        with self.db() as db:
            count=db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0]
            if count>=MAX_TASKS: raise ValueError('Task history is full; clear reviewed history before queuing more tasks')
            db.execute('INSERT INTO tasks(id,plan,status,created,updated,due,total) VALUES(?,?,?,?,?,?,?)',(tid,payload,'queued',now,now,due,len(plan['steps'])))
        return tid

    def get(self,tid):
        with self.db() as db: row=db.execute('SELECT * FROM tasks WHERE id=?',(tid,)).fetchone()
        if row is None: return None
        item=dict(row)
        item['plan']=json.loads(item['plan'])
        return item

    def list(self,limit=100):
        with self.db() as db: rows=db.execute('SELECT id,status,created,updated,due,cursor,total,error,plan FROM tasks ORDER BY created DESC LIMIT ?',(max(1,min(200,int(limit))),)).fetchall()
        items=[]
        for row in rows:
            item=dict(row)
            item['goal']=json.loads(item.pop('plan'))['goal']
            items.append(item)
        return items

    def claim_next(self):
        now=self.clock()
        with self.db() as db:
            if db.execute('SELECT 1 FROM tasks WHERE status=? LIMIT 1',('running',)).fetchone(): return None
            row=db.execute('SELECT id FROM tasks WHERE status=? AND due<=? ORDER BY due,created LIMIT 1',('queued',now)).fetchone()
            if row is None: return None
            tid=row['id']
            db.execute('UPDATE tasks SET status=?,updated=? WHERE id=? AND status=?',('running',now,tid,'queued'))
        return self.get(tid)

    def receipt(self,tid,event):
        from .security import redact
        safe={k:event[k] for k in ('step','tool','execution_id','status','verified','candidate','attempt','recovery','observed_postcondition') if k in event}
        safe['error']=redact(str(event.get('error') or ''))[:300]
        eid=safe['execution_id']
        with self.db() as db:
            state=db.execute('SELECT status FROM tasks WHERE id=?',(tid,)).fetchone()
            if state is None or state['status']!='running': raise RuntimeError('Task no longer owns execution')
            count=db.execute('SELECT COUNT(*) FROM receipts WHERE task_id=?',(tid,)).fetchone()[0]
            if count>=MAX_RECEIPTS and not db.execute('SELECT 1 FROM receipts WHERE task_id=? AND execution_id=?',(tid,eid)).fetchone(): raise RuntimeError('Receipt budget exhausted')
            db.execute('INSERT INTO receipts(task_id,execution_id,payload,updated) VALUES(?,?,?,?) ON CONFLICT(task_id,execution_id) DO UPDATE SET payload=excluded.payload,updated=excluded.updated',(tid,eid,json.dumps(safe,ensure_ascii=False),self.clock()))

    def receipts(self,tid):
        with self.db() as db: rows=db.execute('SELECT payload FROM receipts WHERE task_id=? ORDER BY updated,rowid',(tid,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def checkpoint(self,tid,cursor):
        with self.db() as db:
            changed=db.execute('UPDATE tasks SET cursor=?,updated=? WHERE id=? AND status=? AND cursor<=? AND total>=?',(int(cursor),self.clock(),tid,'running',int(cursor),int(cursor))).rowcount
            if changed!=1: raise RuntimeError('Invalid task checkpoint')

    def transition(self,tid,expected,status,error=''):
        from .security import redact
        allowed={'queued':{'paused','cancelled'},'paused':{'queued','cancelled'},'running':TERMINAL|{'paused'}}
        if status not in allowed.get(expected,set()): raise ValueError('Invalid task state transition')
        with self.db() as db:
            return db.execute('UPDATE tasks SET status=?,error=?,updated=? WHERE id=? AND status=?',(status,redact(str(error))[:500],self.clock(),tid,expected)).rowcount==1

    def pause_queued(self):
        with self.db() as db: return db.execute('UPDATE tasks SET status=?,updated=? WHERE status=?',('paused',self.clock(),'queued')).rowcount

    def clear_reviewed_history(self):
        with self.db() as db: return db.execute('DELETE FROM tasks WHERE status IN (?,?,?)',('completed','failed','cancelled')).rowcount
