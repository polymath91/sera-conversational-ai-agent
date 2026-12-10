import time, sys, platform, socket, threading, sqlite3, json
from collections import deque
from pathlib import Path
from .security import redact
from . import __version__ as VERSION
_START=time.monotonic()
_LOCK=threading.RLock()
_EVENTS=deque(maxlen=200)
def record(component,event,elapsed_ms=None,error=None):
    item=dict(timestamp=time.time(),component=redact(component)[:64],event=redact(event)[:64])
    if elapsed_ms is not None: item['elapsed_ms']=round(max(0,float(elapsed_ms)),1)
    if error is not None: item['error_type']=type(error).__name__ if isinstance(error,BaseException) else redact(error)[:200]
    with _LOCK: _EVENTS.append(item)
def snapshot():
    with _LOCK: events=list(_EVENTS)
    return dict(version=VERSION,uptime_s=round(time.monotonic()-_START,1),events=events)
def loopback_health(port):
    try:
        with socket.create_connection(('127.0.0.1',int(port)),timeout=0.25): return True
    except OSError: return False
def self_check():
    from . import config
    report=snapshot()
    report.update(platform=platform.system(),python=platform.python_version(),packaged=bool(getattr(sys,'frozen',False)),python_threads=threading.active_count(),ollama_port_reachable=loopback_health(11434))
    try:
        import psutil
        proc=psutil.Process()
        report.update(rss_mib=round(proc.memory_info().rss/1048576,1),os_threads=proc.num_threads(),available_ram_mib=round(psutil.virtual_memory().available/1048576,1))
    except Exception as exc: report['resource_check']=type(exc).__name__
    databases=dict()
    for path in sorted(config.state_dir().glob('*.sqlite3'))[:10]:
        try:
            with __import__('contextlib').closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.5)) as db:
                databases[path.name]=db.execute('PRAGMA quick_check(1)').fetchone()[0]=='ok'
        except Exception as exc: databases[path.name]=type(exc).__name__
    report['database_integrity']=databases
    return report
def formatted_check():
    return redact(json.dumps(self_check(),indent=2,ensure_ascii=False))
