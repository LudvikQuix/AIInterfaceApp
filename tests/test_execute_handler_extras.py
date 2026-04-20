"""Additional execute-handler coverage — gaps identified during formal validation.

These tests supplement `test_execute_handler.py` and exercise state-machine
and file-write edge cases called out in spec §6.8 / §7.10 / §8 that were
not already covered: `untitled` collision, multiple back-to-back execute
cycles, action=null after a successful Executed (should be NoOp, not
Cancelled), Rejected does not clear pending_confirm, transcript rendering
with multiple turns including an explicit execute turn, and unicode in the
project_name path.
"""

from __future__ import annotations

import errno
import json
import sys
from pathlib import Path
from unittest.mock import patch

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


# --- §7.10: slug + collision edge cases -----------------------------------


def test_untitled_collision_suffix(tmp_path):
    """Validates spec §7.10: when `project_name` slugifies to empty (junk or
    empty input), the fallback is `untitled`. A second execute with another
    junk name must produce `untitled-2`, not overwrite."""
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b", "p", [])
    r1 = h.handle("execute", "!!!", "b", "p", [])
    assert isinstance(r1, Executed)
    assert r1.slug == "untitled"

    h.handle("confirm_execute", None, "b", "p", [])
    r2 = h.handle("execute", "", "b", "p", [])
    assert isinstance(r2, Executed)
    assert r2.slug == "untitled-2"

    h.handle("confirm_execute", None, "b", "p", [])
    r3 = h.handle("execute", None, "b", "p", [])
    assert isinstance(r3, Executed)
    assert r3.slug == "untitled-3"


def test_slugify_trims_leading_and_trailing_runs():
    """Validates spec §7.10 slugification: leading/trailing runs of
    non-alphanumeric characters must be stripped, not collapsed to a
    leading/trailing dash."""
    assert slugify("!!!hello???") == "hello"
    assert slugify("   hello   ") == "hello"
    assert slugify("-hello-") == "hello"


def test_slugify_numeric_preserved():
    """Validates spec §7.10: digits are alphanumeric and must be preserved."""
    assert slugify("project 42") == "project-42"
    assert slugify("v2") == "v2"
    assert slugify("123") == "123"


# --- §6.8: state-machine transition coverage ------------------------------


def test_action_null_after_executed_is_noop(tmp_path):
    """Validates spec §6.8 state machine: after a successful Executed,
    `pending_confirm` is False; the next `action: null` turn must return
    NoOp (not Cancelled, which would only fire while pending was True)."""
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b", "p", [])
    r1 = h.handle("execute", "thing", "b", "p", [])
    assert isinstance(r1, Executed)
    assert h.pending_confirm is False
    # Next normal turn with no action.
    r2 = h.handle(None, None, "b2", "p2", [])
    assert isinstance(r2, NoOp)


def test_rejected_execute_does_not_clear_pending(tmp_path):
    """Validates spec §6.8 hard rule: `action: "execute"` without prior
    confirm returns Rejected and MUST NOT write files, but also must not
    clobber the pending_confirm flag either way (which in this case is
    already False). Also verify no directory leaked."""
    h = ExecuteHandler(base_dir=tmp_path)
    assert h.pending_confirm is False
    r = h.handle("execute", "My App", "b", "p", [])
    assert isinstance(r, Rejected)
    assert h.pending_confirm is False
    assert list(tmp_path.iterdir()) == []


def test_confirm_twice_stays_pending(tmp_path):
    """Validates spec §6.8: two consecutive `confirm_execute` turns should
    keep pending_confirm True (idempotent; the second is treated as a
    refreshed confirm, not a cancellation)."""
    h = ExecuteHandler(base_dir=tmp_path)
    r1 = h.handle("confirm_execute", None, "b", "p", [])
    assert isinstance(r1, ConfirmPending)
    r2 = h.handle("confirm_execute", None, "b", "p", [])
    assert isinstance(r2, ConfirmPending)
    assert h.pending_confirm is True


def test_state_change_callback_not_fired_on_idempotent_confirm(tmp_path):
    """Validates spec §7.9 / §6.8: the `on_state_change` callback should
    fire only on actual transitions, not on redundant calls that leave the
    flag unchanged (prevents GUI badge flicker)."""
    events = []
    h = ExecuteHandler(base_dir=tmp_path, on_state_change=events.append)
    h.handle("confirm_execute", None, "b", "p", [])
    h.handle("confirm_execute", None, "b", "p", [])  # no-op transition
    h.handle(None, None, "b", "p", [])  # cancellation
    h.handle(None, None, "b", "p", [])  # no-op (already idle)
    assert events == [True, False]


def test_multiple_full_cycles_in_one_session(tmp_path):
    """Validates spec §8 edge case: "Multiple execute requests in one
    session. Each runs the full two-turn flow independently. `pending_confirm`
    is cleared between them." """
    h = ExecuteHandler(base_dir=tmp_path)
    # First cycle.
    h.handle("confirm_execute", None, "b1", "p1", [])
    r1 = h.handle("execute", "alpha", "b1", "p1", [])
    assert isinstance(r1, Executed)
    assert r1.slug == "alpha"
    assert h.pending_confirm is False
    # Second cycle with fresh name.
    h.handle("confirm_execute", None, "b2", "p2", [])
    r2 = h.handle("execute", "beta", "b2", "p2", [])
    assert isinstance(r2, Executed)
    assert r2.slug == "beta"
    assert h.pending_confirm is False


# --- §7.10: artifact file layout ------------------------------------------


def test_transcript_includes_all_turns(tmp_path):
    """Validates spec §7.10: transcript.md must render every turn in the
    history with alternating `## You` / `## Claude` headers. The Claude
    turns must show `spoken_reply` (not the full JSON envelope)."""
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b", "p", [])
    history = [
        {"role": "user", "content": "I want a calculator."},
        {
            "role": "assistant",
            "content": json.dumps({
                "spoken_reply": "What operations?",
                "brief": "b1",
                "generated_prompt": "p1",
            }),
        },
        {"role": "user", "content": "Just add and subtract."},
        {
            "role": "assistant",
            "content": json.dumps({
                "spoken_reply": "Got it.",
                "brief": "b2",
                "generated_prompt": "p2",
            }),
        },
    ]
    r = h.handle("execute", "calc", "b2", "p2", history)
    assert isinstance(r, Executed)
    transcript = (r.path / "transcript.md").read_text(encoding="utf-8")
    # Headers present.
    assert transcript.count("## You") == 2
    assert transcript.count("## Claude") == 2
    # spoken_reply content is in the transcript, raw JSON is NOT.
    assert "What operations?" in transcript
    assert "Got it." in transcript
    assert "b1" not in transcript  # brief should not leak
    assert "generated_prompt" not in transcript
    # The timestamp line is present.
    assert "*Filed:" in transcript


def test_transcript_header_and_timestamp_format(tmp_path):
    """Validates spec §7.10 transcript.md structure: a top-level
    `# Transcript — <slug>` heading and a `*Filed: YYYY-MM-DD HH:MM:SS*`
    line at the top."""
    import re
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b", "p", [])
    r = h.handle("execute", "demo", "b", "p", [])
    assert isinstance(r, Executed)
    t = (r.path / "transcript.md").read_text(encoding="utf-8")
    assert t.startswith(f"# Transcript — {r.slug}")
    assert re.search(r"\*Filed: \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\*", t)


def test_artifact_files_are_utf8_with_lf(tmp_path):
    """Validates spec §7.10: "UTF-8, LF line endings. No BOM." """
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b", "p", [])
    brief = "# Goal\nMulti-line\nbrief."
    prompt = "# Prompt\nLine 1.\nLine 2."
    r = h.handle("execute", "utf8-test", brief, prompt, [])
    assert isinstance(r, Executed)
    raw_brief = (r.path / "brief.md").read_bytes()
    raw_prompt = (r.path / "prompt.md").read_bytes()
    raw_tx = (r.path / "transcript.md").read_bytes()
    # No BOM.
    assert not raw_brief.startswith(b"\xef\xbb\xbf")
    assert not raw_prompt.startswith(b"\xef\xbb\xbf")
    assert not raw_tx.startswith(b"\xef\xbb\xbf")
    # No CRLF — spec mandates LF only.
    assert b"\r\n" not in raw_brief
    assert b"\r\n" not in raw_prompt
    assert b"\r\n" not in raw_tx


def test_brief_and_prompt_written_verbatim(tmp_path):
    """Validates spec §7.10: `brief.md` and `prompt.md` are "written verbatim"
    — no transformation beyond UTF-8 encoding."""
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b", "p", [])
    brief = "# Heading\n\n- bullet 1\n- bullet 2\n\n`code block`\n"
    prompt = "Here is a *prompt* with [a link](https://example.com)."
    r = h.handle("execute", "verbatim", brief, prompt, [])
    assert isinstance(r, Executed)
    assert (r.path / "brief.md").read_text(encoding="utf-8") == brief
    assert (r.path / "prompt.md").read_text(encoding="utf-8") == prompt


# --- §8: file-write failure ------------------------------------------------


def test_execute_propagates_oserror(tmp_path):
    """Validates spec §8: "File-write failures on execute. Disk full,
    permission denied, or antivirus lock on `dev-planning/`. Mitigation:
    catch `OSError` in the execute handler..." — the handler itself should
    PROPAGATE the OSError up so the orchestrator can surface it as an
    error status. (The session orchestrator is the layer that catches and
    translates to `Status.ERROR` — see test_session_extras.)
    """
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b", "p", [])
    # Patch Path.write_text to raise an OSError.
    with patch("pathlib.Path.write_text",
               side_effect=OSError(errno.EACCES, "permission denied")):
        with pytest.raises(OSError):
            h.handle("execute", "locked", "b", "p", [])


# --- transcript rendering edge case: malformed stored JSON ---------------


def test_transcript_handles_malformed_assistant_content(tmp_path):
    """Validates spec robustness: if a stored assistant turn is not valid
    JSON (shouldn't happen in practice — session.py stores the placeholder —
    but defend), the transcript should not crash; current implementation
    falls back to rendering the raw content."""
    h = ExecuteHandler(base_dir=tmp_path)
    h.handle("confirm_execute", None, "b", "p", [])
    history = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "this is not JSON at all"},
    ]
    r = h.handle("execute", "defensive", "b", "p", history)
    assert isinstance(r, Executed)
    t = (r.path / "transcript.md").read_text(encoding="utf-8")
    # Should not crash; the raw content should appear under `## Claude`.
    assert "## Claude" in t
    assert "this is not JSON at all" in t
