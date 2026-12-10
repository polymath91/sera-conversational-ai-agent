"""Turn-aware transcript assembly (Phase 2.1).

The Live API streams transcription as many small events. Depending on the
server path an event can be:

- a *delta* (only the new words),
- a *cumulative* update (everything said so far),
- a duplicate replay of the previous chunk,
- an out-of-order stale fragment.

Phase 1 rendered every event with ``finished=True`` as its own chat bubble,
so a single answer looked like a dozen fragments. This module merges all
events of one speaker turn into exactly one message with a stable id, and
only finalizes it at a real turn boundary.

Rules implemented here (all covered by tests):

1. One user turn -> one user message; one assistant turn -> one message.
2. Deltas, cumulative updates and duplicates all resolve to the same text.
3. Whitespace and punctuation from the source are preserved; a separating
   space is inserted only when two alphanumeric fragments would otherwise
   collide.
4. A finalized turn never absorbs text from a later turn; after an
   interruption the next assistant chunk starts a new message.
5. A late cumulative correction that continues the last finalized text
   within a short transport window re-opens that same message instead of
   creating a duplicate bubble; an exact duplicate is swallowed.
"""

from __future__ import annotations

import threading
import unicodedata
import time
from dataclasses import dataclass
from typing import Optional

USER = "user"
CERA = "cera"

# A late cumulative correction is only merged into the just-finalized turn
# while it is still plausible to be the same utterance (transport latency,
# not a new user request).
_REOPEN_WINDOW_S = 2.0

# Punctuation that ends a sentence: a chunk that starts with it never gets a
# separating space ("Done" + "." -> "Done.").


@dataclass(frozen=True)
class TranscriptUpdate:
    """One rendering instruction for the UI (and tests)."""

    role: str
    text: str
    turn_id: str
    final: bool
    revision: int
    interrupted: bool = False


@dataclass
class _Turn:
    turn_id: str
    role: str
    text: str = ""
    revision: int = 0
    final: bool = False
    interrupted: bool = False


def _clean(chunk: str) -> str:
    """Trim transport padding but keep the words, punctuation and inner spaces."""
    return str(chunk or "").strip()


def _words(text: str) -> list[str]:
    return [w for w in str(text or "").split() if any(ch.isalnum() for ch in w)]


def _word_key(text: str) -> list[str]:
    return ["".join(ch for ch in word.lower() if ch.isalnum() or unicodedata.category(ch).startswith('M')) for word in _words(text)]


def _same_utterance(a: str, b: str) -> bool:
    """True when two strings share the same leading words (ignoring case/punctuation)."""
    left, right = _word_key(a), _word_key(b)
    if not left or not right:
        return False
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    return longer[: len(shorter)] == shorter


def merge_text(current: str, chunk: str) -> str:
    """Merge one streaming chunk into the text accumulated so far.

    Handles delta, cumulative and duplicate forms without losing punctuation
    or duplicating words.
    """
    current = current or ""
    chunk = _clean(chunk)
    if not chunk:
        return current
    if not current:
        return chunk
    if chunk == current:
        return current
    if current.endswith(chunk):
        return current
    if chunk.startswith(current):
        return chunk
    if current.startswith(chunk):
        return current
    current_words, chunk_words = current.split(), chunk.split()
    if current_words and chunk_words:
        # A cumulative update whose punctuation was cleaned still counts as the
        # same text once the words match.
        if _word_key(current) == _word_key(chunk):
            return chunk
        # Replayed prefix with extra words: keep the longer, better-formed one.
        if chunk_words[: len(current_words)] == current_words:
            return chunk
    joiner = ""
    if unicodedata.category(chunk[0]).startswith('M') or chunk[0] in ",.!?;:…)]}":
        joiner = ""
    elif current[-1] in (" ", "\n", "\t", "(", "[", "{", "/", "-", "—"):
        joiner = ""
    else:
        joiner = " "
    return current + joiner + chunk


class TurnAssembler:
    """Builds stable, one-per-turn messages from streaming transcription."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._turns: dict[str, Optional[_Turn]] = {USER: None, CERA: None}
        self._last_final: dict[str, tuple[_Turn, float]] = {}
        self._counter = {USER: 0, CERA: 0}

    # ------------------------------------------------------------------ API
    def update(self, role: str, chunk: str, *, final: bool = False) -> Optional[TranscriptUpdate]:
        """Apply one streaming chunk. Returns the update to render, if any."""
        role = CERA if role == CERA else USER
        text = _clean(chunk)
        if not text:
            return None
        with self._lock:
            turn = self._turns[role]
            if turn is None or turn.final:
                reopened = self._try_reopen(role, text)
                if reopened is _DUPLICATE:
                    return None
                turn = reopened or self._open_turn(role)
            merged = merge_text(turn.text, text)
            changed = merged != turn.text
            turn.text = merged
            if changed:
                turn.revision += 1
            if final:
                turn.final = True
                self._remember_final(turn)
            self._turns[role] = turn
            if not changed and not final:
                return None
            return self._update(turn)

    def finish(self, role: str, *, interrupted: bool = False) -> Optional[TranscriptUpdate]:
        """Finalize the open turn (idempotent)."""
        role = CERA if role == CERA else USER
        with self._lock:
            turn = self._turns.get(role)
            if turn is None:
                return None
            newly_final = not turn.final
            newly_interrupted = interrupted and not turn.interrupted
            turn.final = True
            if interrupted:
                turn.interrupted = True
            self._remember_final(turn)
            self._turns[role] = None
            if not newly_final and not newly_interrupted:
                return None
            return self._update(turn)

    def interrupt(self, role: str = CERA) -> Optional[TranscriptUpdate]:
        """Close a half-spoken turn; the next chunk starts a new message."""
        return self.finish(role, interrupted=True)

    def reset(self, role: Optional[str] = None) -> None:
        with self._lock:
            roles = (USER, CERA) if role is None else (role,)
            for name in roles:
                self._turns[name] = None
                self._last_final.pop(name, None)

    def open_turn_text(self, role: str) -> str:
        with self._lock:
            turn = self._turns.get(role)
            return turn.text if turn else ""

    # -------------------------------------------------------------- internal
    def _try_reopen(self, role: str, text: str) -> object:
        """Merge a late continuation into the just-finalized turn.

        Returns the reopened turn, ``_DUPLICATE`` for an exact replay, or
        ``None`` when this really is a new turn.
        """
        previous = self._last_final.get(role)
        if previous is None:
            return None
        turn, closed_at = previous
        if turn.interrupted or time.monotonic() - closed_at > _REOPEN_WINDOW_S:
            return None
        if not _same_utterance(turn.text, text):
            return None
        if len(_word_key(text)) <= len(_word_key(turn.text)):
            # Same words or a shorter stale prefix: an already-rendered replay.
            return _DUPLICATE
        if not text.startswith(turn.text):
            return None
        turn.final = False
        return turn

    def _open_turn(self, role: str) -> _Turn:
        self._counter[role] += 1
        turn = _Turn(
            turn_id=f"{'u' if role == USER else 'c'}{self._counter[role]}",
            role=role,
        )
        self._turns[role] = turn
        return turn

    def _remember_final(self, turn: _Turn) -> None:
        if turn.text:
            self._last_final[turn.role] = (turn, time.monotonic())

    @staticmethod
    def _update(turn: _Turn) -> TranscriptUpdate:
        return TranscriptUpdate(
            role=turn.role,
            text=turn.text,
            turn_id=turn.turn_id,
            final=turn.final,
            revision=turn.revision,
            interrupted=turn.interrupted,
        )


_DUPLICATE = object()
