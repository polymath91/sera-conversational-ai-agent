"""Provider-independent secondary reasoning for Cera Phase 2.

Gemini Live remains the primary voice/conversational brain. This module adds a
replaceable secondary *text* reasoning path used for complex reasoning, coding
assistance, task planning, structured extraction and text-only fallback.

Design goals (Part G):

- provider health tracking with temporary cooldowns
- capability-aware routing (text vs. vision)
- configurable model priorities
- timeouts and rate-limit handling
- exponential backoff with jitter
- compatible-model fallback
- sanitized logging (no keys)
- NO credential rotation, NO paid models, NO billing

Providers:

- ``GeminiTextProvider`` — direct Gemini free-tier text model (always available).
- ``OpenAICompatProvider`` — optional, disabled until a gateway endpoint is
  configured (e.g. a localhost OpenAI-compatible gateway). Uses ``requests``.
- ``GroqProvider`` — permanently disabled until the HTTP 403 problem is fixed.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from . import config as cfg
from .security import redact

log = logging.getLogger("cera_next.providers")

# Capabilities a provider may offer.
CAP_TEXT = "text"
CAP_VISION = "vision"


class ProviderUnavailable(RuntimeError):
    """Raised when a provider cannot serve a request right now."""


class _HealthTracking:
    """Shared health/cooldown bookkeeping used by every concrete provider.

    The routing layer (``ReasoningRouter``) only needs this small interface,
    so concrete adapters do not have to inherit the ``Provider`` dataclass.
    """

    name: str = ""
    capabilities: set[str] = frozenset({CAP_TEXT})  # type: ignore[assignment]
    enabled: bool = True
    disabled_reason: str = ""

    def _init_health(self, name: str, capabilities: Optional[set[str]] = None) -> None:
        self.name = name
        self.capabilities = set(capabilities or {CAP_TEXT})
        self.enabled = True
        self.disabled_reason = ""
        self._cooldown_until = 0.0
        self._failures = 0
        self._lock = threading.Lock()

    @property
    def healthy(self) -> bool:
        return bool(self.enabled) and time.time() >= self._cooldown_until

    @property
    def in_cooldown(self) -> bool:
        return time.time() < self._cooldown_until

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._cooldown_until = 0.0

    def record_failure(self, *, rate_limited: bool = False) -> None:
        with self._lock:
            self._failures += 1
            backoff = min(120.0, 2.0 * (2 ** self._failures))
            if rate_limited:
                backoff = max(backoff, 60.0)
            jitter = random.uniform(0.5, 1.0)
            self._cooldown_until = time.time() + backoff * jitter

    def cooldown_seconds_left(self) -> float:
        return max(0.0, self._cooldown_until - time.time())

    def health_dict(self) -> dict:
        return {
            "name": self.name,
            "enabled": bool(self.enabled),
            "healthy": self.healthy,
            "cooldown_s": round(self.cooldown_seconds_left(), 1),
            "models": list(getattr(self, "models", []) or []),
            "capabilities": sorted(self.capabilities),
            "disabled_reason": self.disabled_reason if not self.enabled else "",
        }


@dataclass
class ProviderResult:
    ok: bool
    text: str = ""
    provider: str = ""
    model: str = ""
    error: str = ""
    fallback_used: bool = False
    latency: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    usage_estimated: bool = True


@dataclass
class Provider:
    name: str
    kind: str  # "gemini" | "openai_compat" | "groq"
    models: list[str] = field(default_factory=list)
    capabilities: set[str] = field(default_factory=lambda: {CAP_TEXT})
    base_url: str = ""
    api_key: Optional[str] = None
    enabled: bool = True
    disabled_reason: str = ""
    timeout: float = 60.0
    _cooldown_until: float = field(default=0.0, repr=False)
    _failures: int = field(default=0, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def healthy(self) -> bool:
        return self.enabled and time.time() >= self._cooldown_until

    @property
    def in_cooldown(self) -> bool:
        return time.time() < self._cooldown_until

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._cooldown_until = 0.0

    def record_failure(self, *, rate_limited: bool = False) -> None:
        with self._lock:
            self._failures += 1
            backoff = min(120.0, 2.0 * (2 ** self._failures))
            if rate_limited:
                backoff = max(backoff, 60.0)
            jitter = random.uniform(0.5, 1.0)
            self._cooldown_until = time.time() + backoff * jitter

    def cooldown_seconds_left(self) -> float:
        return max(0.0, self._cooldown_until - time.time())


class GeminiTextProvider(_HealthTracking):
    """Direct Gemini free-tier text/vision provider (google-genai)."""

    def __init__(self, api_key: Optional[str] = None, models: Optional[list[str]] = None) -> None:
        self.api_key = api_key
        self.models = models or [cfg.TEXT_MODEL_DEFAULT]
        self._init_health("gemini", {CAP_TEXT, CAP_VISION})

    def complete(
        self,
        messages: list[dict],
        *,
        system: str = "",
        temperature: float = 0.3,
        max_tokens: int = 1024,
        images: Optional[list[bytes]] = None,
    ) -> ProviderResult:
        from google import genai
        from google.genai import types as gt

        key = self.api_key or cfg.load_api_key()
        client = genai.Client(api_key=key, http_options=gt.HttpOptions(api_version=cfg.API_VERSION))
        contents: list[Any] = []
        if system:
            contents.append(gt.Part(text=f"[System]\n{system}"))
        for msg in messages:
            role = msg.get("role", "user")
            text = str(msg.get("content", ""))
            contents.append(gt.Part(text=f"[{role}]\n{text}"))
        if images:
            contents.extend(
                gt.Part(inline_data=gt.Blob(data=img, mime_type="image/png")) for img in images
            )
        # Compatible-model fallback: try each configured model until one works.
        last_error = ""
        for model in self.models:
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=gt.GenerateContentConfig(
                        temperature=temperature, max_output_tokens=max_tokens
                    ),
                )
                usage = getattr(response,'usage_metadata',None)
                return ProviderResult(ok=True,text=(response.text or str()).strip(),provider='gemini',model=model,input_tokens=int(getattr(usage,'prompt_token_count',0) or 0),output_tokens=int(getattr(usage,'candidates_token_count',0) or 0),usage_estimated=usage is None)
            except Exception as exc:  # noqa: BLE001 - fall back to the next model
                last_error = _safe(str(exc))
                log.warning("gemini text model %s failed: %s", model, last_error)
        return ProviderResult(ok=False, provider="gemini", error=last_error or "Gemini text call failed")


class OpenAICompatProvider(_HealthTracking):
    """Optional OpenAI-compatible gateway adapter (disabled until configured)."""

    def __init__(
        self,
        base_url: str = "",
        api_key: Optional[str] = None,
        models: Optional[list[str]] = None,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key
        self.models = models or []
        self._init_health("gateway")
        self.enabled = bool(self.base_url)
        if not self.enabled:
            self.disabled_reason = "No gateway URL configured"

    def complete(
        self,
        messages: list[dict],
        *,
        system: str = "",
        temperature: float = 0.3,
        max_tokens: int = 1024,
        images: Optional[list[bytes]] = None,
    ) -> ProviderResult:
        if not self.enabled:
            return ProviderResult(ok=False, provider="gateway", error="Gateway is not configured")
        import requests

        payload_messages: list[dict] = []
        if system:
            payload_messages.append({"role": "system", "content": system})
        payload_messages.extend(messages)
        last_error = ""
        for model in self.models:
            body = {
                "model": model,
                "messages": payload_messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            try:
                resp = requests.post(
                    f"{self.base_url}/chat/completions",
                    json=body,
                    headers=headers,
                    timeout=30.0,
                )
                if resp.status_code == 429:
                    last_error = "gateway rate limited (429)"
                    continue
                if resp.status_code >= 400:
                    last_error = f"gateway HTTP {resp.status_code}"
                    continue
                data = resp.json()
                text = _extract_openai_text(data)
                usage = data.get('usage') or dict()
                return ProviderResult(ok=True,text=text,provider='gateway',model=model,input_tokens=int(usage.get('prompt_tokens',0) or 0),output_tokens=int(usage.get('completion_tokens',0) or 0),usage_estimated=not bool(usage))
            except Exception as exc:  # noqa: BLE001
                last_error = _safe(str(exc))
        return ProviderResult(ok=False, provider="gateway", error=last_error or "Gateway call failed")


class GroqProvider(_HealthTracking):
    """Groq remains disabled: the previous API key returned HTTP 403."""

    def __init__(self, api_key: Optional[str] = None) -> None:
        self.api_key = api_key
        self.models: list[str] = []
        self._init_health("groq")
        self.enabled = False
        self.disabled_reason = "Groq is disabled: previous API key returned HTTP 403."

    def complete(self, messages, **kwargs) -> ProviderResult:
        return ProviderResult(ok=False, provider="groq", error=self.disabled_reason)


class ReasoningRouter:
    """Capability-aware router with health tracking, backoff and fallback."""

    def __init__(self, providers: Optional[list] = None) -> None:
        self._providers: list = []
        self._lock = threading.Lock()
        for provider in providers or []:
            self.register(provider)

    def register(self, provider) -> None:
        with self._lock:
            self._providers.append(provider)

    def providers(self) -> list:
        with self._lock:
            return list(self._providers)

    def _candidates(self, capability: str) -> list:
        with self._lock:
            return [p for p in self._providers if p.supports(capability)]

    def complete(
        self,
        messages: list[dict],
        *,
        system: str = "",
        capability: str = CAP_TEXT,
        temperature: float = 0.3,
        max_tokens: int = 1024,
        images: Optional[list[bytes]] = None,
    ) -> ProviderResult:
        """Route a request to the first healthy capable provider; fall back on
        failure. Never raises."""
        candidates = self._candidates(capability)
        if not candidates:
            return ProviderResult(ok=False, error=f"No provider supports '{capability}'")
        last = ProviderResult(ok=False, error="No provider attempted")
        for provider in candidates:
            if not provider.healthy:
                continue
            start = time.perf_counter()
            try:
                result = provider.complete(
                    messages,
                    system=system,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    images=images,
                )
                result.latency = time.perf_counter() - start
                if result.ok:
                    provider.record_success()
                    result.fallback_used = result.provider != getattr(candidates[0], "name", "")
                    return result
                provider.record_failure(rate_limited="rate limit" in result.error.lower())
                last = result
            except Exception as exc:  # noqa: BLE001
                provider.record_failure()
                last = ProviderResult(ok=False, provider=provider.name, error=_safe(str(exc)))
        # Everything failed: report the last error and which provider to blame.
        last.fallback_used = True
        return last

    def health_report(self) -> list[dict]:
        report = []
        for p in self.providers():
            if hasattr(p, "health_dict"):
                report.append(p.health_dict())
            else:
                report.append(
                    {
                        "name": getattr(p, "name", type(p).__name__),
                        "enabled": bool(getattr(p, "enabled", False)),
                        "healthy": bool(getattr(p, "healthy", False)),
                        "cooldown_s": 0.0,
                        "models": list(getattr(p, "models", []) or []),
                        "capabilities": sorted(getattr(p, "capabilities", []) or []),
                        "disabled_reason": getattr(p, "disabled_reason", ""),
                    }
                )
        return report


def _extract_openai_text(data: dict) -> str:
    try:
        return str(data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        return ""


def _safe(text: str) -> str:
    return redact(text)


def build_default_router(settings: Optional[cfg.Settings] = None) -> ReasoningRouter:
    """Assemble the default provider set from settings (no keys logged)."""
    settings = settings or cfg.load_settings()
    key = None
    try:
        key = cfg.load_api_key()
    except cfg.ConfigError:
        key = None

    from .brain_router import IntelligentModelRouter,OllamaProvider
    router = IntelligentModelRouter()
    router.register(GeminiTextProvider(api_key=key, models=[settings.text_model]))
    if settings.gateway_url:
        router.register(
            OpenAICompatProvider(
                base_url=settings.gateway_url,
                api_key=settings.gateway_key or None,
                models=[settings.gateway_model] if settings.gateway_model else [],
            )
        )
    router.register(GroqProvider(api_key=None))
    router.register(OllamaProvider())
    return router
