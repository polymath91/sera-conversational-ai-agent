"""Audio engine for Cera Next: mic capture, speaker playback, levels, ducking.

Hardware I/O runs on PortAudio callback threads; nothing here touches Qt or
asyncio. All buffers are bounded — the speaker drops the oldest bytes under
overload (stay live), the mic drops the oldest block (stay fresh).

Formats (Gemini Live contract):
- Mic input:  16 kHz, 1 channel, int16  -> "audio/pcm;rate=16000"
- Speaker out: 24 kHz, 1 channel, int16 (model audio resampled to this)
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from collections import deque
from typing import Callable, Optional

import numpy as np
import sounddevice as sd

from . import echo

INPUT_RATE = 16000
OUTPUT_RATE = 24000
INPUT_BLOCKSIZE = 1600  # 100 ms
OUTPUT_BLOCKSIZE = 2400  # 100 ms
CHANNELS = 1
DTYPE = "int16"

log = logging.getLogger("cera_next.audio")


class AudioError(RuntimeError):
    """Raised when an audio device cannot be opened."""


def parse_pcm_rate(mime: Optional[str], default: int = OUTPUT_RATE) -> int:
    """Extract ``rate=`` from a PCM mime type (e.g. 'audio/pcm;rate=24000')."""
    if not mime:
        return default
    match = re.search(r"rate=(\d+)", mime)
    return int(match.group(1)) if match else default


def resample_int16(data: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Linear resample int16 PCM bytes. Identity when rates match."""
    if not data:
        return b""
    if src_rate == dst_rate:
        return data
    src = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    n_out = max(1, int(round(len(src) * dst_rate / src_rate)))
    x_old = np.linspace(0.0, 1.0, num=len(src), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False)
    out = np.interp(x_new, x_old, src).astype(np.int16)
    return out.tobytes()


def rms_level(data: bytes) -> float:
    """RMS of int16 PCM in [0, 1]. Empty -> 0.0."""
    if not data:
        return 0.0
    arr = np.frombuffer(data, dtype=np.int16)
    if arr.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(arr.astype(np.float32) ** 2)) / 32768.0)


class ByteBuffer:
    """Thread-safe bounded byte FIFO that drops the oldest bytes when full."""

    def __init__(self, max_bytes: int) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self._max = int(max_bytes)
        self._chunks: deque[bytes] = deque()
        self._size = 0
        self._dropped = 0  # total bytes dropped because the buffer was full
        self._lock = threading.Lock()

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            self._chunks.append(bytes(data))
            self._size += len(data)
            while self._size > self._max and self._chunks:
                dropped_chunk = self._chunks.popleft()
                self._size -= len(dropped_chunk)
                self._dropped += len(dropped_chunk)

    def read(self, n: int) -> bytes:
        """Pop up to n bytes (FIFO order). Shorter result = underrun."""
        with self._lock:
            out = bytearray()
            while self._chunks and len(out) < n:
                chunk = self._chunks.popleft()
                need = n - len(out)
                if len(chunk) <= need:
                    out += chunk
                    self._size -= len(chunk)
                else:
                    out += chunk[:need]
                    self._chunks.appendleft(chunk[need:])
                    self._size -= need
            return bytes(out)

    def clear(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._size = 0

    def pending(self) -> int:
        with self._lock:
            return self._size

    @property
    def dropped_bytes(self) -> int:
        with self._lock:
            return self._dropped

    def __bool__(self) -> bool:
        return self.pending() > 0


class MicCapture:
    """16 kHz mono int16 input stream -> bounded queue + smoothed RMS level.

    If an :class:`echo.EchoProcessor` is attached, each captured block is
    cleaned against the rendered speaker reference (full-duplex AEC) inside
    the PortAudio callback, and ``level`` reflects the *cleaned* signal —
    so the meter and ducking see the user's voice, not Cera's echo.
    """

    def __init__(
        self,
        *,
        device: Optional[str] = None,
        gain: float = 1.0,
        blocksize: int = INPUT_BLOCKSIZE,
        adaptive_conditioning: bool = False,
        max_seconds: float = 10.0,
        echo: Optional["echo.EchoProcessor"] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._device = device or None
        self._gain = float(gain)
        from .mic_processing import MicrophoneConditioner
        self.conditioner = MicrophoneConditioner() if adaptive_conditioning else None
        self._blocksize = int(blocksize)
        self._echo = echo
        self._on_error = on_error
        self._out: "queue.Queue[bytes]" = queue.Queue(
            maxsize=max(2, int(max_seconds * INPUT_RATE / blocksize) * 2)
        )
        self.level = 0.0  # smoothed RMS of the cleaned block, written by PortAudio
        self._stream: Optional[sd.InputStream] = None
        self._error_reported = False
        self._last_drop_log = 0.0

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._stream is not None:
            return
        try:
            self._stream = sd.RawInputStream(
                samplerate=INPUT_RATE,
                blocksize=self._blocksize,
                device=self._device,
                channels=CHANNELS,
                dtype=DTYPE,
                callback=self._callback,
            )
            self._stream.start()
        except Exception as exc:  # sounddevice raises many error types
            self._stream = None
            raise AudioError(f"Could not open microphone ({self._device or 'default'}): {exc}") from exc

    def stop(self) -> None:
        stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.stop()
            stream.close()
        except Exception:
            pass

    def running(self) -> bool:
        return self._stream is not None

    # -- data path ---------------------------------------------------------
    def read(self, timeout: float = 0.2) -> bytes:
        """Block up to ``timeout`` for the next mic block (raises queue.Empty)."""
        return self._out.get(timeout=timeout)

    def _callback(self, indata: np.ndarray, frames: int, time_info, status) -> None:  # noqa: N803
        if status and not self._error_reported:
            self._error_reported = True
            message = f"Mic input issue: {status}"
            log.warning(message)
            if self._on_error:
                self._on_error(message)
        try:
            data = bytes(indata)
            if self._gain != 1.0:
                arr = np.frombuffer(data, dtype=np.int16).astype(np.float32) * self._gain
                np.clip(arr, -32768, 32767, out=arr)
                data = arr.astype(np.int16).tobytes()
            if self._echo is not None:
                # Full-duplex AEC: remove Cera's own rendered output from the
                # capture. Both streams stamp blocks with time.monotonic() —
                # PortAudio's per-stream ADC/DAC clocks are not comparable
                # across two independent WASAPI streams, so they are not used.
                data = self._echo.process(data, time.monotonic())
            if self.conditioner is not None and (self._echo is None or not getattr(self._echo,'calibrating',False)):
                data = self.conditioner.process(data)
            # Smoothed level of the CLEANED block for the UI meter and
            # ducking — echo must not count as "the user is talking".
            level = rms_level(data)
            self.level += 0.35 * (level - self.level)
            try:
                self._out.put_nowait(data)
            except queue.Full:
                try:
                    self._out.get_nowait()  # drop oldest block, stay fresh
                except queue.Empty:
                    pass
                try:
                    self._out.put_nowait(data)
                except queue.Full:
                    pass
                now = time.monotonic()
                if now - self._last_drop_log > 2.0:
                    self._last_drop_log = now
                    log.warning("mic queue full — dropping the oldest block (consumer overloaded)")
        except Exception:
            log.exception("Mic callback failed")


class SpeakerPlayer:
    """24 kHz mono int16 output stream fed by a bounded buffer.

    Primes itself with ~120 ms of audio before playing (no leading gap of
    silence), pads underruns with zeros, and applies a smoothly ramped duck
    gain so echo feedback can be softened without clicks.

    Every block that is actually rendered (post-duck, including priming
    silence) is tapped into the :class:`echo.FarEndTap` with its DAC time —
    that tap is the far-end reference for full-duplex acoustic echo
    cancellation, so it must carry exactly what the speaker emits.
    """

    def __init__(
        self,
        *,
        device: Optional[str] = None,
        samplerate: int = OUTPUT_RATE,
        blocksize: int = OUTPUT_BLOCKSIZE,
        max_seconds: float = 180.0,
        prebuffer_ms: float = 120.0,
        far_tap: Optional["echo.FarEndTap"] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._device = device or None
        self._samplerate = int(samplerate)
        self._blocksize = int(blocksize)
        self._on_error = on_error
        self._far_tap = far_tap
        self._buf = ByteBuffer(int(max_seconds * self._samplerate * 2))
        self._prebuffer = max(1, int(prebuffer_ms / 1000.0 * self._samplerate * 2))
        self._primed = False
        self._duck_target = 1.0
        self._duck = 1.0
        self._last_write = 0.0
        self._last_drop_log = 0.0
        self._lock = threading.Lock()
        self._stream: Optional[sd.OutputStream] = None
        self._error_reported = False

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._stream is not None:
            return
        try:
            self._stream = sd.RawOutputStream(
                samplerate=self._samplerate,
                blocksize=self._blocksize,
                device=self._device,
                channels=CHANNELS,
                dtype=DTYPE,
                callback=self._callback,
            )
            self._stream.start()
        except Exception as exc:
            self._stream = None
            raise AudioError(f"Could not open speaker ({self._device or 'default'}): {exc}") from exc

    def stop(self) -> None:
        stream, self._stream = self._stream, None
        self.flush()
        if stream is None:
            return
        try:
            stream.stop()
            stream.close()
        except Exception:
            pass

    # -- data path ---------------------------------------------------------
    def write(self, data: bytes) -> None:
        """Feed int16 PCM at the device rate (resample before calling)."""
        if not data:
            return
        with self._lock:
            dropped_before = self._buf.dropped_bytes
            self._buf.write(data)
            dropped = self._buf.dropped_bytes - dropped_before
            if dropped:
                now = time.monotonic()
                if now - self._last_drop_log > 2.0:
                    self._last_drop_log = now
                    log.warning(
                        "speaker queue overflow — %d bytes of speech dropped "
                        "(playback is falling behind)", dropped
                    )
            self._last_write = time.monotonic()

    def flush(self) -> None:
        """Drop all queued audio immediately (interrupt / stop)."""
        with self._lock:
            self._buf.clear()
            self._primed = False
            self._last_write = 0.0

    def set_duck(self, gain: float) -> None:
        with self._lock:
            self._duck_target = max(0.0, min(1.0, float(gain)))

    @property
    def duck(self) -> float:
        with self._lock:
            return self._duck

    @property
    def playing(self) -> bool:
        """True while audio is queued or was written very recently."""
        if self._buf.pending() > 0:
            return True
        with self._lock:
            return (time.monotonic() - self._last_write) < 0.25

    def _callback(self, outdata: np.ndarray, frames: int, time_info, status) -> None:  # noqa: N803
        if status and not self._error_reported:
            self._error_reported = True
            message = f"Speaker output issue: {status}"
            log.warning(message)
            if self._on_error:
                self._on_error(message)
        need = frames * 2
        with self._lock:
            if not self._primed:
                if self._buf.pending() >= self._prebuffer:
                    self._primed = True
                else:
                    outdata[:] = np.zeros((frames, CHANNELS), dtype=np.int16)
                    return
            data = self._buf.read(need)
            self._duck += 0.12 * (self._duck_target - self._duck)
            duck = self._duck
            if len(data) < need:
                data += b"\x00" * (need - len(data))
            arr = np.frombuffer(data, dtype=np.int16).copy()
            if duck < 0.999:
                arr = (arr.astype(np.float32) * duck).astype(np.int16)
            outdata[:] = arr.reshape(frames, CHANNELS)
            if self._far_tap is not None:
                # Far-end reference: exactly what reached the speaker, stamped
                # with the wall clock (same clock the mic callback stamps with).
                self._far_tap.write(arr.tobytes(), time.monotonic())


class AudioEngine:
    """Owns the mic, speaker and echo processor; the single audio entry point
    for the app. The far-end tap carries rendered speaker PCM; the echo
    processor cleans every mic block against it (or reports half-duplex).

    On start (AEC mode), a background thread plays a short soft noise burst
    and cross-correlates the render against the raw capture to MEASURE the
    echo path delay (this machine: ~660 ms — beyond AEC3's own estimation
    range, so the reference window is pre-shifted by the measurement). Mic
    transmission is held while calibration runs.
    """

    def __init__(
        self,
        settings=None,
        on_error: Optional[Callable[[str], None]] = None,
        on_echo_calibrated: Optional[Callable[[Optional[float]], None]] = None,
    ) -> None:
        # Local import to keep audio.py decoupled from config for tests.
        from .config import Settings

        settings = settings or Settings()
        # 3 s of render history: enough for the echo delay (this machine
        # ~660 ms) plus the calibration burst's full length.
        self.far_tap = echo.FarEndTap(max_seconds=3.0)
        self.echo = echo.EchoProcessor(self.far_tap, mode=settings.echo_mode, isolated=True)
        self.mic = MicCapture(
            device=settings.input_device or None,
            gain=settings.mic_gain,
            adaptive_conditioning=True,
            echo=self.echo,
            on_error=on_error,
        )
        self.speaker = SpeakerPlayer(
            device=settings.output_device or None,
            far_tap=self.far_tap,
            on_error=on_error,
        )
        self._on_error = on_error
        self._on_echo_calibrated = on_echo_calibrated
        self._calib_thread: Optional[threading.Thread] = None
        self._closing=threading.Event()
        self._calib_lock=threading.Lock()

    def start(self) -> None:
        """Open both streams. Raises AudioError on failure (first failure wins)."""
        self._closing.clear()
        self.mic.start()
        try:
            self.speaker.start()
        except Exception:
            self.mic.stop()
            raise
        if self.echo.mode == echo.AEC_MODE and self.echo.available:
            self.echo.calibrating = True
            self._calib_thread = threading.Thread(
                target=self._calibrate_echo_delay, name="cera-echo-calib", daemon=True
            )
            self._calib_thread.start()

    def _calibrate_echo_delay(self) -> None:
        """Measure the echo path delay, then apply it. Best-effort: on any
        failure the delay falls back to the PortAudio latency estimate."""
        measured: Optional[float] = None
        try:
            calib = echo.EchoCalibrator(
                self.far_tap,
                self.mic.read,  # signature matches read_mic(timeout)
                self.speaker.write,
            )
            measured = calib.measure()
        except Exception:  # noqa: BLE001 - calibration is best-effort
            log.exception("echo delay calibration failed")
        with self._calib_lock:
            if self._closing.is_set(): return
            if measured is not None:
                self.echo.delay_ms = measured + echo.CALIBRATION_MARGIN_MS
                log.info("AEC echo path delay measured: %.0f ms", measured)
            else:
                fallback = self._latency_estimate_ms()
                self.echo.delay_ms = fallback
                log.warning(
                    "echo delay calibration inconclusive — using latency estimate %.0f ms", fallback
                )
            self.echo.calibrating = False
            self.echo.reset()  # re-adapt from scratch with the correct alignment
            if self._on_echo_calibrated is not None:
                try:
                    self._on_echo_calibrated(measured)
                except Exception:  # noqa: BLE001
                    pass

    def _latency_estimate_ms(self) -> float:
        """Output + input stream latency as a rough echo delay fallback."""
        try:
            out_lat = float(getattr(self.speaker._stream, "latency", 0.0) or 0.0)
            in_lat = float(getattr(self.mic._stream, "latency", 0.0) or 0.0)
            return (out_lat + in_lat) * 1000.0 + 10.0
        except Exception:  # noqa: BLE001
            return 0.0

    def stop(self) -> None:
        self._closing.set()
        self.mic.stop()
        self.speaker.stop()
        with self._calib_lock:
            self.echo.calibrating = False
            self.echo.close()
        thread=self._calib_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.5)

    def reset_echo(self) -> None:
        """Clear AEC filter state and far-end history (reconnect/interrupt)."""
        self.echo.reset()
        self.far_tap.reset()

    @property
    def calibrating(self) -> bool:
        return bool(self.echo.calibrating)

    @property
    def mic_level(self) -> float:
        return float(self.mic.level)

    @property
    def playing(self) -> bool:
        return self.speaker.playing

    @property
    def effective_echo_mode(self) -> str:
        """The mode the controller must actually honor. 'aec' requests can
        downgrade to 'half_duplex' when pywebrtc-audio is unavailable."""
        return self.echo.effective_mode
