"""Structured tool registry for Cera Phase 2.

Every tool has a unique name, a clear description, a JSON-schema input spec,
a required permission category, a timeout, optional cancellation awareness,
and a callable that returns a plain dict (never raises). The registry turns
the registered tools into Gemini Live ``FunctionDeclaration`` objects and maps
incoming function calls back to their implementations.

``ToolResult`` is the single structured execution result returned to the AI
session: it is always JSON-serialisable and never claims success unless the
underlying tool actually reported it (``verified`` is only set when the tool
performed real verification on disk / in the OS).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from google.genai import types as gt

from . import permissions as perms

# Tool-call payloads can carry executable instructions from the model; we
# never treat them as code, only as argument dictionaries. This helper keeps
# that boundary explicit and rejects non-JSON values.
_JSON_SCALARS = (str, int, float, bool, type(None))


def _jsonable(value: Any) -> Any:
    """Recursively coerce a value to JSON-safe primitives."""
    if isinstance(value, _JSON_SCALARS):
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return str(value)


@dataclass
class ToolResult:
    """Structured result of one tool execution.

    ``status`` is one of: ok, error, approval_required, cancelled,
    unknown_tool. ``data`` carries the tool's own dict (already ``ok``-flagged
    by the underlying implementation) plus any verification detail.
    """

    name: str
    exec_id: str
    status: str
    data: dict = field(default_factory=dict)
    error: str = ""
    verified: bool = False
    duration: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict:
        payload: dict[str, Any] = {
            "status": self.status,
            "tool": self.name,
            "verified": bool(self.verified),
        }
        if self.data:
            payload["result"] = _jsonable(self.data)
        if self.error:
            payload["error"] = self.error
        if self.duration:
            payload["duration_s"] = round(self.duration, 3)
        return payload

    @classmethod
    def success(cls, name: str, exec_id: str, data: dict, *, verified: bool = False,
                duration: float = 0.0) -> "ToolResult":
        return cls(name, exec_id, "ok", data=_jsonable(data), verified=verified, duration=duration)

    @classmethod
    def failure(cls, name: str, exec_id: str, message: str, *, data: dict | None = None,
                duration: float = 0.0) -> "ToolResult":
        return cls(name, exec_id, "error", data=_jsonable(data or {}), error=message, duration=duration)

    @classmethod
    def unknown(cls, name: str, exec_id: str) -> "ToolResult":
        return cls(name, exec_id, "unknown_tool", error=f"Unknown tool '{name}'")

    @classmethod
    def cancelled(cls, name: str, exec_id: str, reason: str = "Cancelled by emergency stop") -> "ToolResult":
        return cls(name, exec_id, "cancelled", error=str(reason or "Cancelled"))

    @classmethod
    def approval_required(cls, name: str, exec_id: str, reason: str) -> "ToolResult":
        return cls(name, exec_id, "approval_required", error=reason)


@dataclass
class Tool:
    """A single registered capability.

    ``fn`` maps validated keyword arguments to a dict result. It must be
    defensive: return ``{"ok": False, "error": ...}`` rather than raise.
    ``verify`` (optional) takes that dict and returns a bool indicating the
    tool actually confirmed its effect (e.g. re-read the file, re-query the
    volume). ``side_effect`` marks mutating tools for idempotency tracking.
    """

    name: str
    description: str
    category: str
    parameters: dict  # JSON Schema object
    fn: Callable[..., dict]
    timeout: float = 30.0
    verify: Optional[Callable[[dict], bool]] = None
    side_effect: bool = False

    def to_declaration(self) -> gt.FunctionDeclaration:
        return gt.FunctionDeclaration(
            name=self.name,
            description=self.description,
            parameters_json_schema=self.parameters,
        )


class ToolRegistry:
    """Ordered, de-duplicated registry of tools."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._order: list[str] = []

    def register(self, tool: Tool) -> None:
        if not tool.name:
            raise ValueError("Tool must have a name")
        if tool.name in self._tools:
            raise ValueError(f"Duplicate tool name: {tool.name}")
        self._tools[tool.name] = tool
        self._order.append(tool.name)

    def register_many(self, tools: list[Tool]) -> None:
        for tool in tools:
            self.register(tool)

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._order)

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def declarations(self) -> list[gt.FunctionDeclaration]:
        return [self._tools[name].to_declaration() for name in self._order]

    def live_tools(self) -> list[gt.Tool]:
        """The ``tools=`` list for ``LiveConnectConfig``."""
        return [gt.Tool(function_declarations=self.declarations())]


# ---------------------------------------------------------------------------
# JSON Schema helpers (OpenAPI-flavoured object specs for the Live API)
# ---------------------------------------------------------------------------

def str_schema(description: str = "") -> dict:
    return {"type": "STRING", "description": description}


def int_schema(description: str = "") -> dict:
    return {"type": "INTEGER", "description": description}


def number_schema(description: str = "") -> dict:
    return {"type": "NUMBER", "description": description}


def bool_schema(description: str = "") -> dict:
    return {"type": "BOOLEAN", "description": description}


def object_schema(properties: dict, required: Optional[list[str]] = None,
                  description: str = "") -> dict:
    schema: dict[str, Any] = {"type": "OBJECT", "properties": properties}
    if required:
        schema["required"] = list(required)
    if description:
        schema["description"] = description
    return schema


def validate_args(schema: dict, args: dict) -> tuple[dict, Optional[str]]:
    """Best-effort validation of incoming args against the declared schema.

    Returns ``(cleaned_args, error)``. Missing required keys and wrong scalar
    types are reported; unknown keys are dropped so a malformed model call
    cannot smuggle extra parameters into a tool.
    """
    if not isinstance(args, dict):
        return {}, "Arguments must be a JSON object"
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    cleaned: dict[str, Any] = {}
    for key in required:
        if key not in args:
            return {}, f"Missing required argument '{key}'"
    for key, value in args.items():
        if key not in properties:
            continue  # drop unknown keys
        prop = properties[key]
        ptype = str(prop.get("type", "")).upper()
        coerced, err = _coerce(value, ptype)
        if err:
            return {}, f"Argument '{key}': {err}"
        cleaned[key] = coerced
    return cleaned, None


def _coerce(value: Any, ptype: str) -> tuple[Any, Optional[str]]:
    if ptype == "STRING":
        if value is None:
            return "", None
        return (value if isinstance(value, str) else str(value)), None
    if ptype == "INTEGER":
        try:
            return int(value), None
        except (TypeError, ValueError):
            return None, "must be an integer"
    if ptype == "NUMBER":
        try:
            return float(value), None
        except (TypeError, ValueError):
            return None, "must be a number"
    if ptype == "BOOLEAN":
        if isinstance(value, bool):
            return value, None
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes"), None
        return bool(value), None
    return value, None


def now_epoch() -> float:
    return time.time()
