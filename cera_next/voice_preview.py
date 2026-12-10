"""Short voice preview: one throwaway Gemini Live session that speaks a
single sample line in the selected voice, so the user can audition voices
before committing. Never touches the main conversation session.

Threading: each preview runs on its own daemon thread + asyncio loop. Audio
chunks cross to the GUI thread through Qt signals; the main window resamples
them and writes them into the existing speaker (whose far-end tap keeps the
AEC loop closed, so the preview cannot cause echo feedback either).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Optional

from PySide6.QtCore import QObject, Signal

from . import config as cfg
from .live import LiveClient, LiveEvent

log = logging.getLogger("cera_next.voice_preview")

SAMPLE_PROMPT = (
    'Say exactly this one line, nothing else, in your natural voice: '
    '"Hey — this is my voice. How do I sound?"'
)
STOP_AFTER_AUDIO_S = 2.5  # after the first audio chunk arrives, stop shortly
PREVIEW_TIMEOUT_S = 15.0


class VoicePreview(QObject):
    """Plays one sample line with a given voice through the app speaker."""

    audio_chunk = Signal(bytes, str)  # (pcm, mime) — emitted from the loop thread
    done = Signal(bool, str)  # (ok, message) — GUI thread via queued signal

    def __init__(self, voice_name: str, api_key: str, parent=None) -> None:
        super().__init__(parent)
        self._voice = voice_name
        self._api_key = api_key
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="cera-voice-preview", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._preview(loop))
        except Exception as exc:  # noqa: BLE001 - report and finish
            log.warning("voice preview crashed: %s", exc)
            self.done.emit(False, f"Preview failed: {exc}")
        finally:
            loop.close()

    async def _preview(self, loop: asyncio.AbstractEventLoop) -> None:
        finished = asyncio.Event()
        got_audio = False
        message = ""
        stop_timer: Optional[asyncio.TimerHandle] = None

        def _finish(text: str = "") -> None:
            nonlocal message
            if not finished.is_set():
                message = text
                finished.set()

        def on_event(event: LiveEvent) -> None:
            nonlocal got_audio, stop_timer
            if event.kind == "audio":
                got_audio = True
                data, mime = event.payload
                self.audio_chunk.emit(data, mime)
                if stop_timer is None:
                    stop_timer = loop.call_later(STOP_AFTER_AUDIO_S, _finish)
            elif event.kind in ("fatal_error", "retries_exhausted"):
                _finish(str(event.payload))
            elif event.kind == "setup":
                client.send_text(SAMPLE_PROMPT)

        client = LiveClient(
            cfg.Settings(voice_name=self._voice),
            on_event,
            api_key=self._api_key,
        )
        client._greeted = True  # preview must not greet first (same package)
        client.start(loop)
        deadline = loop.call_later(PREVIEW_TIMEOUT_S, _finish, "timed out")
        try:
            await asyncio.wait_for(finished.wait(), PREVIEW_TIMEOUT_S + 2.0)
        except asyncio.TimeoutError:  # noqa: BLE001 - belt and braces
            pass
        finally:
            deadline.cancel()
            if stop_timer is not None:
                stop_timer.cancel()
            await client.shutdown(timeout=3.0)
        self.done.emit(got_audio, message)
