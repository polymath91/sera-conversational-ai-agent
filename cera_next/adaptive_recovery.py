from dataclasses import dataclass
from urllib.parse import urlsplit
import time,uuid
from . import cancellation

@dataclass(frozen=True)
class RecoveryDecision:
    status: str
    reason: str
    tool: str = ''
    args: dict | None = None

BROWSER_TOOLS=frozenset({'browser_click_text','browser_read_page','browser_scroll','browser_tabs','browser_switch_tab','media_control'})

def classify_failure(candidate,result):
    data=result.data or {}
    if result.status in ('approval_required','cancelled','unknown_tool') or data.get('autopilot_blocked'): return RecoveryDecision('blocked','Permission or cancellation boundary')
    # Only explicit evidence produced by trusted adapters establishes nonexecution.
    if data.get('attempted') is False and data.get('failure_kind') in ('endpoint_lost','connect_failed','wrong_app','focus_lost','control_missing'):
        return RecoveryDecision('not_started',str(data['failure_kind']))
    return RecoveryDecision('uncertain','Action outcome is uncertain; no automatic replay')

def recovery_strategy(candidate,result,*,autopilot=False):
    decision=classify_failure(candidate,result)
    if decision.status!='not_started': return decision
    args=dict(candidate.args)
    name=candidate.tool
    browser=str(args.get('browser') or '').casefold()
    if name in BROWSER_TOOLS and browser in ('chrome','opera','edge'):
        if name=='browser_click_text' and decision.reason in ('connect_failed','control_missing','endpoint_lost'):
            if autopilot: return RecoveryDecision('blocked','Visual clicking requires direct review in Autopilot')
            label=str(args.get('label') or '').strip()
            if label: return RecoveryDecision('inspect','Locate the requested control with UIA then OCR in the exact browser','desktop_visual_find',dict(app=browser,label=label))
        if decision.reason in ('endpoint_lost','connect_failed','wrong_app'):
            return RecoveryDecision('recover_session','Re-establish the exact requested browser session','launch_app',dict(name=browser))
    if decision.reason=='focus_lost' and str(args.get('app') or '').strip():
        return RecoveryDecision('restore_focus','Restore and verify the original application focus','desktop_focus_app',dict(app=args['app'],title=args.get('title','')))
    return RecoveryDecision('needs_review','No safe registered fallback for this operation')

class AdaptiveRecovery:
    def __init__(self,executor): self.executor=executor

    async def attempt(self,candidate,result,*,token,deadline,autopilot=False):
        decision=recovery_strategy(candidate,result,autopilot=autopilot)
        if token.cancelled or self.executor.stopped or time.monotonic()>=deadline:
            return dict(status='cancelled',reason='Recovery cancelled or time budget exhausted',calls=0)
        if not decision.tool: return dict(status=decision.status,reason=decision.reason,calls=0)
        tool=self.executor.registry.get(decision.tool)
        if tool is None: return dict(status='needs_review',reason='Recovery capability unavailable',calls=0)
        probe=await self.executor.execute_async(decision.tool,decision.args,uuid.uuid4().hex,timeout=min(float(tool.timeout),max(0.1,deadline-time.monotonic())),token=token,**({'autopilot':True} if autopilot else {}))
        receipt=dict(tool=decision.tool,status=probe.status,verified=bool(probe.ok and probe.verified))
        if token.cancelled or self.executor.stopped: return dict(status='cancelled',reason='Recovery cancelled',calls=1,receipt=receipt)
        if not probe.ok or not probe.verified: return dict(status='needs_review',reason='Recovery action could not be verified',calls=1,receipt=receipt)
        if decision.status=='inspect':
            return dict(status='needs_review',reason='Exact UIA or OCR target located; visual click requires semantic outcome verification before continuing',calls=1,receipt=receipt)
        if decision.status=='recover_session':
            if probe.data.get('browser')!=candidate.args.get('browser'): return dict(status='needs_review',reason='Recovered browser identity does not match requested application',calls=1,receipt=receipt)
        return dict(status='retry_safe',reason=decision.reason,calls=1,receipt=receipt)

def file_outcome_probe(candidate):
    # Only known, narrow postconditions are supported. Never execute model-provided verifiers.
    if candidate.tool=='desktop_create_text_file':
        path=candidate.args.get('path')
        content=candidate.args.get('content')
        if isinstance(path,str) and isinstance(content,str) and len(content)<=8000:
            return RecoveryDecision('inspect_outcome','Inspect current file contents without replaying creation','read_file',dict(path=path,max_chars=max(1,len(content)+1)))
    return RecoveryDecision('needs_review','No trusted postcondition probe for this action')

async def inspect_uncertain_outcome(executor,candidate,*,token,deadline,autopilot=False):
    decision=file_outcome_probe(candidate)
    if not decision.tool: return dict(status=decision.status,reason=decision.reason,calls=0)
    if token.cancelled or executor.stopped or time.monotonic()>=deadline: return dict(status='needs_review',reason='Outcome inspection deferred because execution is stopped or its budget expired',calls=0)
    tool=executor.registry.get(decision.tool)
    if tool is None: return dict(status='needs_review',reason='Read-only outcome probe unavailable',calls=0)
    try:
        result=await executor.execute_async(decision.tool,decision.args,uuid.uuid4().hex,timeout=min(float(tool.timeout),max(0.1,deadline-time.monotonic())),token=token,**({'autopilot':True} if autopilot else {}))
    except Exception: return dict(status='needs_review',reason='Outcome probe failed',calls=1)
    data=result.data or {}
    actual=data.get('content')
    matches=bool(result.ok and result.verified and isinstance(actual,str) and actual==candidate.args.get('content') and not data.get('truncated'))
    # Matching state alone does not establish causation or that a timed-out worker has terminated.
    return dict(status='needs_review',reason='Desired file contents observed; original action completion remains uncertain' if matches else 'Desired file state not established; do not retry automatically',calls=1,observed_postcondition=matches,receipt=dict(tool=decision.tool,status=result.status,verified=bool(result.ok and result.verified)))
