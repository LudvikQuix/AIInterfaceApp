"""Voice Activity Detection + speech endpointing for Live Mode.

Pure logic — no audio I/O. The recorder module feeds us float32 frames; we
convert them to the PCM16 format webrtcvad expects and classify each frame
as speech or silence. A small state machine on top of that turns the frame
classifications into higher-level events:

  - `SpeechStart()` — fired the first time we observe speech after silence.
  - `SpeechEnd()` — fired when a run of silence (≥ silence_ms) follows
    speech. The run-of-speech must have lasted ≥ min_speech_ms, otherwise
    it's discarded as a cough / pop and no events are emitted.
  - `BargeIn()`  — fired when speech during TTS lasts ≥ barge_in_ms.
    (Different name from SpeechStart so the session orchestrator can
    distinguish "user is speaking in LIVE_IDLE" from "user is speaking
    during TTS playback".)

Design notes:
  - webrtcvad operates on 20 ms or 30 ms frames at 8, 16, 32, or 48 kHz
    linear PCM (int16, mono). Our pipeline runs at 16 kHz mono float32, so
    we use 20 ms frames (= 320 samples) and convert float32 → int16 per
    frame (`float32_to_pcm16`).
  - Aggressiveness is 0–3. Default 2 per spec §9 requirement.
  - Thresholds are specified in milliseconds by the caller and converted
    to frame counts internally so we don't carry float arithmetic through
    hot paths.
  - The detector is stateful but purely synchronous. The recorder is
    responsible for running it on whatever thread makes sense (typically a
    dedicated consumer thread — not the PortAudio callback thread).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator, List, Optional

import numpy as np


# Audio format constants — must match MicRecorder's format exactly so we
# don't silently mis-classify mis-aligned audio.
VAD_SAMPLE_RATE = 16_000
VAD_FRAME_MS = 20
VAD_FRAME_SAMPLES = VAD_SAMPLE_RATE * VAD_FRAME_MS // 1000  # 320
VAD_FRAME_BYTES = VAD_FRAME_SAMPLES * 2  # int16 = 2 bytes per sample

# Defaults per spec locked decisions §4. Overridable via env by main.py.
DEFAULT_AGGRESSIVENESS = 2
DEFAULT_SILENCE_MS = 1200
DEFAULT_MIN_SPEECH_MS = 300
DEFAULT_BARGE_IN_MS = 300


def is_available() -> bool:
    """Cheap startup probe — True if the webrtcvad module imports.

    The session only builds a VoiceActivityDetector on first live-mode
    engagement, so the app starts fine without webrtcvad. The UI uses
    this to pre-emptively disable the Live segment if the wheel is
    missing rather than waiting for the first engage-and-crash.
    """
    try:
        import webrtcvad  # noqa: F401
        return True
    except Exception:
        return False


@dataclass(frozen=True)
class SpeechStart:
    """Endpointer observed the onset of speech (LIVE_IDLE → LISTENING)."""


@dataclass(frozen=True)
class SpeechEnd:
    """Endpointer observed enough trailing silence after a valid speech
    segment to treat it as a complete utterance."""


@dataclass(frozen=True)
class BargeIn:
    """User spoke long enough (≥ barge_in_ms) during TTS playback to
    warrant interrupting Claude."""


VadEvent = SpeechStart | SpeechEnd | BargeIn


def float32_to_pcm16(frame: np.ndarray) -> bytes:
    """Convert a float32 mono frame in [-1.0, 1.0] to little-endian int16 bytes.

    Values outside the clipping range are clamped — webrtcvad will happily
    accept any int16 but loud overdrive can skew its voice detector. A hard
    clip is both correct and cheap.
    """
    if frame.dtype != np.float32:
        frame = frame.astype(np.float32, copy=False)
    # np.clip + scaling + cast is the standard float→PCM16 pipeline.
    clipped = np.clip(frame, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype(np.int16)
    return pcm.tobytes()


class _VadBackend:
    """Thin wrapper over `webrtcvad.Vad` that accepts PCM16 bytes.

    Separated so tests can inject a fake that classifies by amplitude
    instead of requiring the real VAD (which can't be driven reliably by
    synthetic waveforms on all platforms).
    """

    def __init__(self, aggressiveness: int) -> None:
        import webrtcvad  # lazy: keeps import error localized if the wheel is missing
        self._vad = webrtcvad.Vad(aggressiveness)

    def is_speech(self, pcm16_frame: bytes, sample_rate: int) -> bool:
        return bool(self._vad.is_speech(pcm16_frame, sample_rate))


class VoiceActivityDetector:
    """Classifies a single PCM16 frame as speech or silence.

    This is a paper-thin wrapper but lets us keep construction and frame
    classification separate, and lets tests supply a fake backend that
    behaves deterministically for synthetic audio.
    """

    def __init__(
        self,
        aggressiveness: int = DEFAULT_AGGRESSIVENESS,
        sample_rate: int = VAD_SAMPLE_RATE,
        backend: Optional[_VadBackend] = None,
    ) -> None:
        if sample_rate not in (8_000, 16_000, 32_000, 48_000):
            raise ValueError(
                f"VAD sample rate must be 8/16/32/48 kHz, got {sample_rate}"
            )
        if not 0 <= aggressiveness <= 3:
            raise ValueError(
                f"VAD aggressiveness must be 0..3, got {aggressiveness}"
            )
        self._sample_rate = sample_rate
        self._backend = backend or _VadBackend(aggressiveness)

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    def is_speech_frame(self, frame: np.ndarray) -> bool:
        """Classify a single float32 frame.

        Frame must be exactly VAD_FRAME_SAMPLES long. Any other length is a
        programming error (the recorder's frame blocker is responsible for
        providing aligned frames).
        """
        if frame.shape[0] != VAD_FRAME_SAMPLES:
            raise ValueError(
                f"VAD frame length mismatch: got {frame.shape[0]}, "
                f"expected {VAD_FRAME_SAMPLES} samples (20 ms @ 16 kHz)"
            )
        return self._backend.is_speech(
            float32_to_pcm16(frame), self._sample_rate
        )


class SpeechEndpointer:
    """Turns per-frame speech/silence flags into utterance-level events.

    State machine (internal):
      SILENCE ── frame is_speech? no ─> SILENCE
      SILENCE ── frame is_speech? yes ─> SPEAKING (emit SpeechStart)
      SPEAKING ── frame is_speech? yes ─> SPEAKING
      SPEAKING ── frame is_speech? no, silence_run < silence_frames ─> SPEAKING
      SPEAKING ── frame is_speech? no, silence_run ≥ silence_frames ─>
        if speech_duration_frames ≥ min_speech_frames:
          SILENCE (emit SpeechEnd)
        else:
          SILENCE (discard — too short, no events emitted at all —
          the SpeechStart emitted earlier is retracted via the `reset()`
          path described below.)

    Spec says min_speech_ms "filters coughs" — we implement that by
    committing the SpeechStart only after the speech run has lasted long
    enough. Before that commitment the endpointer is in a "tentative
    speaking" state internally; no event is emitted yet. Once the run
    crosses min_speech_ms, SpeechStart fires. This way the caller never
    gets a spurious start/end pair for a cough.

    Barge-in mode is identical to normal endpointing except a BargeIn
    event is emitted once the speech run crosses barge_in_frames. The
    session orchestrator switches the endpointer to barge-in mode while
    TTS is playing, then switches back.
    """

    def __init__(
        self,
        silence_ms: int = DEFAULT_SILENCE_MS,
        min_speech_ms: int = DEFAULT_MIN_SPEECH_MS,
        barge_in_ms: int = DEFAULT_BARGE_IN_MS,
        frame_ms: int = VAD_FRAME_MS,
    ) -> None:
        if frame_ms <= 0:
            raise ValueError("frame_ms must be positive")
        if silence_ms <= 0 or min_speech_ms <= 0 or barge_in_ms <= 0:
            raise ValueError("endpointer thresholds must be positive")
        self._frame_ms = frame_ms
        self._silence_frames = max(1, silence_ms // frame_ms)
        self._min_speech_frames = max(1, min_speech_ms // frame_ms)
        self._barge_in_frames = max(1, barge_in_ms // frame_ms)
        self.reset()

    def reset(self) -> None:
        """Reset to SILENCE, no pending speech. Call on mode switches."""
        self._in_speech = False
        self._speech_frames = 0  # consecutive speech frames in current run
        self._silence_frames_since_speech = 0  # silence frames following speech
        self._start_emitted = False  # whether SpeechStart was emitted for this run

    def process(self, is_speech: bool, barge_in_mode: bool = False) -> List[VadEvent]:
        """Consume one frame's verdict; return any events that fire.

        barge_in_mode=True routes the start-of-speech threshold through
        barge_in_frames instead of min_speech_frames, and emits BargeIn in
        lieu of SpeechStart.
        """
        events: List[VadEvent] = []
        if is_speech:
            self._speech_frames += 1
            self._silence_frames_since_speech = 0
            if not self._in_speech:
                self._in_speech = True
            start_threshold = (
                self._barge_in_frames if barge_in_mode else self._min_speech_frames
            )
            if self._speech_frames >= start_threshold and not self._start_emitted:
                self._start_emitted = True
                events.append(BargeIn() if barge_in_mode else SpeechStart())
            return events

        # silence frame
        if self._in_speech:
            self._silence_frames_since_speech += 1
            if self._silence_frames_since_speech >= self._silence_frames:
                # End of the speech run. Fire SpeechEnd only if we had
                # emitted a SpeechStart for this run (otherwise the whole
                # run was below min_speech_ms and counted as noise).
                if self._start_emitted:
                    events.append(SpeechEnd())
                # Reset state for the next utterance.
                self._in_speech = False
                self._speech_frames = 0
                self._silence_frames_since_speech = 0
                self._start_emitted = False
        return events

    @property
    def in_speech(self) -> bool:
        """Whether the endpointer currently believes speech is ongoing
        (including pre-commit). Useful for debug / logging."""
        return self._in_speech

    @property
    def started(self) -> bool:
        """Whether SpeechStart (or BargeIn) has been emitted for the
        current speech run. False if we're mid-cough under threshold."""
        return self._start_emitted


def iter_frames(buffer: np.ndarray, frame_samples: int = VAD_FRAME_SAMPLES) -> Iterator[np.ndarray]:
    """Split a float32 mono buffer into fixed-size frames.

    Drops any trailing partial frame. Used by the recorder to hand aligned
    frames to the VAD; also handy in tests.
    """
    n_full = buffer.shape[0] // frame_samples
    for i in range(n_full):
        yield buffer[i * frame_samples : (i + 1) * frame_samples]
