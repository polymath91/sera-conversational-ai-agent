"""Lightweight task planner/executor for Cera Phase 2.

The primary planner is the Gemini Live model itself: it emits function calls
step by step and the executor verifies each one. This module adds a small,
explicit ``TaskRunner`` for pre-defined multi-step workflows (used by the
secondary reasoning path and by acceptance tests) with:

- ordered execution with dependency substitution
- per-step verification and bounded retries
- bounded step count and wall-clock budget
- emergency-stop awareness

Deliberately NOT a multi-agent framework: one executor, one ordered plan.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from . import tools as t

log = logging.getLogger("cera_next.planner")


def _fingerprint(name: str, args: dict) -> str:
    """Stable execution id for a side-effecting step (idempotency guard)."""
    sig = ",".join(f"{k}={args.get(k)}" for k in sorted(args))
    return f"{name}:{sig}"


@dataclass
class Step:
    """One plan step."""

    tool: str
    args: dict = field(default_factory=dict)
    description: str = ""
    retries: int = 0
    verify: Optional[Callable[[t.ToolResult], bool]] = None
    exec_key: str = ""

    def key(self) -> str:
        return self.exec_key or _fingerprint(self.tool, self.args)


@dataclass
class StepResult:
    step: Step
    result: t.ToolResult
    attempts: int
    verified: bool
    status: str  # ok | failed | cancelled | skipped


@dataclass
class TaskSummary:
    task: str
    steps: list[StepResult]
    status: str  # completed | failed | cancelled
    started_at: float
    duration: float
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "completed"

    def to_dict(self) -> dict:
        return {
            "task": self.task,
            "status": self.status,
            "duration_s": round(self.duration, 2),
            "error": self.error,
            "steps": [
                {
                    "tool": s.step.tool,
                    "description": s.step.description,
                    "status": s.status,
                    "verified": s.verified,
                    "attempts": s.attempts,
                    "result": s.result.to_dict(),
                }
                for s in self.steps
            ],
        }


class TaskRunner:
    """Executes an ordered list of steps through the shared ToolExecutor."""

    def __init__(
        self,
        executor,
        *,
        max_steps: int = 16,
        max_seconds: float = 180.0,
    ) -> None:
        self.executor = executor
        self.max_steps = max(1, int(max_steps))
        self.max_seconds = max(5.0, float(max_seconds))

    async def run_async(self, steps: list[Step], task: str = "", *, token=None, on_progress=None) -> TaskSummary:
        started = time.perf_counter()
        deadline = started + self.max_seconds
        results: list[StepResult] = []
        steps = list(steps)
        if len(steps)>self.max_steps:
            return TaskSummary(task,[],'failed',started,time.perf_counter()-started,'Plan exceeds step budget; nothing executed')
        if not steps:
            return TaskSummary(task,[],'failed',started,time.perf_counter()-started,'Empty plan')
        status = "completed"
        error = ""

        for step in steps:
            if self.executor.stopped or (token is not None and token.cancelled):
                results.append(
                    StepResult(step, t.ToolResult.cancelled(step.tool, step.key()), 0, False, "cancelled")
                )
                status = "cancelled"
                error = "Cancelled by emergency stop"
                break
            if time.perf_counter() >= deadline:
                status = "failed"
                error = "Task exceeded its time budget"
                break

            verified, result, attempts = await self._run_step(step,token=token,deadline=deadline)
            step_status = "ok" if result.ok and verified else "failed"
            results.append(StepResult(step, result, attempts, verified, step_status))
            if token is not None and step_status=='ok': token.note_completed(step.tool)
            if on_progress is not None:
                try: on_progress(dict(tool=step.tool,status=step_status,verified=verified,attempts=attempts,completed=len(results),total=len(steps)))
                except Exception: log.warning('Planner progress callback failed')
            if step_status != "ok":
                status = "cancelled" if result.status=="cancelled" else "approval_required" if result.status=="approval_required" else "failed"
                error = result.error or f"Step '{step.tool}' failed"
                break

        return TaskSummary(task, results, status, started, time.perf_counter() - started, error)

    async def _run_step(self,step: Step,*,token=None,deadline=None) -> tuple[bool,t.ToolResult,int]:
        attempts=0
        result=t.ToolResult.failure(step.tool,step.key(),'Not executed')
        registry=getattr(self.executor,'registry',None)
        tool=registry.get(step.tool) if registry is not None else None
        # Unknown execution semantics are treated as side-effecting.
        read_only=bool(tool is not None and getattr(tool,'side_effect',True) is False)
        max_attempts=1+min(2,max(0,int(step.retries))) if read_only else 1
        for attempt in range(max_attempts):
            if self.executor.stopped or (token is not None and token.cancelled):
                return False,t.ToolResult.cancelled(step.tool,step.key()),attempts
            remaining=None if deadline is None else deadline-time.perf_counter()
            if remaining is not None and remaining<=0:
                return False,t.ToolResult.failure(step.tool,step.key(),'Task time budget exhausted'),attempts
            attempts+=1
            exec_id=f"{step.key()}-{uuid.uuid4().hex[:6]}"
            kwargs=dict(call_id=None)
            if token is not None: kwargs['token']=token
            if remaining is not None:
                limit=float(getattr(tool,'timeout',30.0) or 30.0)
                kwargs['timeout']=min(limit,remaining)
            result=await self.executor.execute_async(step.tool,dict(step.args),exec_id,**kwargs)
            verified=self._verify(step,result)
            if result.ok and verified: return True,result,attempts
            if result.status in ('approval_required','cancelled','unknown_tool'): break
            if not read_only: break
            log.info('Read-only step %s attempt %d failed',step.tool,attempts)
        return False,result,attempts

    @staticmethod
    def _verify(step: Step, result: t.ToolResult) -> bool:
        if step.verify is not None:
            try:
                return bool(step.verify(result))
            except Exception:  # noqa: BLE001
                return False
        # Default: a tool's own ok + verification hook. Tools that cannot
        # self-verify return verified=False; we treat a successful call as
        # acceptable only when the tool explicitly reports verification.
        return result.ok and result.verified


async def run_plan(executor, steps: list[Step], task: str = "", **kwargs) -> TaskSummary:
    """Convenience wrapper: build a runner and execute one plan."""
    runner = TaskRunner(executor, **kwargs)
    return await runner.run_async(steps, task=task)
