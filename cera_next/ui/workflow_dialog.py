from datetime import datetime
import time
from PySide6.QtCore import QTimer,Qt
from PySide6.QtWidgets import QDialog,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QPlainTextEdit,QListWidget,QListWidgetItem,QLineEdit,QComboBox,QSpinBox,QMessageBox
from .. import routines
class WorkflowDialog(QDialog):
    def __init__(self,controller,parent=None):
        super().__init__(parent)
        self.controller=controller
        self.engine=controller._workflow_engine
        self.setWindowTitle('CERA - Automation and Activity')
        self.resize(760,680)
        layout=QVBoxLayout(self)
        self.state_label=QLabel()
        layout.addWidget(self.state_label)
        self.workflows=QListWidget()
        layout.addWidget(self.workflows,1)
        self.name=QLineEdit()
        self.name.setPlaceholderText('Workflow name')
        layout.addWidget(self.name)
        self.routine=QComboBox()
        self.routine.addItems(['Reminder','Workspace startup','Repository inspection','Local service health'])
        layout.addWidget(self.routine)
        self.argument=QLineEdit()
        layout.addWidget(self.argument)
        self.trigger=QComboBox()
        self.trigger.addItems(['Manual','Once','Repeat','App startup event','Service unhealthy event','Repository changed event'])
        layout.addWidget(self.trigger)
        self.minutes=QSpinBox()
        self.minutes.setRange(1,525600)
        self.minutes.setValue(5)
        self.minutes.setSuffix(' minutes')
        layout.addWidget(self.minutes)
        self.routine.currentIndexChanged.connect(self._hint)
        self._hint()
        row=QHBoxLayout()
        for text,callback in [('Create workflow',self.create),('Run selected',self.run_selected),('Disable selected',self.disable_selected)]:
            button=QPushButton(text)
            button.clicked.connect(callback)
            row.addWidget(button)
        layout.addLayout(row)
        self.approval_label=QLabel('No pending workflow approvals')
        self.approval_label.setWordWrap(True)
        self.approval_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.approval_label)
        row=QHBoxLayout()
        self.approve_btn=QPushButton('Approve exact step')
        self.deny_btn=QPushButton('Deny')
        self.approve_btn.clicked.connect(lambda:self.resolve(True))
        self.deny_btn.clicked.connect(lambda:self.resolve(False))
        row.addWidget(self.approve_btn)
        row.addWidget(self.deny_btn)
        stop=QPushButton('EMERGENCY STOP')
        stop.clicked.connect(controller.emergency_stop)
        row.addWidget(stop)
        resume=QPushButton('Resume scheduler')
        resume.clicked.connect(self.resume)
        row.addWidget(resume)
        layout.addLayout(row)
        self.timeline=QPlainTextEdit()
        self.timeline.setReadOnly(True)
        layout.addWidget(self.timeline,2)
        self.displayed_approval=None
        self.timer=QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(750)
        self.refresh()
    def _hint(self,*args):
        self.argument.setPlaceholderText(['Reminder message','Apps: notepad,calculator,explorer,vscode','Approved repository root','Local TCP port'][self.routine.currentIndex()])
    def selected(self):
        item=self.workflows.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None
    def create(self):
        if self.engine is None:
            return
        try:
            value=self.argument.text().strip()
            index=self.routine.currentIndex()
            if index==0:
                steps=routines.reminder(value)
            elif index==1:
                steps=routines.workspace_startup([app.strip().lower() for app in value.split(',')])
            elif index==2:
                steps=routines.repository_inspection(value)
            else:
                steps=routines.service_check(int(value))
            choice=self.trigger.currentIndex()
            trigger=['manual','once','interval','event','event','event'][choice]
            event=['app_startup','service_unhealthy','repository_changed'][choice-3] if choice>=3 else None
            seconds=self.minutes.value()*60
            self.engine.store.create(self.name.text(),steps,trigger,due=time.time()+seconds if choice in (1,2) else None,interval_s=seconds if choice==2 else None,event=event)
            self.refresh()
        except Exception as exc:
            QMessageBox.warning(self,'Workflow not created',str(exc))
    def run_selected(self):
        if self.engine and self.selected():
            if not self.engine.submit(self.selected()):
                QMessageBox.information(self,'Workflow','Scheduler paused, workflow disabled or already active.')
    def disable_selected(self):
        if self.engine and self.selected():
            self.engine.store.disable(self.selected())
            self.refresh()
    def resolve(self,granted):
        if self.engine and self.displayed_approval:
            self.engine.approve(self.displayed_approval,granted)
            self.displayed_approval=None
            self.refresh()
    def resume(self):
        if QMessageBox.question(self,'Resume automation','Resume scheduled workflows? Overdue schedules may run. Sensitive steps still require approval.')==QMessageBox.StandardButton.Yes:
            self.controller.resume_workflows()
            self.refresh()
    def refresh(self):
        if self.engine is None:
            self.state_label.setText('Automation unavailable')
            self.approve_btn.setEnabled(False)
            self.deny_btn.setEnabled(False)
            return
        self.state_label.setText('SCHEDULER PAUSED' if self.engine.stopped.is_set() else 'SCHEDULER ACTIVE')
        selected=self.selected()
        self.workflows.clear()
        for row in self.engine.store.list_workflows():
            item=QListWidgetItem(row['name']+' | '+row['trigger']+(' | enabled' if row['enabled'] else ' | disabled'))
            item.setData(Qt.ItemDataRole.UserRole,row['id'])
            self.workflows.addItem(item)
            if row['id']==selected:
                self.workflows.setCurrentItem(item)
        pending=self.engine.pending_approval()
        self.displayed_approval=pending['id'] if pending else None
        self.approval_label.setText(('Approve launching '+pending['app']+'? Workflow step '+str(pending['step']+1)) if pending else 'No pending workflow approvals')
        self.approve_btn.setEnabled(bool(pending))
        self.deny_btn.setEnabled(bool(pending))
        rows=self.engine.store.timeline(150)
        text=chr(10).join(datetime.fromtimestamp(row['ts']).strftime('%H:%M:%S')+' | '+row['action']+' | '+row['status']+' | '+row['detail'] for row in rows)
        if text!=self.timeline.toPlainText():
            self.timeline.setPlainText(text)
