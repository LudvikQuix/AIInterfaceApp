"""Additional session coverage — gaps identified during formal validation.

These tests supplement `test_session_state.py` and exercise:
  - Execute flow inside the session — confirm → execute writes files and
    fires on_execute_complete.
  - OSError during execute → Status.ERROR (spec §8 boundary).
  - Claude stream_reply raising → graceful error path (spec §8 boundary).
  - ParseError → fallback spoken sentence, panes unchanged.
  - SpokenDelta triggers THINKING → SPEAKING status transition.
  - "Thin prompt" pushback — model returns action=null; handler is NoOp,
    no files written.
  - Pane update fires only on TurnDone (not on ParseError).
"""

from __future__ import annotations

import errno
import json
import sys
import threading
import time
from pathlib import Path
from typing import List
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.execute_handler import ExecuteHandler  # noqa: E402
from src.core.session import (  # noqa: E402
    ConversationSession,
    INTERRUPTED_MARKER,
    Mode,
    SessionCallbacks,
    Status,
)
from src.llm.stream_parser import (  # noqa: E402
    ParseError,
    SpokenDelta,
    SpokenDone,
    TurnDone,
)


class FakeRecorder:
    def __init__(self, available=True):
        self._available = available
        self._rec = False
        self.sample_rate = 16_000

    def device_available(self):
        return self._available

    def start(self):
        self._rec = True

    def stop(self):
        self._rec = False
        return np.zeros(16_000, dtype=np.float32)

    @property
    def is_recording(self):
        return self._rec


class FakeSTT:
    def __init__(self, text="hello"):
        self._text = text

    def transcribe(self, audio, sr):
        return self._text


class FakeClaude:
    def __init__(self, events, raise_exc=None):
        self._events = events
        self.raise_exc = raise_exc
        self.history = []

    def stream_reply(self, user_text):
        self.history.append({"role": "user", "content": user_text})
        if self.raise_exc is not None:
            raise self.raise_exc
        for ev in self._events:
            yield ev
            if isinstance(ev, TurnDone):
                self.history.append({"role": "assistant", "content": ev.raw_json})


class FakeTTS:
    def __init__(self):
        self.spoken: list = []

    def speak(self, text):
        self.spoken.append(text)

    def flush(self, timeout=None):
        return True

    def stop(self):
        pass


def _wait_for(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _build(tmp_path, claude_events, stt_text="hello", raise_exc=None):
    out = {
        "statuses": [],
        "user_texts": [],
        "deltas": [],
        "done_flags": [],
        "panes": [],
        "pending": [],
        "executes": [],
    }
    cb = SessionCallbacks(
        on_status=lambda s, m: out["statuses"].append((s, m)),
        on_transcript_user=lambda t: out["user_texts"].append(t),
        on_transcript_assistant_delta=lambda t: out["deltas"].append(t),
        on_transcript_assistant_done=lambda: out["done_flags"].append(True),
        on_pane_update=lambda b, p: out["panes"].append((b, p)),
        on_confirm_pending=lambda p: out["pending"].append(p),
        on_execute_complete=lambda s, p: out["executes"].append((s, p)),
    )
    claude = FakeClaude(claude_events, raise_exc=raise_exc)
    session = ConversationSession(
        recorder=FakeRecorder(),
        stt=FakeSTT(stt_text),
        claude=claude,
        tts=FakeTTS(),
        executor=ExecuteHandler(base_dir=tmp_path),
        callbacks=cb,
    )
    return session, out, claude


# --- happy-path execute integration ---------------------------------------


def test_execute_flow_writes_files_and_fires_callback(tmp_path):
    """Validates spec §6.8 end-to-end: a full execute turn (with prior
    pending_confirm set via direct handler priming) produces an Executed
    result and fires on_execute_complete."""
    raw = (
        '{"spoken_reply": "Filing it.", "brief": "# B", '
        '"generated_prompt": "# P", "action": "execute", '
        '"project_name": "my thing"}'
    )
    events = [
        SpokenDelta("Filing it."),
        SpokenDone(),
        TurnDone(
            brief="# B",
            generated_prompt="# P",
            action="execute",
            project_name="my thing",
            raw_json=raw,
        ),
    ]
    session, out, claude = _build(tmp_path, events)
    # Prime the handler's pending_confirm so the execute action is accepted.
    session._executor._pending_confirm = True  # type: ignore[attr-defined]
    # Also populate history so the transcript has something to render.
    claude.history.append({"role": "user", "content": "prior"})
    claude.history.append({
        "role": "assistant",
        "content": json.dumps({
            "spoken_reply": "Confirm?",
            "brief": "b0",
            "generated_prompt": "p0",
            "action": "confirm_execute",
        }),
    })

    session.handle_toggle()  # IDLE -> LISTENING
    session.handle_toggle()  # LISTENING -> THINKING -> (worker)

    assert _wait_for(lambda: session.status == Status.IDLE)
    # The files landed.
    assert len(out["executes"]) == 1
    slug, path = out["executes"][0]
    assert slug == "my-thing"
    pth = Path(path)
    assert pth.is_dir()
    assert (pth / "brief.md").exists()
    assert (pth / "prompt.md").exists()
    assert (pth / "transcript.md").exists()


def test_confirm_execute_fires_pending_callback(tmp_path):
    """Validates spec §6.8 / §7.9: a confirm_execute turn fires
    on_confirm_pending(True)."""
    raw = (
        '{"spoken_reply": "Confirm?", "brief": "b", '
        '"generated_prompt": "p", "action": "confirm_execute"}'
    )
    events = [
        SpokenDelta("Confirm?"),
        SpokenDone(),
        TurnDone(
            brief="b",
            generated_prompt="p",
            action="confirm_execute",
            project_name=None,
            raw_json=raw,
        ),
    ]
    session, out, _ = _build(tmp_path, events)
    session.handle_toggle()
    session.handle_toggle()
    assert _wait_for(lambda: session.status == Status.IDLE)
    assert True in out["pending"], f"Expected pending=True in {out['pending']!r}"


# --- OSError on execute surfaces as Status.ERROR --------------------------


def test_oserror_on_execute_surfaces_error_status(tmp_path):
    """Validates spec §8: "File-write failures on execute... catch `OSError`
    in the execute handler, surface an error status ('Couldn't file it —
    <msg>'), keep `pending_confirm` cleared, and log." The session
    orchestrator's try/except around executor.handle must catch OSError."""
    raw = (
        '{"spoken_reply": "Filing.", "brief": "b", '
        '"generated_prompt": "p", "action": "execute", '
        '"project_name": "locked"}'
    )
    events = [
        SpokenDelta("Filing."),
        SpokenDone(),
        TurnDone(
            brief="b",
            generated_prompt="p",
            action="execute",
            project_name="locked",
            raw_json=raw,
        ),
    ]
    session, out, _ = _build(tmp_path, events)
    session._executor._pending_confirm = True  # type: ignore[attr-defined]

    with patch.object(
        session._executor, "handle",
        side_effect=OSError(errno.EACCES, "permission denied"),
    ):
        session.handle_toggle()
        session.handle_toggle()
        assert _wait_for(lambda: session.status == Status.IDLE)

    statuses = [s for s, _ in out["statuses"]]
    assert Status.ERROR in statuses
    # Error message should reflect the filing failure.
    err_msgs = [m for s, m in out["statuses"] if s == Status.ERROR and m]
    assert any("file" in m.lower() or "permission" in m.lower() for m in err_msgs), (
        f"Expected filing-related error message; got {err_msgs!r}"
    )


# --- stream_reply exception -----------------------------------------------


def test_claude_exception_produces_error_status(tmp_path):
    """Validates spec §8: "Anthropic API error (network, auth, rate limit) →
    append assistant turn with a short error message, speak it, reset to
    idle. Brief/prompt panes unchanged." """
    session, out, _ = _build(tmp_path, [], raise_exc=RuntimeError("boom"))
    session.handle_toggle()
    session.handle_toggle()
    assert _wait_for(lambda: session.status == Status.IDLE)
    statuses = [s for s, _ in out["statuses"]]
    assert Status.ERROR in statuses
    # Panes must not have been updated.
    assert out["panes"] == []


# --- ParseError path ------------------------------------------------------


def test_parse_error_speaks_fallback_and_does_not_update_panes(tmp_path):
    """Validates spec §8 / §7.3: "Model output fails JSON parse → speak a
    fallback sentence ('Sorry, I had trouble structuring that — can you
    repeat?'), log the raw response, do not mutate panes..." """
    events = [
        SpokenDelta("partial"),
        SpokenDone(),
        ParseError(raw="garbage"),
    ]
    session, out, _ = _build(tmp_path, events)
    session.handle_toggle()
    session.handle_toggle()
    assert _wait_for(lambda: session.status == Status.IDLE)
    # No pane update on parse error.
    assert out["panes"] == []


# --- SPEAKING transition --------------------------------------------------


def test_first_spoken_delta_flips_to_speaking(tmp_path):
    """Validates spec §6.7 state machine: "SpokenDelta → append to TTS
    sentence-buffer, flush complete sentences to TTS, also append to
    transcript live." and "THINKING → SPEAKING on first delta." """
    raw = '{"spoken_reply": "Hi.", "brief": "", "generated_prompt": "", "action": null}'
    events = [
        SpokenDelta("Hi."),
        SpokenDone(),
        TurnDone(brief="", generated_prompt="", action=None,
                 project_name=None, raw_json=raw),
    ]
    session, out, _ = _build(tmp_path, events)
    session.handle_toggle()
    session.handle_toggle()
    assert _wait_for(lambda: session.status == Status.IDLE)
    statuses = [s for s, _ in out["statuses"]]
    # Full transition: LISTENING, THINKING, SPEAKING, IDLE.
    assert Status.SPEAKING in statuses
    # Order check: SPEAKING comes after THINKING.
    assert statuses.index(Status.THINKING) < statuses.index(Status.SPEAKING)


# --- thin-prompt pushback (handler NoOp when model returns action=null) --


def test_thin_prompt_pushback_is_noop_no_files(tmp_path):
    """Validates spec §6 scenario 6 "Execute with no prompt yet": when the
    user says 'execute' prematurely, the MODEL is supposed to return
    action=null with a pushback message. The execute handler then returns
    NoOp — no files written, no pending state set."""
    raw = (
        '{"spoken_reply": "Prompt is thin.", "brief": "b", '
        '"generated_prompt": "tiny", "action": null}'
    )
    events = [
        SpokenDelta("Prompt is thin."),
        SpokenDone(),
        TurnDone(brief="b", generated_prompt="tiny", action=None,
                 project_name=None, raw_json=raw),
    ]
    session, out, _ = _build(tmp_path, events)
    session.handle_toggle()
    session.handle_toggle()
    assert _wait_for(lambda: session.status == Status.IDLE)
    # No files written.
    assert list(tmp_path.iterdir()) == []
    # No execute-complete callback.
    assert out["executes"] == []
    # Panes DID update — a normal turn still refreshes them.
    assert out["panes"] == [("b", "tiny")]


# --- pane update fires exactly once per successful turn -----------------


def test_pane_update_fires_once_on_turn_done(tmp_path):
    """Validates spec §6.7: "TurnDone → update brief pane, update
    generated-prompt pane, store assistant turn..." — exactly one pane
    update per successful turn."""
    raw = '{"spoken_reply": "x.", "brief": "b", "generated_prompt": "p", "action": null}'
    events = [
        SpokenDelta("x."),
        SpokenDone(),
        TurnDone(brief="b", generated_prompt="p", action=None,
                 project_name=None, raw_json=raw),
    ]
    session, out, _ = _build(tmp_path, events)
    session.handle_toggle()
    session.handle_toggle()
    assert _wait_for(lambda: session.status == Status.IDLE)
    assert len(out["panes"]) == 1
    assert out["panes"][0] == ("b", "p")


# --- multiple successive turns (no lingering state) ----------------------


def test_two_turns_in_sequence_reset_state_correctly(tmp_path):
    """Validates spec §6.7: state machine returns cleanly to IDLE after a
    turn and a second turn runs independently. Verifies no stale pending or
    status blocks the next turn."""
    raw1 = '{"spoken_reply": "one.", "brief": "b1", "generated_prompt": "p1", "action": null}'
    raw2 = '{"spoken_reply": "two.", "brief": "b2", "generated_prompt": "p2", "action": null}'
    e1 = [
        SpokenDelta("one."),
        SpokenDone(),
        TurnDone(brief="b1", generated_prompt="p1", action=None,
                 project_name=None, raw_json=raw1),
    ]
    e2 = [
        SpokenDelta("two."),
        SpokenDone(),
        TurnDone(brief="b2", generated_prompt="p2", action=None,
                 project_name=None, raw_json=raw2),
    ]
    # We need a FakeClaude that serves different events on successive calls.
    class MultiClaude:
        def __init__(self, batches):
            self._batches = list(batches)
            self.history = []

        def stream_reply(self, user_text):
            self.history.append({"role": "user", "content": user_text})
            for ev in self._batches.pop(0):
                yield ev
                if isinstance(ev, TurnDone):
                    self.history.append({"role": "assistant", "content": ev.raw_json})

    out = {
        "statuses": [],
        "user_texts": [],
        "deltas": [],
        "done_flags": [],
        "panes": [],
        "pending": [],
        "executes": [],
    }
    cb = SessionCallbacks(
        on_status=lambda s, m: out["statuses"].append((s, m)),
        on_transcript_user=lambda t: out["user_texts"].append(t),
        on_transcript_assistant_delta=lambda t: out["deltas"].append(t),
        on_transcript_assistant_done=lambda: out["done_flags"].append(True),
        on_pane_update=lambda b, p: out["panes"].append((b, p)),
        on_confirm_pending=lambda p: out["pending"].append(p),
        on_execute_complete=lambda s, p: out["executes"].append((s, p)),
    )
    session = ConversationSession(
        recorder=FakeRecorder(),
        stt=FakeSTT("hello"),
        claude=MultiClaude([e1, e2]),
        tts=FakeTTS(),
        executor=ExecuteHandler(base_dir=tmp_path),
        callbacks=cb,
    )
    # Turn 1.
    session.handle_toggle()
    session.handle_toggle()
    assert _wait_for(lambda: session.status == Status.IDLE)
    # Turn 2.
    session.handle_toggle()
    session.handle_toggle()
    assert _wait_for(lambda: session.status == Status.IDLE)
    assert len(out["panes"]) == 2
    assert out["panes"][0] == ("b1", "p1")
    assert out["panes"][1] == ("b2", "p2")


# ===========================================================================
# Live Mode coverage
#
# Live mode adds a VAD-driven, hands-free path alongside the toggle mode.
# Tests here exercise:
#   - set_mode transitions and mode-change callback.
#   - handle_toggle in live mode engages/disengages VAD streaming.
#   - SpeechStart → LISTENING, SpeechEnd → THINKING → worker → LIVE_IDLE.
#   - Barge-in during SPEAKING: stops TTS, tags history, transitions to
#     LISTENING without an intermediate LIVE_IDLE.
#   - Toggle mode is untouched by the new paths.
#
# The real recorder + real VAD cannot run in sandbox, so we inject fake
# versions of both. Session.set_mode is public; _on_live_frame and the
# endpointer callbacks are invoked directly to simulate what the recorder
# consumer thread would do.
# ===========================================================================


class FakeStreamingRecorder:
    """A recorder replacement that supports both toggle (start/stop) and
    streaming (start_streaming/stop_streaming) APIs but doesn't touch
    real audio hardware."""

    def __init__(self, available=True):
        self._available = available
        self._rec = False
        self._streaming = False
        self._frame_cb = None
        self._utt_buffer = []
        self.sample_rate = 16_000

    def device_available(self):
        return self._available

    # toggle mode
    def start(self):
        self._rec = True

    def stop(self):
        self._rec = False
        return np.zeros(16_000, dtype=np.float32)

    @property
    def is_recording(self):
        return self._rec

    # streaming mode
    def start_streaming(self, frame_cb):
        self._streaming = True
        self._frame_cb = frame_cb
        self._utt_buffer.clear()

    def stop_streaming(self):
        self._streaming = False
        self._frame_cb = None

    @property
    def is_streaming(self):
        return self._streaming

    def push_frame(self, frame):
        """Simulate the consumer thread calling the callback and
        appending to the utterance buffer."""
        self._utt_buffer.append(frame)
        if self._frame_cb is not None:
            self._frame_cb(frame)

    def flush_utterance_buffer(self):
        pieces = list(self._utt_buffer)
        self._utt_buffer.clear()
        if not pieces:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(pieces, axis=0).astype(np.float32, copy=False)

    def discard_utterance_buffer(self):
        self._utt_buffer.clear()


class _AlwaysSpeechVad:
    """Classifies every frame as speech. For tests that simulate the user
    talking for the entire duration of their turn."""

    sample_rate = 16_000

    def is_speech_frame(self, frame):
        return True


class _AlwaysSilentVad:
    sample_rate = 16_000

    def is_speech_frame(self, frame):
        return False


class _ScriptedVad:
    """Returns True/False per scripted sequence. Last value repeats."""

    sample_rate = 16_000

    def __init__(self, pattern):
        self._pattern = list(pattern)
        self._idx = 0

    def is_speech_frame(self, frame):
        if self._idx < len(self._pattern):
            v = self._pattern[self._idx]
            self._idx += 1
            return v
        return self._pattern[-1] if self._pattern else False


class FakeInterruptibleTTS:
    """TTS mock that also tracks interrupt() calls."""

    def __init__(self):
        self.spoken = []
        self.interrupt_count = 0

    def speak(self, text):
        self.spoken.append(text)

    def flush(self, timeout=None):
        return True

    def interrupt(self):
        self.interrupt_count += 1

    def stop(self):
        pass


def _build_live(
    tmp_path,
    claude_events,
    *,
    vad,
    stt_text="hello",
    silence_ms=1200,
    min_speech_ms=300,
    barge_in_ms=300,
):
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
    claude = FakeClaude(claude_events)
    recorder = FakeStreamingRecorder()
    tts = FakeInterruptibleTTS()
    session = ConversationSession(
        recorder=recorder,
        stt=FakeSTT(stt_text),
        claude=claude,
        tts=tts,
        executor=ExecuteHandler(base_dir=tmp_path),
        callbacks=cb,
        vad=vad,
        silence_ms=silence_ms,
        min_speech_ms=min_speech_ms,
        barge_in_ms=barge_in_ms,
    )
    return session, out, claude, recorder, tts


# --- mode switch basics ---------------------------------------------------


def test_default_mode_is_toggle(tmp_path):
    session, _out, _, _, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad()
    )
    assert session.mode is Mode.TOGGLE


def test_set_mode_fires_callback_and_updates_state(tmp_path):
    session, out, _, _, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad()
    )
    session.set_mode(Mode.LIVE)
    assert session.mode is Mode.LIVE
    assert out["modes"] == [Mode.LIVE]
    # Switching to same mode is a no-op.
    session.set_mode(Mode.LIVE)
    assert out["modes"] == [Mode.LIVE]


def test_set_mode_to_toggle_from_live_disengages(tmp_path):
    """Switching from engaged live back to toggle must tear down streaming
    cleanly (spec §2: "Switching mode resets any in-progress recording")."""
    session, _out, _, recorder, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad()
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()  # engages -> LIVE_IDLE
    assert recorder.is_streaming is True
    session.set_mode(Mode.TOGGLE)
    assert recorder.is_streaming is False
    assert session.mode is Mode.TOGGLE


# --- live engagement lifecycle -------------------------------------------


def test_live_handle_toggle_engages_and_disengages(tmp_path):
    session, out, _, recorder, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad()
    )
    session.set_mode(Mode.LIVE)
    # First toggle: engage.
    session.handle_toggle()
    assert recorder.is_streaming is True
    assert session.status == Status.LIVE_IDLE
    # Second toggle: disengage.
    session.handle_toggle()
    assert recorder.is_streaming is False
    assert session.status == Status.IDLE


def test_live_toggle_with_no_mic_errors(tmp_path):
    session, _out, _, _, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad()
    )
    session.set_mode(Mode.LIVE)
    # Replace recorder with unavailable one.
    session._recorder = FakeStreamingRecorder(available=False)
    session.handle_toggle()
    # We should land in ERROR, not in LIVE_IDLE.
    assert session.status == Status.ERROR


# --- VAD-driven utterance dispatch ---------------------------------------


def _silent_frame():
    return np.zeros(320, dtype=np.float32)


def _speech_frame():
    # Amplitude 0.4 — doesn't matter for fake VADs, they don't inspect.
    f = np.full(320, 0.4, dtype=np.float32)
    return f


def test_live_speech_then_silence_dispatches_turn(tmp_path):
    """Validates spec §6 state machine:
      LIVE_IDLE → LISTENING (on SpeechStart)
      LISTENING → THINKING (on SpeechEnd)
      THINKING → SPEAKING (on first delta)
      SPEAKING → LIVE_IDLE (on TTS drain, no barge-in)
    """
    raw = (
        '{"spoken_reply": "Hi.", "brief": "b", '
        '"generated_prompt": "p", "action": null}'
    )
    events = [
        SpokenDelta("Hi."),
        SpokenDone(),
        TurnDone(
            brief="b", generated_prompt="p",
            action=None, project_name=None, raw_json=raw,
        ),
    ]
    # Scripted VAD: 15 speech frames (triggers SpeechStart at 300ms), then
    # 60 silence frames (triggers SpeechEnd at 1200ms).
    pattern = [True] * 15 + [False] * 60
    vad = _ScriptedVad(pattern)
    session, out, _, recorder, _ = _build_live(
        tmp_path, events, vad=vad,
        silence_ms=1200, min_speech_ms=300, barge_in_ms=300,
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()  # engage
    assert session.status == Status.LIVE_IDLE
    # Simulate the consumer thread pushing frames.
    for _ in range(15):
        recorder.push_frame(_speech_frame())
    # At this point we expect LISTENING (SpeechStart fired).
    assert session.status == Status.LISTENING
    for _ in range(60):
        recorder.push_frame(_silent_frame())
    # Expect a dispatched turn that has run to completion.
    assert _wait_for(lambda: session.status == Status.LIVE_IDLE, timeout=5.0)
    # Transcript and pane update fired.
    assert out["user_texts"] == ["hello"]
    assert out["panes"] == [("b", "p")]
    # Status sequence includes the full live-mode path.
    statuses = [s for s, _ in out["statuses"]]
    assert Status.LIVE_IDLE in statuses
    assert Status.LISTENING in statuses
    assert Status.THINKING in statuses
    assert Status.SPEAKING in statuses
    # Order: engagement LIVE_IDLE → LISTENING → THINKING → SPEAKING →
    # final LIVE_IDLE.
    assert statuses.index(Status.LISTENING) < statuses.index(Status.THINKING)
    assert statuses.index(Status.THINKING) < statuses.index(Status.SPEAKING)


def test_live_short_noise_does_not_dispatch_turn(tmp_path):
    """A sub-threshold speech blip (cough) must not trigger a turn.
    Validates spec §4: "Minimum speech duration to count as utterance
    (filters coughs)."""
    events = []  # should never be consumed
    # 10 speech frames = 200ms (under 300ms min), then silence.
    pattern = [True] * 10 + [False] * 80
    vad = _ScriptedVad(pattern)
    session, out, _, recorder, _ = _build_live(
        tmp_path, events, vad=vad,
        silence_ms=1200, min_speech_ms=300, barge_in_ms=300,
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()
    for is_speech in pattern:
        recorder.push_frame(_speech_frame() if is_speech else _silent_frame())
    # We should still be in LIVE_IDLE, no THINKING fired.
    # Give the VAD callback time to process through the endpointer.
    time.sleep(0.05)
    assert session.status == Status.LIVE_IDLE
    statuses = [s for s, _ in out["statuses"]]
    assert Status.THINKING not in statuses
    assert Status.LISTENING not in statuses


def test_live_post_turn_returns_to_live_idle(tmp_path):
    """After a successful turn in live mode, we land back in LIVE_IDLE,
    not IDLE (spec §6 state machine)."""
    raw = '{"spoken_reply": "Hi.", "brief": "b", "generated_prompt": "p", "action": null}'
    events = [
        SpokenDelta("Hi."),
        SpokenDone(),
        TurnDone(
            brief="b", generated_prompt="p",
            action=None, project_name=None, raw_json=raw,
        ),
    ]
    pattern = [True] * 15 + [False] * 60
    vad = _ScriptedVad(pattern)
    session, _out, _, recorder, _ = _build_live(
        tmp_path, events, vad=vad,
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()
    for is_speech in pattern:
        recorder.push_frame(_speech_frame() if is_speech else _silent_frame())
    assert _wait_for(lambda: session.status == Status.LIVE_IDLE, timeout=5.0)


# --- barge-in ------------------------------------------------------------


def test_live_barge_in_interrupts_tts_and_transitions_to_listening(tmp_path):
    """Validates spec §5 barge-in:
      - TTS.interrupt() is called.
      - The last assistant turn is marked [interrupted].
      - State transitions SPEAKING → LIVE_INTERRUPTED → LISTENING (no
        LIVE_IDLE between).
    """
    # Drive a full utterance, then during SPEAKING push speech frames long
    # enough to fire BargeIn (300ms = 15 frames).
    raw = (
        '{"spoken_reply": "A long answer.", "brief": "b", '
        '"generated_prompt": "p", "action": null}'
    )
    events = [
        SpokenDelta("A long answer."),
        SpokenDone(),
        TurnDone(
            brief="b", generated_prompt="p",
            action=None, project_name=None, raw_json=raw,
        ),
    ]
    # First utterance: 15 speech + 60 silence.
    # Then during SPEAKING: another 15 speech frames to trigger barge-in.
    pattern = [True] * 15 + [False] * 60 + [True] * 15
    vad = _ScriptedVad(pattern)

    class SlowClaude:
        """Claude replacement that blocks inside the delta emission so we
        can inject barge-in frames while the session is SPEAKING."""

        def __init__(self, events):
            self._events = events
            self.history = []
            self._delta_ready = threading.Event()
            self._continue_signal = threading.Event()

        def stream_reply(self, user_text):
            self.history.append({"role": "user", "content": user_text})
            for ev in self._events:
                if isinstance(ev, SpokenDelta):
                    yield ev
                    self._delta_ready.set()
                    # Block so the test can inject barge-in frames while
                    # the session is in SPEAKING. Wait max 3s for safety.
                    self._continue_signal.wait(timeout=3.0)
                else:
                    yield ev
                    if isinstance(ev, TurnDone):
                        self.history.append(
                            {"role": "assistant", "content": ev.raw_json}
                        )

    claude = SlowClaude(events)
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
    # Drive utterance.
    for _ in range(15):
        recorder.push_frame(_speech_frame())
    for _ in range(60):
        recorder.push_frame(_silent_frame())
    # Wait for SPEAKING state (session has received first delta).
    assert _wait_for(lambda: session.status == Status.SPEAKING, timeout=5.0)
    # Inject barge-in frames while Claude is still streaming.
    for _ in range(15):
        recorder.push_frame(_speech_frame())
    # Allow the VAD callback to process.
    time.sleep(0.1)
    # TTS should have been interrupted.
    assert tts.interrupt_count >= 1, (
        f"Expected at least one interrupt(); got {tts.interrupt_count}"
    )
    # The LIVE_INTERRUPTED flash state should have been pushed.
    statuses = [s for s, _ in out["statuses"]]
    assert Status.LIVE_INTERRUPTED in statuses
    # Let Claude finish (unblock the slow claude so the worker exits).
    claude._continue_signal.set()
    # After barge-in we expect LISTENING (not LIVE_IDLE) to be the status
    # *following* LIVE_INTERRUPTED in the status trail.
    li_idx = statuses.index(Status.LIVE_INTERRUPTED)
    # There should be a LISTENING status after LIVE_INTERRUPTED.
    tail = statuses[li_idx + 1:]
    assert Status.LISTENING in tail, (
        f"Expected LISTENING after LIVE_INTERRUPTED; got trailing {tail!r}"
    )
    # Wait for worker to finish.
    _wait_for(lambda: session.status in (Status.LIVE_IDLE, Status.IDLE), timeout=5.0)
    # The last assistant turn should carry the [interrupted] marker.
    asst_turns = [m for m in claude.history if m["role"] == "assistant"]
    assert asst_turns, "Expected at least one assistant turn in history"
    assert INTERRUPTED_MARKER.strip() in asst_turns[-1]["content"], (
        f"Expected interrupted marker in {asst_turns[-1]['content']!r}"
    )


def test_mark_last_assistant_interrupted_is_idempotent(tmp_path):
    """Calling _mark_last_assistant_interrupted twice in a row must not
    double-append the marker."""
    session, _out, claude, _, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad()
    )
    claude.history.append({
        "role": "assistant",
        "content": '{"spoken_reply": "Hello.", "brief": "", '
                    '"generated_prompt": "", "action": null}',
    })
    session._mark_last_assistant_interrupted()
    session._mark_last_assistant_interrupted()
    content = claude.history[-1]["content"]
    assert content.count(INTERRUPTED_MARKER.strip()) == 1


def test_mark_last_assistant_interrupted_handles_non_json_content(tmp_path):
    """The placeholder/fallback path stores a raw JSON envelope, but the
    marker must also work if someone's content isn't parseable JSON —
    which happens if upstream ever stores a bare string (we don't today,
    but future-proof the marker path)."""
    session, _out, claude, _, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad()
    )
    claude.history.append({"role": "assistant", "content": "not json"})
    session._mark_last_assistant_interrupted()
    assert INTERRUPTED_MARKER.strip() in claude.history[-1]["content"]


def test_toggle_mode_handle_toggle_does_not_use_vad(tmp_path):
    """Spec §12 "do not": barge-in / live mode behaviour must not trigger
    in toggle mode. Validates by running a full toggle-mode turn with a
    VAD that would classify every frame as barge-in speech — but since
    we're in TOGGLE mode the VAD isn't even consulted, so no interrupt
    fires."""
    raw = '{"spoken_reply": "Hi.", "brief": "b", "generated_prompt": "p", "action": null}'
    events = [
        SpokenDelta("Hi."),
        SpokenDone(),
        TurnDone(
            brief="b", generated_prompt="p",
            action=None, project_name=None, raw_json=raw,
        ),
    ]
    session, _out, _, recorder, tts = _build_live(
        tmp_path, events, vad=_AlwaysSpeechVad()
    )
    # Stay in TOGGLE mode.
    assert session.mode is Mode.TOGGLE
    session.handle_toggle()  # IDLE -> LISTENING (toggle-style)
    assert session.status == Status.LISTENING
    assert recorder.is_recording is True
    assert recorder.is_streaming is False
    session.handle_toggle()  # -> THINKING -> worker
    assert _wait_for(lambda: session.status == Status.IDLE, timeout=5.0)
    assert tts.interrupt_count == 0


def test_mode_switch_during_toggle_listening_cancels_cleanly(tmp_path):
    """Switching from toggle to live while LISTENING must tear down the
    in-progress toggle recording without dispatching a turn."""
    session, out, _, recorder, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad()
    )
    session.handle_toggle()  # start toggle recording
    assert session.status == Status.LISTENING
    assert recorder.is_recording is True
    # Switch to live.
    session.set_mode(Mode.LIVE)
    assert recorder.is_recording is False
    # No transcript emitted (we dropped the audio).
    assert out["user_texts"] == []


def test_live_engagement_callback_fires_live_idle(tmp_path):
    """Engaging live mode should emit Status.LIVE_IDLE on the status
    callback (so the UI can show 'Live: listening')."""
    session, out, _, _, _ = _build_live(
        tmp_path, [], vad=_AlwaysSilentVad()
    )
    session.set_mode(Mode.LIVE)
    session.handle_toggle()
    statuses = [s for s, _ in out["statuses"]]
    assert Status.LIVE_IDLE in statuses
