"""Conversation state machine for Cera Next.

Pure Python, thread-safe, no Qt/audio/network imports — usable from the
asyncio loop thread, the GUI thread and unit tests alike.
"""

from __future__ import annotations

import threading
from enum import Enum


class CeraState(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    ERROR = "error"


_TRANSITIONS: dict[CeraState, frozenset[CeraState]] = {
    CeraState.DISCONNECTED: frozenset({CeraState.CONNECTING, CeraState.ERROR}),
    CeraState.CONNECTING: frozenset(
        {CeraState.LISTENING, CeraState.ERROR, CeraState.DISCONNECTED}
    ),
    CeraState.LISTENING: frozenset(
        {
            CeraState.THINKING,
            CeraState.SPEAKING,
            CeraState.CONNECTING,
            CeraState.ERROR,
            CeraState.DISCONNECTED,
        }
    ),
    CeraState.THINKING: frozenset(
        {
            CeraState.SPEAKING,
            CeraState.LISTENING,
            CeraState.CONNECTING,
            CeraState.ERROR,
            CeraState.DISCONNECTED,
        }
    ),
    CeraState.SPEAKING: frozenset(
        {
            CeraState.LISTENING,
            CeraState.THINKING,
            CeraState.CONNECTING,
            CeraState.ERROR,
            CeraState.DISCONNECTED,
        }
    ),
    CeraState.ERROR: frozenset({CeraState.CONNECTING, CeraState.DISCONNECTED}),
}


class StateMachine:
    """Guarded state holder. Invalid transitions are rejected (return False)."""

    def __init__(self, initial: CeraState = CeraState.DISCONNECTED) -> None:
        self._state = initial
        self._previous = initial
        self._history: list[CeraState] = [initial]
        self._lock = threading.Lock()

    @property
    def state(self) -> CeraState:
        with self._lock:
            return self._state

    @property
    def previous(self) -> CeraState:
        with self._lock:
            return self._previous

    @property
    def history(self) -> list[CeraState]:
        with self._lock:
            return list(self._history)

    def can_transition(self, new: CeraState) -> bool:
        with self._lock:
            return new in _TRANSITIONS[self._state]

    def transition(self, new: CeraState) -> bool:
        """Move to ``new`` if allowed. Returns True on success, False if rejected."""
        with self._lock:
            if new not in _TRANSITIONS[self._state]:
                return False
            self._previous = self._state
            self._state = new
            self._history.append(new)
            if len(self._history)>512:
                del self._history[:-512]
            return True

    def force(self, new: CeraState) -> None:
        """Set the state unconditionally (shutdown paths only)."""
        with self._lock:
            self._previous = self._state
            self._state = new
            self._history.append(new)
            if len(self._history)>512:
                del self._history[:-512]
