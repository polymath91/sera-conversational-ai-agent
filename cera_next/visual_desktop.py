from dataclasses import dataclass
import time
from . import cancellation
from .desktop_target import DesktopTargetEngine,NativeWindows

@dataclass(frozen=True)
class Control:
    label: str
    rect: tuple
    method: str
    kind: str = ''
    confidence: float = 1.0
    native: object = None

def _label(text):
    return ' '.join(str(text or '').casefold().split())

def _center(rect):
    x1,y1,x2,y2=rect
    return int((x1+x2)/2),int((y1+y2)/2)

def _inside(inner,outer):
    return outer[0]<=inner[0]<inner[2]<=outer[2] and outer[1]<=inner[1]<inner[3]<=outer[3]

class VisualBackend(NativeWindows):
    def window_rect(self,target):
        import win32gui
        return tuple(win32gui.GetWindowRect(target.hwnd))

    def capture(self,target):
        import mss,numpy as np
        x1,y1,x2,y2=self.window_rect(target)
        if x2<=x1 or y2<=y1 or (x2-x1)*(y2-y1)>16000000: raise RuntimeError('Invalid or excessively large window')
        with mss.mss() as sct:
            screen=sct.monitors[0]
            if not _inside((x1,y1,x2,y2),(screen['left'],screen['top'],screen['left']+screen['width'],screen['top']+screen['height'])): raise RuntimeError('Target window is partly outside the visible desktop')
            shot=sct.grab(dict(left=x1,top=y1,width=x2-x1,height=y2-y1))
            return np.asarray(shot)[:,:,:3].copy(),(x1,y1,x2,y2)

    def uia_controls(self,target):
        from tools import ui_control as ui
        import uiautomation as auto
        root=auto.ControlFromHandle(target.hwnd)
        if root is None: raise RuntimeError('UI Automation unavailable')
        controls=[]
        for control in ui._walk_controls(root):
            if cancellation.cancelled(): break
            if isinstance(control,tuple): control=control[0]
            try:
                if not ui._is_visible(control): continue
                name=ui._control_name(control)
                kind=ui._control_type(control)
                r=control.BoundingRectangle
                rect=(int(r.left),int(r.top),int(r.right),int(r.bottom))
                if name and _inside(rect,self.window_rect(target)): controls.append(Control(name,rect,'uia',kind,1.0,control))
            except Exception: continue
            if len(controls)>=300: break
        return controls

    def visual_controls(self,target,frame):
        from tools import ui_control as ui
        image,rect=frame
        _,engine=ui._load_ocr_engine()
        detections=ui._normalize_ocr_output(engine(image))
        controls=[]
        for points,label,confidence in detections[:300]:
            box=(rect[0]+int(min(x for x,y in points)),rect[1]+int(min(y for x,y in points)),rect[0]+int(max(x for x,y in points)),rect[1]+int(max(y for x,y in points)))
            if confidence>=0.80 and _inside(box,rect): controls.append(Control(label,box,'ocr','visible_text',float(confidence)))
        return controls

    def owns_point(self,target,point):
        import win32gui,win32con
        hwnd=win32gui.WindowFromPoint(tuple(point))
        return bool(hwnd and win32gui.GetAncestor(hwnd,win32con.GA_ROOT)==target.hwnd)

    def click_at(self,point):
        import pyautogui
        pyautogui.click(*point)

    def type_text(self,text):
        from tools.ui_control import _send_unicode_input
        if not _send_unicode_input(text): raise RuntimeError('Unicode input delivery failed')

    def drag_points(self,start,end):
        import pyautogui
        pyautogui.moveTo(*start)
        pyautogui.dragTo(*end,duration=0.35,button='left')

    def scroll_at(self,point,amount):
        import pyautogui
        pyautogui.moveTo(*point)
        pyautogui.scroll(amount)

    def control_value(self,control):
        if control.native is None: return None
        # Read actual editable value, not the accessibility name or help text.
        pattern=control.native.GetValuePattern()
        if pattern is None: return None
        return str(pattern.Value or '')

class VisualDesktopEngine:
    def __init__(self,backend=None):
        self.backend=backend or VisualBackend()
        self.targets=DesktopTargetEngine(self.backend)

    def _guard(self,target):
        if cancellation.cancelled(): raise RuntimeError('Action cancelled')
        current=self.backend.snapshot(target.hwnd)
        foreground=self.backend.foreground()
        if current is None or foreground is None or current.identity()!=target.identity() or foreground.identity()!=target.identity(): raise RuntimeError('Application identity or focus changed')

    def _locate(self,target,label,frame,edit=False):
        wanted=_label(label)
        if not wanted: raise ValueError('Specify a visible control label')
        try: native=self.backend.uia_controls(target)
        except Exception: native=[]
        matches=[c for c in native if _label(c.label)==wanted and (not edit or any(k in c.kind.casefold() for k in ('edit','document','textbox')))]
        if len(matches)>1: raise RuntimeError('Ambiguous UI Automation control')
        if matches: return matches[0]
        visual=self.backend.visual_controls(target,frame)
        matches=[c for c in visual if _label(c.label)==wanted and c.confidence>=0.80]
        if len(matches)!=1: raise RuntimeError('Visual target missing or ambiguous')
        if edit: raise RuntimeError('OCR identifies visible text, not a verified editable field; use a verified UIA edit control')
        return matches[0]

    def _check_point(self,target,point,rect):
        self._guard(target)
        x,y=point
        if not rect[0]<=x<rect[2] or not rect[1]<=y<rect[3] or not self.backend.owns_point(target,point): raise RuntimeError('Control is outside or obscured by another window')

    def _change(self,before,after):
        import numpy as np
        a,ar=before;b,br=after
        if ar!=br or a.shape!=b.shape: return 1.0
        return float(np.mean(np.max(np.abs(a.astype(np.int16)-b.astype(np.int16)),axis=2)>20))

    def execute(self,app,action,label='',text='',destination='',amount=3,title=''):
        from .desktop_target import _INPUT_LOCK
        attempted=False
        try:
            action=str(action).casefold().strip()
            if action not in ('inspect','find','click','type','drag','scroll'): raise ValueError('Unsupported visual action')
            if action=='type' and (not isinstance(text,str) or not text or len(text)>4000): raise ValueError('Type text must contain 1 to 4000 characters')
            if action=='scroll' and (isinstance(amount,bool) or not isinstance(amount,int) or not -20<=amount<=20 or not amount): raise ValueError('Scroll amount must be a nonzero integer from -20 to 20')
            with _INPUT_LOCK:
                if cancellation.cancelled(): raise RuntimeError('Action cancelled')
                target=self.targets.resolve(app,title)
                current=self.backend.snapshot(target.hwnd)
                if current is None or current.identity()!=target.identity(): raise RuntimeError('Window identity changed before focus')
                if not self.backend.focus(target): raise RuntimeError('Cannot focus requested application')
                self._guard(target)
                before=self.backend.capture(target)
                if action=='inspect':
                    try: controls=self.backend.uia_controls(target)
                    except Exception: controls=[]
                    if not controls: controls=self.backend.visual_controls(target,before)
                    self._guard(target)
                    return dict(ok=True,verified=True,attempted=False,app=app,controls=[dict(label=c.label,rect=c.rect,method=c.method,kind=c.kind,confidence=c.confidence) for c in controls[:80]])
                control=self._locate(target,label,before,edit=action=='type')
                if action=='find':
                    self._guard(target)
                    return dict(ok=True,verified=True,attempted=False,app=app,label=control.label,rect=control.rect,method=control.method)
                fresh=self.backend.capture(target)
                if before[1]!=fresh[1] or self._change(before,fresh)>0.005:
                    control=self._locate(target,label,fresh,edit=action=='type')
                    before=fresh
                point=_center(control.rect)
                self._check_point(target,point,before[1])
                end=None
                if action=='drag':
                    end=_center(self._locate(target,destination,before).rect)
                    self._check_point(target,end,before[1])
                    # Reject a drag crossing another application, not only obscured endpoints.
                    steps=max(1,min(300,max(abs(end[0]-point[0]),abs(end[1]-point[1]))//8+1))
                    for i in range(1,steps):
                        sample=(round(point[0]+(end[0]-point[0])*i/steps),round(point[1]+(end[1]-point[1])*i/steps))
                        self._check_point(target,sample,before[1])
                prior_value=None
                if action=='type':
                    if any(c in text for c in (chr(10),chr(13),chr(9))): raise ValueError('Multiline or control-key input is not supported by this visual text action')
                    prior_value=self.backend.control_value(control)
                    if prior_value is None: raise RuntimeError('Editable value cannot be read safely')
                self._check_point(target,point,before[1])
                attempted=True
                if action=='click': self.backend.click_at(point)
                elif action=='scroll': self.backend.scroll_at(point,amount)
                elif action=='drag': self.backend.drag_points(point,end)
                elif action=='type':
                    self.backend.click_at(point)
                    self._guard(target)
                    self.backend.type_text(text)
                changed=0.0
                readback=False
                for _ in range(5):
                    time.sleep(0.12)
                    self._guard(target)
                    after=self.backend.capture(target)
                    changed=max(changed,self._change(before,after))
                    if action=='type':
                        try:
                            current=self._locate(target,label,after,edit=True)
                            value=self.backend.control_value(current)
                            readback=value is not None and value!=prior_value and text in value
                        except Exception: readback=False
                        if readback: break
                    elif changed>0.002: break
                verified=readback if action=='type' else changed>0.002
                return dict(ok=verified,verified=verified,attempted=True,app=app,method=control.method,label=control.label,screen_changed=changed>0.002,changed_fraction=round(changed,4),text_readback_verified=readback,semantic_effect_verified=readback,error=None if verified else 'Input delivered but effect not verified; do not repeat blindly')
        except Exception as exc: return dict(ok=False,verified=False,attempted=attempted,error=str(exc))

_ENGINE=None
def visual_desktop_action(app,action,label='',text='',destination='',amount=3,title=''):
    global _ENGINE
    if _ENGINE is None: _ENGINE=VisualDesktopEngine()
    return _ENGINE.execute(app,action,label,text,destination,amount,title)
