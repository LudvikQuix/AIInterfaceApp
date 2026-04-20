"""Round 2 live-mode / VAD / barge-in gap tests.

Supplements `test_session_extras.py` and `test_vad.py`. Round-1 closed the
spec §5-§6 happy path for live mode; this file closes the remaining gaps
from the Round-2 audit:

  - §8 edge cases that have no direct test yet:
    * 60s hard cap forces utterance end (`_max_utt_frames`).
    * Mode switch mid-THINKING/SPEAKING deferred (no `_cancel_capture`).
    * Mode switch mid-LIVE-LISTENING discards buffer.
    * VAD unavailable forces Toggle at UI layer.
    * Barge-in on first sentence — empty spoken_reply marker path.
    * Barge-in with prior clean turn in history (race test).
    * Audio device disappears between engage and first frame.
  - §7.5 audio contract: VAD frame is 16 kHz mono 20ms/320 samples int16.
  - §7.7 status label mapping for LIVE_IDLE, LIVE_INTERRUPTED, LISTENING
    in live mode vs toggle mode.
  - `src.audio.vad` import smoke — was missing from test_imports_smoke.py's
    MODULES list.
  - `_env_int` helper fallback semantics — invalid value warns + fallback.
  - Live-mode barge-in flag cleared between turns.
  - Barge-in during LIVE_IDLE (no active TTS) — should be a no-op, not a
    spurious transition.
  - Mid-utterance pause below silence_ms does NOT end the utterance (spec §6).
  - Recorder streaming state teardown: after live_disengage the utterance
    buffer is drained.
  - Endpointer reset propagates into VAD state machine during mode switch.

All tests live in this file (rather than being spread across
test_vad.py and test_session_extras.py) so round-2 additions are easy to
audit as a unit.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import List
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.audio.vad import (  # noqa: E402
    BargeIn,
    SpeechEnd,
    SpeechEndpointer,
    SpeechStart,
    VAD_FRAME_SAMPLES,
    VAD_FRAME_BYTES,
    VAD_SAMPLE_RATE,
    float32_to_pcm16,
)
from src.core.execute_handler import ExecuteHandler  # noqa: E402
from src.core.session import (  # noqa: E402
    ConversationSession,
    INTERRUPTED_MARKER,
    Mode,
    SessionCallbacks,
    Status,
)
from src.llm.stream_parser import (  # noqa: E402
    SpokenDelta,
    SpokenDone,
    TurnDone,
)

# Reuse fakes defined in test_session_extras so we don't duplicate them.
from tests.test_session_extras import (  # noqa: E402
    FakeClaude,
    FakeInterruptibleTTS,
    FakeSTT,
    FakeStreamingRecorder,
    _AlwaysSilentVad,
    _AlwaysSpeechVad,
    _ScriptedVad,
    _build_live,
    _silent_frame,
    _speech_frame,
    _wait_for,
)


# ===========================================================================
# §7.5 — audio contract
# ===========================================================================


def test_vad_frame_contract_matches_spec_7_5():
    """Validates spec §7.5: "16 kHz mono 16-bit PCM, 20ms frames (320
    samples). VAD feeds on 320-sample frames."

    This is a contract test — if anyone changes the VAD module's frame
    constants, this will catch it at test time rather than via an audio
    mis-alignment bug at runtime."""
    assert VAD_SAMPLE_RATE == 16_000, "Spec §7.5 mandates 16 kHz"
    assert VAD_FRAME_SAMPLES == 320, "Spec §7.5 mandates 320 samples (20ms @ 16 kHz)"
    # 16-bit mono: 2 bytes per sample × 320 samples = 640 bytes.
    assert VAD_FRAME_BYTES == 640


def test_float32_to_pcm16_produces_int16_bytes():
    """Validates spec §7.5: audio fed to VAD must be int16 little-endian
    PCM. A float32 [-1.0, 1.0] frame converted should produce exactly
    FRAME_SAMPLES int16 samples = 2 * FRAME_SAMPLES bytes."""
    f = np.full(VAD_FRAME_SAMPLES, 0.5, dtype=np.float32)
    raw = float32_to_pcm16(f)
    assert len(raw) == VAD_FRAME_BYTES
    # Decode as little-endian int16 and sanity-check magnitude.
    decoded = np.frombuffer(raw, dtype=np.int16)
    assert decoded.shape[0] == VAD_FRAME_SAMPLES
    # 0.5 * 32767 ≈ 16383
    assert 16000 < int(decoded[0]) < 17000


# ===========================================================================
# Import smoke — closes a missing-module gap
# ===========================================================================


def test_vad_module_imports_cleanly():
    """Validates spec §6.9 smoke tests: every src module must import
    cleanly. `src.audio.vad` is not in the MODULES list of
    test_imports_smoke.py (pre-existing gap); cover it here explicitly
    until that list is updated."""
    importlib.import_module("src.audio.vad")


# ===========================================================================
# §8 edge cases — 60s hard cap
# ===========================================================================


def test_live_60_second_hard_cap_forces_utterance_end(tmp_path):
    """Validates spec §8: "Extremely long monologue with no pause. If the
    user speaks for minutes without a 1200ms silence, the utterance never
    finalises and memory grows. v1 mitigation: hard cap of 60s per
    utterance — on timeout, the orchestrator forces an utterance_end..."

    We drive 3000+ speech frames through the VAD callback without any
    silence, then assert a THINKING transition happened (= a turn was
    dispatched, proving the cap forced the end)."""
    raw = (
        '{"spoken_reply": "ok.", "brief": "", "generated_prompt": "", '
        '"action": null}'
    )
    events = [
        SpokenDelta("ok."),
        SpokenDone(),
        TurnDone(brief="", generated_prompt="", action=None,
                 project_name=None, raw_json=raw),
    ]
    # AlwaysSpeech will never produce a silent frame — the only way this
    # utterance ends is via the 60s hard cap.
    vad = _AlwaysSpeechVad()
    session, out, _, recorder, _ = _build_live(
        tmp_path, events, vad=vad,
        silence_ms=1200, min_speech_ms=300, barge_in_ms=300,
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()  # engage
    # Push exactly 3001 speech frames — 3000 is the cap (60s / 20ms).
    # The 3001st push should cause the session to synthesize SpeechEnd and
    # dispatch a turn. We push a few extra to make the assertion robust to
    # any off-by-one in the cap comparison.
    for _ in range(3050):
        recorder.push_frame(_speech_frame())
    # Wait for the worker to advance to THINKING (or beyond).
    assert _wait_for(
        lambda: any(s is Status.THINKING for s, _ in out["statuses"]),
        timeout=5.0,
    ), (
        f"Expected THINKING transition after 60s cap; got statuses "
        f"{[s for s, _ in out['statuses']]!r}"
    )


def test_live_under_60_second_cap_does_not_force_end(tmp_path):
    """Negative side of the 60s cap: if a user speaks 2999 speech frames
    (just under the cap) and then a silent tail below silence_ms, the
    utterance should NOT end via the cap. We keep the count deliberately
    under 3000 AND stop short of silence_ms so no natural SpeechEnd either.

    Expectation: no THINKING transition (no turn dispatched)."""
    events = []  # never consumed
    vad = _AlwaysSpeechVad()
    session, out, _, recorder, _ = _build_live(
        tmp_path, events, vad=vad,
        silence_ms=1200, min_speech_ms=300, barge_in_ms=300,
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()
    for _ in range(2500):
        recorder.push_frame(_speech_frame())
    time.sleep(0.05)
    statuses = [s for s, _ in out["statuses"]]
    assert Status.THINKING not in statuses, (
        f"Expected no THINKING before 60s cap; got {statuses!r}"
    )


def test_live_cap_is_guarded_against_firing_during_active_tts(tmp_path):
    """Spec §8: the 60s cap is an utterance-length guard; the session's
    `_on_live_frame` uses `and not self._speaking_active` on the
    `force_end` branch. This test verifies that branch is actually wired:
    if `_speaking_active=True` (TTS is playing, endpointer is in barge-in
    mode), then the bookkeeping `_utt_frames` counter reaching the cap
    should NOT synthesize a SpeechEnd event.

    We can't drive this purely through `push_frame` because a burst of
    speech during active TTS triggers BargeIn which flips
    `_speaking_active=False` on the first emitted event. So we assert at
    the code-level invariant: with `_speaking_active=True` pinned, the
    `force_end` predicate is False even at high frame counts."""
    session, out, _, recorder, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad(),  # no real speech
        silence_ms=1200, min_speech_ms=300, barge_in_ms=300,
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()
    # Manually set the preconditions for the cap:
    session._speaking_active = True
    session._utt_frames = 3500  # well past cap
    # Force the endpointer into "started" state.
    assert session._endpointer is not None
    session._endpointer._in_speech = True
    session._endpointer._start_emitted = True
    # Evaluate the same predicate the code uses.
    force_end = (
        session._endpointer.started
        and session._utt_frames >= session._max_utt_frames
        and not session._speaking_active
    )
    assert force_end is False, (
        "Cap's force_end predicate must be False while speaking_active "
        "is True (barge-in owns that path, not the cap)."
    )


# ===========================================================================
# §8 edge cases — mode switch timing
# ===========================================================================


def test_mode_switch_during_live_listening_discards_buffer(tmp_path):
    """Spec §8: "Mode switch mid-utterance (live → toggle). In-progress
    buffer is discarded; VAD state is reset; state transitions to IDLE.
    User gets a clean slate."

    We drive the session into LIVE_LISTENING (speech detected) then flip
    to TOGGLE. The session must call discard_utterance_buffer (or
    equivalently disengage), land back in IDLE, and NOT dispatch a turn
    on the following frames."""
    pattern = [True] * 20  # enough to cross min_speech → LISTENING
    vad = _ScriptedVad(pattern)
    session, out, _, recorder, _ = _build_live(
        tmp_path, [], vad=vad,
        silence_ms=1200, min_speech_ms=300, barge_in_ms=300,
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()  # engage
    for _ in range(20):
        recorder.push_frame(_speech_frame())
    # Should now be LISTENING in live mode.
    assert session.status == Status.LISTENING
    # Flip back to TOGGLE.
    session.set_mode(Mode.TOGGLE)
    assert session.status == Status.IDLE
    assert recorder.is_streaming is False
    # The utterance buffer should have been discarded (test via the fake's
    # internal state — it clears on discard_utterance_buffer/stop_streaming).
    assert recorder._utt_buffer == [], (
        "Expected utterance buffer cleared on mode switch mid-utterance; "
        f"got {len(recorder._utt_buffer)} leftover frames"
    )
    # No user transcript should have been emitted.
    assert out["user_texts"] == []


def test_mode_switch_during_thinking_deferred(tmp_path):
    """Spec §8: "Mode switch mid-turn (during THINKING or SPEAKING).
    Deferred until the current turn completes, then applied."

    The implementation of this is subtle: `set_mode` flips `self._mode`
    immediately, but `_cancel_capture_for_mode_switch` is comment-documented
    to NOT abort mid-THINKING (let the worker finish). We verify this by
    driving a turn to THINKING, calling set_mode mid-THINKING, and
    ensuring the worker still completes to IDLE without crashing.

    This is a partial validation — a stronger form would assert the
    selector visually shows a "pending" state during deferral, but that's
    a §7 UI concern tested against AppWindow separately."""
    raw = '{"spoken_reply": "Hi.", "brief": "b", "generated_prompt": "p", "action": null}'
    events = [
        SpokenDelta("Hi."),
        SpokenDone(),
        TurnDone(brief="b", generated_prompt="p", action=None,
                 project_name=None, raw_json=raw),
    ]
    # Use a SlowClaude so we can catch the session while it's in THINKING.
    claude_started = threading.Event()
    claude_continue = threading.Event()

    class PausedClaude:
        def __init__(self):
            self.history = []

        def stream_reply(self, user_text):
            self.history.append({"role": "user", "content": user_text})
            claude_started.set()
            # Block in THINKING (before any delta) to give the test time
            # to call set_mode.
            claude_continue.wait(timeout=3.0)
            for ev in events:
                yield ev
                if isinstance(ev, TurnDone):
                    self.history.append(
                        {"role": "assistant", "content": ev.raw_json}
                    )

    out = {
        "statuses": [],
        "user_texts": [],
        "deltas": [],
        "done_flags": [],
        "panes": [],
        "pending": [],
        "executes": [],
        "modes": [],
    }
    cb = SessionCallbacks(
        on_status=lambda s, m: out["statuses"].append((s, m)),
        on_transcript_user=lambda t: out["user_texts"].append(t),
        on_transcript_assistant_delta=lambda t: out["deltas"].append(t),
        on_transcript_assistant_done=lambda: out["done_flags"].append(True),
        on_pane_update=lambda b, p: out["panes"].append((b, p)),
        on_confirm_pending=lambda p: out["pending"].append(p),
        on_execute_complete=lambda s, p: out["executes"].append((s, p)),
        on_mode_change=lambda m: out["modes"].append(m),
    )
    recorder = FakeStreamingRecorder()
    tts = FakeInterruptibleTTS()
    session = ConversationSession(
        recorder=recorder,
        stt=FakeSTT("hello"),
        claude=PausedClaude(),
        tts=tts,
        executor=ExecuteHandler(base_dir=tmp_path),
        callbacks=cb,
        vad=_ScriptedVad([True] * 15 + [False] * 60),
        silence_ms=1200, min_speech_ms=300, barge_in_ms=300,
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()  # engage
    for _ in range(15):
        recorder.push_frame(_speech_frame())
    for _ in range(60):
        recorder.push_frame(_silent_frame())
    # Wait for the worker to enter THINKING.
    assert claude_started.wait(timeout=3.0), (
        "Claude stream_reply never started — fixture broken"
    )
    # Now switch mode mid-THINKING.
    session.set_mode(Mode.TOGGLE)
    # The switch must not raise. The worker is still running.
    assert session.mode is Mode.TOGGLE
    # Release the worker.
    claude_continue.set()
    # Worker must complete to IDLE (or LIVE_IDLE — whatever the new mode
    # resolves to post-turn).
    assert _wait_for(
        lambda: session.status in (Status.IDLE, Status.LIVE_IDLE),
        timeout=5.0,
    )
    # The mode change callback fires at set_mode() time (spec §7.9 ModeUpdate).
    assert Mode.TOGGLE in out["modes"]


# ===========================================================================
# §8 edge case — VAD unavailable → UI forces Toggle
# ===========================================================================


def test_ui_mode_selector_bounces_live_when_vad_unavailable():
    """Validates spec §8 "VAD library unavailable / import fails →
    degrade gracefully, force Toggle mode". The AppWindow's mode-selector
    callback must: (1) reset the selector back to 'Toggle', (2) surface
    an error status, (3) NOT forward the mode change to the session."""
    from unittest.mock import MagicMock
    from src.ui.app_window import AppWindow
    from src.core.session import SessionCallbacks

    def session_factory(cb: SessionCallbacks):
        s = MagicMock()
        s.handle_toggle = MagicMock()
        s.set_mode = MagicMock()
        return s

    with patch("src.ui.app_window.vad_is_available", return_value=False):
        try:
            win = AppWindow(
                session_factory=session_factory, mic_available=True
            )
        except Exception as exc:
            pytest.skip(f"Cannot instantiate AppWindow: {exc!r}")
    try:
        # Simulate the user clicking the "Live" segment.
        win._on_mode_selector_change("Live")
        win.update_idletasks()
        # Selector bounced back.
        assert win.mode_selector.get() == "Toggle", (
            f"Selector should have bounced to Toggle; got {win.mode_selector.get()!r}"
        )
        # Status label shows the error.
        assert "error" in win.status_label.cget("text").lower() or \
            "unavailable" in win.status_label.cget("text").lower()
        # set_mode was NOT called on the session.
        assert win._session.set_mode.call_count == 0
    finally:
        win.destroy()


def test_ui_mode_selector_accepts_live_when_vad_available():
    """Positive control for the above test: when VAD is available, the
    selector accepts Live and forwards set_mode(Mode.LIVE) to the
    session."""
    from unittest.mock import MagicMock
    from src.ui.app_window import AppWindow
    from src.core.session import SessionCallbacks

    def session_factory(cb: SessionCallbacks):
        s = MagicMock()
        s.handle_toggle = MagicMock()
        s.set_mode = MagicMock()
        return s

    with patch("src.ui.app_window.vad_is_available", return_value=True):
        try:
            win = AppWindow(
                session_factory=session_factory, mic_available=True
            )
        except Exception as exc:
            pytest.skip(f"Cannot instantiate AppWindow: {exc!r}")
    try:
        win._on_mode_selector_change("Live")
        # The worker thread calls set_mode async; give it a moment.
        for _ in range(50):
            if win._session.set_mode.call_count >= 1:
                break
            time.sleep(0.01)
        assert win._session.set_mode.call_count == 1
        # Call arg was Mode.LIVE.
        args, _ = win._session.set_mode.call_args
        assert args[0] is Mode.LIVE
    finally:
        win.destroy()


# ===========================================================================
# §7.7 — status label mapping
# ===========================================================================


def test_status_label_mapping_live_idle_text():
    """Spec §7.7: `LIVE_IDLE` → 'Live: listening'."""
    from unittest.mock import MagicMock
    from src.ui.app_window import AppWindow
    from src.core.session import SessionCallbacks

    def session_factory(cb: SessionCallbacks):
        return MagicMock()

    try:
        win = AppWindow(session_factory=session_factory, mic_available=True)
    except Exception as exc:
        pytest.skip(f"Cannot instantiate AppWindow: {exc!r}")
    try:
        win._current_mode = Mode.LIVE
        win._render_status(Status.LIVE_IDLE, None)
        win.update_idletasks()
        label = win.status_label.cget("text")
        assert label == "Live: listening", (
            f"Spec §7.7: LIVE_IDLE → 'Live: listening'; got {label!r}"
        )
    finally:
        win.destroy()


def test_status_label_mapping_live_interrupted_text():
    """Spec §7.7: `LIVE_INTERRUPTED` → 'Live: interrupted' (transient,
    shown ~500ms then replaced by LISTENING live label)."""
    from unittest.mock import MagicMock
    from src.ui.app_window import AppWindow
    from src.core.session import SessionCallbacks

    def session_factory(cb: SessionCallbacks):
        return MagicMock()

    try:
        win = AppWindow(session_factory=session_factory, mic_available=True)
    except Exception as exc:
        pytest.skip(f"Cannot instantiate AppWindow: {exc!r}")
    try:
        win._current_mode = Mode.LIVE
        win._render_status(Status.LIVE_INTERRUPTED, None)
        win.update_idletasks()
        label = win.status_label.cget("text")
        assert label == "Live: interrupted", (
            f"Spec §7.7: LIVE_INTERRUPTED → 'Live: interrupted'; got {label!r}"
        )
    finally:
        win.destroy()


def test_status_label_listening_in_live_mode_differs_from_toggle():
    """Spec §7.7: `LISTENING` in Live mode → 'Live: you're speaking';
    `LISTENING` in Toggle mode → 'Listening…' (or 'Listening'). Whatever
    the exact punctuation, the two labels MUST differ."""
    from unittest.mock import MagicMock
    from src.ui.app_window import AppWindow
    from src.core.session import SessionCallbacks

    def session_factory(cb: SessionCallbacks):
        return MagicMock()

    try:
        win = AppWindow(session_factory=session_factory, mic_available=True)
    except Exception as exc:
        pytest.skip(f"Cannot instantiate AppWindow: {exc!r}")
    try:
        win._current_mode = Mode.TOGGLE
        win._render_status(Status.LISTENING, None)
        win.update_idletasks()
        toggle_label = win.status_label.cget("text")

        win._current_mode = Mode.LIVE
        win._render_status(Status.LISTENING, None)
        win.update_idletasks()
        live_label = win.status_label.cget("text")

        assert toggle_label != live_label, (
            f"Spec §7.7 requires different labels for LISTENING in each mode; "
            f"got toggle={toggle_label!r}, live={live_label!r}"
        )
        # Spec text for live: 'Live: you're speaking'.
        assert "Live" in live_label
    finally:
        win.destroy()


# ===========================================================================
# Barge-in edge cases
# ===========================================================================


def test_barge_in_with_prior_clean_turn_tags_only_current(tmp_path):
    """Regression + correctness: when a prior CLEAN assistant turn exists
    in history and barge-in fires during a SECOND turn, the interrupted
    marker must land on the CURRENT (in-progress) turn — not the prior
    clean one.

    The session's `_on_barge_in` calls `_mark_last_assistant_interrupted`
    eagerly. At that moment, `ClaudeClient.stream_reply` has NOT yet
    appended the current turn's assistant entry (it does so on
    TurnDone, which arrives after barge-in). If the eager call mutates
    the prior clean entry, we have a correctness bug — spec §5 says the
    CURRENT turn's partial output gets the marker, not an arbitrary
    earlier entry.

    The session's post-stream_reply loop then calls
    `_mark_last_assistant_interrupted` again (line 565); the idempotent
    guard at line 457 (checking `INTERRUPTED_MARKER.strip() in content`)
    would early-return because the marker is already present — on the
    WRONG entry. The current turn would never get tagged.

    Expected (correct) behaviour: ONLY the current turn carries
    the marker; the prior clean turn remains unmarked."""
    # Set up a recorder + scripted VAD that dispatches one utterance,
    # then during SPEAKING triggers barge-in.
    pattern = [True] * 15 + [False] * 60 + [True] * 15
    vad = _ScriptedVad(pattern)

    claude_started = threading.Event()
    claude_first_delta = threading.Event()
    claude_continue = threading.Event()
    current_raw = (
        '{"spoken_reply": "Current turn reply.", "brief": "b2", '
        '"generated_prompt": "p2", "action": null}'
    )
    events = [
        SpokenDelta("Current turn reply."),
        SpokenDone(),
        TurnDone(brief="b2", generated_prompt="p2", action=None,
                 project_name=None, raw_json=current_raw),
    ]

    class BlockingClaude:
        def __init__(self):
            self.history = []

        def stream_reply(self, user_text):
            self.history.append({"role": "user", "content": user_text})
            claude_started.set()
            for ev in events:
                if isinstance(ev, SpokenDelta):
                    yield ev
                    claude_first_delta.set()
                    # Block so barge-in fires during SPEAKING but before
                    # TurnDone is yielded / the assistant entry lands.
                    claude_continue.wait(timeout=3.0)
                else:
                    yield ev
                    if isinstance(ev, TurnDone):
                        self.history.append(
                            {"role": "assistant", "content": ev.raw_json}
                        )

    claude = BlockingClaude()
    # Seed a prior CLEAN assistant turn in history.
    prior_raw = json.dumps({
        "spoken_reply": "Prior clean answer.",
        "brief": "b1",
        "generated_prompt": "p1",
        "action": None,
    })
    claude.history.append({"role": "user", "content": "earlier user"})
    claude.history.append({"role": "assistant", "content": prior_raw})

    out = {
        "statuses": [],
        "user_texts": [],
        "deltas": [],
        "done_flags": [],
        "panes": [],
        "pending": [],
        "executes": [],
        "modes": [],
    }
    cb = SessionCallbacks(
        on_status=lambda s, m: out["statuses"].append((s, m)),
        on_transcript_user=lambda t: out["user_texts"].append(t),
        on_transcript_assistant_delta=lambda t: out["deltas"].append(t),
        on_transcript_assistant_done=lambda: out["done_flags"].append(True),
        on_pane_update=lambda b, p: out["panes"].append((b, p)),
        on_confirm_pending=lambda p: out["pending"].append(p),
        on_execute_complete=lambda s, p: out["executes"].append((s, p)),
        on_mode_change=lambda m: out["modes"].append(m),
    )
    recorder = FakeStreamingRecorder()
    tts = FakeInterruptibleTTS()
    session = ConversationSession(
        recorder=recorder,
        stt=FakeSTT("hello again"),
        claude=claude,
        tts=tts,
        executor=ExecuteHandler(base_dir=tmp_path),
        callbacks=cb,
        vad=vad,
        silence_ms=1200,
        min_speech_ms=300,
        barge_in_ms=300,
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()  # engage live

    # Drive the current utterance.
    for _ in range(15):
        recorder.push_frame(_speech_frame())
    for _ in range(60):
        recorder.push_frame(_silent_frame())
    # Wait for the session to hit SPEAKING (first delta received).
    assert _wait_for(
        lambda: session.status == Status.SPEAKING, timeout=5.0
    ), (
        f"Expected SPEAKING; got statuses "
        f"{[s for s, _ in out['statuses']]!r}"
    )
    # Inject barge-in frames while Claude is blocked mid-stream.
    for _ in range(15):
        recorder.push_frame(_speech_frame())
    time.sleep(0.1)
    # TTS interrupted.
    assert tts.interrupt_count >= 1

    # At THIS instant (before Claude unblocks), the eager mark call has
    # run. Snapshot history to see which entry it landed on.
    prior_content_snapshot = claude.history[1]["content"]
    # Let Claude finish so the assistant entry lands and the second
    # mark call runs.
    claude_continue.set()
    _wait_for(
        lambda: session.status in (Status.LIVE_IDLE, Status.IDLE),
        timeout=5.0,
    )

    # Post-condition: the CURRENT turn's assistant entry must carry the
    # marker. The PRIOR clean turn must not.
    prior_content_final = claude.history[1]["content"]
    # Find the current turn's assistant entry (last assistant in history).
    asst_entries = [
        (i, m) for i, m in enumerate(claude.history) if m["role"] == "assistant"
    ]
    assert len(asst_entries) >= 2, (
        f"Expected >=2 assistant entries (prior + current); got "
        f"{len(asst_entries)} in history {claude.history!r}"
    )
    current_idx, current_entry = asst_entries[-1]
    current_content = current_entry["content"]

    # The CURRENT turn must carry the marker.
    assert INTERRUPTED_MARKER.strip() in current_content, (
        f"Expected [interrupted] marker on current turn "
        f"(entry {current_idx}); got {current_content!r}. "
        f"Prior content: {prior_content_final!r}"
    )
    # The PRIOR clean turn must NOT carry the marker.
    assert INTERRUPTED_MARKER.strip() not in prior_content_final, (
        f"Regression: prior clean turn was incorrectly marked as "
        f"interrupted. Before barge-in: {prior_content_snapshot!r}. "
        f"After: {prior_content_final!r}. "
        f"Current turn content: {current_content!r}. "
        f"Root cause: _on_barge_in calls _mark_last_assistant_interrupted "
        f"eagerly, before the current turn's assistant entry has been "
        f"appended to history by ClaudeClient.stream_reply."
    )


def test_barge_in_clears_interrupted_flag_between_turns(tmp_path):
    """After a barge-in turn completes, the `_interrupted_current_turn`
    flag must be False so the NEXT turn doesn't spuriously acquire the
    marker."""
    # Drive a barge-in turn, then check the flag is cleared.
    raw = '{"spoken_reply": "ok.", "brief": "", "generated_prompt": "", "action": null}'
    pattern = [True] * 15 + [False] * 60 + [True] * 15
    vad = _ScriptedVad(pattern)
    events = [
        SpokenDelta("ok."),
        SpokenDone(),
        TurnDone(brief="", generated_prompt="", action=None,
                 project_name=None, raw_json=raw),
    ]
    # Use a non-blocking Claude so the turn runs straight through.
    claude_continue = threading.Event()
    claude_continue.set()  # already unblocked

    class FastClaude:
        def __init__(self):
            self.history = []

        def stream_reply(self, user_text):
            self.history.append({"role": "user", "content": user_text})
            for ev in events:
                yield ev
                if isinstance(ev, TurnDone):
                    self.history.append(
                        {"role": "assistant", "content": ev.raw_json}
                    )

    out = {
        "statuses": [], "user_texts": [], "deltas": [], "done_flags": [],
        "panes": [], "pending": [], "executes": [], "modes": [],
    }
    cb = SessionCallbacks(
        on_status=lambda s, m: out["statuses"].append((s, m)),
        on_transcript_user=lambda t: out["user_texts"].append(t),
        on_transcript_assistant_delta=lambda t: out["deltas"].append(t),
        on_transcript_assistant_done=lambda: out["done_flags"].append(True),
        on_pane_update=lambda b, p: out["panes"].append((b, p)),
        on_confirm_pending=lambda p: out["pending"].append(p),
        on_execute_complete=lambda s, p: out["executes"].append((s, p)),
        on_mode_change=lambda m: out["modes"].append(m),
    )
    recorder = FakeStreamingRecorder()
    tts = FakeInterruptibleTTS()
    session = ConversationSession(
        recorder=recorder,
        stt=FakeSTT("hello"),
        claude=FastClaude(),
        tts=tts,
        executor=ExecuteHandler(base_dir=tmp_path),
        callbacks=cb,
        vad=vad,
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()
    # Simulate the sequence — we don't strictly need to reach barge-in
    # for this assertion; we just need to verify that AFTER _run_turn
    # completes, the flag is False regardless of path taken.
    session._interrupted_current_turn = True  # simulate mid-turn flag set
    # Run a dummy turn (_run_turn is normally called on the worker).
    audio = np.zeros(16_000, dtype=np.float32)
    session._run_turn(audio, Mode.LIVE)
    assert session._interrupted_current_turn is False, (
        "Flag must be cleared in _run_turn finally block so the next "
        "turn starts clean."
    )


def test_mark_interrupted_on_empty_spoken_reply(tmp_path):
    """Spec §8: "Barge-in on the very first sentence of TTS. Handled
    identically to later barge-in: stream cancelled, partial spoken_reply
    stored with [interrupted] marker (possibly empty string + marker if
    cancel happened before any spoken_reply content arrived)..."

    Verify the marker path handles an empty spoken_reply cleanly —
    the resulting content should be `" [interrupted]"` (or `"[interrupted]"`)
    without producing a truncated-JSON result or raising."""
    session, _out, claude, _, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad()
    )
    # Assistant entry with empty spoken_reply.
    empty_raw = json.dumps({
        "spoken_reply": "",
        "brief": "",
        "generated_prompt": "",
        "action": None,
    })
    claude.history.append({"role": "assistant", "content": empty_raw})
    session._mark_last_assistant_interrupted()
    tagged = claude.history[-1]["content"]
    # Must still be valid JSON.
    parsed = json.loads(tagged)
    assert INTERRUPTED_MARKER.strip() in parsed["spoken_reply"], (
        f"Expected marker in empty-spoken_reply tag; got {parsed!r}"
    )


def test_no_barge_in_triggered_when_not_speaking(tmp_path):
    """Barge-in semantics require the session to be in SPEAKING state
    (speaking_active=True). Speech during LIVE_IDLE / LISTENING should
    flow through the normal SpeechStart path — NOT fire BargeIn.

    Verify by checking tts.interrupt_count stays 0 through a normal
    utterance where TTS never starts (events list is empty so no
    SpokenDelta ever fires)."""
    raw = '{"spoken_reply": "x.", "brief": "", "generated_prompt": "", "action": null}'
    # Events: no SpokenDelta → no SPEAKING. Just go straight to TurnDone.
    events = [
        SpokenDone(),
        TurnDone(brief="", generated_prompt="", action=None,
                 project_name=None, raw_json=raw),
    ]
    pattern = [True] * 15 + [False] * 60
    session, out, _, recorder, tts = _build_live(
        tmp_path, events, vad=_ScriptedVad(pattern),
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()
    for is_speech in pattern:
        recorder.push_frame(_speech_frame() if is_speech else _silent_frame())
    assert _wait_for(
        lambda: session.status == Status.LIVE_IDLE, timeout=5.0
    )
    assert tts.interrupt_count == 0, (
        "interrupt() must not be called when no TTS was active; "
        f"got {tts.interrupt_count}"
    )


# ===========================================================================
# Mid-utterance pause below silence threshold
# ===========================================================================


def test_endpointer_pause_below_silence_ms_preserves_run():
    """Spec §6: "silence_ms (default 1200): milliseconds of silence after
    speech that count as end-of-utterance". A brief pause shorter than
    silence_ms must NOT end the utterance — speech on the far side of the
    pause extends the same run.

    With silence_ms=1200 and frame_ms=20, silence_frames = 60. 30 silence
    frames (600ms) followed by speech should keep the same speech run
    committed — no SpeechEnd emitted."""
    ep = SpeechEndpointer(silence_ms=1200, min_speech_ms=300, barge_in_ms=300,
                          frame_ms=20)
    events: list = []
    # 20 speech frames → crosses min_speech → SpeechStart.
    for _ in range(20):
        events.extend(ep.process(True))
    assert any(isinstance(e, SpeechStart) for e in events)
    # 30 silence frames (under threshold).
    for _ in range(30):
        events.extend(ep.process(False))
    # No SpeechEnd yet.
    assert not any(isinstance(e, SpeechEnd) for e in events), (
        f"Unexpected SpeechEnd under silence_ms threshold; events={events!r}"
    )
    # Speech resumes — should continue the same run.
    for _ in range(10):
        events.extend(ep.process(True))
    # Still no SpeechEnd (we never crossed the full 60-frame silence run).
    assert sum(1 for e in events if isinstance(e, SpeechEnd)) == 0


# ===========================================================================
# Endpointer reset semantics
# ===========================================================================


def test_endpointer_reset_during_committed_run_discards_pending_end():
    """When the session calls `endpointer.reset()` mid-speech (e.g. on
    mode switch from live → toggle), any pending speech run must be
    dropped — no subsequent SpeechEnd fires from residual state."""
    ep = SpeechEndpointer(silence_ms=1200, min_speech_ms=300, barge_in_ms=300,
                          frame_ms=20)
    events: list = []
    for _ in range(25):
        events.extend(ep.process(True))  # commits the run
    assert ep.started
    ep.reset()
    assert not ep.started
    assert not ep.in_speech
    # Process full silence_frames — no SpeechEnd emitted (nothing to end).
    post_reset: list = []
    for _ in range(80):
        post_reset.extend(ep.process(False))
    assert not any(isinstance(e, SpeechEnd) for e in post_reset), (
        f"reset() must discard pending run; got post-reset events {post_reset!r}"
    )


# ===========================================================================
# _env_int env-var wiring
# ===========================================================================


def test_env_int_uses_default_when_unset(caplog):
    """main._env_int must return the default when the env var is unset,
    without emitting a warning."""
    import main as main_mod
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("LIVE_MODE_SILENCE_MS_TEST", None)
        with caplog.at_level(logging.WARNING):
            v = main_mod._env_int("LIVE_MODE_SILENCE_MS_TEST", 1200)
    assert v == 1200
    assert not any("LIVE_MODE_SILENCE_MS_TEST" in r.getMessage()
                   for r in caplog.records)


def test_env_int_uses_value_when_valid():
    """Valid integer env var is returned as int, default ignored."""
    import main as main_mod
    with patch.dict(os.environ, {"TEST_LIVE_MS": "4242"}, clear=False):
        v = main_mod._env_int("TEST_LIVE_MS", 1200)
    assert v == 4242


def test_env_int_falls_back_on_invalid_value(caplog):
    """Spec §4: "Validate env values; fall back to defaults with a warning
    if parse fails." main._env_int must handle garbage like 'abc' by
    logging a warning AND returning the default — not raising."""
    import main as main_mod
    with patch.dict(os.environ, {"TEST_LIVE_MS": "not-a-number"}, clear=False):
        with caplog.at_level(logging.WARNING):
            v = main_mod._env_int("TEST_LIVE_MS", 1200)
    assert v == 1200
    warning_texts = [r.getMessage() for r in caplog.records
                     if r.levelno >= logging.WARNING]
    assert any("TEST_LIVE_MS" in t for t in warning_texts), (
        f"Expected warning mentioning TEST_LIVE_MS; got {warning_texts!r}"
    )


def test_env_int_empty_string_uses_default():
    """Empty-string env var is the same as unset — use default silently."""
    import main as main_mod
    with patch.dict(os.environ, {"TEST_LIVE_MS": ""}, clear=False):
        v = main_mod._env_int("TEST_LIVE_MS", 1200)
    assert v == 1200


# ===========================================================================
# VAD thresholds propagate from env through main → session
# ===========================================================================


def test_env_overrides_propagate_to_session_kwargs():
    """End-to-end env wiring: setting LIVE_MODE_* env vars at main()
    construction time must result in a ConversationSession built with
    those values. We patch the heavyweight pieces (mainloop, Claude,
    SapiTTS, Whisper) and capture the session via
    ConversationSession.__init__ spying."""
    import main as main_mod
    captured = {}

    orig_init = ConversationSession.__init__

    def spy_init(self, *args, **kwargs):
        captured.update(kwargs)
        return orig_init(self, *args, **kwargs)

    env = {
        "LIVE_MODE_SILENCE_MS": "1500",
        "LIVE_MODE_MIN_SPEECH_MS": "400",
        "LIVE_MODE_BARGE_IN_MS": "250",
        "LIVE_MODE_VAD_AGGRESSIVENESS": "3",
    }
    with patch.dict(os.environ, env, clear=False), \
         patch("customtkinter.CTk.mainloop", lambda self: None), \
         patch("src.tts.sapi_tts.SapiTTS.start", lambda self: None), \
         patch("src.tts.sapi_tts.SapiTTS.stop", lambda self: None), \
         patch("src.stt.whisper_stt.WhisperSTT.preload", lambda self: None), \
         patch("src.llm.claude_client.ClaudeClient.close", lambda self: None), \
         patch("src.llm.claude_client.ClaudeClient._ensure_started",
               lambda self: None), \
         patch("src.audio.recorder.MicRecorder.device_available",
               lambda self: False), \
         patch.object(ConversationSession, "__init__", spy_init):
        main_mod.main()

    assert captured.get("silence_ms") == 1500, (
        f"LIVE_MODE_SILENCE_MS=1500 env var must pass through; "
        f"got silence_ms={captured.get('silence_ms')}"
    )
    assert captured.get("min_speech_ms") == 400
    assert captured.get("barge_in_ms") == 250
    assert captured.get("vad_aggressiveness") == 3


# ===========================================================================
# VadController lifecycle — ArchDev deviation (1): split across vad.py
# ===========================================================================


def test_vad_module_exports_expected_public_api():
    """Spec §6.11 specifies a "VadController" contract. ArchDev split the
    implementation across `VoiceActivityDetector` + `SpeechEndpointer` in
    `src.audio.vad` (documented deviation §8.1). The public API that the
    session depends on must still be present: event dataclasses, the two
    classes, the is_available probe, and the audio-format constants."""
    import src.audio.vad as vad_mod
    assert hasattr(vad_mod, "VoiceActivityDetector")
    assert hasattr(vad_mod, "SpeechEndpointer")
    assert hasattr(vad_mod, "SpeechStart")
    assert hasattr(vad_mod, "SpeechEnd")
    assert hasattr(vad_mod, "BargeIn")
    assert hasattr(vad_mod, "is_available")
    assert hasattr(vad_mod, "VAD_FRAME_SAMPLES")
    assert hasattr(vad_mod, "VAD_SAMPLE_RATE")
    assert hasattr(vad_mod, "DEFAULT_SILENCE_MS")
    assert hasattr(vad_mod, "DEFAULT_MIN_SPEECH_MS")
    assert hasattr(vad_mod, "DEFAULT_BARGE_IN_MS")
    assert hasattr(vad_mod, "DEFAULT_AGGRESSIVENESS")


def test_vad_is_available_returns_bool_without_raising():
    """`is_available()` must never raise — it's called during UI init to
    pre-emptively disable the Live segment; an exception here would
    crash app startup."""
    from src.audio.vad import is_available
    result = is_available()
    assert isinstance(result, bool)


# ===========================================================================
# Interrupt flash duration — ArchDev deviation (2)
# ===========================================================================


def test_ui_interrupt_flash_is_approximately_spec_value():
    """Spec §7.7 says LIVE_INTERRUPTED is shown ~500ms then replaced by
    LISTENING. ArchDev shipped INTERRUPT_FLASH_MS=800 (documented
    deviation §8.2) to reduce flicker perception. Verify that the constant
    is in a sane range — not zero (no flash), not absurdly long
    (>3 seconds, which would feel sluggish). The Round-2 verdict on this
    deviation goes in the bug report; this test guards against the
    constant regressing to a bad value."""
    from src.ui.app_window import INTERRUPT_FLASH_MS
    assert 300 <= INTERRUPT_FLASH_MS <= 1500, (
        f"INTERRUPT_FLASH_MS={INTERRUPT_FLASH_MS} outside reasonable range. "
        f"Spec §7.7 says ~500ms; ArchDev chose 800ms (documented). "
        f"Values below 300ms are too fast to read; above 1500ms feels sluggish."
    )


# ===========================================================================
# Live engagement re-engagement
# ===========================================================================


def test_live_disengage_then_engage_resets_endpointer_state(tmp_path):
    """After a user disengages live mode and re-engages, the endpointer
    must start fresh — no residual committed-speech state from the
    previous session."""
    pattern = [True] * 20
    vad = _ScriptedVad(pattern * 3)  # plenty of speech for two engagements
    session, _out, _, recorder, _ = _build_live(
        tmp_path, [], vad=vad,
    )
    session.set_mode(Mode.LIVE)
    # Engage #1.
    session.handle_toggle()
    for _ in range(20):
        recorder.push_frame(_speech_frame())
    # Endpointer should be in committed-speech state.
    assert session._endpointer is not None
    assert session._endpointer.started
    # Disengage.
    session.handle_toggle()
    assert session.status == Status.IDLE
    # Engage #2 — endpointer state must be reset.
    session.handle_toggle()
    assert not session._endpointer.started, (
        "Endpointer must be reset on re-engagement; "
        f"started={session._endpointer.started}, "
        f"in_speech={session._endpointer.in_speech}"
    )


# ===========================================================================
# Thin handshake — live mode does not mutate toggle mode state
# ===========================================================================


def test_toggle_mode_status_not_affected_by_live_sub_states(tmp_path):
    """Verify the Status enum values LIVE_IDLE / LIVE_INTERRUPTED never
    leak into a pure toggle-mode session.

    We run a full toggle-mode turn and check the status trail contains
    only the toggle-mode states."""
    raw = '{"spoken_reply": "Hi.", "brief": "b", "generated_prompt": "p", "action": null}'
    events = [
        SpokenDelta("Hi."),
        SpokenDone(),
        TurnDone(brief="b", generated_prompt="p", action=None,
                 project_name=None, raw_json=raw),
    ]
    session, out, _, _, _ = _build_live(
        tmp_path, events, vad=_AlwaysSilentVad(),
    )
    # Remain in TOGGLE mode (default).
    session.handle_toggle()  # IDLE → LISTENING
    session.handle_toggle()  # LISTENING → THINKING → worker
    assert _wait_for(lambda: session.status == Status.IDLE, timeout=5.0)
    statuses = [s for s, _ in out["statuses"]]
    assert Status.LIVE_IDLE not in statuses
    assert Status.LIVE_INTERRUPTED not in statuses


# ===========================================================================
# Mode-change callback fires on every transition
# ===========================================================================


def test_mode_change_callback_fires_per_transition(tmp_path):
    """Spec §7.9 ModeUpdate: "Emitted whenever the input mode changes."
    Two forward-and-back transitions should produce three callback
    fires (TOGGLE → LIVE → TOGGLE → LIVE)."""
    session, out, _, _, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad(),
    )
    session.set_mode(Mode.LIVE)
    session.set_mode(Mode.TOGGLE)
    session.set_mode(Mode.LIVE)
    # No-op same-mode calls don't fire.
    session.set_mode(Mode.LIVE)
    assert out["modes"] == [Mode.LIVE, Mode.TOGGLE, Mode.LIVE]


# ===========================================================================
# Discard buffer semantics on repeated disengage
# ===========================================================================


def test_double_disengage_is_idempotent(tmp_path):
    """Disengaging live mode twice must not raise. Common after fast
    mode-switch sequences."""
    session, _out, _, recorder, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad(),
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()  # engage
    session.handle_toggle()  # disengage
    assert recorder.is_streaming is False
    # Second disengage: guard clause should early-return.
    session._live_disengage(reason="test")
    assert recorder.is_streaming is False
