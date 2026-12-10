from PySide6.QtWidgets import QDialog,QVBoxLayout,QCheckBox,QLabel,QListWidget,QPushButton,QInputDialog,QMessageBox
from PySide6.QtCore import Qt
class MemoryDialog(QDialog):
    def __init__(self,store,parent=None):
        super().__init__(parent)
        self.store=store
        self.setWindowTitle('Cera - Personal Memory')
        self.resize(580,440)
        layout=QVBoxLayout(self)
        info=QLabel('Memory is optional. Explicit preferences and project decisions are stored locally. Relevant facts may be sent to your configured AI provider. Sensitive-text filtering is not foolproof.')
        info.setWordWrap(True)
        layout.addWidget(info)
        self.toggle=QCheckBox('Enable personal memory')
        self.toggle.setChecked(store.enabled())
        self.toggle.toggled.connect(store.set_enabled)
        layout.addWidget(self.toggle)
        self.items=QListWidget()
        layout.addWidget(self.items)
        for label,callback in [('Edit selected memory',self.edit_selected),('Delete selected memory',self.delete_selected),('Clear all memory',self.clear_all),('Refresh',self.refresh),('Close',self.accept)]:
            button=QPushButton(label)
            button.clicked.connect(callback)
            layout.addWidget(button)
        self.refresh()
    def refresh(self):
        from PySide6.QtWidgets import QListWidgetItem
        self.items.clear()
        for row in self.store.list_facts():
            item=QListWidgetItem(row['category']+' | '+row['subject']+': '+row['value'])
            item.setData(Qt.ItemDataRole.UserRole,row)
            self.items.addItem(item)
    def selected(self):
        item=self.items.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None
    def edit_selected(self):
        row=self.selected()
        if row:
            value,ok=QInputDialog.getText(self,'Edit memory','Value',text=row['value'])
            if ok:
                if not self.store.edit(row['id'],value):
                    QMessageBox.warning(self,'Memory','Invalid or sensitive value.')
                self.refresh()
    def delete_selected(self):
        row=self.selected()
        if row and QMessageBox.question(self,'Delete memory','Delete this fact and clear stored conversation history and summaries? Other facts are preserved.')==QMessageBox.StandardButton.Yes:
            self.store.delete(row['id'])
            self.refresh()
    def clear_all(self):
        if QMessageBox.question(self,'Clear memory','Permanently clear all locally stored facts, conversation history and summaries? This does not clear cloud session history.')==QMessageBox.StandardButton.Yes:
            self.store.clear()
            self.refresh()
