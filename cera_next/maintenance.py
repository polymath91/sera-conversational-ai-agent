import sys, json, re, subprocess
from pathlib import Path
from urllib.request import Request,build_opener,HTTPRedirectHandler
from urllib.parse import urlsplit
from .diagnostics import VERSION
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None
def check_version(url):
    parsed=urlsplit(url)
    if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.port not in (None,443):
        raise ValueError('Use an explicit HTTPS release manifest URL without credentials or query parameters.')
    request=Request(url,headers={'Accept':'application/json','User-Agent':'Cera-VersionCheck/1.0'})
    with build_opener(NoRedirect()).open(request,timeout=5) as response:
        data=response.read(16385)
    if len(data)>16384: raise ValueError('Manifest too large')
    version=json.loads(data)['version']
    if not isinstance(version,str) or not re.fullmatch(r'[0-9]{1,5}[.][0-9]{1,5}[.][0-9]{1,5}',version): raise ValueError('Invalid version format')
    return dict(current=VERSION,available=version,newer=tuple(map(int,version.split('.')))>tuple(map(int,VERSION.split('.'))),verified_release=False)
def startup_command():
    if getattr(sys,'frozen',False): return subprocess.list2cmdline([str(Path(sys.executable).resolve())])
    pythonw=Path(sys.executable).with_name('pythonw.exe')
    root=str(Path(__file__).resolve().parent.parent)
    bootstrap='import sys; sys.path.insert(0,'+repr(root)+'); from cera_next.__main__ import main; main()'
    return subprocess.list2cmdline([str(pythonw),'-c',bootstrap])
def startup_registration(enabled=None):
    if sys.platform!='win32': raise RuntimeError('Windows only')
    import winreg
    key_path=chr(92).join(('Software','Microsoft','Windows','CurrentVersion','Run'))
    name='CeraDesktop'
    if enabled is True:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER,key_path,0,winreg.KEY_SET_VALUE) as key: winreg.SetValueEx(key,name,0,winreg.REG_SZ,startup_command())
    elif enabled is False:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,key_path,0,winreg.KEY_SET_VALUE) as key: winreg.DeleteValue(key,name)
        except FileNotFoundError: pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,key_path) as key: return winreg.QueryValueEx(key,name)[0]==startup_command()
    except FileNotFoundError: return False
