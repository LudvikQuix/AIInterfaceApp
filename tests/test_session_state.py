from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.execute_handler import ExecuteHandler  # noqa: E402
from src.core.session import (  # noqa: E402
    ConversationSession,
    SessionCallbacks,
    Status,
)
from src.llm.stream_parser import (  # noqa: E402
    SpokenDelta,
    SpokenDone,
    TurnDone,
)


class FakeRecorder:
    def __init__(self, available: bool = True) -> None:
        self._available = available
        self._rec = False
        self.sample_rate = 16_000

    def device_available(self) -> bool:
        return self._available

    def start(self) -> None:
        self._rec = True

    def stop(self) -> np.ndarray:
        self._rec = False
        return np.zeros(16_000, dtype=np.float32)

    @property
    def is_recording(self) -> bool:
        return self._rec


class FakeSTT:
    def __init__(self, text: str = "hello") -> None:
        self._text = text

    def transcribe(self, audio, sr):  # noqa: ANN001
        return self._text


class FakeClaude:
    def __init__(self, events):
        self._events = events
        self.history = []

    def stream_reply(self, user_text: str):
        self.history.append({"role": "user", "content": user_text})
        for ev in self._events:
            yield ev
            if isinstance(ev, TurnDone):
                self.history.append({"role": "assistant", "content": ev.raw_json})


class FakeTTS:
    def __init__(self) -> None:
        self.spoken = []

    def speak(self, text: str) -> None:
        self.spoken.append(text)

    def flush(self, timeout=None) -> bool:  # noqa: ANN001
        return True

    def stop(self) -> None:
        pass


def _wait_for(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _build_session(tmp_path, claude_events, stt_text="hello"):
    statuses = []
    user_texts = []
    deltas = []
    done_flags = []
    panes = []
    pending = []
    executes = []
    cb = SessionCallbacks(
        on_status=lambda s, m: statuses.append((s, m)),
        on_transcript_user=lambda t: user_texts.append(t),
        on_transcript_assistant_delta=lambda t: deltas.append(t),
        on_transcript_assistant_done=lambda: done_flags.append(True),
        on_pane_update=lambda b, p: panes.append((b, p)),
        on_confirm_pending=lambda p: pending.append(p),
        on_execute_complete=lambda s, p: executes.append((s, p)),
    )
    session = ConversationSession(
        recorder=FakeRecorder(),
        stt=FakeSTT(stt_text),
        claude=FakeClaude(claude_events),
        tts=FakeTTS(),
        executor=ExecuteHandler(base_dir=tmp_path),
        callbacks=cb,
    )
    return session, {
        "statuses": statuses,
        "user_texts": user_texts,
        "deltas": deltas,
        "done_flags": done_flags,
        "panes": panes,
        "pending": pending,
        "executes": executes,
    }


def test_happy_path(tmp_path):
    raw = (
        '{"spoken_reply": "Hi.", "brief": "# B", '
        '"generated_prompt": "# P", "action": null}'
    )
    events = [
        SpokenDelta("Hi."),
        SpokenDone(),
        TurnDone(
            brief="# B",
            generated_prompt="# P",
            action=None,
            project_name=None,
            raw_json=raw,
        ),
    ]
    session, out = _build_session(tmp_path, events)

    # Idle -> Listening
    session.handle_toggle()
    assert session.status == Status.LISTENING

    # Listening -> Thinking -> (worker) -> Idle
    session.handle_toggle()
    assert _wait_for(lambda: session.status == Status.IDLE, timeout=5.0)
    assert out["user_texts"] == ["hello"]
    assert "Hi." in "".join(out["deltas"])
    assert out["panes"] == [("# B", "# P")]


def test_no_mic_blocks_toggle(tmp_path):
    events = []
    session, out = _build_session(tmp_path, events)
    session._recorder = FakeRecorder(available=False)  # type: ignore[assignment]
    session.handle_toggle()
    # Should go to ERROR without entering LISTENING.
    statuses = [s for s, _m in out["statuses"]]
    assert Status.ERROR in statuses
    assert Status.LISTENING not in statuses


def test_toggle_ignored_during_thinking(tmp_path):
    # Build a session mid-think.
    session, _out = _build_session(tmp_path, [])
    session._status = Status.THINKING  # type: ignore[attr-defined]
    # Should be a no-op — no exception, no state change.
    session.handle_toggle()
    assert session.status == Status.THINKING


def test_empty_transcript_returns_to_idle(tmp_path):
    session, out = _build_session(tmp_path, [], stt_text="   ")
    session.handle_toggle()
    session.handle_toggle()
    assert _wait_for(lambda: session.status == Status.IDLE, timeout=5.0)
    # No user turn should be emitted for empty transcripts.
    assert out["user_texts"] == []
