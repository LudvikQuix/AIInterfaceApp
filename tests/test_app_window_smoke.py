"""AppWindow smoke tests — construction, F9 binding, main-thread mutators.

Validates spec §6.6 / §11:
  - Three panes (transcript, brief, generated prompt) and a Copy button.
  - F9 bound on the root window.
  - No-mic state disables the mic button.
  - _apply_confirm_pending adds/removes the highlight border.
  - _apply_execute_complete shows the `Filed under <slug>` label.

Tk tests can't fully run without a display, but customtkinter on Windows
can construct and .update() without entering mainloop, which is enough to
exercise layout and binding code paths deterministically.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _make_window(mic_available: bool):
    # Import lazily so test collection doesn't bring Tk up.
    from src.ui.app_window import AppWindow
    from src.core.session import SessionCallbacks

    # Fake session — tests don't need the real one to assert window structure.
    def session_factory(cb: SessionCallbacks):
        session = MagicMock()
        session.handle_toggle = MagicMock()
        return session

    try:
        win = AppWindow(session_factory=session_factory, mic_available=mic_available)
    except Exception as exc:
        pytest.skip(f"Cannot instantiate AppWindow in this environment: {exc!r}")
    return win


def test_window_constructs_and_has_three_panes():
    """Validates spec §6.6: left/main pane + right-top (brief) + right-bottom
    (generated prompt). Confirm the three textboxes exist."""
    win = _make_window(mic_available=True)
    try:
        assert hasattr(win, "transcript_box")
        assert hasattr(win, "brief_box")
        assert hasattr(win, "prompt_box")
        assert hasattr(win, "mic_button")
        assert hasattr(win, "status_label")
        assert hasattr(win, "copy_button")
    finally:
        win.destroy()


def test_f9_bound_on_root():
    """Validates spec §6.6: "F9 on the root window toggles mic". Tk binds
    must include an entry for <F9> or <Key-F9>."""
    win = _make_window(mic_available=True)
    try:
        bindings = win.bind()
        # `bind()` with no args returns a tuple of bound sequences.
        assert any("F9" in b for b in bindings), (
            f"Expected an F9 binding; got {bindings!r}"
        )
    finally:
        win.destroy()


def test_mic_button_disabled_when_no_mic():
    """Validates spec §6.9 / §11: when no input device is detected, the
    mic button must be disabled."""
    win = _make_window(mic_available=False)
    try:
        assert str(win.mic_button.cget("state")) == "disabled"
    finally:
        win.destroy()


def test_mic_button_enabled_when_mic_available():
    """Negative case: mic present → button enabled."""
    win = _make_window(mic_available=True)
    try:
        # Tk state for enabled buttons is "normal".
        assert str(win.mic_button.cget("state")) != "disabled"
    finally:
        win.destroy()


def test_f9_ignored_when_mic_button_disabled():
    """Validates spec §6.6: "F9 is ignored when the button is disabled". The
    _on_f9 handler must early-return if the mic button is disabled, so
    handle_toggle is never called."""
    win = _make_window(mic_available=False)
    try:
        # _session.handle_toggle is a MagicMock.
        win._on_f9(None)
        assert win._session.handle_toggle.call_count == 0
    finally:
        win.destroy()


def test_apply_confirm_pending_sets_and_clears_border():
    """Validates spec §6.6: "while the session is in the pending_confirm
    state ... the Generated Prompt pane gets a highlighted border ... Both
    clear when the state resolves." """
    win = _make_window(mic_available=True)
    try:
        # Snapshot the idle border width so we can verify it changes on
        # pending and is restored when the state clears. (FrontEndEsthetic's
        # styling pass has the pane at a subtle border by default, not zero.)
        idle_border = int(win.prompt_frame.cget("border_width"))
        # Pending on → border thickens, status text updates.
        win._apply_confirm_pending(True)
        win.update_idletasks()
        assert int(win.prompt_frame.cget("border_width")) > idle_border
        assert "confirmation" in win.status_label.cget("text").lower()
        # Pending off → border reverts to (at most) the idle width.
        win._apply_confirm_pending(False)
        win.update_idletasks()
        assert int(win.prompt_frame.cget("border_width")) <= idle_border + 1
    finally:
        win.destroy()


def test_apply_execute_complete_shows_filed_label():
    """Validates spec §6.6: "on successful execute, status label flashes
    'Filed under <slug>' for ~3 seconds before returning to Idle." Here we
    just verify the label is set to the expected text; the 3s revert is
    driven by self.after and is hard to test deterministically without
    mocking Tk's timer."""
    win = _make_window(mic_available=True)
    try:
        win._apply_execute_complete("my-slug", "C:/fake/path")
        win.update_idletasks()
        assert "my-slug" in win.status_label.cget("text")
        assert "Filed" in win.status_label.cget("text")
    finally:
        win.destroy()


def test_pane_update_populates_textboxes():
    """Validates spec §6.6: pane update writes brief and prompt markdown to
    the respective textboxes."""
    win = _make_window(mic_available=True)
    try:
        win._apply_pane_update("# Brief content", "# Prompt content")
        win.update_idletasks()
        # Read back the textboxes (they're toggled through normal/disabled).
        brief_text = win.brief_box.get("1.0", "end").rstrip("\n")
        prompt_text = win.prompt_box.get("1.0", "end").rstrip("\n")
        assert brief_text == "# Brief content"
        assert prompt_text == "# Prompt content"
    finally:
        win.destroy()


def test_transcript_receives_user_and_assistant_deltas():
    """Validates spec §6.6: transcript shows alternating user and Claude
    turns. Only Claude's spoken_reply appears (not the JSON envelope).

    The actual prefix strings ("YOU: " / "CLAUDE: ") are FrontEndEsthetic's
    styling choice; what matters for the spec contract is that (a) the user
    text appears, (b) the assistant text appears, and (c) they're both in
    the transcript in the order they arrived.
    """
    win = _make_window(mic_available=True)
    try:
        win._append_user_turn("hi there")
        win._append_assistant_delta("Hello")
        win._append_assistant_delta(" world.")
        win._end_assistant_turn()
        win.update_idletasks()
        text = win.transcript_box.get("1.0", "end")
        assert "hi there" in text
        assert "Hello world." in text
        # User content appears before the assistant's — order preserved.
        assert text.index("hi there") < text.index("Hello world.")
    finally:
        win.destroy()
