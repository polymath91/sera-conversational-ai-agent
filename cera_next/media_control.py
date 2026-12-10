import math
from . import cancellation

ACTIONS=frozenset({'status','seek_relative','seek_absolute','speed','captions','fullscreen','play','pause','next'})

_SCRIPT = r"""
async ({action,value}) => {
  const fail=(error,attempted=false)=>({ok:false,verified:false,error,attempted});
  const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
  const visible=e=>{if(!e)return false;const r=e.getBoundingClientRect();const s=getComputedStyle(e);return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none';};
  const unavailable=[...document.querySelectorAll('#movie_player .ytp-error, ytd-player-error-message-renderer')].some(visible);
if(unavailable)return {ok:false,verified:false,attempted:false,unavailable:true,error:'The current video is unavailable.'};
const candidates=[...document.querySelectorAll('video')].filter(v=>visible(v)&&v.readyState>=1);
  const playing=candidates.filter(v=>!v.paused&&!v.ended);
  const targets=playing.length?playing:candidates;
  if(targets.length!==1)return fail(targets.length?'Multiple visible videos; identify the target first.':'No ready video in the active tab.');
  const v=targets[0];
  const player=v.closest('#movie_player');
  const youtube=/^(www[.]|m[.])?youtube[.]com$/.test(location.hostname);
  const state=()=>{const current=action==='next'?document.querySelector('#movie_player video'):v;return {position_seconds:current?current.currentTime:null,duration_seconds:current&&Number.isFinite(current.duration)?current.duration:null,paused:current?current.paused:null,ended:current?current.ended:null,speed:current?current.playbackRate:null,url:location.href,ready_state:current?current.readyState:0};};
  const before=state();
  if(action==='status')return {ok:true,verified:true,attempted:false,state:before};
  let verify=()=>false;let expected=null;let attempted=false;
  try{
    if(action==='seek_relative'||action==='seek_absolute'){
      if(!Number.isFinite(v.duration)||v.duration<=0)return fail('Media duration is unavailable or live.');
      expected=Math.max(0,Math.min(v.duration,action==='seek_relative'?v.currentTime+value:value));
      let seekable=false;for(let i=0;i<v.seekable.length;i++)if(expected>=v.seekable.start(i)&&expected<=v.seekable.end(i))seekable=true;
      if(!seekable)return fail('Requested position is outside the seekable range.');
      attempted=true;v.currentTime=expected;
      verify=()=>!v.seeking&&Math.abs(v.currentTime-expected)<=1.5;
    }else if(action==='speed'){
      expected=value;attempted=true;v.playbackRate=value;verify=()=>Math.abs(v.playbackRate-value)<0.01;
    }else if(action==='play'||action==='pause'){
      expected=action==='pause';attempted=true;
      if(expected)v.pause();else await Promise.race([v.play(),wait(1500)]);
      verify=()=>v.paused===expected&&!v.ended;
    }else if(action==='captions'){
      if(!youtube||!player)return fail('YouTube caption control unavailable.');
      const button=player.querySelector('.ytp-subtitles-button');
      if(!visible(button)||button.disabled||button.getAttribute('aria-disabled')==='true')return fail('Captions unavailable.');
      const pressed=button.getAttribute('aria-pressed');
      if(pressed!=='true'&&pressed!=='false')return fail('Caption state unavailable.');
      expected=value===null?pressed!=='true':value;
      if((pressed==='true')!==expected){attempted=true;button.click();}
      verify=()=>button.getAttribute('aria-pressed')===(expected?'true':'false');
    }else if(action==='fullscreen'){
      expected=value===null?!document.fullscreenElement:value;
      const full=()=>Boolean(document.fullscreenElement&&(document.fullscreenElement===v||document.fullscreenElement.contains(v)));
const actualBefore=full();
      if(expected!==full()){
        const button=youtube&&player?player.querySelector('.ytp-fullscreen-button'):null;
        if(!visible(button))return {...fail('Fullscreen control unavailable.'),fallback_safe:true,expected,initial_fullscreen:actualBefore,url:location.href};
        attempted=true;button.click();
      }
      verify=()=>full()===expected;
    }else if(action==='next'){
      if(!youtube||!player)return fail('Next-video control unavailable.');
      const button=player.querySelector('.ytp-next-button');
      if(!visible(button)||button.getAttribute('aria-disabled')==='true')return fail('No next video is available.');
      const oldId=new URL(location.href).searchParams.get('v');
      if(!oldId)return fail('Current video identity unavailable.');
      attempted=true;button.click();
      verify=()=>{const id=new URL(location.href).searchParams.get('v');const current=document.querySelector('#movie_player video');return Boolean(id&&id!==oldId&&current&&current.readyState>=1);};
    }else return fail('Unsupported media action.');
    for(let i=0;i<20;i++){if(verify())return {ok:true,verified:true,attempted,before,state:state(),expected,action};await wait(100);}
    return {...fail('Action was not verified; do not repeat blindly.',attempted),before,state:state(),expected,action};
  }catch(error){return fail('Media control failed.',attempted);}
}
"""

def normalize_value(action,value):
    if action not in ACTIONS: raise ValueError('Unsupported media action')
    if action in ('seek_relative','seek_absolute','speed'):
        if isinstance(value,bool): raise ValueError('Numeric media value required')
        try: value=float(value)
        except (TypeError,ValueError): raise ValueError('Numeric media value required')
        if not math.isfinite(value): raise ValueError('Finite media value required')
        if action=='seek_relative' and not -600<=value<=600: raise ValueError('Relative seek must be between -600 and 600 seconds')
        if action=='seek_absolute' and not 0<=value<=86400: raise ValueError('Absolute seek must be between 0 and 86400 seconds')
        if action=='speed' and not 0.25<=value<=4: raise ValueError('Playback speed must be between 0.25x and 4x')
        return value
    if action in ('captions','fullscreen'):
        if value is None or str(value).casefold()=='toggle': return None
        if isinstance(value,bool): return value
        if str(value).casefold() in ('on','true'): return True
        if str(value).casefold() in ('off','false'): return False
        raise ValueError('Use on, off or toggle')
    if value not in (None,''): raise ValueError('This action does not accept a value')
    return None

def _fullscreen_fallback(page,result):
    # Browser-scoped keyboard delivery, never global OS input.
    if cancellation.cancelled(): return dict(ok=False,verified=False,attempted=False,error='Cancelled before fallback')
    if result.get('attempted') or not result.get('fallback_safe'): return result
    expected=result.get('expected')
    if not isinstance(expected,bool): return result
    try:
        before=page.evaluate("() => {const v=document.querySelector('#movie_player video');return {url:location.href,ready:!!v&&v.readyState>=1,fullscreen:!!(v&&document.fullscreenElement&&document.fullscreenElement.contains(v))};}")
        if not isinstance(before,dict) or not before.get('ready') or before.get('url')!=result.get('url'): return result
        from urllib.parse import urlparse
        if urlparse(before['url']).hostname not in ('youtube.com','www.youtube.com','m.youtube.com'): return result
        if before.get('fullscreen')==expected: return dict(ok=True,verified=True,attempted=False,action='fullscreen',state=before)
        if before.get('fullscreen')!=result.get('initial_fullscreen'): return result
        player=page.locator('#movie_player')
        if player.count()!=1 or not player.is_visible(): return result
        player.focus(timeout=1000)
        if cancellation.cancelled(): return dict(ok=False,verified=False,attempted=False,error='Cancelled before keyboard input')
        page.keyboard.press('f')
        page.wait_for_function("({url,expected}) => {const v=document.querySelector('#movie_player video');return location.href===url&&!!v&&Boolean(document.fullscreenElement&&document.fullscreenElement.contains(v))===expected;}",arg=dict(url=before['url'],expected=expected),timeout=2000)
        return dict(ok=True,verified=True,attempted=True,action='fullscreen',method='page_keyboard',state=dict(url=before['url'],fullscreen=expected))
    except Exception: return dict(ok=False,verified=False,attempted=True,error='Keyboard fallback could not be verified; do not repeat')

def control(page,action,value=None):
    try:
        action=str(action).strip().casefold()
        value=normalize_value(action,value)
        if page is None: raise ValueError('No active verified browser tab')
        if cancellation.cancelled(): raise ValueError('Action cancelled')
        result=page.evaluate(_SCRIPT,dict(action=action,value=value))
        if not isinstance(result,dict): raise ValueError('Invalid media response')
        if result.get('ok') and not result.get('verified'): return dict(ok=False,verified=False,attempted=True,error='Media effect not verified')
        if action=='fullscreen' and not result.get('ok') and result.get('fallback_safe') and not result.get('attempted'): return _fullscreen_fallback(page,result)
        return result
    except ValueError as exc: return dict(ok=False,verified=False,attempted=False,error=str(exc))
    except Exception: return dict(ok=False,verified=False,attempted=True,error='Media action could not be verified; do not retry blindly')
