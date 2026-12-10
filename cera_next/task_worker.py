import asyncio,threading,time
from . import cancellation
from .task_planning import VerifiedPlanRunner

class PersistentTaskWorker:
    def __init__(self,store,executor,*,on_progress=None,idle_check=None):
        self.store=store
        self.executor=executor
        self.on_progress=on_progress
        self.idle_check=idle_check or (lambda:True)
        self._lock=threading.RLock()
        self._stop=threading.Event()
        self._wake=threading.Event()
        self._thread=None
        self._active=None
        self._token=None
        self._request=None
        self._enabled=False
        self._recovered=False

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive(): return
            if not self._recovered:
                self.store.recover_startup()
                self._recovered=True
            self._stop.clear()
            self._enabled=False
            self._thread=threading.Thread(target=self._loop,name='cera-persistent-tasks',daemon=True)
            self._thread.start()

    def enable(self):
        with self._lock:
            if self.executor.stopped or not self.executor.policy.autopilot_enabled or self._stop.is_set(): return False
            self._enabled=True
            self._wake.set()
            return True

    def enqueue(self,raw,*,due=None):
        if self.executor.stopped: raise ValueError('Emergency Stop is active')
        tid=self.store.enqueue(raw,self.executor.policy,due=due)
        self._wake.set()
        return tid

    @property
    def active(self):
        with self._lock: return self._active

    def pause_for_foreground(self):
        with self._lock:
            if self._active is None: return False
            if self._request!='cancelled': self._request='paused'
            return True

    def pause(self,tid):
        with self._lock:
            if self._active==tid:
                self._request='paused'
                return True
            return self.store.transition(tid,'queued','paused')

    def resume(self,tid):
        with self._lock:
            if self.executor.stopped or not self.executor.policy.autopilot_enabled: return False
            if not self.store.transition(tid,'paused','queued'): return False
            self._enabled=True
            self._wake.set()
            return True

    def cancel(self,tid):
        with self._lock:
            if self._active==tid:
                self._request='cancelled'
                if self._token is not None: self._token.cancel('Persistent task cancelled by user')
                return True
            return self.store.transition(tid,'queued','cancelled') or self.store.transition(tid,'paused','cancelled')

    def emergency_stop(self):
        with self._lock:
            self._enabled=False
            self._request='cancelled'
            if self._token is not None: self._token.cancel('Emergency Stop')
            self.store.pause_queued()
            self._wake.set()

    def shutdown(self,timeout=8):
        self.emergency_stop()
        self._stop.set()
        self._wake.set()
        thread=self._thread
        if thread is not None and thread is not threading.current_thread(): thread.join(timeout)
        return thread is None or not thread.is_alive()

    def _emit(self,event):
        if self.on_progress is not None:
            try: self.on_progress(dict(event))
            except Exception: pass

    def _loop(self):
        while not self._stop.is_set():
            try:
                worked=asyncio.run(self.run_next())
            except Exception:
                worked=False
                with self._lock: self._enabled=False
                self._emit(dict(status='needs_review',error='Persistent worker stopped after an internal error'))
            if not worked:
                self._wake.wait(0.5)
                self._wake.clear()

    async def run_next(self):
        ownership=getattr(self,'background_ownership',None)
        if ownership is not None and not ownership.acquire(blocking=False): return False
        try: return await self._run_owned_task()
        finally:
            if ownership is not None: ownership.release()

    async def _run_owned_task(self):
        with self._lock:
            if self._active is not None or not self._enabled or self._stop.is_set() or self.executor.stopped or not self.executor.policy.autopilot_enabled or not self.idle_check(): return False
            task=self.store.claim_next()
            if task is None: return False
            tid=task['id']
            self._active=tid
            self._token=cancellation.TaskToken(tid)
            self._request=None
            token=self._token
        status='needs_review'
        error='Task interrupted; review journal'
        try:
            plan=task['plan']
            for cursor in range(task['cursor'],task['total']):
                with self._lock: requested=self._request
                if token.cancelled or self.executor.stopped or requested=='cancelled':
                    status,error='cancelled','Task cancelled at a safe boundary'
                    break
                if requested=='paused' or not self.executor.policy.autopilot_enabled or not self.idle_check():
                    status,error='paused','Task paused before the next step'
                    break
                step=dict(plan['steps'][cursor])
                # Dependencies were resolved and validated when the plan was stored.
                step['depends_on']=[]
                raw=dict(goal=plan['goal'],steps=[step])
                self._emit(dict(task_id=tid,status='running',completed=cursor,total=task['total'],step=step['id']))
                runner=VerifiedPlanRunner(self.executor,max_seconds=180,max_calls=12)
                result=await runner.run(raw,token=token,autopilot=True,on_receipt=lambda event:self.store.receipt(tid,event),on_progress=lambda event:self._emit({**event,'task_id':tid,'completed':cursor,'total':task['total']}))
                if not result['ok']:
                    status=result['status']
                    error=result.get('error') or 'Step not verified'
                    # Cancelled in-flight operations cannot safely resume from the same cursor.
                    if status=='cancelled' and result.get('calls',0)>0: status='needs_review'
                    break
                self.store.checkpoint(tid,cursor+1)
                self._emit(dict(task_id=tid,status='running',completed=cursor+1,total=task['total']))
            else:
                status,error='completed',''
        except Exception:
            status,error='needs_review','Task interrupted or journal update failed; inspect receipts before continuing'
        finally:
            try:
                self.store.transition(tid,'running',status,error)
                current=self.store.get(tid)
                self._emit(dict(task_id=tid,status=status,completed=current['cursor'],total=current['total'],error=error))
            finally:
                with self._lock:
                    self._active=None
                    self._token=None
                    self._request=None
        return True
