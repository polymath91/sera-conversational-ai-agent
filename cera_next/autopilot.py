from dataclasses import dataclass
from pathlib import Path
import os,stat

SAFE_ROUTINE_TOOLS=frozenset({'launch_app','open_url','web_search','youtube_search','youtube_play_first','youtube_play_verified','browser_session','browser_tabs','browser_switch_tab','browser_back','browser_forward','browser_read_page','browser_scroll','media_control','media_seek_forward','desktop_window_targets','desktop_focus_app','desktop_visual_inspect','desktop_visual_find','system_stats','set_volume','set_brightness','mute_audio'})
FILE_ARGUMENTS={'read_file':('path',),'write_file':('path',),'open_file_or_folder':('path',),'desktop_create_folder':('path',),'desktop_create_text_file':('path',),'desktop_copy_file':('source','destination'),'desktop_move_path':('source','destination'),'desktop_rename_path':('source','destination'),'developer_git_status':('directory',)}
PROTECTED_PARTS=frozenset({'.git','.ssh','.aws','.azure','.gnupg','.credentials','credentials','secrets','appdata','windows','system32','program files','program files (x86)','node_modules','.venv'})
PROTECTED_NAMES=frozenset({'settings.json','credentials.json','config.json','id_rsa','id_ed25519','known_hosts','authorized_keys','security.py','permissions.py','autopilot.py','executor.py','execution_guard.py'})
PROTECTED_SUFFIXES=frozenset({'.pem','.key','.pfx','.p12','.kdbx','.exe','.dll','.sys','.bat','.cmd','.ps1'})
TRUSTED_COMMANDS=frozenset({'git status','git diff --stat','python --version','git --version'})

@dataclass(frozen=True)
class AutopilotDecision:
    allowed: bool
    reason: str
    protected: bool=False

def _deny(reason,protected=True): return AutopilotDecision(False,reason,protected)
def _allow(reason): return AutopilotDecision(True,reason)

def checked_path(value):
    if not isinstance(value,str) or not value or len(value)>2048 or chr(0) in value: raise ValueError('Invalid absolute path')
    if value.startswith(chr(92)*2) or value.startswith('//'): raise ValueError('Network and device paths are protected')
    path=Path(value).expanduser()
    if not path.is_absolute() or '..' in path.parts: raise ValueError('Use an explicit absolute path without traversal')
    if any(chr(58) in part for part in path.parts[1:]): raise ValueError('Alternate data streams are protected')
    for part in path.parts[1:]:
        lower=part.casefold()
        if lower in PROTECTED_PARTS or lower in PROTECTED_NAMES or lower.startswith('.env') or any(word in lower for word in ('credential','secret','password','api_key','private_key')): raise ValueError('Sensitive path requires direct user review')
        if Path(part).suffix.casefold() in PROTECTED_SUFFIXES: raise ValueError('Executable or sensitive file is protected')
    if getattr(path,'is_reserved',lambda:False)(): raise ValueError('Reserved device name')
    for ancestor in (path,*path.parents):
        try: info=ancestor.lstat()
        except FileNotFoundError: continue
        if stat.S_ISLNK(info.st_mode) or getattr(info,'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',1024): raise ValueError('Symbolic links and reparse points are protected')
    return path.resolve(strict=False)

def _scoped(path,roots):
    for root in roots:
        try:
            base=checked_path(str(root))
            if base==Path(base.anchor) or base==Path.home().resolve() or base==Path.home().resolve().parent or not base.is_dir(): continue
            if path==base or path.is_relative_to(base): return True
        except (ValueError,OSError): continue
    return False

class TrustedAutopilot:
    def __init__(self,*,enabled=False,roots=(),trusted_commands=()):
        self.enabled=bool(enabled)
        self.roots=tuple(str(x) for x in roots)
        self.trusted_commands=frozenset(str(x).strip() for x in trusted_commands)&TRUSTED_COMMANDS

    def decide(self,tool,args,*,stopped=False):
        if stopped: return _deny('Emergency Stop overrides Autopilot')
        if not self.enabled: return _deny('Trusted Autopilot is disabled',False)
        if tool is None: return _deny('Unregistered capability')
        name=tool.name
        if tool.category in ('file_delete','network','sensitive'): return _deny('Protected action requires direct user confirmation')
        if name=='run_command':
            command=str(args.get('command','')).strip()
            if command not in self.trusted_commands: return _deny('Command is not in the explicitly configured trusted allowlist')
            try: cwd=checked_path(args.get('cwd'))
            except (ValueError,OSError): return _deny('Trusted command requires a safe explicit project directory')
            if not _scoped(cwd,self.roots): return _deny('Command directory is outside approved project roots')
            return _allow('Exact trusted development command within scope')
        if name in FILE_ARGUMENTS:
            try:
                for key in FILE_ARGUMENTS[name]:
                    path=checked_path(args.get(key))
                    if not _scoped(path,self.roots): return _deny('File target is outside approved project roots')
                    if name in ('desktop_move_path','desktop_rename_path') and key=='source' and path.is_dir(): return _deny('Recursive directory relocation requires direct review')
                return _allow('Ordinary file action within approved scope')
            except (ValueError,OSError) as exc: return _deny(str(exc))
        if name in SAFE_ROUTINE_TOOLS:
            if name=='open_url':
                from urllib.parse import urlsplit
                try: url=urlsplit(str(args.get('url','')))
                except ValueError: return _deny('Invalid URL')
                if url.scheme not in ('http','https') or not url.hostname or url.username or url.password: return _deny('Only ordinary HTTP(S) browsing is automatic')
            if name=='launch_app':
                from .desktop_target import process_name
                try: process_name(args.get('name',''))
                except (ValueError,TypeError): return _deny('Application is not in the supported trusted alias set')
            return _allow('Approved routine capability')
        return _deny('Capability is not approved for unattended execution; direct user review required')

def run_trusted_command(command,cwd):
    # Called only after both Autopilot and ordinary executor scope admission.
    import subprocess,shutil,sys
    from . import cancellation
    from .desktop_files import developer_git_status
    try:
        if command not in TRUSTED_COMMANDS: raise ValueError('Unsupported trusted command')
        root=checked_path(cwd)
        if not root.is_dir(): raise ValueError('Project directory unavailable')
        if cancellation.cancelled(): return dict(ok=False,cancelled=True,error='Cancelled before execution')
        if command=='git status': return developer_git_status(str(root))
        git=shutil.which('git.exe') or shutil.which('git')
        if command=='python --version':
            # A frozen Cera executable is not a Python interpreter.
            if getattr(sys,'frozen',False): raise ValueError('Trusted Python version inspection is unavailable in the frozen package')
            argv=[sys.executable,'-I','--version']
        elif command=='git --version':
            if not git: raise ValueError('Git unavailable')
            argv=[git,'--version']
        else:
            if not git or not (root/'.git').is_dir(): raise ValueError('Select a local Git repository root')
            metadata=(root/'.git').lstat()
            if stat.S_ISLNK(metadata.st_mode) or getattr(metadata,'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',1024): raise ValueError('Redirected Git metadata is protected')
            argv=[git,'--no-optional-locks','-c','core.fsmonitor=false','diff','--stat','--no-ext-diff','--no-textconv','--ignore-submodules=all']
        env={k:v for k,v in os.environ.items() if not k.upper().startswith(('GIT_','PYTHON'))}
        env.update(GIT_OPTIONAL_LOCKS='0',GIT_TERMINAL_PROMPT='0',GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull,GIT_CEILING_DIRECTORIES=str(root.parent))
        if cancellation.cancelled(): return dict(ok=False,cancelled=True,error='Cancelled before execution')
        result=subprocess.run(argv,cwd=str(root),env=env,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=15,shell=False)
        if cancellation.cancelled(): return dict(ok=False,cancelled=True,error='Cancelled during command')
        return dict(ok=result.returncode==0,verified=result.returncode==0,exit_code=result.returncode,output=result.stdout[:16000],error='Trusted command failed' if result.returncode else None)
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc: return dict(ok=False,verified=False,error=type(exc).__name__+': trusted command unavailable')
