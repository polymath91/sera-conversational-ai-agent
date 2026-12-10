from pathlib import Path
import stat

ALLOWED_SUFFIXES=frozenset(('.txt','.md','.csv','.json','.py','.dart','.js','.ts','.log'))
MAX_BYTES=32768

def load_attachment(path):
    p=Path(path)
    if p.suffix.lower() not in ALLOWED_SUFFIXES: raise ValueError('Unsupported attachment type')
    info=p.lstat()
    if not stat.S_ISREG(info.st_mode) or p.is_symlink() or getattr(info,'st_file_attributes',0)&1024: raise ValueError('Choose an ordinary local text file')
    if info.st_size>MAX_BYTES: raise ValueError('Text attachments must be at most 32 KiB each')
    with p.open('rb') as stream: data=stream.read(MAX_BYTES+1)
    if len(data)>MAX_BYTES or bytes([0]) in data: raise ValueError('Oversized or binary attachment')
    try: content=data.decode('utf-8-sig')
    except UnicodeError: raise ValueError('Only UTF-8 text attachments are supported') from None
    return p.name,content
