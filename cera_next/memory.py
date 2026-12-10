import sqlite3, re, time, json
from pathlib import Path
from contextlib import contextmanager
from threading import RLock
from .security import contains_secret
SENSITIVE = re.compile(r'password|passphrase|api[_ -]?key|secret|access[_ -]?token|bearer|private[_ -]?key|otp|credit card|bank account|aadhaar|aadhar|social security|medical|diagnos|sexual|religion|political affiliation|ethnicity|race|-----BEGIN|AIza[0-9A-Za-z_-]{20,}|sk-[0-9A-Za-z_-]{12,}|gsk_[0-9A-Za-z_-]{12,}|[0-9]{12,}',re.I)
def safe_text(text):
    return isinstance(text,str) and 0 < len(text.strip()) <= 4000 and not SENSITIVE.search(text) and not contains_secret(text)
def tokens(text):
    return set(re.findall(r'[^\W_]+',text.casefold())) - set('i my me the a an is are to for of in and it that this what do you with on about please tell can'.split())
class MemoryStore:
    def __init__(self,path):
        self.path=Path(path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.lock=RLock()
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS facts(id INTEGER PRIMARY KEY, category TEXT NOT NULL, subject TEXT NOT NULL, value TEXT NOT NULL, importance REAL NOT NULL, updated REAL NOT NULL, UNIQUE(category,subject))')
            db.execute('CREATE TABLE IF NOT EXISTS turns(session TEXT, turn_id TEXT, role TEXT, text TEXT, updated REAL, PRIMARY KEY(session,turn_id))')
            db.execute('CREATE TABLE IF NOT EXISTS summaries(session TEXT PRIMARY KEY, text TEXT, updated REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS options(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO options VALUES (?,?)',('enabled','0'))
    @contextmanager
    def db(self):
        with self.lock:
            db=sqlite3.connect(self.path,timeout=5)
            db.row_factory=sqlite3.Row
            try:
                db.execute('PRAGMA secure_delete=ON')
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()
    def enabled(self):
        with self.db() as db:
            return db.execute('SELECT value FROM options WHERE key=?',('enabled',)).fetchone()[0]=='1'
    def set_enabled(self,enabled):
        with self.db() as db:
            db.execute('UPDATE options SET value=? WHERE key=?',(str(int(bool(enabled))),'enabled'))
    def remember(self,category,subject,value,importance=0.7):
        if not self.enabled() or category not in ('preference','project','decision','fact') or not safe_text(subject) or not safe_text(value):
            return False
        subject=subject.strip().casefold()[:160]
        value=value.strip()[:1000]
        with self.db() as db:
            db.execute('INSERT INTO facts(category,subject,value,importance,updated) VALUES(?,?,?,?,?) ON CONFLICT(category,subject) DO UPDATE SET value=excluded.value,importance=excluded.importance,updated=excluded.updated',(category,subject,value,max(0,min(1,float(importance))),time.time()))
        return True
    def list_facts(self):
        with self.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM facts ORDER BY updated DESC LIMIT 1000')]
    def edit(self,fact_id,value):
        if not safe_text(value):
            return False
        with self.db() as db:
            return db.execute('UPDATE facts SET value=?,updated=? WHERE id=?',(value.strip()[:1000],time.time(),int(fact_id))).rowcount==1
    def delete(self,fact_id):
        with self.db() as db:
            changed=db.execute('DELETE FROM facts WHERE id=?',(int(fact_id),)).rowcount==1
            if changed:
                db.execute('DELETE FROM turns')
                db.execute('DELETE FROM summaries')
            return changed
    def clear(self):
        with self.db() as db:
            for table in ('facts','turns','summaries'):
                db.execute('DELETE FROM '+table)
    def recall(self,query,limit=5):
        if not self.enabled() or not safe_text(query):
            return []
        wanted=tokens(query)
        ranked=[]
        for row in self.list_facts():
            overlap=len(wanted & tokens(row['subject']+chr(32)+row['value']))
            if overlap:
                score=overlap+row['importance']*0.3+0.1/(1+(time.time()-row['updated'])/86400)
                ranked.append((score,row))
        return [r for _,r in sorted(ranked,key=lambda x:x[0],reverse=True)[:max(1,min(10,limit))]]

    def extract(self,text):
        if not self.enabled() or not safe_text(text):
            return 0
        count=0
        patterns=[('preference',r'^I prefer (.+?) for (.+)$',2,1),('preference',r'^My favorite (.+?) is (.+)$',1,2),('project',r'^My project (.+?) uses (.+)$',1,2),('decision',r'^I decided (.+?) for (.+)$',2,1)]
        for sentence in re.split(r'[.!?]+(?:\s+|$)',text):
            sentence=sentence.strip()
            for category,pattern,key_group,value_group in patterns:
                match=re.fullmatch(pattern,sentence,re.I)
                if match:
                    count+=int(self.remember(category,match.group(key_group),match.group(value_group),0.8))
                    break
        return count
    def record_turn(self,session,turn_id,role,text):
        if not self.enabled() or role!='user' or not safe_text(text):
            return False
        if not any(re.match(pattern,text.strip(),re.I) for pattern in (r'I prefer .+ for .+',r'My favorite .+ is .+',r'My project .+ uses .+',r'I decided .+ for .+')):
            return False
        with self.db() as db:
            db.execute('INSERT INTO turns VALUES(?,?,?,?,?) ON CONFLICT(session,turn_id) DO UPDATE SET text=excluded.text,updated=excluded.updated',(session,turn_id,role,text.strip(),time.time()))
            db.execute('DELETE FROM turns WHERE updated < ?',(time.time()-30*86400,))
            db.execute('DELETE FROM turns WHERE rowid NOT IN (SELECT rowid FROM turns ORDER BY updated DESC LIMIT 300)')
        self.extract(text)
        self.summarize(session)
        return True
    def summarize(self,session):
        with self.db() as db:
            rows=db.execute('SELECT text FROM turns WHERE session=? ORDER BY updated DESC LIMIT 8',(session,)).fetchall()
            summary=chr(10).join(r[0] for r in reversed(rows))[:2000]
            db.execute('INSERT INTO summaries VALUES(?,?,?) ON CONFLICT(session) DO UPDATE SET text=excluded.text,updated=excluded.updated',(session,summary,time.time()))
            db.execute('DELETE FROM summaries WHERE updated < ?',(time.time()-30*86400,))
            db.execute('DELETE FROM summaries WHERE rowid NOT IN (SELECT rowid FROM summaries ORDER BY updated DESC LIMIT 50)')
        return summary
    def context(self,query):
        facts=self.recall(query,limit=4)
        return json.dumps([dict(category=r['category'],subject=r['subject'],value=r['value'][:250]) for r in facts],ensure_ascii=False)
