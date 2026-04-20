from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.execute_handler import (  # noqa: E402
    Cancelled,
    ConfirmPending,
    Executed,
    ExecuteHandler,
    NoOp,
    Rejected,
    slugify,
)


def test_slugify_basic():
    assert slugify("Voice Chat") == "voice-chat"
    assert slugify("Voice   Chat!!!") == "voice-chat"
    assert slugify("---voice---") == "voice"


def test_slugify_empty_and_junk():
    assert slugify("") == "untitled"
    assert slugify(None) == "untitled"
    assert slugify("!!!---???") == "untitled"
    assert slugify("   ") == "untitled"


def test_slugify_unicode_collapses():
    # Accented chars are non-[a-z0-9]; they collapse to dashes and get
    # stripped if trailing. "café" -> "caf".
    assert slugify("café") == "caf"
    # Mid-string accented chars collapse to a single dash.
    assert slugify("café latte") == "caf-latte"
    # Must remain lowercase ASCII alnum + dashes only.
    out = slugify("Voice — Chat")
    assert all(c.islower() or c.isdigit() or c == "-" for c in out)


def test_noop_when_idle(tmp_path):
    h = ExecuteHandler(base_dir=tmp_path)
    r = h.handle(None, None, "b", "p", [])
    assert isinstance(r, NoOp)
    assert h.pending_confirm is False


def test_confirm_sets_flag(tmp_path):
    h = ExecuteHandler(base_dir=tmp_path)
    r = h.handle("confirm_execute", None, "b", "p", [])
    assert isinstance(r, ConfirmPending)
    assert h.pending_confirm is True


def test_execute_without_confirm_rejected(tmp_path):
    h = ExecuteHandler(base_dir=tmp_path)
    r = h.handle("execute", "My App", "b", "p", [])
    assert isinstance(r, Rejected)
    # No directory created.
    assert list(tmp_path.iterdir()) == []


def test_execute_writes_files(tmp_path):
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b1", "p1", [])
    history = [
        {"role": "user", "content": "Hi"},
        {
            "role": "assistant",
            "content": json.dumps(
                {
                    "spoken_reply": "Hello.",
                    "brief": "b1",
                    "generated_prompt": "p1",
                }
            ),
        },
    ]
    r = h.handle("execute", "My Idea", "# brief", "# prompt", history)
    assert isinstance(r, Executed)
    assert r.slug == "my-idea"
    assert r.path.is_dir()
    assert (r.path / "brief.md").read_text(encoding="utf-8") == "# brief"
    assert (r.path / "prompt.md").read_text(encoding="utf-8") == "# prompt"
    transcript = (r.path / "transcript.md").read_text(encoding="utf-8")
    assert "# Transcript — my-idea" in transcript
    assert "## You" in transcript
    assert "Hi" in transcript
    assert "## Claude" in transcript
    assert "Hello." in transcript
    assert h.pending_confirm is False


def test_cancel_after_confirm(tmp_path):
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b", "p", [])
    assert h.pending_confirm is True
    r = h.handle(None, None, "b", "p", [])
    assert isinstance(r, Cancelled)
    assert h.pending_confirm is False


def test_collision_suffix(tmp_path):
    h = ExecuteHandler(base_dir=tmp_path)
    # First execute
    h.handle("confirm_execute", None, "b", "p", [])
    r1 = h.handle("execute", "Thing", "b", "p", [])
    assert isinstance(r1, Executed)
    assert r1.slug == "thing"
    # Second with same name → -2
    h.handle("confirm_execute", None, "b", "p", [])
    r2 = h.handle("execute", "Thing", "b", "p", [])
    assert isinstance(r2, Executed)
    assert r2.slug == "thing-2"
    # Third → -3
    h.handle("confirm_execute", None, "b", "p", [])
    r3 = h.handle("execute", "Thing", "b", "p", [])
    assert isinstance(r3, Executed)
    assert r3.slug == "thing-3"


def test_empty_name_falls_back_to_untitled(tmp_path):
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b", "p", [])
    r = h.handle("execute", "!!!", "b", "p", [])
    assert isinstance(r, Executed)
    assert r.slug == "untitled"


def test_state_change_callback(tmp_path):
    events = []

    def cb(v: bool) -> None:
        events.append(v)

    h = ExecuteHandler(base_dir=tmp_path, on_state_change=cb)
    h.handle("confirm_execute", None, "b", "p", [])
    h.handle(None, None, "b", "p", [])
    assert events == [True, False]


def test_unknown_action_rejected(tmp_path):
    h = ExecuteHandler(base_dir=tmp_path)
    r = h.handle("blah", None, "b", "p", [])
    assert isinstance(r, Rejected)
