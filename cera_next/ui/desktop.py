from __future__ import annotations
import sys,ctypes
from PySide6.QtCore import QObject,Qt,QPoint,QAbstractNativeEventFilter
from PySide6.QtGui import QColor,QIcon,QPixmap,QPainter
from PySide6.QtWidgets import QApplication,QWidget,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QSystemTrayIcon,QMenu
from .orb import OrbWidget
class GlobalShortcuts(QAbstractNativeEventFilter):
    def __init__(self,callbacks,api=None):
        super().__init__()
        self.callbacks=callbacks
        self.registered=set()
        self.api=api if api is not None else (ctypes.windll.user32 if sys.platform=='win32' else None)
    def register(self):
        if self.api is None:
            return set()
        for identifier,key in ((4101,0x20),(4102,0x1B),(4103,0x4D)):
            if identifier not in self.registered and self.api.RegisterHotKey(None,identifier,0x4003,key):
                self.registered.add(identifier)
        return set(self.registered)
    def dispatch(self,identifier):
        if identifier in self.registered and identifier in self.callbacks:
            self.callbacks[identifier]()
            return True
        return False
    def nativeEventFilter(self,event_type,message):
        if sys.platform=='win32' and bytes(event_type) in (b'windows_generic_MSG',b'windows_dispatcher_MSG'):
            from ctypes import wintypes
            msg=wintypes.MSG.from_address(int(message))
            if msg.message==0x0312 and self.dispatch(int(msg.wParam)):
                return True,0
        return False,0
    def close(self):
        if self.api is not None:
            for identifier in tuple(self.registered):
                self.api.UnregisterHotKey(None,identifier)
        self.registered.clear()
class FloatingCompanion(QWidget):
    def __init__(self,desktop):
        super().__init__(None,Qt.WindowType.Tool|Qt.WindowType.WindowStaysOnTopHint)
        self.desktop=desktop
        self.setWindowTitle('C E R A - Companion')
        self.setObjectName('root')
        self.setFixedSize(252,310)
        layout=QVBoxLayout(self)
        layout.setContentsMargins(12,10,12,12)
        title=QLabel('C E R A')
        title.setObjectName('appTitle')
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        self.orb=OrbWidget()
        layout.addWidget(self.orb,1)
        self.state_label=QLabel('Disconnected')
        self.state_label.setObjectName('voiceState')
        self.state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.state_label)
        row=QHBoxLayout()
        self.mute=QPushButton('Mute')
        self.mute.clicked.connect(desktop.toggle_mute)
        row.addWidget(self.mute)
        restore=QPushButton('Expand')
        restore.clicked.connect(desktop.restore)
        row.addWidget(restore)
        layout.addLayout(row)
        stop=QPushButton('Stop All')
        self.stop_button=stop
        stop.setObjectName('danger')
        stop.clicked.connect(desktop.toggle_emergency)
        layout.addWidget(stop)
    def set_state(self,state):
        self.orb.set_state(state)
        self.state_label.setText(state.capitalize())
        self.state_label.setProperty('state',state)
        self.state_label.style().unpolish(self.state_label)
        self.state_label.style().polish(self.state_label)
    def closeEvent(self,event):
        self.desktop.restore()
        event.accept()
class DesktopIntegration(QObject):
    def __init__(self,window,enable_native=True):
        super().__init__(window)
        self.window=window
        self.app=QApplication.instance()
        self.native_enabled=enable_native
        self.closed=False
        self.floating=FloatingCompanion(self)
        self.tray=None
        self.stop_action=None
        self.shortcuts=GlobalShortcuts({4101:self.toggle,4102:self.stop,4103:self.toggle_mute})
        if enable_native and QSystemTrayIcon.isSystemTrayAvailable():
            self.tray=QSystemTrayIcon(self._icon(),self)
            self.tray.setToolTip('CERA - Desktop companion')
            menu=QMenu(window)
            for name,callback in [('Show CERA',self.restore),('Floating companion',self.show_floating),('Toggle microphone',self.toggle_mute),('Stop All',self.toggle_emergency),('Workflows and approvals',self.open_workflows),('Quit CERA',self.quit)]:
                action=menu.addAction(name,callback)
                if name=='Stop All': self.stop_action=action
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(self._tray_activated)
            self.tray.show()
        if enable_native:
            self.app.installNativeEventFilter(self.shortcuts)
            self.shortcuts.register()
        self.app.aboutToQuit.connect(self.close)
        controller=getattr(self.window,'_controller',None)
        self.set_emergency_state(bool(getattr(controller,'emergency_stopped',False)))
    @staticmethod
    def _icon():
        from pathlib import Path
        import sys
        root=Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parents[2]))
        icon_path=root/'assets'/'sera.ico'
        if icon_path.is_file():
            icon=QIcon(str(icon_path))
            if not icon.isNull(): return icon
        pix=QPixmap(64,64)
        pix.fill(Qt.GlobalColor.transparent)
        p=QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QColor('#42E4DF'))
        p.setBrush(QColor('#252B57'))
        p.drawEllipse(4,4,56,56)
        p.setPen(QColor('#EAF5FF'))
        font=p.font()
        font.setPixelSize(30)
        font.setBold(True)
        p.setFont(font)
        p.drawText(pix.rect(),Qt.AlignmentFlag.AlignCenter,'C')
        p.end()
        return QIcon(pix)
    def _tray_activated(self,reason):
        if reason==QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle()
    def toggle(self):
        if self.window.isVisible():
            self.show_floating()
        else:
            self.restore()
    def show_floating(self):
        if self.closed:
            return
        self.floating.set_state(self.window.orb.state)
        self.floating.mute.setText('Unmute' if self.window.mute_btn.isChecked() else 'Mute')
        screen=self.window.screen() or self.app.primaryScreen()
        if screen:
            area=screen.availableGeometry()
            self.floating.move(area.right()-self.floating.width()-18,area.bottom()-self.floating.height()-18)
        self.floating.show()
        self.window.hide()
    def restore(self):
        if not self.closed:
            self.floating.hide()
            self.window.showNormal()
            self.window.raise_()
            self.window.activateWindow()
    def toggle_mute(self):
        self.window.mute_btn.setChecked(not self.window.mute_btn.isChecked())
        self.window._on_mute()
        self.floating.mute.setText('Unmute' if self.window.mute_btn.isChecked() else 'Mute')
    def toggle_emergency(self):
        self.window._toggle_emergency_control()

    def set_emergency_state(self,stopped):
        label='Resume' if stopped else 'Stop All'
        self.floating.stop_button.setText(label)
        if self.stop_action is not None: self.stop_action.setText(label)

    def stop(self):
        self.window._on_emergency_stop()
    def open_workflows(self):
        self.restore()
        self.window._open_workflows()
    def set_state(self,state):
        self.floating.set_state(state)
        if self.tray:
            self.tray.setToolTip('CERA | '+state.capitalize())
    def set_level(self,level,state):
        if self.floating.isVisible() and self.floating.orb.state==state:
            self.floating.orb.set_level(level)
    def workflow_event(self,event):
        kind=event.get('kind')
        if self.tray and kind in ('reminder','approval'):
            message='A workflow needs your approval. Open Activity to review the exact step.' if kind=='approval' else 'A scheduled CERA reminder is due. Open CERA to view it.'
            self.tray.showMessage('CERA',message,QSystemTrayIcon.MessageIcon.Information,5000)
        if kind=='approval' and not self.window.isVisible():
            self.restore()
    def quit(self):
        self.close()
        self.window.close()
        self.app.quit()
    def close(self):
        if self.closed:
            return
        self.closed=True
        self.shortcuts.close()
        self.app.removeNativeEventFilter(self.shortcuts) if self.native_enabled else None
        self.floating.hide()
        if self.tray:
            self.tray.hide()
