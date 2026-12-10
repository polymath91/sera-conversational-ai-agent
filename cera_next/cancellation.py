"""Per-request cancellation tokens for Cera's computer-control workflow.

Phase 2.1 problem: the Stop button set a global "stopped" flag, but a tool
call that was already running kept going, queued tool calls in the same
batch were still dispatched, and a result that arrived after the stop could
restart work. This module gives every user request its own token so the
controller can:

- cancel the active task without touching unrelated state;
- let long-running tools (browser navigation, launcher waits) abort at the
  next safe check point;
- detect a result that completed *after* cancellation and report it honestly
  instead of treating it as fresh work.

The token is thread-safe. A thread-local "current token" lets tools check for
cancellation without threading a parameter through every signature:

    from . import cancellation
    cancellation.raise_if_cancelled()
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager
from typing import Iterator, Optional


class TaskCancelled(RuntimeError):
    """Raised inside a tool when the active task has been cancelled."""


class TaskToken:
    """Cancellation flag for one user request / computer task."""

    __slots__ = ("task_id", "created_at", "_event", "reason", "completed_steps")

    def __init__(self, task_id: str = "") -> None:
        self.task_id = task_id or uuid.uuid4().hex[:10]
        self.created_at = time.time()
        self._event = threading.Event()
        self.reason = ""
        self.completed_steps: list[str] = []

    # ------------------------------------------------------------- control
    def cancel(self, reason: str = "Cancelled by user") -> None:
        if not self._event.is_set():
            self.reason = str(reason or "Cancelled by user")
        self._event.set()

    def note_completed(self, step: str) -> None:
        text = str(step or "").strip()
        if text:
            self.completed_steps.append(text)

    # -------------------------------------------------------------- state
    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    # Alias kept because two call sites read more naturally as a predicate.
    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        """Raise :class:`TaskCancelled` when the token is cancelled."""
        if self._event.is_set():
            raise TaskCancelled(self.reason or "Cancelled")

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"TaskToken({self.task_id!r}, cancelled={self.cancelled!r})"


_STATE = threading.local()


def activate(token: Optional[TaskToken]) -> None:
    """Make ``token`` the current thread's active token (or clear it)."""
    _STATE.token = token


def deactivate() -> None:
    _STATE.token = None


def current() -> Optional[TaskToken]:
    return getattr(_STATE, "token", None)


def cancelled() -> bool:
    token = current()
    return bool(token is not None and token.cancelled)


def raise_if_cancelled() -> None:
    token = current()
    if token is not None:
        token.check()


@contextmanager
def scoped(token: Optional[TaskToken]) -> Iterator[Optional[TaskToken]]:
    """Temporarily bind a token to the current thread."""
    previous = current()
    activate(token)
    try:
        yield token
    finally:
        activate(previous)
