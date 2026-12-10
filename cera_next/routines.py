from __future__ import annotations
import os,socket,subprocess,shutil
from pathlib import Path
from .autonomy import validate_steps
def reminder(message):
    return [dict(action='reminder',args=dict(message=message))]
def workspace_startup(apps):
    return validate_steps([dict(action='launch_app',args=dict(app=app)) for app in apps])
def repository_inspection(path):
    return validate_steps([dict(action='repository_status',args=dict(path=str(path)))])
def service_check(port):
    return validate_steps([dict(action='service_health',args=dict(port=port))])
class RoutineActions:
    def __init__(self,approved_roots,notify,emit_event=lambda event:None,policy=None):
        self.approved_roots=approved_roots
        self.notify=notify
        self.emit_event=emit_event
        self.policy=policy
        self.observations={}
    def __call__(self,action,args,token):
        validate_steps([dict(action=action,args=args)])
        token.check()
        if self.policy is not None and self.policy.stopped:
            return dict(ok=False,error='Computer actions stopped by permission policy')
        if action=='reminder':
            self.notify(dict(kind='reminder',message=args['message']))
            return dict(ok=True)
        if action=='repository_status':
            return self._repository(args['path'],token)
        if action=='service_health':
            return self._health(args['port'],token)
        if action=='launch_app':
            return self._launch(args['app'],token)
        return dict(ok=False,error='Unsupported routine action')
    def _repository(self,path,token):
        target=Path(path).expanduser().resolve()
        roots=[Path(root).expanduser().resolve() for root in self.approved_roots()]
        if not roots or not any(target==root or root in target.parents for root in roots) or not target.is_dir():
            return dict(ok=False,error='Repository outside approved folders or missing')
        git=shutil.which('git')
        if not git:
            return dict(ok=False,error='Git unavailable')
        env=dict(os.environ,GIT_OPTIONAL_LOCKS='0',GIT_TERMINAL_PROMPT='0')
        command=[git,'-c','core.fsmonitor=false','-c','core.hooksPath=NUL','-C',str(target),'status','--porcelain=v1','--untracked-files=no']
        root=subprocess.run([git,'-C',str(target),'rev-parse','--show-toplevel'],capture_output=True,text=True,timeout=5,env=env,shell=False,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if root.returncode or Path(root.stdout.strip()).resolve()!=target:
            return dict(ok=False,error='Select an approved repository root')
        token.check()
        result=subprocess.run(command,capture_output=True,text=True,timeout=8,env=env,shell=False,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        token.check()
        if result.returncode:
            return dict(ok=False,error='Repository inspection failed')
        import hashlib
        head=subprocess.run([git,'-C',str(target),'rev-parse','HEAD'],capture_output=True,text=True,timeout=5,env=env,shell=False,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        token.check()
        fingerprint=hashlib.sha256((result.stdout+head.stdout).encode()).hexdigest()
        previous=self.observations.get(('repository',str(target)))
        self.observations[('repository',str(target))]=fingerprint
        count=len(result.stdout.splitlines())
        self.notify(dict(kind='routine_result',message='Repository inspection: '+str(count)+' tracked changes.'))
        if previous is not None and previous!=fingerprint:
            self.emit_event('repository_changed')
        return dict(ok=True,changed_files=count)
    def _health(self,port,token):
        token.check()
        try:
            with socket.create_connection(('127.0.0.1',port),timeout=1):
                healthy=True
        except OSError:
            healthy=False
        token.check()
        previous=self.observations.get(('service',port))
        self.observations[('service',port)]=healthy
        self.notify(dict(kind='routine_result',message='Local TCP port '+str(port)+(' reachable' if healthy else ' unreachable')))
        if not healthy and previous is not False:
            self.emit_event('service_unhealthy')
        return dict(ok=True,healthy=healthy)
    def _launch(self,app,token):
        if os.name!='nt':
            return dict(ok=False,error='Windows application required')
        windows=Path(os.environ.get('SystemRoot',r'C:\Windows'))
        mapping=dict(notepad=windows/'System32'/'notepad.exe',calculator=windows/'System32'/'calc.exe',explorer=windows/'explorer.exe')
        if app=='vscode':
            candidates=[Path(os.environ.get('LOCALAPPDATA',''))/'Programs'/'Microsoft VS Code'/'Code.exe',Path(os.environ.get('ProgramFiles',r'C:\Program Files'))/'Microsoft VS Code'/'Code.exe']
            target=next((path for path in candidates if path.is_absolute() and path.is_file()),None)
        else:
            target=mapping.get(app)
        if target is None or not target.is_file():
            return dict(ok=False,error='Approved application not installed')
        token.check()
        subprocess.Popen([str(target)],shell=False,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        return dict(ok=True,launched=True)
