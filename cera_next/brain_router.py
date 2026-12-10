from dataclasses import dataclass,asdict,replace
from collections import OrderedDict
import hashlib,json,re,time,threading,urllib.request,urllib.error
from . import providers as prov
from .memory import SENSITIVE
@dataclass(frozen=True)
class TaskProfile:
    brain: str
    complexity: int
    offline: bool=False
    cacheable: bool=False
def classify_task(text,voice=False,offline=False):
    text=str(text or str()).casefold()
    offline=offline or bool(re.search(r'\b(offline|local only|without internet|no cloud)\b',text))
    coding=bool(re.search(r'\b(debug|code|coding|python|flutter|javascript|refactor|stack trace|compile|algorithm|function|unit test|sql)\b',text))
    reasoning=bool(re.search(r'\b(analyze|analyse|compare|evaluate|derive|tradeoffs|architecture|strategy|reasoning|explain why|step by step)\b',text))
    complexity=min(5,1+int(len(text)>180)+int(len(text)>700)+2*int(coding or reasoning))
    brain='local' if offline else ('coding' if coding else ('reasoning' if reasoning or complexity>=3 else 'voice'))
    volatile=bool(re.search(r'\b(today|latest|current|now|news|weather|price|my|remember|file|open|send|delete|run|search|install|execute)\b',text))
    cacheable=not voice and not volatile and not SENSITIVE.search(text) and brain in ('reasoning','coding') and len(text)<=2000
    return TaskProfile(brain,complexity,offline,cacheable)
import threading as _threading
_LOCAL_INFERENCE_SLOT=_threading.BoundedSemaphore(1)

class OllamaProvider(prov._HealthTracking):
    def __init__(self,model='qwen2.5:3b',*,keep_alive_seconds=None):
        self._init_health('ollama',{prov.CAP_TEXT})
        self.models=[model]
        import os
        raw=os.environ.get('SERA_LOCAL_KEEP_ALIVE_SECONDS','0') if keep_alive_seconds is None else keep_alive_seconds
        try: self.keep_alive_seconds=max(0,min(120,int(raw)))
        except (TypeError,ValueError,OverflowError): self.keep_alive_seconds=0
        self.enabled=model in ('qwen2.5:3b','qwen3:4b')
        self.disabled_reason=str() if self.enabled else 'Model exceeds configured lightweight allowlist'
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler(dict()))
    def complete(self,messages,*,system=str(),temperature=0.3,max_tokens=1024,images=None):
        if not _LOCAL_INFERENCE_SLOT.acquire(blocking=False):
            return prov.ProviderResult(ok=False,provider=self.name,error='Local brain is busy; try again shortly')
        try:
            if not self.enabled or images:
                return prov.ProviderResult(ok=False,provider=self.name,error='Local text model unavailable for this request')
            try:
                payload=dict(model=self.models[0],messages=([dict(role='system',content='You are Cera, a helpful AI assistant. Your name is Cera. Be warm, concise, accurate and honest about your capabilities.'+chr(10)+system[:3500])])+messages,stream=False,keep_alive=self.keep_alive_seconds,options=dict(num_ctx=2048,num_predict=min(max_tokens,768),temperature=temperature))
                request=urllib.request.Request('http://127.0.0.1:11434/api/chat',data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
                with self.opener.open(request,timeout=60) as response:
                    data=json.load(response)
                text=str(data.get('message',dict()).get('content',str())).strip()
                result=prov.ProviderResult(ok=bool(text),text=text,provider=self.name,model=self.models[0],error=str() if text else 'Empty local response')
                result.input_tokens=int(data.get('prompt_eval_count',0))
                result.output_tokens=int(data.get('eval_count',0))
                result.usage_estimated=False
                return result
            except Exception as exc:
                return prov.ProviderResult(ok=False,provider=self.name,error='Local inference unavailable: '+type(exc).__name__)
        finally:
            _LOCAL_INFERENCE_SLOT.release()
class IntelligentModelRouter(prov.ReasoningRouter):
    def __init__(self,providers=None,*,clock=time.monotonic,rates=None,cache_ttl=300):
        super().__init__(providers)
        self.clock=clock
        self.cache_ttl=cache_ttl
        self.rates=rates or dict()
        self.cache=OrderedDict()
        self.metrics_lock=threading.RLock()
        self.metrics=dict(requests=0,cache_hits=0,fallbacks=0,failures=0,input_tokens=0,output_tokens=0,estimated_tokens=0,known_cost_usd=0.0,unpriced_calls=0)
        self.last_route=dict(brain='voice',provider='gemini_live')
        self.latencies=dict()
        self.voice_state=dict(status='not connected',reported_usage_events=0,last_reported_input_tokens=0,last_reported_output_tokens=0,last_reported_total_tokens=0,rate_limits=0)
    def voice_event(self,kind,payload=None):
        with self.metrics_lock:
            if kind=='voice_usage' and isinstance(payload,dict):
                self.voice_state['reported_usage_events']+=1
                for field in ('input_tokens','output_tokens','total_tokens'):
                    self.voice_state['last_reported_'+field]=int(payload.get(field,0) or 0)
            elif kind=='setup':
                self.voice_state['status']='connected'
                self.last_route=dict(brain='voice',provider='gemini_live')
            elif kind=='rate_limited':
                self.voice_state['status']='rate limited'
                self.voice_state['rate_limits']+=1
            elif kind in ('connecting','retry_scheduled','connection_error','fatal_error','retries_exhausted','closed'):
                self.voice_state['status']=kind.replace('_',' ')
    def plan(self,text,voice=False,offline=False):
        return classify_task(text,voice,offline)
    def complete(self,messages,*,system=str(),capability=prov.CAP_TEXT,temperature=0.3,max_tokens=1024,images=None,offline=False,voice=False):
        text=str(messages[-1].get('content',str())) if messages else str()
        profile=self.plan(text,voice,offline)
        with self.metrics_lock:
            self.metrics['requests']+=1
        candidates=[p for p in self.providers() if p.supports(capability) and (not profile.offline or p.name=='ollama')]
        preferred=['ollama'] if profile.offline else (['gateway','gemini','ollama'] if profile.brain=='coding' else ['gemini','gateway','ollama'])
        def rank(provider):
            priority=preferred.index(provider.name) if provider.name in preferred else 9
            latency=self.latencies.get(provider.name,2.0 if provider.name!='ollama' else 12.0)
            model=next(iter(getattr(provider,'models',[]) or []),str())
            rate=self.rates.get(model)
            estimated_cost=0.0 if provider.name=='ollama' else (sum(rate)*1000/1000000 if rate else None)
            cost_penalty=min(2.0,estimated_cost*20) if estimated_cost is not None else 0.5
            return priority*2.0+min(4.0,latency/5.0)+cost_penalty
        candidates.sort(key=rank)
        eligible=profile.cacheable and not profile.offline and not images and len(messages)==1 and not SENSITIVE.search(system) and not any(marker in system.casefold() for marker in ('relevant local memory data','remembered facts:','conversation context:'))
        key=hashlib.sha256(json.dumps([messages,system,capability,temperature,max_tokens,preferred],sort_keys=True).encode()).hexdigest() if eligible else None
        with self.metrics_lock:
            cached=self.cache.get(key) if key else None
            if cached and self.clock()-cached[0]<self.cache_ttl:
                self.metrics['cache_hits']+=1
                self.last_route=dict(brain=profile.brain,provider=cached[1].provider,cached=True)
                return replace(cached[1],latency=0.0)
        last=prov.ProviderResult(ok=False,error='No healthy capable provider')
        for provider in candidates:
            if not provider.healthy:
                continue
            start=time.perf_counter()
            try:
                result=provider.complete(messages,system=system,temperature=temperature,max_tokens=max_tokens,images=images)
            except Exception as exc:
                result=prov.ProviderResult(ok=False,provider=provider.name,error=type(exc).__name__)
            result.latency=time.perf_counter()-start
            if not result.ok or not result.text.strip():
                provider.record_failure(rate_limited=any(x in result.error.casefold() for x in ('429','rate limit','quota','resource_exhausted')))
                last=result
                continue
            provider.record_success()
            result.fallback_used=provider is not candidates[0]
            with self.metrics_lock:
                self.latencies[provider.name]=0.7*self.latencies.get(provider.name,result.latency)+0.3*result.latency
                self.metrics['fallbacks']+=int(result.fallback_used)
                estimated=getattr(result,'usage_estimated',True)
                it=getattr(result,'input_tokens',0) or max(1,(len(system)+sum(len(str(m.get('content',str()))) for m in messages))//4)
                ot=getattr(result,'output_tokens',0) or max(1,len(result.text)//4)
                self.metrics['input_tokens']+=it
                self.metrics['output_tokens']+=ot
                self.metrics['estimated_tokens']+=(it+ot)*int(estimated)
                rate=self.rates.get(result.model)
                if provider.name!='ollama':
                    if rate is None:
                        self.metrics['unpriced_calls']+=1
                    else:
                        self.metrics['known_cost_usd']+=(it*rate[0]+ot*rate[1])/1000000
                self.last_route=dict(brain=profile.brain,provider=provider.name,model=result.model,latency_s=round(result.latency,3),cached=False,fallback=result.fallback_used)
                if key and not SENSITIVE.search(result.text):
                    self.cache[key]=(self.clock(),replace(result))
                    self.cache.move_to_end(key)
                    while len(self.cache)>64:
                        self.cache.popitem(last=False)
            return result
        with self.metrics_lock:
            self.metrics['failures']+=1
        return last
    def snapshot(self):
        with self.metrics_lock:
            return dict(metrics=dict(self.metrics),route=dict(self.last_route),providers=self.health_report(),latencies=dict(self.latencies),cache_entries=len(self.cache),voice=dict(self.voice_state))
