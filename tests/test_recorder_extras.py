"""Additional recorder coverage — gaps identified during formal validation.

These tests supplement `test_recorder_no_device.py` and exercise:
  - Default sample rate, channels, dtype match spec §7.5.
  - is_recording flag semantics.
  - stop() after a stop is idempotent.
  - Double-start is a no-op (not an error).
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.audio import recorder as recorder_mod  # noqa: E402


def test_default_sample_rate_is_16khz():
    """Validates spec §7.5: "Sample rate: 16 000 Hz (Whisper's native rate
    — no resampling)." """
    assert recorder_mod.SAMPLE_RATE == 16_000
    rec = recorder_mod.MicRecorder()
    assert rec.sample_rate == 16_000


def test_default_channels_is_mono():
    """Validates spec §7.5: "Channels: 1 (mono)." """
    assert recorder_mod.CHANNELS == 1


def test_default_dtype_is_float32():
    """Validates spec §7.5: "Sample format: float32 in [-1.0, 1.0]." """
    assert recorder_mod.DTYPE == "float32"


def test_is_recording_false_initially():
    rec = recorder_mod.MicRecorder()
    assert rec.is_recording is False


def test_stop_twice_is_safe():
    """Stopping without having started must not raise; a second stop after
    an already-stopped recorder is also a no-op."""
    rec = recorder_mod.MicRecorder()
    a1 = rec.stop()
    a2 = rec.stop()
    assert a1.shape == (0,)
    assert a2.shape == (0,)


def test_start_twice_does_not_open_two_streams():
    """Validates recorder.start() guard: calling start twice in a row while
    already recording must not open a second InputStream (which would race
    the first for the device)."""
    if recorder_mod.sd is None:
        # No backend; can't validate.
        return
    rec = recorder_mod.MicRecorder()
    # Patch InputStream so we can count construction calls.
    with patch.object(recorder_mod.sd, "InputStream") as mock_stream:
        instance = MagicMock()
        mock_stream.return_value = instance
        rec.start()
        rec.start()  # second call should be a no-op
        assert mock_stream.call_count == 1


def test_stop_returns_mono_1d_ndarray():
    """Validates spec §7.5: "Passed between modules as a contiguous
    np.ndarray with shape (n_samples,)." The stop() result must be 1-D
    even if chunks came in shaped (frames, 1)."""
    rec = recorder_mod.MicRecorder()
    # Inject some chunks directly into the internal queue.
    rec._chunks.put(np.zeros((160, 1), dtype=np.float32))
    rec._chunks.put(np.ones((160, 1), dtype=np.float32))
    rec._is_recording = True
    # Fake stream so _stream.stop()/.close() succeeds.
    stream = MagicMock()
    rec._stream = stream
    audio = rec.stop()
    assert audio.ndim == 1
    assert audio.dtype == np.float32
    assert audio.shape == (320,)
