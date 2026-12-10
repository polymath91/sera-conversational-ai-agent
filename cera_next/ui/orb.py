from __future__ import annotations
import math,time
from collections import deque
from PySide6.QtCore import QPointF,QRectF,Qt,QTimer
from PySide6.QtGui import QColor,QPainter,QPen,QRadialGradient,QPainterPath
from PySide6.QtWidgets import QWidget
_STATE_COLORS={'disconnected':'#66748A','connecting':'#90A9DD','listening':'#42E4DF','thinking':'#AC96FF','speaking':'#8D8AFF','executing':'#F4C078','error':'#FF637F'}
class OrbWidget(QWidget):
    def __init__(self,parent=None):
        super().__init__(parent)
        self.setMinimumSize(160,160)
        self._state='disconnected'
        self._level=0.0
        self._target=0.0
        self._history=deque([0.0]*48,maxlen=48)
        self._angles={n:tuple((math.tau*i/n,math.cos(math.tau*i/n),math.sin(math.tau*i/n)) for i in range(n+1)) for n in (36,72,40,80)}
        self._last_level=time.monotonic()
        self._t0=time.monotonic()
        self._economy=False
        self._timer=QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(125)
        self._timer.timeout.connect(self._tick)
    def showEvent(self,event):
        super().showEvent(event)
        self._timer.start()
    def hideEvent(self,event):
        self._timer.stop()
        super().hideEvent(event)
    def _tick(self):
        if time.monotonic()-self._last_level>0.18:
            self._target*=0.78
        self._level+=0.3*(self._target-self._level)
        self._history.append(self._level)
        interval=16 if self._state in ('speaking','thinking','executing') or self._level>0.025 else (66 if self._state=='connecting' else 125)
        if self._economy: interval=max(80,interval)
        if self._timer.interval()!=interval:
            self._timer.setInterval(interval)
        self.update()
    def set_economy(self,enabled):
        self._economy=bool(enabled)
        self._timer.setInterval(100 if self._economy else 16)
        if self.isVisible(): self.update()

    def set_state(self,state):
        if state in _STATE_COLORS:
            if state!=self._state:
                self._target=0.0
            self._state=state
            self.update()
    @property
    def state(self):
        return self._state
    def set_level(self,level):
        self._target=max(0.0,min(1.0,float(level)))
        self._level+=0.25*(self._target-self._level)
        self._last_level=time.monotonic()
        if self._target>0.025 and self._timer.interval()>33:
            self._timer.setInterval(16)
        self.update()
    def paintEvent(self,event):
        p=QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t=time.monotonic()-self._t0
        w=min(self.width(),self.height())
        cx,cy=self.width()/2,self.height()/2
        color=QColor(_STATE_COLORS[self._state])
        energy=self._level if self._state in ('listening','speaking') else 0.0
        r=w*0.285
        pulse=1+0.025*math.sin(t*2.1)+0.08*energy
        glow=QRadialGradient(QPointF(cx,cy),r*1.7)
        glow.setColorAt(0,QColor(color.red(),color.green(),color.blue(),90))
        glow.setColorAt(0.62,QColor(color.red(),color.green(),color.blue(),35))
        glow.setColorAt(1,QColor(color.red(),color.green(),color.blue(),0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QPointF(cx,cy),r*1.7,r*1.7)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for i in range(3):
            ring=r*(1.18+i*0.19)*pulse
            p.setPen(QPen(QColor(color.red(),color.green(),color.blue(),76-i*19),1.0))
            p.drawEllipse(QPointF(cx,cy),ring,ring)
        samples=36 if self._economy else 72
        for i in range(samples):
            angle,cos_a,sin_a=self._angles[samples][i]
            sample=self._history[i%len(self._history)] if energy else 0.0
            inner=r*1.22
            outer=inner+w*(0.009+sample*0.075)
            p.setPen(QPen(QColor(color.red(),color.green(),color.blue(),95+int(sample*140)),max(1.0,w*0.003)))
            p.drawLine(QPointF(cx+cos_a*inner,cy+sin_a*inner),QPointF(cx+cos_a*outer,cy+sin_a*outer))
        core=QRadialGradient(QPointF(cx-r*0.25,cy-r*0.35),r*1.55)
        core.setColorAt(0,QColor('#F1F7FF'))
        core.setColorAt(0.18,color)
        core.setColorAt(0.63,QColor('#252B57'))
        core.setColorAt(1,QColor('#080D1B'))
        p.setPen(QPen(color,1.4))
        p.setBrush(core)
        p.drawEllipse(QPointF(cx,cy),r*pulse,r*pulse)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for i in range(3):
            path=QPainterPath()
            segments=40 if self._economy else 80
            for j in range(segments+1):
                a,cos_a,sin_a=self._angles[segments][j]
                rr=r*(0.72+0.09*math.sin(a*3+t*(0.8+i*0.2)+i*2)+0.05*energy*math.sin(a*7-t*5))
                point=QPointF(cx+rr*cos_a,cy+rr*sin_a)
                path.moveTo(point) if j==0 else path.lineTo(point)
            p.setPen(QPen(QColor(190,219,255,70+i*20),1.1))
            p.drawPath(path)
        if self._state in ('thinking','executing','connecting'):
            rr=r*1.44
            pen=QPen(color,2.4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawArc(QRectF(cx-rr,cy-rr,rr*2,rr*2),int(t*120*16)%5760,100*16)
        p.end()
