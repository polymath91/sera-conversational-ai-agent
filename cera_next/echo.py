"""Full-duplex acoustic echo cancellation for Cera Next.

Uses pywebrtc-audio (WebRTC AEC3 + noise suppression, Apache-2.0, prebuilt
Windows wheels) with the *rendered* speaker PCM as the far-end reference and
the microphone PCM as the near-end signal. This is true echo cancellation,
not volume ducking: Cera's own voice is subtracted out of the mic signal
before it ever reaches Gemini, so the server can never "hear" Cera speaking
and trigger a self-interrupt feedback loop.

Pipeline and timing:

- The PortAudio speaker callback taps every block it actually renders
  (post-duck gain, including priming silence) into a :class:`FarEndTap` ring
  stamped with ``time.monotonic()``.
- The mic callback stamps each captured block with ``time.monotonic()`` as
  well. Both streams share the wall clock — PortAudio's per-stream
  ADC/DAC clocks are NOT comparable across two independent WASAPI streams
  (and are even zero on some hosts), so they are deliberately unused.
- :class:`EchoProcessor` slices the far reference covering the capture
  window SHIFTED BACK by the measured echo path delay ``delay_ms`` — i.e.
  ``window(capture_time - dur - delay, capture_time - delay)`` — resamples
  it 24k -> 16k and hands both to ``AudioProcessor.process(near, far)``.
  Pre-aligning by the measured delay is essential: real echo paths here
  measure ~660 ms, beyond AEC3's own ~500 ms estimation range. AEC3 then
  only fine-tunes the residual jitter.
- ``delay_ms`` is measured once at startup (:class:`EchoCalibrator` plays a
  short soft noise burst and cross-correlates the rendered reference with
  the raw capture). Until calibration finishes, mic blocks bypass the AEC
  and the controller holds mic transmission (``calibrating``).

Fallback modes (settings.echo_mode):

- "aec"          full-duplex WebRTC AEC (default). If pywebrtc-audio cannot
                 be imported or fails at runtime, the processor permanently
                 downgrades its *effective* mode to "half_duplex" and the
                 controller reports it. If calibration fails, the delay
                 falls back to the PortAudio latency estimate.
- "half_duplex"  no AEC: the controller gates microphone transmission while
                 the speaker is playing plus a short tail
                 (:class:`HalfDuplexGate`). This is a safety fallback, NOT
                 echo cancellation.
- "off"          headphone mode: no acoustic echo path, no processing.

Threading: :class:`EchoProcessor.process` is called only by the mic
callback thread (pywebrtc-audio instances are not thread-safe);
:class:`FarEndTap` is the only cross-thread object (speaker callback writes,
mic callback reads) and is fully locked. The calibrator thread only sets the
plain ``delay_ms`` / ``calibrating`` attributes (atomic under the GIL) and
never calls process().

This module must never import sounddevice, Qt or google.genai — it is pure
numpy + the optional pywebrtc-audio package, so it can be tested standalone.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from typing import Optional

import numpy as np

log = logging.getLogger("cera_next.echo")

AEC_MODE = "aec"
HALF_DUPLEX_MODE = "half_duplex"
OFF_MODE = "off"
ECHO_MODES = (AEC_MODE, HALF_DUPLEX_MODE, OFF_MODE)

DEFAULT_NEAR_RATE = 16000
DEFAULT_FAR_RATE = 24000
DEFAULT_NS_LEVEL = 1  # 12 dB: audible noise reduction without voice distortion

# Cross-correlation sanity bounds for the startup echo-delay calibration.
MIN_DELAY_MS = 0.0
MAX_DELAY_MS = 900.0
# Systematic offset between the cross-correlation measurement and AEC3's
# frame alignment (its 10 ms frames + the callback running just after the
# block boundary). Small and well within AEC3's tolerance.
CALIBRATION_MARGIN_MS = 10.0


def _resample_int16(data: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Linear resample of int16 PCM bytes (same math as audio.resample_int16,
    duplicated here so this module never imports the sounddevice layer)."""
    if not data or src_rate == dst_rate:
        return data
    src = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    n_out = max(1, int(round(len(src) * dst_rate / src_rate)))
    x_old = np.linspace(0.0, 1.0, num=len(src), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False)
    return np.interp(x_new, x_old, src).astype(np.int16).tobytes()


def cross_correlation_lag_ms(near: np.ndarray, far: np.ndarray, rate: int) -> tuple[float, float]:
    """Best lag (ms) of ``far`` inside ``near`` + normalized peak confidence.

    Used by the startup calibration: the rendered calibration signal is
    ``far``, the raw mic capture is ``near``. The lag is the echo path
    delay; the confidence guards against noise-only captures.

    Implemented with FFT convolution — ``np.correlate(mode='full')`` is
    O(n^2) and takes >10 s for a ~3 s capture, while the FFT finishes in
    tens of milliseconds.
    """
    if near.size < 1024 or far.size < 1024 or near.size < far.size // 2:
        return 0.0, 0.0
    n = min(near.size, far.size)
    x = near[:n].astype(np.float64)
    y = far[:n].astype(np.float64)
    x = x - x.mean()
    y = y - y.mean()
    energy = float(np.sqrt(np.sum(x**2) * np.sum(y**2)))
    if energy <= 1e-9:
        return 0.0, 0.0
    size = 2 * n - 1
    nfft = 1 << (size - 1).bit_length()
    # np.correlate(x, y, 'full') == conv(x, reversed(y)) — do it via FFT.
    corr = np.fft.irfft(np.fft.rfft(x, nfft) * np.fft.rfft(y[::-1], nfft), nfft)[:size]
    lags = np.arange(-(n - 1), n)
    peak = int(np.argmax(np.abs(corr)))
    return float(lags[peak]) / rate * 1000.0, float(abs(corr[peak]) / energy)


class FarEndTap:
    """Bounded ring of rendered speaker blocks stamped with the DAC time of
    each block's first sample. Written by the speaker callback, read by the
    AEC inside the mic callback. Oldest history is dropped when full (a far
    reference is only ever consumed forwards in time)."""

    def __init__(self, max_seconds: float = 2.0, sample_rate: int = DEFAULT_FAR_RATE) -> None:
        self._rate = int(sample_rate)
        self._max_bytes = max(1, int(max_seconds * self._rate * 2))
        self._chunks: deque[tuple[float, bytes]] = deque()
        self._size = 0
        self._lock = threading.Lock()

    def write(self, data: bytes, first_sample_time: float) -> None:
        if not data:
            return
        with self._lock:
            self._chunks.append((float(first_sample_time), bytes(data)))
            self._size += len(data)
            while self._size > self._max_bytes and self._chunks:
                _, dropped = self._chunks.popleft()
                self._size -= len(dropped)

    def window(self, start: float, end: float) -> bytes:
        """Exactly the int16 samples rendered in [start, end), render order."""
        if end <= start:
            return b""
        out = bytearray()
        with self._lock:
            for t0, data in self._chunks:
                chunk_end = t0 + len(data) / (2 * self._rate)
                if chunk_end <= start:
                    continue  # chunk entirely before the window
                if t0 >= end:
                    break  # chunks are time-ordered; the rest is past the window
                k_start = max(0, int(np.ceil((start - t0) * self._rate)))
                k_end = min(len(data) // 2, int(np.ceil((end - t0) * self._rate)))
                if k_end > k_start:
                    out += data[k_start * 2 : k_end * 2]
        return bytes(out)

    def reset(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._size = 0


class EchoProcessor:
    """Cleans mic PCM (near-end) against the rendered speaker PCM (far-end).

    Runs on the mic callback thread only. ``process`` returns the cleaned
    bytes of the same length as the input; when AEC is off, unavailable or
    broken it returns the input unchanged and the *effective* mode is what
    the controller must honor.
    """

    def __init__(
        self,
        far_tap: FarEndTap,
        mode: str = AEC_MODE,
        *,
        near_rate: int = DEFAULT_NEAR_RATE,
        far_rate: int = DEFAULT_FAR_RATE,
        ns_level: int = DEFAULT_NS_LEVEL,
        stream_delay_ms: float = 0.0,
     isolated: bool = False,
    ) -> None:
        self._far = far_tap
        self._near_rate = int(near_rate)
        self._far_rate = int(far_rate)
        self._ns_level = int(ns_level)
        self._stream_delay_ms = max(0.0, min(500.0, float(stream_delay_ms)))
        self._mode = mode if mode in ECHO_MODES else AEC_MODE
        self._ap = None
        self._ap_failed = False
        self._failure_reason = ""
        # Echo path delay (ms): how long rendered audio takes to return
        # through the room into the capture. Measured by the startup
        # calibration; the far reference window is shifted back by it.
        self._delay_ms = 0.0
        # True while the startup calibration runs: process() bypasses and
        # the controller gates mic transmission.
        self.calibrating = False
        self._isolated = isolated
        self._retired_ap = None
        if self._mode == AEC_MODE:
            self._build()

    # -- configuration -----------------------------------------------------
    @property
    def mode(self) -> str:
        return self._mode

    @mode.setter
    def mode(self, value: str) -> None:
        self._mode = value if value in ECHO_MODES else AEC_MODE

    @property
    def delay_ms(self) -> float:
        """Echo path delay the far reference window is shifted back by."""
        return self._delay_ms

    @delay_ms.setter
    def delay_ms(self, value: float) -> None:
        self._delay_ms = max(MIN_DELAY_MS, min(MAX_DELAY_MS, float(value)))

    @property
    def available(self) -> bool:
        return self._ap is not None

    @property
    def effective_mode(self) -> str:
        """The mode the system must actually honor. A failed AEC downgrades
        to half-duplex automatically — the controller gates the mic."""
        if self._mode == AEC_MODE:
            return AEC_MODE if self._ap is not None else HALF_DUPLEX_MODE
        return self._mode

    @property
    def failure_reason(self) -> str:
        return self._failure_reason

    @property
    def stream_delay_ms(self) -> float:
        return self._stream_delay_ms

    @stream_delay_ms.setter
    def stream_delay_ms(self, value: float) -> None:
        """Echo path delay hint for AEC3: how long it takes the rendered
        audio to travel back through the room into the microphone (the
        PortAudio output + input latencies plus a little air time). A good
        hint makes AEC3 converge fast; it still refines the estimate itself."""
        value = max(0.0, min(500.0, float(value)))
        self._stream_delay_ms = float(int(round(value)))
        if self._ap is not None:
            try:
                self._ap.stream_delay_ms = int(self._stream_delay_ms)  # pybind11: int only
            except Exception:  # noqa: BLE001
                pass

    def _build(self) -> None:
        if self._ap_failed:
            return
        try:
            from pywebrtc_audio import AudioProcessor  # optional runtime dep

            factory = AudioProcessor
            args = dict(
                sample_rate=self._near_rate,
                num_channels=1,
                echo_cancellation=True,
                noise_suppression=True,
                # HP filter is applied automatically with AEC (Chrome behavior).
                high_pass_filter=True,
                # No AGC2: adaptive gain can distort quiet speech and pump
                # noise. Gain stays a user-controlled mic_gain setting.
                auto_gain_control=False,
                ns_level=self._ns_level,
                stream_delay_ms=int(self._stream_delay_ms),  # pybind11: int only
            )
            if self._isolated:
                from .native_audio import IsolatedAudioProcessor
                self._ap = IsolatedAudioProcessor(factory, **args)
            else:
                self._ap = factory(**args)
        except Exception as exc:  # noqa: BLE001 - optional dependency
            self._ap = None
            self._ap_failed = True
            self._failure_reason = f"pywebrtc-audio unavailable ({exc})"
            log.warning("AEC unavailable — echo guard downgrades to half-duplex: %s", exc)

    # -- data path ---------------------------------------------------------
    def process(self, near: bytes, capture_time: Optional[float]) -> bytes:
        """Remove the speaker's echo from a mic block (int16, near_rate).

        The far reference is sliced from the render history shifted back by
        ``delay_ms`` — the exact window whose echo lands in this capture
        block. AEC3 then only absorbs residual clock jitter.
        """
        if self._mode != AEC_MODE or self._ap is None or not near or self.calibrating:
            return near
        if capture_time is None:
            capture_time = time.monotonic()
        duration = len(near) / (2 * self._near_rate)
        delay_s = self.delay_ms / 1000.0
        far = self._far.window(capture_time - duration - delay_s, capture_time - delay_s)
        if self._far_rate != self._near_rate:
            far = _resample_int16(far, self._far_rate, self._near_rate)
        if len(far) < len(near):
            far += b"\x00" * (len(near) - len(far))
        elif len(far) > len(near):
            far = far[: len(near)]
        near_arr = np.frombuffer(near, dtype=np.int16)
        far_arr = np.frombuffer(far, dtype=np.int16)
        try:
            out = self._ap.process(near_arr, far_arr)
        except Exception as exc:  # noqa: BLE001 - fall back, never drop audio
            self._retired_ap = self._ap
            self._ap = None
            self._ap_failed = True
            self._failure_reason = f"AEC processing failed ({exc})"
            from .faults import report
            report('audio','native_aec_failed',exc)
            return bytes(len(near)) if self._isolated else near
        return np.asarray(out, dtype=np.int16).tobytes()

    def reset(self) -> None:
        """Clear AEC filter/noise state (after interruptions or reconnects)."""
        if self._ap is not None:
            try:
                self._ap.reset()
            except Exception:  # noqa: BLE001
                pass

    def close(self):
        processors=(self._ap,self._retired_ap)
        self._ap=None
        self._retired_ap=None
        for processor in processors:
            if processor is not None and hasattr(processor,'close'):
                processor.close()



class HalfDuplexGate:
    """Blocks microphone transmission while the speaker is playing, plus a
    short tail after playback ends. This is the safety fallback when AEC is
    unavailable — it is NOT echo cancellation: the user cannot barge in by
    voice during playback (Stop and typed text still work)."""

    def __init__(self, tail_ms: float = 350.0) -> None:
        self.tail_ms = max(0.0, float(tail_ms))
        self._until = 0.0

    def update(self, playing: bool, now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        if playing:
            self._until = now + self.tail_ms / 1000.0

    def blocked(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        return now < self._until

    def reset(self) -> None:
        self._until = 0.0


class EchoCalibrator:
    """Measures the echo path delay at startup.

    Plays a short, soft broadband noise burst through the speaker, captures
    the RAW microphone signal (the processor is bypassed while calibrating)
    and cross-correlates the rendered reference against the capture. The
    measured lag is the echo path delay: on real hardware this machine
    measures ~660 ms — far beyond AEC3's own estimation range, which is why
    the reference window must be pre-shifted by exactly this amount.

    All I/O goes through injected callables, so this class is testable
    without sounddevice.
    """

    def __init__(
        self,
        far_tap: FarEndTap,
        read_mic,          # () -> bytes (blocking, raises queue.Empty on timeout)
        write_speaker,     # (bytes) -> None
        *,
        near_rate: int = DEFAULT_NEAR_RATE,
        far_rate: int = DEFAULT_FAR_RATE,
        duration_s: float = 1.6,
        amplitude: float = 0.75,
        min_confidence: float = 0.03,
        min_near_rms: float = 80.0,
        clock=time.monotonic,  # injectable for tests
    ) -> None:
        self._far = far_tap
        self._read_mic = read_mic
        self._write_speaker = write_speaker
        self._near_rate = int(near_rate)
        self._far_rate = int(far_rate)
        self._duration = float(duration_s)
        self._amplitude = float(amplitude)
        self._min_confidence = float(min_confidence)
        self._min_near_rms = float(min_near_rms)
        self._clock = clock
        # Calibration signal: a swept tone (300 -> 1800 Hz), NOT white noise.
        # Laptop mic arrays run their own noise suppression, which eats
        # broadband noise bursts (captured RMS collapsed to ~25); a tonal
        # sweep passes through (captured RMS ~2500) and still has a sharp
        # cross-correlation peak for delay estimation.
        n = int(self._duration * self._far_rate)
        t = np.arange(n) / self._far_rate
        f = 300.0 + (1800.0 - 300.0) * (t / self._duration)
        phase = 2 * math.pi * np.cumsum(f) / self._far_rate
        self._burst = (np.sin(phase) * self._amplitude * 32767).astype(np.int16)

    def measure(self) -> Optional[float]:
        """Return the echo path delay in ms, or None if it can't be measured."""
        t_start = self._clock()
        self._write_speaker(self._burst.tobytes())
        chunks: list[bytes] = []
        deadline = t_start + self._duration + 1.2
        while self._clock() < deadline:
            try:
                chunks.append(self._read_mic(timeout=0.2))
            except Exception:  # noqa: BLE001 - queue.Empty or stopped stream
                pass
        near = np.frombuffer(b"".join(chunks), dtype=np.int16)
        far = np.frombuffer(
            _resample_int16(
                self._far.window(t_start - 0.3, self._clock()),
                self._far_rate,
                self._near_rate,
            ),
            dtype=np.int16,
        )
        near_rms = float(np.sqrt(np.mean(near.astype(np.float32) ** 2))) if near.size else 0.0
        log.debug(
            "echo calibration: near=%d samples (rms %.0f), far=%d samples",
            near.size, near_rms, far.size,
        )
        if near_rms < self._min_near_rms:
            return None
        lag_ms, confidence = cross_correlation_lag_ms(near, far, self._near_rate)
        log.debug("echo calibration: lag=%.1f ms confidence=%.3f", lag_ms, confidence)
        if confidence < self._min_confidence or not (MIN_DELAY_MS <= lag_ms <= MAX_DELAY_MS):
            return None
        return lag_ms
