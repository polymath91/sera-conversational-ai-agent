from pathlib import Path
import os,shutil,stat

def _path(value):
    raw=str(value).strip()
    if not raw or raw.startswith((chr(92)*2,chr(47)*2)) or chr(0) in raw:
        raise ValueError('Invalid or remote path')
    path=Path(raw).expanduser()
    if any(chr(58) in part for part in path.parts[1:]): raise ValueError('Alternate data streams are not allowed')
    if not path.is_absolute(): raise ValueError('Absolute path required')
    if any(part=='..' for part in path.parts): raise ValueError('Parent traversal is not allowed')
    for part in (path,*path.parents):
        try: info=part.lstat()
        except FileNotFoundError: continue
        if part.is_symlink() or getattr(info,'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',1024):
            raise ValueError('Redirected paths are not allowed')
    if getattr(path,'is_reserved',lambda:False)(): raise ValueError('Reserved device paths are not allowed')
    return path

def _fail(exc):
    return dict(ok=False,verified=False,error=str(exc)[:300])

def create_folder(path):
    try:
        target=_path(path)
        target.mkdir(parents=False,exist_ok=False)
        return dict(ok=target.is_dir(),verified=target.is_dir(),path=str(target))
    except (OSError,ValueError) as exc: return _fail(exc)

def create_text_file(path,content=''):
    try:
        target=_path(path)
        payload=str(content).encode('utf-8')
        if len(payload)>1048576: raise ValueError('Text exceeds 1 MiB limit')
        with target.open('xb') as stream: stream.write(payload)
        verified=target.read_bytes()==payload
        return dict(ok=verified,verified=verified,path=str(target),bytes=len(payload))
    except (OSError,ValueError) as exc: return _fail(exc)

def copy_file(source,destination):
    try:
        src,dst=_path(source),_path(destination)
        if not src.is_file(): raise ValueError('Source must be a regular file')
        if src.stat().st_size>536870912: raise ValueError('File exceeds 512 MiB operation limit')
        created=False
        try:
            with src.open('rb') as reader, dst.open('xb') as writer:
                created=True
                shutil.copyfileobj(reader,writer,length=1048576)
            verified=dst.is_file() and dst.stat().st_size==src.stat().st_size
            if not verified: raise OSError('Copy verification failed')
        except Exception:
            if created:
                try: dst.unlink()
                except OSError: pass
            raise
        return dict(ok=True,verified=True,source=str(src),destination=str(dst),bytes=dst.stat().st_size)
    except (OSError,ValueError) as exc: return _fail(exc)

def move_path(source,destination):
    try:
        src,dst=_path(source),_path(destination)
        if not src.exists(): raise ValueError('Source does not exist')
        if dst.exists() or dst.is_symlink(): raise FileExistsError('Destination already exists')
        if src==dst or src in dst.parents: raise ValueError('Cannot move an item into itself')
        if os.name!='nt': raise OSError('Verified non-overwriting move requires Windows')
        # Windows os.rename fails on an existing destination; never overwrite or silently copy-delete.
        os.rename(src,dst)
        verified=dst.exists() and not src.exists()
        return dict(ok=verified,verified=verified,source=str(src),destination=str(dst))
    except (OSError,ValueError) as exc: return _fail(exc)

def rename_path(source,destination):
    try:
        if _path(source).parent!=_path(destination).parent: raise ValueError('Rename must remain in the same folder; use move for relocation')
        return move_path(source,destination)
    except (OSError,ValueError) as exc: return _fail(exc)

def developer_git_status(directory):
    import subprocess
    try:
        root=_path(directory)
        if not root.is_dir(): raise ValueError('Project directory does not exist')
        # Fixed argv; no shell, no user-supplied flags, no Git writes or network.
        git=shutil.which('git.exe') or shutil.which('git')
        if not git: raise OSError('Git is not installed')
        metadata=_path(root/'.git')
        if not metadata.is_dir(): raise ValueError('Select an approved repository root with a local .git directory; redirected worktrees are not supported by this inspector')
        env={k:v for k,v in os.environ.items() if not k.upper().startswith('GIT_')}
        env.update(GIT_OPTIONAL_LOCKS='0',GIT_TERMINAL_PROMPT='0',GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull,GIT_CEILING_DIRECTORIES=str(root.parent))
        result=subprocess.run([git,'--no-optional-locks','-c','core.fsmonitor=false','-c','core.untrackedCache=false','status','--porcelain=v1','--branch','--untracked-files=normal','--ignore-submodules=all'],cwd=str(root),env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=15,encoding='utf-8',errors='replace')
        if result.returncode: return dict(ok=False,verified=False,error='Git status failed')
        return dict(ok=True,verified=True,directory=str(root),status=result.stdout[:16000],truncated=len(result.stdout)>16000)
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc: return _fail(exc)
