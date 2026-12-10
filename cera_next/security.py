import re, logging, hashlib, json
PATTERNS=tuple(re.compile(pattern) for pattern in ['AIza[0-9A-Za-z_-]{20,}', '(?:sk-|gsk_|ghp_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{12,}', 'eyJ[A-Za-z0-9_-]+[.][A-Za-z0-9_-]+[.][A-Za-z0-9_-]+', '(?i)bearer\\s+[A-Za-z0-9._~+/=-]{8,}', '(?is)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)', '(?i)(?:api[_ -]?key|password|passphrase|client[_ -]?secret|access[_ -]?token|refresh[_ -]?token|authorization)["\']?\\s*[:=]\\s*(?:"[^"]*"|\'[^\']*\'|[^\\s,;}{&]+)'])

def redact(value):
    text=str(value)
    for pattern in PATTERNS:
        text=pattern.sub('<redacted>',text)
    return text

def contains_secret(value):
    return any(pattern.search(str(value)) for pattern in PATTERNS)

class RedactingFilter(logging.Filter):
    def filter(self,record):
        record.msg=redact(record.getMessage())
        record.args=()
        if record.exc_info:
            record.exc_text=redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info=None
        if record.stack_info:
            record.stack_info=redact(record.stack_info)
        return True

def install_log_filters():
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f,RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())

def approval_fingerprint(name,args):
    payload=json.dumps([name,args],sort_keys=True,separators=(',',':'),ensure_ascii=False)
    return name+':'+hashlib.sha256(payload.encode('utf-8')).hexdigest()

def canonical_path(value):
    import os, stat
    from pathlib import Path
    try:
        raw=os.path.expandvars(str(value)).strip()
        if not raw or chr(0) in raw:
            return None
        path=Path(raw).expanduser()
        if path.drive.startswith(chr(92)*2) or any(chr(58) in part for part in path.parts[1:]):
            return None
        if any(part=='..' for part in path.parts):
            return None
        if path.drive and not path.is_absolute():
            return None
        if any(part.rstrip(' .').split('.')[0].upper() in {'CON','PRN','AUX','NUL',*['COM'+str(i) for i in range(1,10)],*['LPT'+str(i) for i in range(1,10)]} or part.endswith(('.',' ')) for part in path.parts if part != path.anchor):
            return None
        if any(chr(58) in part for part in path.parts if part != path.anchor):
            return None
        path=path.absolute()
        for item in (path,*path.parents):
            if item.exists() or item.is_symlink():
                info=item.lstat()
                if item.is_symlink() or getattr(info,'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',1024):
                    return None
        return path.resolve()
    except (OSError,ValueError,RuntimeError):
        return None
