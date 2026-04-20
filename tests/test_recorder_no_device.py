from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.audio import recorder as recorder_mod  # noqa: E402


def test_device_available_false_when_sounddevice_raises():
    rec = recorder_mod.MicRecorder()
    # Patch check_input_settings to raise.
    if recorder_mod.sd is None:
        # Backend is already missing — device_available should be False.
        assert rec.device_available() is False
        return
    with patch.object(
        recorder_mod.sd, "check_input_settings", side_effect=OSError("no device")
    ):
        assert rec.device_available() is False


def test_start_without_backend_raises():
    rec = recorder_mod.MicRecorder()
    with patch.object(recorder_mod, "sd", None):
        import pytest

        with pytest.raises(RuntimeError):
            rec.start()


def test_stop_without_start_returns_empty():
    rec = recorder_mod.MicRecorder()
    audio = rec.stop()
    assert audio.shape == (0,)
