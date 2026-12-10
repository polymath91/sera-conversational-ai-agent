"""Bounded, verified tool executor for Cera Phase 2.

Runs registered tools on worker threads so neither the audio loop nor the
GUI thread ever blocks on a tool call. Adds:

- permission gating (auto-allow / confirmation) via ``PermissionPolicy``
- per-tool and global timeouts
- emergency-stop cancellation
- idempotency: a model function-call id is executed at most once, so a
  replayed call after a reconnect/provider fallback cannot repeat a
  side effect
- real verification: a tool's own ``ok`` plus an optional ``verify`` hook;
  a result is never marked successful merely because it was invoked
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from . import cancellation
from . import permissions as perms
from . import tools as t
from .security import approval_fingerprint, canonical_path
from .execution_guard import ExecutionGuard

log = logging.getLogger("cera_next.executor")

DEFAULT_TIMEOUT = 30.0

# Tools whose arguments name filesystem locations that must stay inside the
# approved scope. Values map to the arg that carries the path.
_SCOPE_ARGS = {
    "desktop_create_folder": ("path",),
    "desktop_create_text_file": ("path",),
    "desktop_copy_file": ("source", "destination"),
    "desktop_move_path": ("source", "destination"),
    "desktop_rename_path": ("source", "destination"),
    "developer_git_status": ("directory",),
    "read_file": ("path",),
    "write_file": ("path",),
    "delete_file": ("path",),
    "move_file": ("src", "dst"),
    "find_files": ("directory",),
    "list_directory": ("path",),
    "open_file_or_folder": ("path",),
}


class ToolExecutor:
    """Thread-safe tool execution engine used by the Live tool handler."""

    def __init__(
        self,
        registry: t.ToolRegistry,
        policy: Optional[perms.PermissionPolicy] = None,
        *,
        max_workers: int = 2,
    ) -> None:
        self.registry = registry
        self.policy = policy or perms.PermissionPolicy()
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="cera-tool")
        self._lock = threading.Lock()
        self._executed_ids: dict[str, t.ToolResult] = {}  # call_id -> result (idempotency)
        self._pending: dict[str, dict] = {}  # exec_id -> pending approval entry
        self._guard = ExecutionGuard(capacity=8)
        from .faults import ExecutionWatchdog
        self._watchdog = ExecutionWatchdog(self._guard)
        self._worker_tokens = {}
        self._transition_lock = threading.RLock()

    # ------------------------------------------------------------ lifecycle
    def shutdown(self) -> None:
        self.emergency_stop()
        self._watchdog.close()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def emergency_stop(self) -> None:
        with self._transition_lock:
            self._guard.stop()
            self.policy.emergency_stop()
            with self._lock:
                tokens=list(self._worker_tokens.values())
                self._pending.clear()
            for token in tokens:
                token.cancel('Emergency stop')

    def clear_stop(self) -> None:
        with self._transition_lock:
            self.policy.clear_stop()
            self._guard.resume()

    @property
    def stopped(self) -> bool:
        return self.policy.stopped

    # ------------------------------------------------------------ approval
    def approve_pending(self, exec_id: str, granted: bool) -> Optional[dict]:
        """Resolve a pending approval. Returns the entry (name/args/key) so the
        caller can re-dispatch the now-granted action, or None if unknown."""
        with self._transition_lock:
            with self._lock:
                entry = self._pending.pop(exec_id, None)
            if entry is None:
                return None
            if granted:
                self.policy.grant_once(str(entry.get("key") or entry.get("name") or ""))
            return entry

    # ------------------------------------------------------------ execution
    async def execute_async(
        self,
        name: str,
        args: dict,
        exec_id: Optional[str] = None,
        *,
        call_id: Optional[str] = None,
        timeout: Optional[float] = None,
        token: Optional[cancellation.TaskToken] = None,
        autopilot: bool = False,
    ) -> t.ToolResult:
        """Execute one tool. Never raises; always returns a ToolResult."""
        exec_id = exec_id or uuid.uuid4().hex[:12]
        tool = self.registry.get(name)
        if tool is None:
            return t.ToolResult.unknown(name, exec_id)

        # Cancelled before we started: no side effect at all.
        if token is not None and token.cancelled:
            return t.ToolResult.cancelled(name, exec_id, token.reason)

        # Idempotency: a replayed function-call id returns the stored result
        # without touching the side effect again.
        if call_id:
            with self._lock:
                cached = self._executed_ids.get(call_id)
            if cached is not None:
                return cached

        if autopilot:
            decision=self.policy.autopilot_decide(tool,args)
            if not decision.allowed:
                if self.policy.stopped: return t.ToolResult.cancelled(name,exec_id,decision.reason)
                return t.ToolResult.failure(name,exec_id,decision.reason,data=dict(autopilot_blocked=True,requires_direct_review=decision.protected,attempted=False))
        scope_error = _scope_error(tool.name, args, self.policy)
        if scope_error:
            return t.ToolResult.failure(name, exec_id, scope_error)

        with self._transition_lock:
            # Permission gate. The grant key lets a user-approved one-shot action
            # through exactly once; routine categories are still auto-allowed.
            grant_key = _grant_key(name, args)
            if autopilot and name=='run_command':
                # The exact trusted command must already have passed the separate Autopilot gate.
                decision=perms.Decision(not self.policy.stopped,False,tool.category,'Trusted fixed-argv development command')
            else:
                decision = self.policy.decide(tool.category, f"{name} {_brief(args)}", key=grant_key)
            if decision.requires_approval:
                with self._lock:
                    self._pending[exec_id] = {
                        "name": name,
                        "args": args,
                        "key": grant_key,
                        "reason": decision.reason,
                    }
                return t.ToolResult.approval_required(name, exec_id, decision.reason)
            if not decision.allowed:
                return t.ToolResult.cancelled(name, exec_id, decision.reason or "Blocked by policy")

            timeout = timeout or tool.timeout
            cleaned, err = t.validate_args(tool.parameters, args)
            if err:
                return t.ToolResult.failure(name, exec_id, err)

            identity=call_id or None
            fingerprint=_grant_key(name,cleaned)
            media_key='media' if tool.category==perms.CATEGORY_MEDIA else None
            ticket,reason=self._guard.admit(identity,fingerprint,media_key)
            if ticket is None:
                with self._lock: cached=self._executed_ids.get(call_id) if call_id else None
                if cached is not None: return cached
                if reason=='stopped': return t.ToolResult.cancelled(name,exec_id,'Computer actions stopped')
                return t.ToolResult.failure(name,exec_id,'Execution not started: '+str(reason))
            self._watchdog.start()
            started=time.monotonic()
            worker_token=token or cancellation.TaskToken()
            def guarded_invoke():
                if not self._guard.valid(ticket) or self.policy.stopped or worker_token.cancelled:
                    return dict(ok=False,cancelled=True,reason='Computer action cancelled before execution')
                if autopilot:
                    # Re-check current user settings immediately before worker execution.
                    current=self.policy.autopilot_decide(tool,cleaned)
                    if not current.allowed:
                        return dict(ok=False,verified=False,autopilot_blocked=True,requires_direct_review=current.protected,attempted=False,error=current.reason)
                    if name=='run_command':
                        from dataclasses import replace
                        from .autopilot import run_trusted_command
                        safe_tool=replace(tool,fn=run_trusted_command,verify=lambda data:bool(data.get('verified')))
                        return self._invoke(safe_tool,cleaned,worker_token)
                return self._invoke(tool,cleaned,worker_token)
            def worker_finished(future):
                with self._lock: self._worker_tokens.pop(ticket,None)
                self._guard.finish(ticket)
            try:
                with self._lock:
                    self._worker_tokens[ticket]=worker_token
                    future=self._pool.submit(guarded_invoke)
                future.add_done_callback(worker_finished)
            except Exception as exc:
                with self._lock: self._worker_tokens.pop(ticket,None)
                self._guard.finish(ticket,remember=False)
                return t.ToolResult.failure(name,exec_id,'Worker unavailable: '+type(exc).__name__)
        try:
            data=await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)),timeout=timeout)
        except asyncio.TimeoutError:
            worker_token.cancel('Tool deadline exceeded')
            future.cancel()
            return t.ToolResult.failure(name,exec_id,'Timed out: tool deadline exceeded; completion may be uncertain. Do not replay automatically.',duration=timeout)
        except asyncio.CancelledError:
            worker_token.cancel('Execution cancelled')
            future.cancel()
            return t.ToolResult.cancelled(name,exec_id)
        except Exception as exc:
            return t.ToolResult.failure(name,exec_id,'Worker failed: '+type(exc).__name__)
        duration = time.monotonic() - started

        if isinstance(data, dict) and data.get("cancelled"):
            return t.ToolResult.cancelled(
                name, exec_id, str(data.get("reason") or data.get("error") or "Cancelled")
            )

        result = self._build_result(name, exec_id, tool, data, duration=duration)
        # The action finished after the user pressed Stop: report what really
        # happened, but never present it as a fresh successful step.
        if worker_token.cancelled:
            payload = dict(result.data or {})
            payload["cancelled_after_completion"] = True
            return t.ToolResult(
                name,
                exec_id,
                "cancelled",
                data=payload,
                error=(
                    "Stop was pressed while this action was running. It had already "
                    "completed when cancellation arrived — nothing further will run."
                ),
                verified=result.verified,
                duration=duration,
            )
        if call_id:
            with self._lock:
                self._executed_ids[call_id] = result
                # Keep the idempotency memory bounded (this process is long-lived).
                while len(self._executed_ids) > 512:
                    self._executed_ids.pop(next(iter(self._executed_ids)))
        return result

    @staticmethod
    def _invoke(
        tool: t.Tool, cleaned: dict, token: Optional[cancellation.TaskToken] = None
    ) -> dict:
        try:
            with cancellation.scoped(token):
                return tool.fn(**cleaned)
        except cancellation.TaskCancelled as exc:
            return {"ok": False, "cancelled": True, "reason": str(exc) or "Cancelled"}
        except Exception as exc:  # noqa: BLE001 - a tool must never crash the loop
            log.warning("tool %s raised: %s", tool.name, exc)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    @staticmethod
    def _build_result(
        name: str, exec_id: str, tool: t.Tool, data: dict, *, duration: float = 0.0
    ) -> t.ToolResult:
        if not isinstance(data, dict):
            return t.ToolResult.failure(name, exec_id, "Tool returned a non-dict result")
        ok = bool(data.get("ok"))
        if not ok:
            message = str(data.get("error") or "Tool reported failure")
            return t.ToolResult.failure(name, exec_id, message, data=data)
        verified = bool(data.get("verified", False))
        try:
            if tool.verify is not None:
                verified = bool(tool.verify(data))
        except Exception:  # noqa: BLE001 - verification is best-effort
            verified = False
        return t.ToolResult.success(name, exec_id, data, verified=verified, duration=duration)


def _brief(args: dict) -> str:
    if not args:
        return ""
    items = list(args.items())[:2]
    return " ".join(f"{k}={str(v)[:40]}" for k, v in items)


def _grant_key(name: str, args: dict) -> str:
    return approval_fingerprint(name,args)


def _resolve(path_text: str) -> Optional[Path]:
    return canonical_path(path_text)


def _scope_error(name: str, args: dict, policy: perms.PermissionPolicy) -> Optional[str]:
    """Reject file operations outside the approved roots before they run."""
    keys = _SCOPE_ARGS.get(name)
    if not keys:
        return None
    approved = policy.approved_dirs
    for key in keys:
        if args.get(key) and canonical_path(args[key]) is None:
            return 'Refusing unsafe, invalid or redirected file path.'
    if not approved:
        if name.startswith("desktop_") or name == "developer_git_status":
            return "Add an approved workspace folder in Settings before using this operation."
        return None
    roots: list[Path] = []
    for root in approved:
        resolved = _resolve(root)
        if resolved is not None:
            roots.append(resolved)
    for key in keys:
        raw = args.get(key)
        if not raw:
            continue
        target = _resolve(raw)
        if target is None:
            return f"Refusing to use an invalid path: {raw}"
        if not any(target == root or root in target.parents for root in roots):
            return (
                f"Path is outside the approved folders: {target}. "
                "Add it to Settings > Approved folders or use the workspace."
            )
    return None
