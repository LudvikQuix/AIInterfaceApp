"""Boot smoke test — main.py assembles and reaches idle.

Validates the task requirement: "`py -3.12 main.py` boot-to-idle (patch
`Tk.mainloop` or use a timeout)." We patch heavy real-world side effects
(STT model load, SAPI init, Claude SDK connect) so the test runs offline
and deterministically.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_main_boot_to_idle_with_patched_dependencies():
    """Validates architecture §7: main.py builds recorder/STT/TTS/Claude,
    constructs AppWindow, runs mainloop once, cleans up. We patch:
      - customtkinter's root `mainloop` to return immediately.
      - SapiTTS.start/stop to be no-ops (no COM init on test host).
      - WhisperSTT.preload to be a no-op (no model download).
      - ClaudeClient (entire class) so no SDK loop thread is spawned.
      - MicRecorder.device_available returns False (offline host has no mic
        reliably; we just need to boot).
    Success criterion: main() returns without raising.
    """
    import main as main_mod

    # Patch the class-level methods BEFORE main.main() runs so the
    # substitutions take effect when main constructs instances.
    with patch("customtkinter.CTk.mainloop", lambda self: None), \
         patch("src.tts.sapi_tts.SapiTTS.start", lambda self: None), \
         patch("src.tts.sapi_tts.SapiTTS.stop", lambda self: None), \
         patch("src.stt.whisper_stt.WhisperSTT.preload", lambda self: None), \
         patch("src.llm.claude_client.ClaudeClient.close", lambda self: None), \
         patch("src.llm.claude_client.ClaudeClient._ensure_started",
               lambda self: None), \
         patch("src.audio.recorder.MicRecorder.device_available",
               lambda self: False):
        # Should not raise.
        main_mod.main()


def test_main_warns_when_claude_cli_missing(caplog):
    """Validates spec §7.6 / architecture §1.1: main.py must emit a warning
    at launch if the `claude` CLI is not on PATH. The warning text should
    mention that Claude Code authentication is needed."""
    import main as main_mod
    import logging

    with patch("shutil.which", return_value=None), \
         patch("customtkinter.CTk.mainloop", lambda self: None), \
         patch("src.tts.sapi_tts.SapiTTS.start", lambda self: None), \
         patch("src.tts.sapi_tts.SapiTTS.stop", lambda self: None), \
         patch("src.stt.whisper_stt.WhisperSTT.preload", lambda self: None), \
         patch("src.llm.claude_client.ClaudeClient.close", lambda self: None), \
         patch("src.llm.claude_client.ClaudeClient._ensure_started",
               lambda self: None), \
         patch("src.audio.recorder.MicRecorder.device_available",
               lambda self: False):
        with caplog.at_level(logging.WARNING):
            main_mod.main()
    warning_texts = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("claude" in t.lower() for t in warning_texts), (
        f"Expected a warning mentioning `claude` CLI; got: {warning_texts!r}"
    )


def test_main_does_not_warn_when_claude_cli_present(caplog):
    """Validates architecture §1.1: when `claude` is on PATH, main.py must
    NOT emit the warning. (Negative confirmation.)"""
    import main as main_mod
    import logging

    with patch("shutil.which", return_value=r"C:\fake\claude.exe"), \
         patch("customtkinter.CTk.mainloop", lambda self: None), \
         patch("src.tts.sapi_tts.SapiTTS.start", lambda self: None), \
         patch("src.tts.sapi_tts.SapiTTS.stop", lambda self: None), \
         patch("src.stt.whisper_stt.WhisperSTT.preload", lambda self: None), \
         patch("src.llm.claude_client.ClaudeClient.close", lambda self: None), \
         patch("src.llm.claude_client.ClaudeClient._ensure_started",
               lambda self: None), \
         patch("src.audio.recorder.MicRecorder.device_available",
               lambda self: False):
        with caplog.at_level(logging.WARNING):
            main_mod.main()
    warning_texts = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert not any("claude" in t.lower() and "not found" in t.lower()
                   for t in warning_texts)
