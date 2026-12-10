import math

_SEEK_SCRIPT = """
seconds => {
 const candidates = Array.from(document.querySelectorAll('video')).filter(v => {
 const r = v.getBoundingClientRect();
 const style = getComputedStyle(v);
 return r.width > 0 && r.height > 0 && style.visibility !== 'hidden' && style.display !== 'none' && Number.isFinite(v.duration) && v.duration > 0 && v.readyState >= 1;
 });
 const playing = candidates.filter(v => !v.paused && !v.ended);
 const targets = playing.length ? playing : candidates;
 if (targets.length !== 1) return {ok:false,error:targets.length ? 'Multiple eligible videos; identify the target first.' : 'No seekable video in the active tab.'};
 const v=targets[0];
 const before=v.currentTime;
 const target=Math.min(v.duration,Math.max(0,before+seconds));
 if (!Number.isFinite(before) || !Number.isFinite(target)) return {ok:false,error:'Invalid media position.'};
 if (v.seekable.length === 0) return {ok:false,error:'Media is not seekable yet.'};
 let allowed=false;
 for (let i=0;i<v.seekable.length;i++) if (target>=v.seekable.start(i) && target<=v.seekable.end(i)) allowed=true;
 if (!allowed) return {ok:false,error:'Requested position is outside the seekable range.'};
 v.currentTime=target;
 return {ok:true,verified:Math.abs(v.currentTime-target)<=0.5,before_seconds:before,position_seconds:v.currentTime,requested_seconds:seconds};
}
"""

def seek_forward(page, seconds=5):
    """Seek one unambiguous visible video in an existing verified tab."""
    if isinstance(seconds,bool) or not isinstance(seconds,(int,float)) or not math.isfinite(seconds) or not 1<=seconds<=30:
        return dict(ok=False,error='Seek distance must be between 1 and 30 seconds.')
    if page is None:
        return dict(ok=False,error='No active verified browser tab.')
    try:
        result=page.evaluate(_SEEK_SCRIPT,float(seconds))
        if not isinstance(result,dict): return dict(ok=False,error='Invalid media response.')
        if result.get('ok') and not result.get('verified'): return dict(ok=False,error='Seek requested but position could not be verified.')
        return result
    except Exception:
        return dict(ok=False,error='Unable to access or seek the active video.')
