import os,re,sqlite3,time,json,hashlib,threading,stat
from pathlib import Path
from contextlib import contextmanager
import numpy as np
from .memory import SENSITIVE
from .security import contains_secret
MODEL_NAME='BAAI/bge-small-en-v1.5'
EXTENSIONS=set('.txt .md .rst .pdf .py .dart .js .ts .tsx .jsx .java .kt .cpp .c .h .cs .go .rs .sql .html .css'.split())
BLOCKED=set('node_modules __pycache__ build dist vendor credentials secrets appdata windows programdata'.split())
MAX_BYTES=2*1024*1024
MAX_FILES=300
MAX_CHUNKS=3000
def excluded(path):
    name=path.name.casefold()
    return name.startswith('.') or name in BLOCKED or bool(re.search(r'credential|secret|password|private.?key|service.?account|token|firebase.?admin|id_rsa|id_ed25519',name,re.I))
def unsafe_link(path):
    try:
        return path.is_symlink() or bool(getattr(path.lstat(),'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',1024))
    except OSError:
        return True
def chunks(text,location):
    lines=text.splitlines()
    for start in range(0,len(lines),20):
        group=lines[start:start+28]
        if any(SENSITIVE.search(line) or contains_secret(line) for line in group) or contains_secret(chr(10).join(group)):
            continue
        body=chr(10).join(group).strip()
        for offset in range(0,len(body),1400):
            part=body[offset:offset+1600]
            if len(part)>20:
                yield location+' lines '+str(start+1)+'-'+str(start+len(group)),part
class KnowledgeIndex:
    def __init__(self,path,embedder=None,cache_dir=None):
        self.path=Path(path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.cache_dir=Path(cache_dir or self.path.parent/'embedding_models')
        self.embedder=embedder
        self.lock=threading.RLock()
        with self.db() as db:
            db.executescript('CREATE TABLE IF NOT EXISTS roots(path TEXT PRIMARY KEY); CREATE TABLE IF NOT EXISTS documents(path TEXT PRIMARY KEY, digest TEXT NOT NULL); CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, path TEXT NOT NULL, location TEXT NOT NULL, text TEXT NOT NULL, vector BLOB NOT NULL); CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(text);')
    @contextmanager
    def db(self):
        with self.lock:
            db=sqlite3.connect(self.path,timeout=10)
            db.row_factory=sqlite3.Row
            db.execute('PRAGMA secure_delete=ON')
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
    def roots(self):
        with self.db() as db:
            return [Path(r[0]) for r in db.execute('SELECT path FROM roots ORDER BY path')]
    def approve(self,path):
        original=Path(path).expanduser()
        if unsafe_link(original):
            raise ValueError('Linked folders are not supported')
        root=original.resolve(strict=True)
        if not root.is_dir() or root==Path(root.anchor) or root==Path.home().resolve() or any(excluded(Path(part)) for part in root.parts[1:]):
            raise ValueError('Select a specific non-sensitive document or project folder')
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO roots VALUES(?)',(str(root),))
        return root
    def remove_document(self,db,path):
        db.execute('DELETE FROM search_index WHERE rowid IN (SELECT id FROM chunks WHERE path=?)',(str(path),))
        db.execute('DELETE FROM chunks WHERE path=?',(str(path),))
        db.execute('DELETE FROM documents WHERE path=?',(str(path),))
    def revoke(self,path):
        with self.db() as db:
            db.execute('DELETE FROM roots WHERE path=?',(str(Path(path)),))
            roots=[Path(r[0]) for r in db.execute('SELECT path FROM roots')]
            for row in db.execute('SELECT path FROM documents').fetchall():
                if not any(Path(row[0]).is_relative_to(root) for root in roots):
                    self.remove_document(db,row[0])
    def files(self):
        seen=set()
        for root in self.roots():
            if unsafe_link(root) or root.resolve()!=root or not root.is_dir():
                continue
            for folder,dirs,names in os.walk(root,followlinks=False):
                dirs[:]=sorted(d for d in dirs if not excluded(Path(d)) and not unsafe_link(Path(folder)/d))
                for name in sorted(names):
                    path=Path(folder)/name
                    if excluded(path) or unsafe_link(path) or path.suffix.lower() not in EXTENSIONS:
                        continue
                    try:
                        resolved=path.resolve(strict=True)
                        if resolved in seen or not resolved.is_relative_to(root) or not resolved.is_file() or resolved.stat().st_size>MAX_BYTES:
                            continue
                        seen.add(resolved)
                        yield resolved
                        if len(seen)>=MAX_FILES:
                            return
                    except OSError:
                        continue
    def extract(self,path,data):
        if path.suffix.lower()=='.pdf':
            from pypdf import PdfReader
            from io import BytesIO
            reader=PdfReader(BytesIO(data))
            if reader.is_encrypted:
                return
            for index,page in enumerate(reader.pages[:100],1):
                yield from chunks((page.extract_text() or str())[:50000],'page '+str(index))
        else:
            yield from chunks(data.decode('utf-8-sig',errors='replace'),'text')
    def vectors(self,texts):
        if self.embedder is None:
            from fastembed import TextEmbedding
            self.embedder=TextEmbedding(model_name=MODEL_NAME,cache_dir=str(self.cache_dir),threads=2,providers=['CPUExecutionProvider'],local_files_only=True)
        result=np.asarray(list(self.embedder.embed(texts,batch_size=16)),dtype=np.float32)
        return result/np.maximum(np.linalg.norm(result,axis=1,keepdims=True),1e-9)

    def refresh(self):
        stats=dict(indexed=0,unchanged=0,removed=0,skipped=0)
        with self.db() as db:
            paths=list(self.files())
            allowed=set(str(path) for path in paths)
            existing=dict((r[0],r[1]) for r in db.execute('SELECT path,digest FROM documents'))
            for path in existing.keys()-allowed:
                self.remove_document(db,path)
                stats['removed']+=1
            for path in paths:
                key=str(path)
                try:
                    if unsafe_link(path) or path.resolve()!=path:
                        raise ValueError('Unsafe file path')
                    with path.open('rb') as handle:
                        data=handle.read(MAX_BYTES+1)
                    if len(data)>MAX_BYTES:
                        raise ValueError('File exceeds limit')
                    digest=hashlib.sha256(data).hexdigest()
                    if existing.get(key)==digest:
                        stats['unchanged']+=1
                        continue
                    self.remove_document(db,key)
                    capacity=MAX_CHUNKS-db.execute('SELECT count(*) FROM chunks').fetchone()[0]
                    if capacity<=0:
                        stats['skipped']+=1
                        continue
                    from itertools import islice
                    parts=list(islice(self.extract(path,data),min(capacity,120)))
                    if parts:
                        vectors=self.vectors([text for location,text in parts])
                        for (location,text),vector in zip(parts,vectors):
                            cursor=db.execute('INSERT INTO chunks(path,location,text,vector) VALUES(?,?,?,?)',(key,location,text,vector.astype(np.float32).tobytes()))
                            db.execute('INSERT INTO search_index(rowid,text) VALUES(?,?)',(cursor.lastrowid,text))
                    db.execute('INSERT INTO documents VALUES(?,?)',(key,digest))
                    stats['indexed']+=1
                except Exception:
                    self.remove_document(db,key)
                    stats['skipped']+=1
            stats['chunks']=db.execute('SELECT count(*) FROM chunks').fetchone()[0]
        return stats
    def search(self,query,limit=4,refresh=True):
        if not isinstance(query,str) or not query.strip() or len(query)>1000 or SENSITIVE.search(query) or contains_secret(query):
            return []
        with self.lock:
            if refresh:
                try:
                    self.refresh()
                except Exception as exc:
                    from .diagnostics import record
                    record('knowledge','refresh_unavailable',error=exc)
            with self.db() as db:
                rows=db.execute('SELECT * FROM chunks').fetchall()
                if not rows:
                    return []
                words=list(dict.fromkeys(re.findall(r'[^\W_]+',query.casefold())))[:16]
                expression=' OR '.join(chr(34)+word+chr(34) for word in words)
                lexical=dict()
                if expression:
                    for rank,row in enumerate(db.execute('SELECT rowid FROM search_index WHERE search_index MATCH ? ORDER BY bm25(search_index) LIMIT 40',(expression,))):
                        lexical[row[0]]=1/(1+rank*0.12)
                try:
                    q=self.vectors([query])[0]
                    matrix=np.stack([np.frombuffer(row['vector'],dtype=np.float32) for row in rows])
                    similarities=matrix@q
                except Exception as exc:
                    from .diagnostics import record
                    record('knowledge','lexical_fallback',error=exc)
                    similarities=np.zeros(len(rows),dtype=np.float32)
                ranked=[]
                for row,similarity in zip(rows,similarities):
                    if SENSITIVE.search(row['text']) or contains_secret(row['text']):
                        continue
                    keyword=lexical.get(row['id'],0.0)
                    if float(similarity)<0.42 and not keyword:
                        continue
                    score=0.75*float(similarity)+0.25*keyword
                    ranked.append((score,row))
                ranked.sort(key=lambda pair:pair[0],reverse=True)
                return [dict(source='K'+str(i+1),path=row['path'],location=row['location'],excerpt=row['text'][:900],score=round(score,3)) for i,(score,row) in enumerate(ranked[:max(1,min(int(limit),4))])]
