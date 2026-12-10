"""Gemini Live client for Cera Next (asyncio).

Responsibilities (single owner, runs on Cera's dedicated event-loop thread):
- connect to the Live API (model gemini-3.8-live, v1beta, AUDIO modality)
- stream mic PCM in, stream model PCM out via events
- continuous turns with automatic server VAD (no wake word)
- persist session resumption handles and resume after reconnects
- exponential backoff with full jitter; slow retry for fatal 4xx errors
- one-time natural greeting on the first fresh session

Transcripts: gemini-3.8-live accepts only ONE response modality, so we use
AUDIO plus input/output audio transcription (server-side ASR of both sides).

No Qt, no audio device I/O here. Inbound audio bytes are handed to the
controller through the ``emit`` callback, which must be cheap and
thread-safe (it runs on the asyncio loop thread).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from google import genai
from google.genai import errors as genai_errors
from google.genai import types as gt

from . import config as cfg
from .personality import build_system_instruction
from .security import redact

log = logging.getLogger("cera_next.live")

MIC_MIME = "audio/pcm;rate=16000"
EMIT = Callable[["LiveEvent"], None]
RESUMPTION_MAX_AGE_S = 24 * 3600

# Client errors where retrying fast is pointless: the key/model/config must
# change first. We still retry, but slowly, so a fixed key recovers live.
_FATAL_CODES = frozenset({400, 401, 403, 404})
_FATAL_RETRY_DELAY_S = 30.0
_RATE_LIMIT_RETRY_DELAY_S = 60.0
MAX_CONSECUTIVE_FAILURES = 5


class LiveFatalError(RuntimeError):
    """Raised for client-side conditions that must not be retried quickly
    (e.g. missing API key). Treated like a fatal 4xx by the session loop."""


@dataclass
class LiveEvent:
    """One edge of the live conversation, emitted on the asyncio thread.

    Kinds:
      connecting            -> payload: None (a connect attempt started)
      setup                 -> payload: session_id (str)
      audio                 -> payload: (bytes, mime) model PCM chunk
      text                  -> payload: (str, finished) Cera transcript chunk
      user_speech           -> payload: (str, finished) final transcript
      interim_user_speech   -> payload: str live transcript while speaking
      interrupted           -> payload: None (user barged in; flush playback)
      turn_complete         -> payload: None
      generation_complete   -> payload: None
      go_away               -> payload: str server time_left
      resumption_handle     -> payload: str persisted handle
      retry_scheduled       -> payload: float delay seconds
      connection_error      -> payload: str (transient, will retry)
      rate_limited          -> payload: str (HTTP 429; slow bounded retries)
      fatal_error           -> payload: str (4xx/config error; slow retry)
      retries_exhausted     -> payload: str (gave up; manual reconnect needed)
      closed                -> payload: str reason (server closed stream)
      tool_call_cancelled   -> payload: list[str] cancelled call ids
      tool_result           -> payload: (call_id, tool_name, FunctionResponse)
    """

    kind: str
    payload: Any = None


class ReconnectPolicy:
    """Exponential backoff with full jitter: delay in [d/2, d], d caps at ``cap``."""

    def __init__(self, base: float = 1.0, cap: float = 15.0, rng: Optional[random.Random] = None) -> None:
        self._base = float(base)
        self._cap = float(cap)
        self._rng = rng or random.Random()
        self._attempt = 0

    def next_delay(self) -> float:
        d = min(self._cap, self._base * (2 ** self._attempt))
        self._attempt += 1
        return d / 2 + self._rng.random() * d / 2

    def reset(self) -> None:
        self._attempt = 0

    @property
    def attempt(self) -> int:
        return self._attempt


class LiveClient:
    """Async Gemini Live session manager. Thread-safe entry points are:
    ``submit_audio`` (bytes), ``send_text`` (str), ``set_muted``,
    ``shutdown``. Everything else runs on the event loop.

    Note: there is deliberately no ``interrupt()`` here. The SDK exposes no
    server-side interruption call; sending a client-content turn would make
    the model *reply to the stop itself* (an unintended AI response). The
    Stop button therefore cancels locally in the controller instead.
    """

    def __init__(
        self,
        settings: cfg.Settings,
        emit: EMIT,
        *,
        api_key: Optional[str] = None,
        client: Any = None,
        policy: Optional[ReconnectPolicy] = None,
        resumption_path: Optional[Path] = None,
        ephemeral: bool = False,
        tools: Optional[list[Any]] = None,
        tool_handler: Optional[Callable[[list[Any]], Awaitable[list[Any]]]] = None,
    ) -> None:
        self._settings = settings
        self._ephemeral=bool(ephemeral)
        self._emit = emit
        self._api_key = api_key
        self._client = client  # injectable for tests (fake aio.live.connect)
        self._policy = policy or ReconnectPolicy()
        self._resumption_path = Path(resumption_path) if resumption_path else cfg.state_dir() / "resumption.json"
        # Phase 2: native Live function calling. ``tools`` are gt.Tool objects
        # for the connect config; ``tool_handler`` turns a batch of function
        # calls into function responses (run off the asyncio thread by the
        # controller's executor).
        self._tools = list(tools or [])
        self._tool_handler = tool_handler
        self._seen_tool_call_ids: set[str] = set()

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._mic_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
        self._session: Any = None
        self._stopped = asyncio.Event()
        self._muted = False
        self._greeted = self._ephemeral
        self._resumed = False
        self._audio_reported = False
        self._drop_resumption_once = False
        self._used_resumption = False
        self._fatal = False
        self._rate_limited = False
        self._failures = 0
        self._last_error = ""
        self._tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------------ API
    @property
    def ready(self) -> bool:
        return self._session is not None and not self._stopped.is_set() and self._loop is not None and self._loop.is_running()

    @property
    def muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)

    def submit_audio(self, data: bytes) -> None:
        """Thread-safe: enqueue a mic block for the live session."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._push_mic, self._mic_q, data)

    def _push_mic(self, q: asyncio.Queue, data: bytes) -> None:
        if q.full():
            try:
                q.get_nowait()  # drop oldest mic block under overload
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(data)
        except asyncio.QueueFull:
            pass

    def send_text(self, text: str) -> None:
        """Thread-safe: send a typed message as a complete user turn."""
        text = (text or "").strip()
        if not text:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(self._send_turn(text), loop)

    async def _send_turn(self, text: str) -> None:
        session = self._session
        if session is None:
            self._emit(LiveEvent("connection_error", "Connection unavailable before text delivery. Please retry in offline mode."))
            return
        try:
            await session.send_client_content(
                turns=gt.Content(role="user", parts=[gt.Part(text=text)]),
                turn_complete=True,
            )
        except Exception as exc:  # noqa: BLE001 - connection errors handled by session loop
            log.warning("send_client_content failed: %s", _safe_error(exc))
            self._emit(LiveEvent("connection_error", "Text delivery uncertain. Please retry manually; the request was not replayed."))

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._stopped.clear()
        self._tasks = [
            loop.create_task(self._session_loop(), name="cera-live-session"),
            loop.create_task(self._mic_loop(), name="cera-live-mic"),
        ]

    async def shutdown(self, timeout: float = 3.0) -> None:
        """Cancel tasks and close the live session. Safe to call repeatedly."""
        self._stopped.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        session, self._session = self._session, None
        if session is not None:
            try:
                await asyncio.wait_for(session.close(), timeout=timeout)
            except Exception:
                pass
        # Let the SDK's connection cleanup tasks (e.g. BaseApiClient.aclose
        # spawned by the context manager exit) finish before the caller
        # stops the event loop — otherwise they are destroyed pending.
        await asyncio.sleep(0.1)

    # ------------------------------------------------------------- session
    def _make_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not self._api_key:
            raise LiveFatalError(
                "Gemini API key is not configured. Set GEMINI_API_KEY or add "
                "it in Cera's Settings — then Cera will reconnect automatically."
            )
        return genai.Client(
            api_key=self._api_key,
            http_options=gt.HttpOptions(api_version=cfg.API_VERSION),
        )

    def _build_config(self) -> gt.LiveConnectConfig:
        s = self._settings
        resumption = None
        handle = self._load_resumption()
        self._resumed = handle is not None  # snapshot before this session's handle arrives
        self._used_resumption = False
        if handle and not self._drop_resumption_once:
            # NOTE: transparent=True is Enterprise-only; the SDK raises
            # ValueError("transparent parameter is only supported in Gemini
            # Enterprise Agent Platform mode") in Developer API mode. Never
            # set it — this was the Phase 1 infinite-reconnect root cause.
            resumption = gt.SessionResumptionConfig(handle=handle)
            self._used_resumption = True
        elif self._drop_resumption_once:
            self._drop_resumption_once = False
            self._clear_resumption()
        cfg_dict = dict(
            response_modalities=[gt.Modality.AUDIO],
            system_instruction=gt.Content(
                parts=[gt.Part(text=build_system_instruction(s.user_name))]
            ),
            generation_config=gt.GenerationConfig(temperature=0.75),
            speech_config=gt.SpeechConfig(
                voice_config=gt.VoiceConfig(
                    prebuilt_voice_config=gt.PrebuiltVoiceConfig(voice_name=s.voice_name)
                )
            ),
            realtime_input_config=gt.RealtimeInputConfig(
                activity_handling=gt.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS,
                automatic_activity_detection=gt.AutomaticActivityDetection(
                    start_of_speech_sensitivity=gt.StartSensitivity.START_SENSITIVITY_HIGH,
                    end_of_speech_sensitivity=gt.EndSensitivity.END_SENSITIVITY_LOW,
                    prefix_padding_ms=400,
                    silence_duration_ms=1400,
                )
            ),
            # gemini-3.8-live accepts a single response modality; transcripts
            # of Cera's own speech come from server-side output transcription.
            output_audio_transcription=gt.AudioTranscriptionConfig(),
        )
        # Phase 2.1 language stability: declare the languages actually spoken
        # (English + Telugu by default) and bias the ASR towards Cera's domain
        # vocabulary so app/product names survive transcription. Both are
        # hints, not a lock: genuine code-switching still works.
        from . import speech as sp

        transcription = dict(
            language_codes=sp.language_codes(s.language_hint),
            custom_vocabulary=sp.vocabulary(s.vocabulary),
        )
        try:
            cfg_dict["input_audio_transcription"] = gt.AudioTranscriptionConfig(
                **transcription
            )
        except (TypeError, ValueError):
            # Older SDK shapes: fall back to language codes only, then plain.
            try:
                cfg_dict["input_audio_transcription"] = gt.AudioTranscriptionConfig(
                    language_codes=transcription["language_codes"]
                )
            except (TypeError, ValueError):
                cfg_dict["input_audio_transcription"] = gt.AudioTranscriptionConfig()
        if resumption is not None:
            cfg_dict["session_resumption"] = resumption
        if self._tools:
            cfg_dict["tools"] = self._tools
        return gt.LiveConnectConfig(**cfg_dict)

    async def _session_loop(self) -> None:
        while not self._stopped.is_set():
            self._emit(LiveEvent("connecting"))
            try:
                client = self._make_client()
                config = self._build_config()
                async with client.aio.live.connect(model=self._settings.model, config=config) as session:
                    self._session = session
                    iterator = session.receive()
                    # gemini-3.8-live sends a session_resumption_update first
                    # and never sends setup_complete: the session is usable as
                    # soon as any substantive message arrives. Other messages
                    # (usage metadata etc.) are skipped until the deadline.
                    deadline = asyncio.get_running_loop().time() + self._settings.setup_timeout_s
                    while True:
                        remaining = deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            raise ConnectionError("Live setup did not complete in time")
                        msg = await asyncio.wait_for(iterator.__anext__(), timeout=remaining)
                        await self._handle_message(msg)
                        if msg.setup_complete is not None:
                            log.info("live session established (session=%s)", msg.setup_complete.session_id or "")
                            self._emit(LiveEvent("setup", msg.setup_complete.session_id or ""))
                            break
                        if msg.session_resumption_update is not None or msg.server_content is not None:
                            log.info("live session established (no setup_complete for this model)")
                            self._emit(LiveEvent("setup", ""))
                            break
                    self._policy.reset()
                    self._failures = 0
                    if self._should_greet():
                        await self._greet(session)
                    # The SDK's receive() ends at every turn boundary
                    # (turn_complete / interaction IDLE). Start a fresh
                    # receive() on the SAME websocket so the session stays
                    # alive between turns. Exiting the context manager here
                    # would close the socket and force a reconnect after
                    # every single turn (the Phase 1 reconnect bug).
                    while not self._stopped.is_set():
                        async for msg in session.receive():
                            await self._handle_message(msg)
                self._emit(LiveEvent("closed", "Server closed the connection"))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - unified error handling
                self._handle_connection_error(exc)
                self._failures += 1
            finally:
                self._session = None
            if self._stopped.is_set():
                break
            if not self._settings.auto_reconnect:
                self._emit(LiveEvent("fatal_error", "Auto-reconnect is disabled in settings"))
                break
            if self._failures >= MAX_CONSECUTIVE_FAILURES:
                self._emit(LiveEvent("retries_exhausted", self._last_error or "unknown error"))
                break
            delay = self._policy.next_delay()
            if self._fatal:
                delay = max(delay, _FATAL_RETRY_DELAY_S)
            if self._rate_limited:
                delay = max(delay, _RATE_LIMIT_RETRY_DELAY_S)
            self._emit(LiveEvent("retry_scheduled", round(delay, 1)))
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=delay)
                break
            except asyncio.TimeoutError:
                continue

    def _handle_connection_error(self, exc: Exception) -> None:
        code = getattr(exc, "code", None)
        log.warning("live connection error: %s", _safe_error(exc))
        self._last_error = _safe_error(exc)
        # Client-side config errors (ValueError/TypeError from the SDK, e.g.
        # unsupported config flags) can never succeed by retrying.
        is_fatal = (
            isinstance(exc, LiveFatalError)
            or isinstance(exc, (ValueError, TypeError))
            or (isinstance(exc, genai_errors.ClientError) and code in _FATAL_CODES)
        )
        self._rate_limited = isinstance(exc, genai_errors.ClientError) and code == 429
        # A persisted resumption handle may have gone stale server-side:
        # always drop it once after any failure so the next attempt is fresh.
        if self._used_resumption:
            self._drop_resumption_once = True
        if self._rate_limited:
            self._fatal = False
            self._emit(LiveEvent("rate_limited", self._last_error))
        elif is_fatal:
            self._fatal = True
            self._emit(LiveEvent("fatal_error", self._last_error))
        else:
            self._fatal = False
            self._emit(LiveEvent("connection_error", self._last_error))

    # --------------------------------------------------------------- events
    async def _handle_message(self, msg: Any) -> None:
        if msg.setup_complete is not None:
            self._emit(LiveEvent("setup", msg.setup_complete.session_id or ""))
        if msg.session_resumption_update is not None:
            update = msg.session_resumption_update
            if update.new_handle:
                self._persist_resumption(update.new_handle)
                self._emit(LiveEvent("resumption_handle", update.new_handle))
        if msg.go_away is not None:
            self._emit(LiveEvent("go_away", msg.go_away.time_left or ""))
        # Phase 2: native Live function calling.
        if getattr(msg, "tool_call_cancellation", None) is not None:
            ids = list(getattr(msg.tool_call_cancellation, "ids", []) or [])
            self._emit(LiveEvent("tool_call_cancelled", ids))
        function_calls = self._extract_function_calls(msg)
        if function_calls:
            await self._dispatch_tool_calls(function_calls)
        usage=getattr(msg,'usage_metadata',None)
        if usage is not None:
            self._emit(LiveEvent('voice_usage',dict(input_tokens=int(getattr(usage,'prompt_token_count',0) or 0),output_tokens=int(getattr(usage,'response_token_count',0) or getattr(usage,'candidates_token_count',0) or 0),total_tokens=int(getattr(usage,'total_token_count',0) or 0))))
        sc = msg.server_content
        if sc is None:
            return
        if sc.interrupted:
            self._emit(LiveEvent("interrupted"))
        if sc.interim_input_transcription is not None and sc.interim_input_transcription.text:
            self._emit(LiveEvent("interim_user_speech", sc.interim_input_transcription.text))
        # Phase 2.1: only an explicit ``finished is True`` marks a final
        # transcript. The old ``fin is not False`` treated ``None`` (the
        # common streaming case) as final, which produced one chat bubble per
        # few words. ``None``/``False`` chunks are streaming updates.
        if sc.input_transcription is not None and sc.input_transcription.text:
            fin = sc.input_transcription.finished
            self._emit(LiveEvent("user_speech", (sc.input_transcription.text, fin is True)))
        if not sc.interrupted and sc.model_turn is not None:
            for part in sc.model_turn.parts or []:
                if part.inline_data is not None and part.inline_data.data:
                    if not self._audio_reported:
                        self._audio_reported = True
                        log.info("model audio streaming (chunks of ~%d B)", len(part.inline_data.data))
                    self._emit(
                        LiveEvent("audio", (part.inline_data.data, part.inline_data.mime_type))
                    )
                elif part.text:
                    self._emit(LiveEvent("text", (part.text, True)))
        if not sc.interrupted and sc.output_transcription is not None and sc.output_transcription.text:
            fin = sc.output_transcription.finished
            self._emit(LiveEvent("text", (sc.output_transcription.text, fin is True)))
        if sc.generation_complete:
            self._emit(LiveEvent("generation_complete"))
        if sc.turn_complete:
            self._emit(LiveEvent("turn_complete"))

    # ------------------------------------------------------ function calling
    def _extract_function_calls(self, msg: Any) -> list[Any]:
        """Collect function calls from a server message.

        The Live API delivers tool calls either as a top-level ``tool_call``
        (``LiveServerToolCall.function_calls``) or embedded as
        ``server_content.model_turn.parts[].function_call``. Deduplicate by
        call id so a replayed message never triggers a second execution.
        """
        calls: list[Any] = []
        top = getattr(msg, "tool_call", None)
        if top is not None:
            calls.extend(list(getattr(top, "function_calls", []) or []))
        sc = getattr(msg, "server_content", None)
        if sc is not None and getattr(sc, "model_turn", None) is not None:
            for part in sc.model_turn.parts or []:
                fc = getattr(part, "function_call", None)
                if fc is not None:
                    calls.append(fc)
        unique: list[Any] = []
        for call in calls:
            call_id = str(getattr(call, "id", "") or "")
            if call_id and call_id in self._seen_tool_call_ids:
                continue
            if call_id:
                self._seen_tool_call_ids.add(call_id)
            unique.append(call)
        return unique

    async def _dispatch_tool_calls(self, function_calls: list[Any]) -> None:
        if self._tool_handler is None:
            # No tool handler wired (e.g. unit tests): acknowledge without
            # executing so the model can continue instead of hanging.
            responses = [
                gt.FunctionResponse(
                    id=getattr(call, "id", ""),
                    name=getattr(call, "name", ""),
                    response={"status": "error", "error": "Tools are not available in this session."},
                )
                for call in function_calls
            ]
        else:
            try:
                responses = await self._tool_handler(function_calls)
            except Exception as exc:  # noqa: BLE001 - never kill the session loop
                log.warning("tool handler failed: %s", exc)
                responses = [
                    gt.FunctionResponse(
                        id=getattr(call, "id", ""),
                        name=getattr(call, "name", ""),
                        response={"status": "error", "error": f"Tool dispatch failed: {exc}"},
                    )
                    for call in function_calls
                ]
        if not responses:
            return
        session = self._session
        if session is None:
            return
        if hasattr(session, "send_tool_response"):
            await session.send_tool_response(function_responses=responses)
        else:  # pragma: no cover - older SDK fallback
            await session.send_client_content(
                turns=gt.Content(role="user", parts=[gt.Part(function_response=r) for r in responses]),
                turn_complete=False,
            )
        for call, response in zip(function_calls, responses):
            self._emit(
                LiveEvent(
                    "tool_result",
                    (str(getattr(call, "id", "") or ""), str(getattr(call, "name", "") or ""), response),
                )
            )

    # ------------------------------------------------------------ mic loop
    async def _mic_loop(self) -> None:
        while not self._stopped.is_set():
            try:
                data = await asyncio.wait_for(self._mic_q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            if self._muted:
                continue
            session = self._session
            if session is None:
                continue
            try:
                await session.send_realtime_input(
                    audio=gt.Blob(data=data, mime_type=MIC_MIME)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - session loop owns recovery
                if not self._stopped.is_set():
                    log.warning("send_realtime_input failed: %s", exc)

    # ------------------------------------------------------------ greeting
    def _should_greet(self) -> bool:
        """Greet exactly once per app run. ``_resumed`` (snapshotted when the
        connect config was built) picks the light or full greeting nudge."""
        if self._greeted:
            return False
        self._greeted = True
        return True

    async def _greet(self, session: Any) -> None:
        from .personality import build_resumed_nudge, build_greeting_nudge

        name = self._settings.user_name
        nudge = build_resumed_nudge(name) if self._resumed else build_greeting_nudge(name)
        try:
            await session.send_client_content(
                turns=gt.Content(role="user", parts=[gt.Part(text=nudge)]),
                turn_complete=True,
            )
        except Exception as exc:  # noqa: BLE001 - greeting is best-effort
            log.warning("greeting nudge failed: %s", exc)

    # ----------------------------------------------------------- resumption
    def _load_resumption(self) -> Optional[str]:
        if self._ephemeral: return None
        try:
            data = json.loads(self._resumption_path.read_text(encoding="utf-8"))
            saved = float(data.get("saved_at", 0))
            if time.time() - saved > RESUMPTION_MAX_AGE_S:
                return None
            handle = data.get("handle")
            return handle or None
        except Exception:
            return None

    def _persist_resumption(self, handle: str) -> None:
        if self._ephemeral: return
        try:
            payload = json.dumps({"handle": handle, "saved_at": time.time()})
            tmp = self._resumption_path.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(self._resumption_path)
        except Exception as exc:  # noqa: BLE001 - persistence is best-effort
            log.warning("could not persist resumption handle: %s", exc)

    def _clear_resumption(self) -> None:
        if self._ephemeral: return
        try:
            if self._resumption_path.exists():
                self._resumption_path.unlink()
        except Exception:
            pass


def _safe_error(exc: Exception) -> str:
    return redact(str(exc).strip() or type(exc).__name__)
