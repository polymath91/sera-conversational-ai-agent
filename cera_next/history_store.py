import sqlite3,time,unicodedata,uuid
from pathlib import Path
from contextlib import contextmanager

class HistoryStore:
    def __init__(self,path,limit=500,retention_days=30):
        self.path=Path(path)
        self.limit=max(1,min(int(limit),5000))
        self.retention_days=max(1,min(int(retention_days),365))
        self.session=uuid.uuid4().hex
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS conversation_turns(session TEXT NOT NULL,turn_id TEXT NOT NULL,created REAL NOT NULL,role TEXT NOT NULL,text TEXT NOT NULL,interrupted INTEGER NOT NULL,PRIMARY KEY(session,turn_id))')
            self.prune(db)

    @contextmanager
    def connect(self):
        db=sqlite3.connect(str(self.path),timeout=3.0)
        try:
            db.execute('PRAGMA secure_delete=ON')
            with db:
                yield db
        finally:
            db.close()

    def prune(self,db):
        db.execute('DELETE FROM conversation_turns WHERE created < ?',(time.time()-self.retention_days*86400,))
        db.execute('DELETE FROM conversation_turns WHERE rowid NOT IN (SELECT rowid FROM conversation_turns ORDER BY created DESC,rowid DESC LIMIT ?)',(self.limit,))

    def record(self,role,text,turn_id,interrupted=False):
        from .memory import SENSITIVE
        text=str(text).strip()
        if role not in ('user','cera') or not text or SENSITIVE.search(text): return False
        with self.connect() as db:
            db.execute('INSERT INTO conversation_turns VALUES(?,?,?,?,?,?) ON CONFLICT(session,turn_id) DO UPDATE SET role=excluded.role,text=excluded.text,interrupted=excluded.interrupted',(self.session,str(turn_id),time.time(),role,text[:12000],int(bool(interrupted))))
            self.prune(db)
        return True

    def search_entries(self,query=''):
        query=unicodedata.normalize('NFC',str(query)).strip().casefold()
        with self.connect() as db:
            self.prune(db)
            rows=db.execute('SELECT session,turn_id,created,role,text,interrupted FROM conversation_turns ORDER BY created,rowid').fetchall()
        return [(session,turn_id,ts,role,text,bool(interrupted)) for session,turn_id,ts,role,text,interrupted in rows if not query or query in unicodedata.normalize('NFC',role+' '+text).casefold()]

    def search(self,query=''):
        return [row[2:] for row in self.search_entries(query)]

    def clear(self):
        with self.connect() as db:
            db.execute('DELETE FROM conversation_turns')
        with self.connect() as db:
            db.execute('VACUUM')
