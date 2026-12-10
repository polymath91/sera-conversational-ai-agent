import asyncio,logging,sys,threading,time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from .security import RedactingFilter
from .diagnostics import record
log=logging.getLogger('cera_next.faults')

def report(component,event,exc=None):
    try:
        record(component,event,error=exc)
    except Exception: pass
    log.error('component=%s event=%s exception_type=%s',component,event,type(exc).__name__ if exc else 'None')

def install(directory):
    root=logging.getLogger()
    directory=Path(directory)
    directory.mkdir(parents=True,exist_ok=True)
    path=directory/'runtime.log'
    if not any(getattr(handler,'baseFilename',None)==str(path.resolve()) for handler in root.handlers):
        handler=RotatingFileHandler(path,maxBytes=1048576,backupCount=3,encoding='utf-8')
        handler.setLevel(logging.WARNING)
        handler.addFilter(RedactingFilter())
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
        root.addHandler(handler)
    def unhandled(kind,value,traceback):
        report('python','unhandled_exception',value)
    def thread_failed(args):
        report('thread','unhandled_exception',args.exc_value)
    sys.excepthook=unhandled
    threading.excepthook=thread_failed
    return path

def async_exception_handler(loop,context):
    report('asyncio','unhandled_task_exception',context.get('exception'))

class ExecutionWatchdog:
    def __init__(self,guard,interval=2.0,threshold=30.0):
        self.guard=guard
        self.interval=interval
        self.threshold=threshold
        self._stop=threading.Event()
        self._thread=None
        self._reported=False
    def start(self):
        if self._thread is not None and self._thread.is_alive(): return
        self._stop.clear()
        self._thread=threading.Thread(target=self._run,name='cera-execution-watchdog',daemon=True)
        self._thread.start()
    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                stats=self.guard.snapshot()
                stalled=stats['oldest_s']>=self.threshold
                if stalled and not self._reported:
                    report('executor','long_running_worker')
                self._reported=stalled
            except Exception as exc: report('watchdog','inspection_failed',exc)
    def close(self):
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread(): self._thread.join(timeout=1.0)
