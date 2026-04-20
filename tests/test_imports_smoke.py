"""Import smoke tests — every module must import cleanly.

Validates spec §6.9 "Smoke tests" and architecture §7 "import of every
module — PASS". If a module's import raises (e.g., because of a typo, a
missing dep, or a side-effecting constant that fails at import time) this
test will catch it before any other test runs.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


MODULES = [
    "src",
    "src.audio",
    "src.audio.recorder",
    "src.audio.vad",
    "src.core",
    "src.core.execute_handler",
    "src.core.session",
    "src.llm",
    "src.llm.claude_client",
    "src.llm.stream_parser",
    "src.llm.system_prompt",
    "src.stt",
    "src.stt.whisper_stt",
    "src.tts",
    "src.tts.sapi_tts",
    "src.ui",
    "src.ui.app_window",
]


@pytest.mark.parametrize("module_name", MODULES)
def test_module_imports(module_name):
    """Each src module must import without raising."""
    importlib.import_module(module_name)


def test_main_module_imports():
    """main.py imports must succeed (modulo load_dotenv side effects)."""
    # Use import_module on main since it's at repo root.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    mod = importlib.import_module("main")
    # Has the expected entrypoint.
    assert callable(mod.main)
