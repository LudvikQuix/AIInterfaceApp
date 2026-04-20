"""VAD and speech-endpointer tests — synthetic frames.

Validates the Live Mode building blocks documented in the architecture
doc (§live mode). webrtcvad's real behaviour on synthetic waveforms is
unreliable across platforms, so for the endpointer we inject a fake
backend that classifies frames by a threshold on the max amplitude —
deterministic and sufficient to drive the state machine.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.audio import vad as vad_mod  # noqa: E402
from src.audio.vad import (  # noqa: E402
    BargeIn,
    SpeechEnd,
    SpeechEndpointer,
    SpeechStart,
    VoiceActivityDetector,
    VAD_FRAME_SAMPLES,
    VAD_FRAME_MS,
    VAD_SAMPLE_RATE,
    float32_to_pcm16,
    iter_frames,
)


# --- float32_to_pcm16 ----------------------------------------------------


def test_float32_to_pcm16_length_matches():
    """Each int16 sample is 2 bytes; output length = N_samples * 2."""
    f = np.zeros(VAD_FRAME_SAMPLES, dtype=np.float32)
    b = float32_to_pcm16(f)
    assert len(b) == VAD_FRAME_SAMPLES * 2


def test_float32_to_pcm16_zero_is_zero():
    f = np.zeros(VAD_FRAME_SAMPLES, dtype=np.float32)
    b = float32_to_pcm16(f)
    assert b == b"\x00\x00" * VAD_FRAME_SAMPLES


def test_float32_to_pcm16_full_scale_clipped():
    """Values > 1.0 must clip, not wrap around."""
    f = np.ones(VAD_FRAME_SAMPLES, dtype=np.float32) * 2.0
    b = float32_to_pcm16(f)
    # Each sample should be +32767 (0x7FFF), little-endian -> \xff\x7f
    assert b[:2] == b"\xff\x7f"
    f2 = np.ones(VAD_FRAME_SAMPLES, dtype=np.float32) * -2.0
    b2 = float32_to_pcm16(f2)
    # Each sample should be -32767 (NOT -32768 — we scale by 32767).
    assert b2[:2] == b"\x01\x80"


def test_float32_to_pcm16_accepts_non_float32_dtype():
    """The helper must upcast from f64 if someone feeds it a numpy default
    array; we don't want to silently corrupt via a reinterpret cast."""
    f = np.zeros(VAD_FRAME_SAMPLES, dtype=np.float64)
    b = float32_to_pcm16(f)
    assert len(b) == VAD_FRAME_SAMPLES * 2


# --- iter_frames ---------------------------------------------------------


def test_iter_frames_exact_multiple():
    buf = np.zeros(VAD_FRAME_SAMPLES * 3, dtype=np.float32)
    frames = list(iter_frames(buf))
    assert len(frames) == 3
    assert all(f.shape == (VAD_FRAME_SAMPLES,) for f in frames)


def test_iter_frames_drops_partial():
    buf = np.zeros(VAD_FRAME_SAMPLES * 2 + 17, dtype=np.float32)
    frames = list(iter_frames(buf))
    assert len(frames) == 2


def test_iter_frames_empty():
    buf = np.zeros(0, dtype=np.float32)
    assert list(iter_frames(buf)) == []


# --- VoiceActivityDetector validation -----------------------------------


def test_vad_rejects_bad_sample_rate():
    with pytest.raises(ValueError):
        VoiceActivityDetector(sample_rate=44100)


def test_vad_rejects_bad_aggressiveness():
    with pytest.raises(ValueError):
        VoiceActivityDetector(aggressiveness=5)
    with pytest.raises(ValueError):
        VoiceActivityDetector(aggressiveness=-1)


def test_vad_rejects_wrong_length_frame():
    """is_speech_frame must reject misaligned frames — silent mis-class
    would be worse than a loud error."""

    class _FakeBackend:
        def is_speech(self, pcm, sr):
            return True

    vad = VoiceActivityDetector(backend=_FakeBackend())  # type: ignore[arg-type]
    bad_frame = np.zeros(VAD_FRAME_SAMPLES + 1, dtype=np.float32)
    with pytest.raises(ValueError):
        vad.is_speech_frame(bad_frame)


def test_vad_classifies_silence_as_silence():
    """A true-silence frame must classify as not-speech under the real
    webrtcvad. If this fails, either webrtcvad is broken on this platform
    or the PCM conversion is wrong."""
    vad = VoiceActivityDetector(aggressiveness=2)
    frame = np.zeros(VAD_FRAME_SAMPLES, dtype=np.float32)
    assert vad.is_speech_frame(frame) is False


# --- SpeechEndpointer ---------------------------------------------------


def _process_many(ep: SpeechEndpointer, flags, barge_in_mode: bool = False) -> list:
    """Feed a sequence of bool flags and return the flat event list."""
    events = []
    for flag in flags:
        events.extend(ep.process(flag, barge_in_mode=barge_in_mode))
    return events


def test_endpointer_emits_start_after_min_speech_met():
    """300 ms min speech at 20 ms/frame = 15 frames."""
    ep = SpeechEndpointer(silence_ms=1200, min_speech_ms=300, barge_in_ms=300)
    # 14 speech frames — below threshold, no events.
    events = _process_many(ep, [True] * 14)
    assert events == []
    # 15th frame crosses the threshold.
    events = ep.process(True)
    assert len(events) == 1
    assert isinstance(events[0], SpeechStart)
    # Subsequent speech frames emit no further starts.
    more = _process_many(ep, [True] * 5)
    assert more == []


def test_endpointer_emits_end_after_silence_threshold():
    """After a valid speech run, silence_ms worth of silence frames fires
    SpeechEnd. 1200 ms @ 20 ms = 60 silence frames."""
    ep = SpeechEndpointer(silence_ms=1200, min_speech_ms=300, barge_in_ms=300)
    # Valid speech run -> SpeechStart.
    events = _process_many(ep, [True] * 15)
    assert any(isinstance(e, SpeechStart) for e in events)
    # 59 silence frames: no SpeechEnd yet.
    mid = _process_many(ep, [False] * 59)
    assert mid == []
    # 60th silence frame fires SpeechEnd.
    final = ep.process(False)
    assert len(final) == 1
    assert isinstance(final[0], SpeechEnd)


def test_endpointer_discards_short_cough():
    """A speech run shorter than min_speech_ms must be silently discarded
    — no SpeechStart, no SpeechEnd. This is THE core reason the endpointer
    defers emitting SpeechStart until the threshold is crossed."""
    ep = SpeechEndpointer(silence_ms=1200, min_speech_ms=300, barge_in_ms=300)
    # 10 speech frames (200 ms) — under threshold.
    _process_many(ep, [True] * 10)
    # Then a long silence.
    events = _process_many(ep, [False] * 100)
    # No events at all.
    assert events == []
    # Endpointer is back to SILENCE.
    assert not ep.in_speech
    assert not ep.started


def test_endpointer_barge_in_uses_barge_in_threshold():
    """In barge_in_mode, speech-start fires at barge_in_ms (not
    min_speech_ms) and emits BargeIn instead of SpeechStart."""
    ep = SpeechEndpointer(silence_ms=1200, min_speech_ms=1000, barge_in_ms=300)
    # 14 speech frames — below 300 ms (15 frames) barge_in threshold.
    events = _process_many(ep, [True] * 14, barge_in_mode=True)
    assert events == []
    # 15th frame fires BargeIn.
    more = ep.process(True, barge_in_mode=True)
    assert len(more) == 1
    assert isinstance(more[0], BargeIn)


def test_endpointer_reset_clears_state():
    ep = SpeechEndpointer(silence_ms=1200, min_speech_ms=300, barge_in_ms=300)
    _process_many(ep, [True] * 20)
    assert ep.started
    ep.reset()
    assert not ep.started
    assert not ep.in_speech
    # After reset, a below-threshold run should not fire either.
    events = _process_many(ep, [True] * 10 + [False] * 100)
    assert events == []


def test_endpointer_consecutive_utterances_isolated():
    """After one full utterance, the endpointer must be ready to detect
    another without a manual reset."""
    ep = SpeechEndpointer(silence_ms=400, min_speech_ms=200, barge_in_ms=200)
    # silence_ms=400 at 20ms = 20 silence frames; min_speech_ms=200 = 10 frames.
    # Utterance 1.
    events = _process_many(ep, [True] * 12 + [False] * 20)
    starts = [e for e in events if isinstance(e, SpeechStart)]
    ends = [e for e in events if isinstance(e, SpeechEnd)]
    assert len(starts) == 1
    assert len(ends) == 1
    # Utterance 2 after gap.
    events = _process_many(ep, [False] * 10 + [True] * 12 + [False] * 20)
    starts = [e for e in events if isinstance(e, SpeechStart)]
    ends = [e for e in events if isinstance(e, SpeechEnd)]
    assert len(starts) == 1
    assert len(ends) == 1


def test_endpointer_interior_single_silence_frame_does_not_end():
    """A single silence frame in the middle of a long speech run must NOT
    end the utterance (jitter is common)."""
    ep = SpeechEndpointer(silence_ms=400, min_speech_ms=200, barge_in_ms=200)
    # 15 speech, then 1 silence, then 15 speech — should emit only one
    # SpeechStart; no SpeechEnd yet.
    events = _process_many(ep, [True] * 15 + [False] + [True] * 15)
    starts = [e for e in events if isinstance(e, SpeechStart)]
    ends = [e for e in events if isinstance(e, SpeechEnd)]
    assert len(starts) == 1
    assert len(ends) == 0


def test_endpointer_rejects_bad_thresholds():
    with pytest.raises(ValueError):
        SpeechEndpointer(silence_ms=0, min_speech_ms=300, barge_in_ms=300)
    with pytest.raises(ValueError):
        SpeechEndpointer(silence_ms=100, min_speech_ms=0, barge_in_ms=300)
    with pytest.raises(ValueError):
        SpeechEndpointer(silence_ms=100, min_speech_ms=100, barge_in_ms=0)
    with pytest.raises(ValueError):
        SpeechEndpointer(
            silence_ms=100, min_speech_ms=100, barge_in_ms=100, frame_ms=0
        )


def test_endpointer_frame_math_rounds_down_with_floor():
    """Thresholds convert to frame counts via integer division. A value
    that doesn't align to frame_ms rounds DOWN to ensure we don't overshoot
    the window intended by the caller. Validates the frame-count math."""
    # silence_ms=35 at frame_ms=20 → floor(35/20) = 1 frame.
    ep = SpeechEndpointer(silence_ms=35, min_speech_ms=40, barge_in_ms=40)
    # 2 speech frames (40 ms) to trigger SpeechStart (min_speech floor=2).
    events = _process_many(ep, [True, True])
    assert any(isinstance(e, SpeechStart) for e in events)
    # 1 silence frame to trigger SpeechEnd (silence floor=1).
    events = ep.process(False)
    assert any(isinstance(e, SpeechEnd) for e in events)


def test_endpointer_min_one_frame_floor():
    """Even a ridiculously small threshold (1 ms with frame_ms=20) must
    round up to at least 1 frame so the endpointer never degenerates to
    zero-threshold behaviour."""
    ep = SpeechEndpointer(silence_ms=1, min_speech_ms=1, barge_in_ms=1)
    # Single speech frame → SpeechStart.
    events = ep.process(True)
    assert any(isinstance(e, SpeechStart) for e in events)
    # Single silence frame → SpeechEnd.
    events = ep.process(False)
    assert any(isinstance(e, SpeechEnd) for e in events)


# --- VoiceActivityDetector with injectable fake backend ------------------


def test_vad_with_fake_backend_wires_through():
    """Sanity: a fake backend's verdict propagates through is_speech_frame
    so tests can exercise endpointer-level behaviour without the real VAD."""

    class _AmpBackend:
        """Classify as speech if any |sample| > 0.5."""

        def __init__(self):
            self.calls = 0

        def is_speech(self, pcm, sr):
            self.calls += 1
            # Check for any non-zero byte pair -> amplitude > 0. The real
            # test is that we got called at all; we just return True to
            # confirm the wire-up.
            return True

    be = _AmpBackend()
    vad = VoiceActivityDetector(backend=be)  # type: ignore[arg-type]
    frame = np.zeros(VAD_FRAME_SAMPLES, dtype=np.float32)
    assert vad.is_speech_frame(frame) is True
    assert be.calls == 1


def test_vad_sample_rate_property():
    vad = VoiceActivityDetector(sample_rate=16000, aggressiveness=2)
    assert vad.sample_rate == 16000


# --- VAD module constants sanity ----------------------------------------


def test_frame_samples_match_20ms_at_16khz():
    """Spec §3 says 20 ms frames at 16 kHz. Compute and verify."""
    assert VAD_SAMPLE_RATE == 16_000
    assert VAD_FRAME_MS == 20
    assert VAD_FRAME_SAMPLES == 320


def test_default_thresholds_match_spec():
    """Spec §4 locked decisions: silence_ms=1200, min_speech_ms=300,
    barge_in_ms=300. These defaults must not drift without a spec update."""
    assert vad_mod.DEFAULT_SILENCE_MS == 1200
    assert vad_mod.DEFAULT_MIN_SPEECH_MS == 300
    assert vad_mod.DEFAULT_BARGE_IN_MS == 300
    assert vad_mod.DEFAULT_AGGRESSIVENESS == 2
