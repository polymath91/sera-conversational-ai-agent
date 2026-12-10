from PySide6.QtWidgets import QDialog,QVBoxLayout,QLabel,QListWidget,QPushButton,QFileDialog,QMessageBox
from PySide6.QtCore import QThread,Signal
class IndexWorker(QThread):
    completed=Signal(object)
    def __init__(self,index,parent=None):
        super().__init__(parent)
        self.index=index
    def run(self):
        try:
            self.completed.emit(self.index.refresh())
        except Exception as exc:
            self.completed.emit(dict(error=type(exc).__name__))
class KnowledgeDialog(QDialog):
    def __init__(self,index,parent=None):
        super().__init__(parent)
        self.index=index
        self.worker=None
        self.setWindowTitle('Cera - Local Knowledge')
        self.resize(640,420)
        layout=QVBoxLayout(self)
        info=QLabel('Approve specific folders containing documents or project code. Embeddings and indexes stay on this computer; relevant excerpts may be sent to your configured AI provider. Credential filtering is heuristic. Do not approve folders containing private or confidential material. Scanned PDFs require OCR, which is not supported.')
        info.setWordWrap(True)
        layout.addWidget(info)
        self.items=QListWidget()
        layout.addWidget(self.items)
        self.status=QLabel('Select a folder to begin.')
        layout.addWidget(self.status)
        self.buttons=[]
        for title,callback in [('Approve folder',self.approve),('Remove folder and indexed data',self.revoke),('Refresh index',self.refresh),('Close',self.accept)]:
            button=QPushButton(title)
            button.clicked.connect(callback)
            layout.addWidget(button)
            self.buttons.append(button)
        self.reload()
    def reload(self):
        self.items.clear()
        self.items.addItems([str(root) for root in self.index.roots()])
    def approve(self):
        path=QFileDialog.getExistingDirectory(self,'Choose specific knowledge folder')
        if not path:
            return
        if QMessageBox.question(self,'Approve knowledge access','Allow Cera to index supported files in this folder and its eligible subfolders? Relevant excerpts may be shared with your AI provider.'+chr(10)+path)!=QMessageBox.StandardButton.Yes:
            return
        try:
            self.index.approve(path)
            self.reload()
            self.refresh()
        except Exception as exc:
            QMessageBox.warning(self,'Folder not approved',str(exc))
    def revoke(self):
        item=self.items.currentItem()
        if item and QMessageBox.question(self,'Remove knowledge folder','Remove this folder from the index? Original files will not be modified. Files covered by another approved folder may remain indexed.')==QMessageBox.StandardButton.Yes:
            self.index.revoke(item.text())
            self.reload()
            self.status.setText('Folder approval removed.')
    def refresh(self):
        if self.worker is not None and self.worker.isRunning():
            return
        for button in self.buttons:
            button.setEnabled(False)
        self.status.setText('Indexing approved documents locally...')
        self.worker=IndexWorker(self.index,self)
        self.worker.completed.connect(self.report)
        self.worker.finished.connect(self.ready)
        self.worker.start()
    def report(self,result):
        self.status.setText('Index refresh: '+str(result))
    def ready(self):
        for button in self.buttons:
            button.setEnabled(True)
    def reject(self):
        if self.worker is None or not self.worker.isRunning():
            super().reject()
    def closeEvent(self,event):
        if self.worker is not None and self.worker.isRunning():
            event.ignore()
        else:
            super().closeEvent(event)
