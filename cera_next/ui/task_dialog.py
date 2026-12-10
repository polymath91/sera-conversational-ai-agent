import json,time
from PySide6.QtCore import Qt,QTimer,QDateTime
from PySide6.QtWidgets import QDialog,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QPlainTextEdit,QTableWidget,QTableWidgetItem,QHeaderView,QMessageBox,QDateTimeEdit,QCheckBox,QComboBox,QLineEdit,QAbstractItemView

class TaskQueueDialog(QDialog):
    def __init__(self,controller,parent=None):
        super().__init__(parent)
        self.controller=controller
        self.worker=controller.persistent_tasks
        self.setWindowTitle('Sera | Persistent Tasks')
        self.resize(940,680)
        layout=QVBoxLayout(self)
        heading=QLabel('Task Intelligence')
        heading.setStyleSheet('font-size:22px;font-weight:600;')
        layout.addWidget(heading)
        note=QLabel('Queue approved routines, schedule one-shot checks and review execution receipts. Trusted Autopilot must be enabled. Interrupted actions require review; they never silently restart.')
        note.setWordWrap(True)
        layout.addWidget(note)
        self.status_label=QLabel('Queue unavailable' if self.worker is None else 'Queue ready; explicitly start or resume tasks.')
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        form=QHBoxLayout()
        self.routine=QComboBox()
        self.routine.addItems(['System status check','Browser session check','Git project status','Custom structured plan'])
        form.addWidget(self.routine)
        self.project=QLineEdit()
        self.project.setPlaceholderText('Approved absolute Git project path')
        form.addWidget(self.project,1)
        self.schedule=QCheckBox('Run later')
        form.addWidget(self.schedule)
        self.due=QDateTimeEdit(QDateTime.currentDateTime().addSecs(300))
        self.due.setCalendarPopup(True)
        self.due.setDisplayFormat('dd MMM yyyy HH:mm')
        form.addWidget(self.due)
        layout.addLayout(form)
        self.plan_edit=QPlainTextEdit()
        self.plan_edit.setPlaceholderText('Custom plan JSON (goal, steps, candidates, depends_on). Only approved background capabilities are accepted.')
        self.plan_edit.setMaximumHeight(105)
        layout.addWidget(self.plan_edit)
        self.routine.currentIndexChanged.connect(self._update_form)
        self.schedule.toggled.connect(self.due.setEnabled)
        self.due.setEnabled(False)
        self._update_form()
        buttons=QHBoxLayout()
        for label,callback in (('Queue task',self.enqueue),('Start queue',self.start_queue),('Pause',self.pause),('Resume',self.resume),('Cancel',self.cancel),('Refresh',self.refresh)):
            button=QPushButton(label)
            button.clicked.connect(callback)
            button.setEnabled(self.worker is not None)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.table=QTableWidget(0,5)
        self.table.setHorizontalHeaderLabels(['Task','Status','Progress','Scheduled','Updated'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        layout.addWidget(self.table,2)
        self.table.itemSelectionChanged.connect(self.show_receipts)
        layout.addWidget(QLabel('Execution receipts / review details'))
        self.details=QPlainTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details,1)
        bottom=QHBoxLayout()
        clear=QPushButton('Clear completed history')
        clear.clicked.connect(self.clear_history)
        clear.setEnabled(self.worker is not None)
        bottom.addWidget(clear)
        bottom.addStretch(1)
        close=QPushButton('Close')
        close.clicked.connect(self.accept)
        bottom.addWidget(close)
        layout.addLayout(bottom)
        self.timer=QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def _update_form(self,*args):
        self.project.setEnabled(self.routine.currentIndex()==2)
        self.plan_edit.setVisible(self.routine.currentIndex()==3)

    def selected_id(self):
        row=self.table.currentRow()
        item=self.table.item(row,0) if row>=0 else None
        return item.data(Qt.UserRole) if item is not None else None

    def _warn(self,message): QMessageBox.warning(self,'Task queue',str(message))

    def enqueue(self):
        if self.worker is None: return
        try:
            index=self.routine.currentIndex()
            if index==3: raw=json.loads(self.plan_edit.toPlainText())
            else:
                name,args=[('system_stats',{}),('browser_session',{}),('developer_git_status',dict(directory=self.project.text().strip()))][index]
                goal=self.routine.currentText()
                raw=dict(goal=goal,steps=[dict(id='check',description=goal,candidates=[dict(tool=name,args=args)])])
            due=float(self.due.dateTime().toSecsSinceEpoch()) if self.schedule.isChecked() else None
            tid=self.controller.enqueue_persistent_task(raw,due=due)
            self.status_label.setText('Task queued: '+tid[:8]+'. Select Start queue when ready.')
            self.refresh(select=tid)
        except (ValueError,TypeError,RuntimeError) as exc: self._warn(exc)

    def start_queue(self):
        if self.worker is not None and self.worker.enable(): self.status_label.setText('Queue enabled. Due tasks run when the foreground is idle.')
        else: self._warn('Enable Trusted Autopilot and release Emergency Stop explicitly first.')

    def _change(self,method):
        tid=self.selected_id()
        if self.worker is None or not tid: return
        try:
            if not getattr(self.worker,method)(tid): self._warn('This task state does not support that action. Interrupted tasks require review, not replay.')
            self.refresh(select=tid)
        except Exception as exc: self._warn(type(exc).__name__)

    def pause(self): self._change('pause')
    def resume(self): self._change('resume')
    def cancel(self): self._change('cancel')

    def refresh(self,*args,select=None):
        if self.worker is None: return
        try:
            selected=select or self.selected_id()
            items=self.worker.store.list()
            self.table.blockSignals(True)
            try:
                self.table.setRowCount(len(items))
                for row,item in enumerate(items):
                    values=[item['goal'],item['status'],str(item['cursor'])+' / '+str(item['total']),time.strftime('%d %b %H:%M',time.localtime(item['due'])),time.strftime('%d %b %H:%M',time.localtime(item['updated']))]
                    for col,value in enumerate(values):
                        cell=QTableWidgetItem(str(value))
                        if col==0: cell.setData(Qt.UserRole,item['id'])
                        self.table.setItem(row,col,cell)
                    if item['id']==selected: self.table.selectRow(row)
            finally: self.table.blockSignals(False)
            self.show_receipts()
        except Exception: self.status_label.setText('Task journal unavailable; no automatic replay will occur.')

    def show_receipts(self):
        tid=self.selected_id()
        if self.worker is None or not tid: return
        try:
            item=self.worker.store.get(tid)
            if item is None: return
            text='Status: '+item['status']+chr(10)+str(item.get('error') or '')+chr(10)*2
            text+=json.dumps(self.worker.store.receipts(tid),ensure_ascii=False,indent=2)
            if self.details.toPlainText()!=text: self.details.setPlainText(text)
        except Exception: self.details.setPlainText('Receipt history unavailable')

    def clear_history(self):
        if self.worker is None: return
        if QMessageBox.question(self,'Clear history','Remove completed, failed and cancelled task history? Tasks requiring review are preserved.')==QMessageBox.Yes:
            self.worker.store.clear_reviewed_history()
            self.details.clear()
            self.refresh()
