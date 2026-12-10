from dataclasses import dataclass,asdict
from pathlib import Path, PureWindowsPath
from . import cancellation
import threading

ALIASES={'chrome':'chrome.exe','google chrome':'chrome.exe','opera':'opera.exe','opera gx':'opera.exe','edge':'msedge.exe','microsoft edge':'msedge.exe','vs code':'code.exe','visual studio code':'code.exe','vscode':'code.exe','notepad':'notepad.exe','explorer':'explorer.exe','file explorer':'explorer.exe','windows terminal':'windowsterminal.exe','terminal':'windowsterminal.exe','powershell':'powershell.exe','calculator':'calculatorapp.exe'}
_INPUT_LOCK=threading.RLock()

def process_name(app):
    name=str(app or '').strip().casefold()
    if not name or len(name)>100 or any(c in name for c in (chr(92),chr(47),chr(58),chr(0))): raise ValueError('Use an application name, not a path')
    return ALIASES.get(name,name if name.endswith('.exe') else name+'.exe')

@dataclass(frozen=True)
class WindowTarget:
    hwnd:int
    pid:int
    created:float
    exe:str
    title:str

    def identity(self):
        return (self.hwnd,self.pid,self.created,self.exe.casefold())

class NativeWindows:
    def snapshot(self,hwnd):
        import win32gui,win32process,psutil
        try:
            if not win32gui.IsWindow(hwnd): return None
            _,pid=win32process.GetWindowThreadProcessId(hwnd)
            proc=psutil.Process(pid)
            exe=proc.exe()
            if not exe: return None
            return WindowTarget(int(hwnd),int(pid),proc.create_time(),exe,win32gui.GetWindowText(hwnd))
        except Exception: return None

    def windows(self):
        import win32gui
        rows=[]
        def visit(hwnd,unused):
            if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd):
                target=self.snapshot(hwnd)
                if target is not None: rows.append(target)
            return True
        win32gui.EnumWindows(visit,None)
        return rows

    def foreground(self):
        import win32gui
        return self.snapshot(win32gui.GetForegroundWindow())

    def focus(self,target):
        import win32gui,win32con
        from tools.os_control import _bring_window_to_front
        return _bring_window_to_front(win32gui,win32con,target.hwnd)

    def hotkey(self,keys):
        from tools.os_control import ui_hotkey
        return ui_hotkey(keys)

    def scroll(self,amount):
        import win32gui,win32con
        from tools.os_control import ui_scroll
        target=self.foreground()
        if target is None: return dict(ok=False,error='No foreground target')
        point=win32gui.GetCursorPos()
        under=win32gui.WindowFromPoint(point)
        if not under or win32gui.GetAncestor(under,win32con.GA_ROOT)!=target.hwnd:
            return dict(ok=False,error='Pointer is not over the verified application; use desktop_visual_input to scroll a named control')
        if cancellation.cancelled(): return dict(ok=False,error='Scroll cancelled')
        current=self.foreground()
        if current is None or current.identity()!=target.identity(): return dict(ok=False,error='Foreground changed before scrolling')
        return ui_scroll(amount)

class DesktopTargetEngine:
    def __init__(self,backend=None):
        self.backend=backend or NativeWindows()
        self._locks={}
        self._lock=threading.RLock()

    def _app_lock(self,name):
        with self._lock: return self._locks.setdefault(name,threading.RLock())

    def resolve(self,app,title=''):
        name=process_name(app)
        needle=str(title or '').strip().casefold()
        matches=[w for w in self.backend.windows() if PureWindowsPath(w.exe).name.casefold()==name and (not needle or needle in w.title.casefold())]
        if not matches: raise ValueError('Requested application window not found')
        if len(matches)==1: return matches[0]
        active=self.backend.foreground()
        if not needle and active is not None:
            for candidate in matches:
                if candidate.identity()==active.identity(): return candidate
        raise ValueError('Multiple matching windows; specify the exact window title')

    def same_target(self,target,foreground=False):
        current=self.backend.foreground() if foreground else self.backend.snapshot(target.hwnd)
        return current is not None and current.identity()==target.identity()

    def perform(self,app,title='',operation=None):
        attempted=False
        try:
            name=process_name(app)
            with self._app_lock(name),_INPUT_LOCK:
                if cancellation.cancelled(): raise RuntimeError('Action cancelled before focus')
                target=self.resolve(app,title)
                if not self.same_target(target): raise RuntimeError('Window identity changed')
                if not self.backend.focus(target) or not self.same_target(target,foreground=True): return dict(ok=False,verified=False,attempted=False,failure_kind='focus_lost',error='Requested window could not be focused and verified')
                if operation is None: return dict(ok=True,verified=True,target=asdict(target))
                if not self.same_target(target,foreground=True): return dict(ok=False,verified=False,attempted=False,failure_kind='focus_lost',error='Foreground changed before input')
                if cancellation.cancelled(): raise RuntimeError('Action cancelled before input')
                attempted=True
                result=operation()
                same=self.same_target(target,foreground=True)
                ok=bool(isinstance(result,dict) and result.get('ok') and same)
                return dict(ok=ok,verified=ok,target=asdict(target),effect_verified=False,input_result=result,error=None if ok else 'Input failed or foreground changed; action not retried')
        except Exception as exc: return dict(ok=False,verified=False,attempted=attempted,error=str(exc)[:300])

    def hotkey(self,app,keys,title=''):
        parts=[p.strip().lower() for p in str(keys).replace('+',' ').split() if p.strip()]
        if not parts or len(parts)>4 or any(len(p)>24 or not p.replace('_','').isalnum() for p in parts): return dict(ok=False,verified=False,error='Invalid key combination')
        return self.perform(app,title,lambda:self.backend.hotkey(parts))

    def scroll(self,app,amount,title=''):
        try: amount=int(amount)
        except (TypeError,ValueError): return dict(ok=False,verified=False,error='Invalid scroll amount')
        if not -20<=amount<=20 or not amount: return dict(ok=False,verified=False,error='Use between -20 and 20 scroll units')
        return self.perform(app,title,lambda:self.backend.scroll(amount))

ENGINE=DesktopTargetEngine()

def focus_app(app,title=''): return ENGINE.perform(app,title)
def app_hotkey(app,keys,title=''): return ENGINE.hotkey(app,keys,title)
def app_scroll(app,amount,title=''): return ENGINE.scroll(app,amount,title)
def window_targets():
    try: return dict(ok=True,verified=True,windows=[asdict(w) for w in ENGINE.backend.windows()[:100]])
    except Exception as exc: return dict(ok=False,verified=False,error=str(exc)[:300])
