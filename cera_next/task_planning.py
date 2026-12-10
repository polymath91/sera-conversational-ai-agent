import asyncio,json,time,uuid
from dataclasses import dataclass,field
from . import tools as t,cancellation
from .security import redact

MAX_STEPS=24
MAX_ALTERNATIVES=3
MAX_PLAN_BYTES=64000

@dataclass(frozen=True)
class Candidate:
    tool: str
    args: dict

@dataclass(frozen=True)
class PlannedStep:
    id: str
    description: str
    candidates: tuple
    depends_on: tuple=()

@dataclass(frozen=True)
class TaskPlan:
    goal: str
    steps: tuple

def _text(value,limit,field):
    if not isinstance(value,str) or not value.strip() or len(value)>limit: raise ValueError('Invalid '+field)
    return value.strip()

def validate_plan(raw,registry):
    if isinstance(raw,str):
        if len(raw.encode('utf-8'))>MAX_PLAN_BYTES: raise ValueError('Plan exceeds size limit')
        raw=json.loads(raw)
    if not isinstance(raw,dict) or set(raw)-{'goal','steps'}: raise ValueError('Invalid plan fields')
    if len(json.dumps(raw,allow_nan=False).encode('utf-8'))>MAX_PLAN_BYTES: raise ValueError('Plan exceeds size limit')
    goal=_text(raw.get('goal'),1000,'goal')
    steps=raw.get('steps')
    if not isinstance(steps,list) or not 1<=len(steps)<=MAX_STEPS: raise ValueError('Plan must contain 1 to 24 steps')
    parsed=[]
    seen=set()
    for item in steps:
        if not isinstance(item,dict) or set(item)-{'id','description','candidates','depends_on'}: raise ValueError('Invalid step fields')
        sid=_text(item.get('id'),48,'step ID')
        if sid in seen: raise ValueError('Duplicate step ID')
        seen.add(sid)
        description=_text(item.get('description'),400,'step description')
        deps=item.get('depends_on',[])
        if not isinstance(deps,list) or any(not isinstance(d,str) for d in deps) or len(set(deps))!=len(deps): raise ValueError('Invalid dependencies')
        choices=item.get('candidates')
        if not isinstance(choices,list) or not 1<=len(choices)<=MAX_ALTERNATIVES: raise ValueError('Each step requires 1 to 3 tool candidates')
        candidates=[]
        for candidate in choices:
            if not isinstance(candidate,dict) or set(candidate)!={'tool','args'}: raise ValueError('Invalid tool candidate fields')
            name=_text(candidate['tool'],100,'tool name')
            tool=registry.get(name)
            if tool is None or name in {'execute_task_plan','submit_task','resume_task','schedule_task'}: raise ValueError('Unsupported or recursive tool: '+name)
            args=candidate['args']
            if not isinstance(args,dict) or set(args)-set(tool.parameters.get('properties',{})): raise ValueError('Unknown tool argument')
            clean,error=t.validate_args(tool.parameters,args)
            if error: raise ValueError(error)
            candidates.append(Candidate(name,clean))
        parsed.append(PlannedStep(sid,description,tuple(candidates),tuple(deps)))
    ordered=[]
    done=set()
    pending=list(parsed)
    while pending:
        ready=next((step for step in pending if set(step.depends_on)<=done),None)
        if ready is None: raise ValueError('Dependency cycle or unknown dependency')
        pending.remove(ready)
        ordered.append(ready)
        done.add(ready.id)
    return TaskPlan(goal,tuple(ordered))

def registry_catalog(registry):
    return [dict(name=name,description=registry.get(name).description,parameters=registry.get(name).parameters,side_effect=registry.get(name).side_effect) for name in registry.names() if name not in {'execute_task_plan','submit_task','resume_task','schedule_task'}]

class VerifiedPlanRunner:
    def __init__(self,executor,*,max_seconds=180,max_calls=48,probes=None):
        self.executor=executor
        self.max_seconds=max(1,min(float(max_seconds),900))
        self.max_calls=max(1,min(int(max_calls),96))
        # Trusted probes are registered by application code, never by generated plans.
        self.probes=dict(probes or {})
        from .adaptive_recovery import AdaptiveRecovery
        self.recovery=AdaptiveRecovery(executor)

    async def run(self,raw,*,token=None,on_progress=None,on_receipt=None,autopilot=False):
        token=token or cancellation.TaskToken()
        plan=validate_plan(raw,self.executor.registry)
        started=time.monotonic()
        deadline=started+self.max_seconds
        receipts=[]
        completed=[]
        calls=0
        status='completed'
        error=''
        def emit(event):
            if on_progress is not None:
                try: on_progress(dict(event))
                except Exception: pass
        for step in plan.steps:
            if token.cancelled or self.executor.stopped:
                status,error='cancelled','Task cancelled or emergency stopped'
                break
            success=False
            for index,candidate in enumerate(step.candidates):
                tool=self.executor.registry.get(candidate.tool)
                if index>0:
                    primary=self.executor.registry.get(step.candidates[0].tool)
                    if tool.side_effect or primary.side_effect or tool.category!=primary.category:
                        status,error='needs_review','Alternative changes execution effects or permission category; direct review required'
                        break
                read_only=tool.side_effect is False and tool.category in ('read','file_read','screen')
                for attempt in range(2):
                    if token.cancelled or self.executor.stopped:
                        status,error='cancelled','Task cancelled or emergency stopped'
                        break
                    remaining=deadline-time.monotonic()
                    if remaining<=0 or calls>=self.max_calls:
                        status,error='failed','Execution budget exhausted'
                        break
                    calls+=1
                    receipt=dict(step=step.id,tool=candidate.tool,candidate=index,attempt=attempt+1,execution_id=uuid.uuid4().hex,status='running',verified=False)
                    emit({**receipt,'completed':len(completed),'total':len(plan.steps)})
                    if on_receipt is not None: on_receipt(dict(receipt))
                    try:
                        result=await self.executor.execute_async(candidate.tool,dict(candidate.args),receipt['execution_id'],timeout=min(float(tool.timeout),remaining),token=token,**({'autopilot':True} if autopilot else {}))
                    except Exception:
                        result=t.ToolResult.failure(candidate.tool,receipt['execution_id'],'Executor outcome unknown')
                    receipt.update(status=result.status,verified=bool(result.ok and result.verified),error=redact(str(result.error or ''))[:300])
                    receipts.append(dict(receipt))
                    if on_receipt is not None: on_receipt(dict(receipt))
                    emit(receipt)
                    if token.cancelled or self.executor.stopped or result.status=='cancelled':
                        status,error='cancelled','Task cancelled or emergency stopped'
                        break
                    if result.data.get('autopilot_blocked'):
                        status,error='approval_required' if result.data.get('requires_direct_review') else 'failed',result.error or 'Autopilot denied this step'
                        break
                    if result.status=='approval_required':
                        status,error='approval_required','Protected step requires explicit approval'
                        break
                    if receipt['verified']:
                        # Window/input delivery alone is not a verified semantic task outcome.
                        if result.data.get('semantic_effect_verified') is False or result.data.get('effect_verified') is False:
                            receipt['verified']=False
                            receipts[-1]['verified']=False
                            if on_receipt is not None: on_receipt(dict(receipt))
                            status,error='needs_review','Input delivered but intended effect is not established'
                            break
                        success=True
                        break
                    if not read_only:
                        # Recovery may authorize one retry only after trusted pre-dispatch evidence.
                        if attempt==0 and calls+2<=self.max_calls:
                            from .adaptive_recovery import recovery_strategy
                            strategy=recovery_strategy(candidate,result,autopilot=autopilot)
                            if strategy.tool:
                                recovery_receipt=dict(step=step.id,tool=strategy.tool,execution_id=uuid.uuid4().hex,status='running',verified=False,recovery=True)
                                if on_receipt is not None: on_receipt(dict(recovery_receipt))
                                emit(recovery_receipt)
                                try: outcome=await self.recovery.attempt(candidate,result,token=token,deadline=deadline,autopilot=autopilot)
                                except Exception: outcome=dict(status='needs_review',reason='Recovery outcome unknown',calls=1)
                                calls+=outcome.get('calls',0)
                                recovery_receipt.update(status=outcome['status'],verified=bool(outcome.get('receipt',{}).get('verified')),error=outcome.get('reason',''))
                                receipts.append(dict(recovery_receipt))
                                if on_receipt is not None: on_receipt(dict(recovery_receipt))
                                emit(recovery_receipt)
                                if outcome['status']=='retry_safe' and not token.cancelled and not self.executor.stopped: continue
                                status='cancelled' if token.cancelled or self.executor.stopped else 'needs_review'
                                error=outcome.get('reason','Recovery requires direct review')
                                break
                        # Inspect supported postconditions without repeating an uncertain action.
                        from .adaptive_recovery import file_outcome_probe,inspect_uncertain_outcome
                        probe=file_outcome_probe(candidate)
                        if probe.tool and calls<self.max_calls and not token.cancelled and not self.executor.stopped and time.monotonic()<deadline:
                            inspection=dict(step=step.id,tool=probe.tool,execution_id=uuid.uuid4().hex,status='running',verified=False,recovery=True)
                            if on_receipt is not None: on_receipt(dict(inspection))
                            emit(inspection)
                            outcome=await inspect_uncertain_outcome(self.executor,candidate,token=token,deadline=deadline,autopilot=autopilot)
                            calls+=outcome.get('calls',0)
                            inspection.update(status=outcome['status'],verified=False,observed_postcondition=bool(outcome.get('observed_postcondition')),error=outcome['reason'])
                            receipts.append(dict(inspection))
                            if on_receipt is not None: on_receipt(dict(inspection))
                            emit(inspection)
                            status,error='needs_review',outcome['reason']
                            break
                        # Never replay an uncertain side effect merely because a tool returned an error.
                        status,error='needs_review','Side-effect outcome unverified; state inspection is required before continuing'
                        break
                if success or status!='completed': break
            if success:
                completed.append(step.id)
                token.note_completed(step.id)
                continue
            if status=='completed': status,error='failed','All supported read-only strategies failed'
            break
        return dict(ok=status=='completed' and len(completed)==len(plan.steps),verified=status=='completed' and len(completed)==len(plan.steps),status=status,goal=redact(plan.goal),completed_steps=completed,total_steps=len(plan.steps),calls=calls,receipts=receipts,error=error,duration_seconds=round(time.monotonic()-started,3))
