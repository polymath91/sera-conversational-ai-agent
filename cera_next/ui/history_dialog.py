from datetime import datetime
from collections import OrderedDict
import time,logging,unicodedata
from PySide6.QtWidgets import QDialog,QVBoxLayout,QHBoxLayout,QLabel,QLineEdit,QPlainTextEdit,QPushButton,QMessageBox,QCheckBox
from .. import config as cfg
from ..history_store import HistoryStore

log=logging.getLogger(__name__)

class SessionHistory:
    def __init__(self,limit=500,history_dir=None):
        self.limit=limit
        self.turns=OrderedDict()
        self.store=None
        self.storage_error=False
        self.history_dir=history_dir if history_dir is not None else cfg.state_dir()
        from pathlib import Path
        self.history_dir=Path(self.history_dir)
        self.opt_in_path=self.history_dir / 'conversation_history.enabled'
        if self.opt_in_path.is_file(): self.enable_persistence(True)

    def enable_persistence(self,enabled):
        try:
            if enabled:
                if self.store is None:
                    store=HistoryStore(self.history_dir / 'conversation_history.sqlite3',limit=self.limit)
                    self.opt_in_path.write_text('enabled',encoding='utf-8')
                    self.store=store
            else:
                self.opt_in_path.unlink(missing_ok=True)
                self.store=None
            self.storage_error=False
            return True
        except Exception:
            self.storage_error=True
            log.warning('Conversation history persistence setting could not be changed')
            return False

    def update(self,role,text,turn_id,final,interrupted):
        if not final or not text.strip(): return
        key=str(turn_id)
        timestamp=self.turns[key][0] if key in self.turns else time.time()
        self.turns[key]=(timestamp,str(role),str(text)[:12000],bool(interrupted))
        while len(self.turns)>self.limit: self.turns.popitem(last=False)
        if self.store is not None:
            try:
                self.store.record(str(role),str(text),key,interrupted)
            except Exception:
                self.storage_error=True
                log.warning('Conversation history write failed')

    def search(self,query=str()):
        query=unicodedata.normalize('NFC',query).strip().casefold()
        local=[row for row in self.turns.values() if not query or query in unicodedata.normalize('NFC',row[1]+chr(32)+row[2]).casefold()]
        if self.store is None: return local
        try:
            saved=self.store.search_entries()
            persisted={(row[0],row[1]) for row in saved}
            combined=[row[2:] for row in saved]
            combined.extend(row for key,row in self.turns.items() if (self.store.session,key) not in persisted)
            return sorted((row for row in combined if not query or query in unicodedata.normalize('NFC',row[1]+chr(32)+row[2]).casefold()),key=lambda row:row[0])
        except Exception:
            self.storage_error=True
            return local

    def clear(self):
        if self.store is not None:
            self.store.clear()
        elif (self.history_dir / 'conversation_history.sqlite3').exists():
            HistoryStore(self.history_dir / 'conversation_history.sqlite3',limit=self.limit).clear()
        self.turns.clear()
        self.storage_error=False

class HistoryDialog(QDialog):
    def __init__(self,controller,parent=None):
        super().__init__(parent)
        self.history=getattr(parent,'_session_history',None) or SessionHistory()
        self.setWindowTitle('CERA - Conversation history')
        self.resize(660,560)
        layout=QVBoxLayout(self)
        title=QLabel('CONVERSATION HISTORY')
        title.setObjectName('appTitle')
        layout.addWidget(title)
        notice=QLabel('History is session-only by default. Enable local saving for future finalized turns across restarts, up to 30 days and 500 turns. Sensitive-pattern matches are excluded from disk, but filtering is not guaranteed to detect all private information. Disabling saving hides previously saved history until re-enabled or cleared. Personal memory is separate.')
        notice.setWordWrap(True)
        layout.addWidget(notice)
        self.persist=QCheckBox('Save conversation history locally across restarts')
        self.persist.setChecked(self.history.store is not None)
        self.persist.toggled.connect(self.toggle_persistence)
        layout.addWidget(self.persist)
        self.search_input=QLineEdit()
        self.search_input.setPlaceholderText('Search conversation')
        self.search_input.textChanged.connect(self.refresh)
        layout.addWidget(self.search_input)
        self.content=QPlainTextEdit()
        self.content.setReadOnly(True)
        layout.addWidget(self.content,1)
        row=QHBoxLayout()
        refresh=QPushButton('Refresh')
        refresh.clicked.connect(self.refresh)
        row.addWidget(refresh)
        clear=QPushButton('Clear history')
        clear.clicked.connect(self.clear)
        row.addWidget(clear)
        row.addStretch()
        close=QPushButton('Close')
        close.clicked.connect(self.accept)
        row.addWidget(close)
        layout.addLayout(row)
        self.refresh()

    def toggle_persistence(self,enabled):
        if not self.history.enable_persistence(enabled):
            self.persist.blockSignals(True)
            self.persist.setChecked(self.history.store is not None)
            self.persist.blockSignals(False)
            QMessageBox.warning(self,'History unavailable','Local history settings could not be saved.')
        self.refresh()

    def refresh(self,*args):
        rows=self.history.search(self.search_input.text())
        text=(chr(10)*2).join(datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M')+' | '+role.upper()+(' [interrupted]' if interrupted else str())+chr(10)+text for ts,role,text,interrupted in rows) or 'No matching conversation turns.'
        if self.history.storage_error: text='Warning: local history storage unavailable; some turns may not have been saved.'+chr(10)*2+text
        self.content.setPlainText(text)

    def clear(self):
        if QMessageBox.question(self,'Clear conversation history','Delete current and locally saved history? Existing conversation bubbles and separate personal memory are unaffected.')==QMessageBox.StandardButton.Yes:
            try:
                self.history.clear()
                self.refresh()
            except Exception:
                QMessageBox.warning(self,'Clear failed','Saved history could not be completely cleared.')
