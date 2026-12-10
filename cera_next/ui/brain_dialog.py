from PySide6.QtWidgets import QDialog,QVBoxLayout,QLabel,QPlainTextEdit,QPushButton
from PySide6.QtCore import QTimer
class BrainDialog(QDialog):
    def __init__(self,controller,parent=None):
        super().__init__(parent)
        self.controller=controller
        self.setWindowTitle('Cera - Brain status')
        self.resize(650,520)
        layout=QVBoxLayout(self)
        info=QLabel('Session metrics for secondary and local text brains. Cloud costs are unknown unless rates are configured; local inference has no API charge. Voice metadata is displayed separately as the latest reported snapshot, not summed billing usage.')
        info.setWordWrap(True)
        layout.addWidget(info)
        self.details=QPlainTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details)
        button=QPushButton('Close')
        button.clicked.connect(self.accept)
        layout.addWidget(button)
        self.timer=QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1500)
        self.refresh()
    def refresh(self):
        router=getattr(self.controller,'_router',None)
        if router is None or not hasattr(router,'snapshot'):
            self.details.setPlainText('Brain router unavailable')
            return
        state=router.snapshot()
        metrics=state['metrics']
        route=state['route']
        lines=['LAST ROUTE']+[str(k)+': '+str(v) for k,v in route.items()]+[str(),'SESSION USAGE']+[str(k)+': '+str(v) for k,v in metrics.items()]+[str(),'PROVIDER HEALTH (last observed; not a live connectivity probe)']
        for provider in state['providers']:
            lines.append(str(provider.get('name'))+' | '+('disabled' if not provider.get('enabled') else ('available to attempt' if provider.get('healthy') else 'cooldown'))+' | cooldown: '+str(round(provider.get('cooldown_s',0),1))+'s')
            lines.append('Models: '+', '.join(provider.get('models',[])))
        lines.extend([str(),'VOICE BRAIN - LATEST REPORTED METADATA']+[str(k)+': '+str(v) for k,v in state.get('voice',dict()).items()])
        self.details.setPlainText(chr(10).join(lines))
