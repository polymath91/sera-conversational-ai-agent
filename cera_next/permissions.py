"""Persistent Full Auto permission policy for Cera Phase 2.

Phase 2 launches straight into the desktop interface — there is no startup
wizard and no input-mode selection menu. The permission model is therefore
*persistent and capability-based*, not a per-session mode toggle:

- Routine, low-risk actions are auto-allowed every time (open apps, browser
  navigation, web searches, media playback, volume, reading approved files,
  creating files in approved workspaces, running approved workflows).
- A short list of sensitive actions always require confirmation (permanent
  deletion, destructive shell commands, external messages/submissions,
  financial actions, credential access, security-sensitive configuration,
  anything outside the approved scope).
- An emergency-stop flag cancels active work and blocks any new action.

This module is UI-agnostic and thread-safe. The executor drives it, the
activity panel surfaces its decisions, and tests inject fake policies.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Optional

# Tool categories (assigned by each registered Tool).
CATEGORY_READ = "read"             # window titles, system stats, page text
CATEGORY_APP = "app"               # launch/focus/minimize/maximize/close
CATEGORY_BROWSER = "browser"       # navigate, tabs, scroll, click page elements
CATEGORY_MEDIA = "media"           # youtube search/play, pause/resume
CATEGORY_AUDIO = "audio"           # volume, mute
CATEGORY_SCREEN = "screen"         # screenshot, accessibility tree, OCR text
CATEGORY_FILE_READ = "file_read"   # read approved files, find files, list dir
CATEGORY_FILE_WRITE = "file_write" # create/edit/move files in approved workspaces
CATEGORY_FILE_DELETE = "file_delete"
CATEGORY_SHELL = "shell"           # scoped command execution (classified at runtime)
CATEGORY_SYSTEM = "system"         # brightness, system info
CATEGORY_NETWORK = "network"       # external submissions / unrestricted network
CATEGORY_SENSITIVE = "sensitive"   # credentials, security config, financial

# Categories that are always allowed without prompting.
AUTO_CATEGORIES = frozenset(
    {
        CATEGORY_READ,
        CATEGORY_APP,
        CATEGORY_BROWSER,
        CATEGORY_MEDIA,
        CATEGORY_AUDIO,
        CATEGORY_SCREEN,
        CATEGORY_FILE_READ,
        CATEGORY_FILE_WRITE,
        CATEGORY_SYSTEM,
    }
)

# Categories that always require confirmation.
CONFIRM_CATEGORIES = frozenset(
    {
        CATEGORY_FILE_DELETE,
        CATEGORY_NETWORK,
        CATEGORY_SENSITIVE,
    }
)


@dataclass(frozen=True)
class Decision:
    """Outcome of evaluating one tool invocation against the policy."""

    allowed: bool
    requires_approval: bool
    category: str
    reason: str
    detail: str = ""

    def describe(self) -> str:
        if self.requires_approval:
            return f"Needs confirmation ({self.category}): {self.reason}"
        return f"Allowed ({self.category}): {self.reason}"


class PermissionPolicy:
    """Persistent Full Auto policy plus a one-shot grant mechanism.

    One-shot grants let the user approve a specific pending action from the
    activity panel or via voice, without permanently widening the policy.
    """

    def __init__(self, *, approved_dirs: Optional[list[str]] = None) -> None:
        self._lock = threading.Lock()
        self._approved_dirs: list[str] = list(approved_dirs or [])
        self._grants: dict[str, int] = {}  # grant key -> expiry epoch seconds
        self._emergency_stop = threading.Event()
        from .autopilot import TrustedAutopilot
        self._autopilot=TrustedAutopilot()

    # ------------------------------------------------------------ emergency
    @property
    def stopped(self) -> bool:
        return self._emergency_stop.is_set()

    def emergency_stop(self) -> None:
        """Cancel active work and block all new actions until cleared."""
        self._emergency_stop.set()
        with self._lock:
            self._grants.clear()

    def clear_stop(self) -> None:
        self._emergency_stop.clear()

    # ------------------------------------------------------------ approvals
    def set_approved_dirs(self, dirs: list[str]) -> None:
        with self._lock:
            self._approved_dirs = [str(d) for d in dirs if d]

    @property
    def approved_dirs(self) -> list[str]:
        with self._lock:
            return list(self._approved_dirs)

    def configure_autopilot(self,*,enabled=False,roots=(),trusted_commands=()):
        from .autopilot import TrustedAutopilot
        profile=TrustedAutopilot(enabled=enabled,roots=roots,trusted_commands=trusted_commands)
        with self._lock: self._autopilot=profile

    def autopilot_decide(self,tool,args):
        with self._lock: profile=self._autopilot
        return profile.decide(tool,args,stopped=self.stopped)

    @property
    def autopilot_enabled(self):
        with self._lock: return self._autopilot.enabled

    def grant_once(self, key: str, ttl_seconds: float = 120.0) -> None:
        """Authorise one upcoming matching action (best-effort, never raises)."""
        import time

        with self._lock:
            if self._emergency_stop.is_set(): return
            self._grants[key] = time.time() + max(1.0, float(ttl_seconds))

    def _consume_grant(self, key: str) -> bool:
        import time

        with self._lock:
            expiry = self._grants.pop(key, None)
            return bool(expiry and time.time() <= expiry)

    # ------------------------------------------------------------- decide
    def decide(self, category: str, detail: str = "", key: str = "") -> Decision:
        """Return the Decision for a tool invocation.

        ``category`` is the tool's declared category; ``detail`` is a short
        human description; ``key`` is an optional one-shot grant key (e.g. a
        stable fingerprint of the action) already approved by the user.
        """
        category = (category or CATEGORY_READ).strip()
        if self.stopped:
            return Decision(False, False, category, "Emergency stop is active", detail)
        if key and self._consume_grant(key):
            return Decision(True, False, category, "User-approved one-shot action", detail)
        if category in AUTO_CATEGORIES:
            return Decision(True, False, category, "Routine action, auto-allowed", detail)
        if category in CONFIRM_CATEGORIES:
            return Decision(False, True, category, self._confirm_reason(category), detail)
        # Unknown category: conservative — require confirmation.
        return Decision(False, True, category, "Unclassified action requires confirmation", detail)

    @staticmethod
    def _confirm_reason(category: str) -> str:
        reasons = {
            CATEGORY_FILE_DELETE: "permanently deletes a file",
            CATEGORY_NETWORK: "makes an external network call or submission",
            CATEGORY_SENSITIVE: "touches credentials or security-sensitive settings",
        }
        return reasons.get(category, "is outside the approved scope")
