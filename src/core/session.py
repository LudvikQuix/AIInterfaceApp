from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, List, Optional

import numpy as np

from ..audio.recorder import MicRecorder
from ..audio.vad import (
    BargeIn,
    SpeechEnd,
    SpeechEndpointer,
    SpeechStart,
    VoiceActivityDetector,
    DEFAULT_AGGRESSIVENESS,
    DEFAULT_BARGE_IN_MS,
    DEFAULT_MIN_SPEECH_MS,
    DEFAULT_SILENCE_MS,
)
from ..llm.claude_client import ClaudeClient
from ..llm.stream_parser import (
    ParseError,
    SpokenDelta,
    SpokenDone,
    TurnDone,
)
from ..stt.whisper_stt import WhisperSTT
from ..tts.sapi_tts import SapiTTS, split_into_sentences
from .approvals import (
    ApprovalDecision,
    ApprovalGate,
    ApprovalRequest,
    ApprovalScope,
    match_approval_phrase,
)
from .execute_handler import (
    Cancelled,
    ConfirmPending,
    Executed,
    ExecuteHandler,
    NoOp,
    Rejected,
)
from .prompt_handoff import (
    HandoffResult,
    HandoffSkipped,
    NoOpHandoff,
    PromptHandoff,
)


log = logging.getLogger(__name__)


class Status(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    ERROR = "error"
    # Live-mode states. LIVE_IDLE == "mic armed, VAD listening, no speech
    # yet". The LISTENING, THINKING, and SPEAKING states are reused while in
    # live mode — the UI disambiguates via the orthogonal Mode signal.
    LIVE_IDLE = "live_idle"
    # Transient: flashed briefly when barge-in triggers.
    LIVE_INTERRUPTED = "live_interrupted"
    # Voice-approval feature (spec `voice-approvals/spec.md` §5.3). Set
    # while a Claude-Code-side tool-permission prompt is waiting on a
    # user decision. Distinct from LIVE_INTERRUPTED (a transient flash)
    # and from the orthogonal `pending_confirm` flag (execute-it
    # handshake). The UI pins an amber banner and re-routes the mic to
    # the approval matcher while this status is live.
    AWAITING_APPROVAL = "awaiting_approval"


class Mode(str, Enum):
    """Two capture modes coexist; user picks via the UI selector."""
    TOGGLE = "toggle"
    LIVE = "live"


# Mark that gets appended to the spoken portion of an interrupted
# assistant turn in history. Spec §5: "so Claude knows it was cut".
INTERRUPTED_MARKER = " [interrupted]"


@dataclass
class SessionCallbacks:
    on_status: Callable[[Status, Optional[str]], None]
    on_transcript_user: Callable[[str], None]
    on_transcript_assistant_delta: Callable[[str], None]
    on_transcript_assistant_done: Callable[[], None]
    on_pane_update: Callable[[str, str], None]  # brief, generated_prompt
    on_confirm_pending: Callable[[bool], None]
    on_execute_complete: Callable[[str, str], None]  # slug, path
    # Optional (live-mode extension). Signalled on mode change so the UI
    # can re-render. Kept optional so existing callers don't have to
    # construct it.
    on_mode_change: Optional[Callable[[Mode], None]] = None
    # Optional (prompt-handoff extension, spec §7.1). Fires exactly once
    # per successful `Executed` turn, after `on_execute_complete`. The UI
    # uses it to extend the "Filed under <slug>" flash with the target
    # repo basename, or to surface a warning on failure.
    on_handoff_result: Optional[Callable[["HandoffResult"], None]] = None
    # Optional. If provided, the orchestrator calls it during target-repo
    # resolution to read the current value of the UI's "Target repo"
    # text field. `None` or empty string falls through to `.env` default.
    get_ui_target_repo_override: Optional[Callable[[], Optional[str]]] = None
    # Optional (voice-approval extension, spec §6.4 / §7.1). Fires when a
    # new permission request has entered AWAITING_APPROVAL and the UI
    # should render the banner. Carries full request metadata.
    on_approval_request: Optional[Callable[["ApprovalRequest"], None]] = None
    # Fires exactly once per request after the decision is posted (voice
    # / keyboard / UI / timeout / shutdown). The UI clears the banner and
    # appends a transcript line.
    on_approval_resolved: Optional[
        Callable[["ApprovalRequest", "ApprovalDecision"], None]
    ] = None


class ConversationSession:
    """Wires recorder + STT + Claude + TTS + execute handler.

    Two modes coexist:
      - TOGGLE: classic click-to-start / click-to-stop. Pre-existing
        behaviour; `handle_toggle()` drives it.
      - LIVE: VAD-driven, hands-free. `handle_toggle()` engages/disengages
        the always-on mic + VAD; the endpointer decides when each utterance
        ends and dispatches a turn.

    Only one mode is active at a time. The UI calls `set_mode(...)`; that
    cancels any in-progress capture cleanly before switching.
    """

    def __init__(
        self,
        recorder: MicRecorder,
        stt: WhisperSTT,
        claude: ClaudeClient,
        tts: SapiTTS,
        executor: ExecuteHandler,
        callbacks: SessionCallbacks,
        vad: Optional[VoiceActivityDetector] = None,
        silence_ms: int = DEFAULT_SILENCE_MS,
        min_speech_ms: int = DEFAULT_MIN_SPEECH_MS,
        barge_in_ms: int = DEFAULT_BARGE_IN_MS,
        vad_aggressiveness: int = DEFAULT_AGGRESSIVENESS,
        prompt_handoff: Optional[PromptHandoff] = None,
        default_target_repo: Optional[Path] = None,
        approval_gate: Optional[ApprovalGate] = None,
        approval_timeout_ms: int = 60_000,
        approval_max_retries: int = 1,
    ) -> None:
        self._recorder = recorder
        self._stt = stt
        self._claude = claude
        self._tts = tts
        self._executor = executor
        self._cb = callbacks
        # Default to a no-op handoff so existing callers (tests + older
        # integration paths) don't have to pass one. main.py overrides
        # with the factory-built impl.
        self._prompt_handoff: PromptHandoff = prompt_handoff or NoOpHandoff()
        self._default_target_repo = default_target_repo
        self._status = Status.IDLE
        self._mode = Mode.TOGGLE
        self._turn_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

        # Live-mode machinery — built lazily so non-live callers don't pay
        # the VAD import cost. Stored here so tests can inject fakes.
        self._vad_aggressiveness = vad_aggressiveness
        self._silence_ms = silence_ms
        self._min_speech_ms = min_speech_ms
        self._barge_in_ms = barge_in_ms
        self._vad: Optional[VoiceActivityDetector] = vad
        self._endpointer: Optional[SpeechEndpointer] = None
        # Live-mode sub-states beyond Status. These let the VAD callback
        # run without grabbing the main session lock on every 20 ms frame.
        self._live_engaged = False
        # While True, VAD treats incoming speech as barge-in rather than
        # normal utterance start. Set while TTS is playing.
        self._speaking_active = False
        # Set-once per engagement; tracks whether a turn is currently in
        # flight so we don't dispatch overlapping turns if the endpointer
        # mis-fires while we're mid-turn.
        self._turn_in_flight = threading.Event()
        # Lock guarding the endpointer — VAD callbacks and the state
        # machine both mutate it.
        self._ep_lock = threading.Lock()
        # Set by _on_barge_in when the user interrupts mid-TTS. Consumed
        # after the in-flight turn's assistant entry lands in history
        # (the ClaudeClient appends on TurnDone, after barge-in fires).
        self._interrupted_current_turn = False
        # Hard cap on a single utterance in live mode. Spec §8 "Extremely
        # long monologue with no pause" — if the user speaks for 60 s
        # without a 1200 ms silence, force an utterance_end so the buffer
        # doesn't grow unbounded. Counted in frames so the live callback
        # stays in integer math.
        self._max_utt_frames = 60_000 // 20  # 60 s / 20 ms per frame = 3000
        # Monotonic frame count during an active speech run (reset on
        # SpeechEnd / SpeechStart). Used only to enforce the 60 s cap.
        self._utt_frames = 0

        # ---- voice-approval machinery (spec voice-approvals/spec.md) ----
        # The gate bridges the SDK's async can_use_tool callback to this
        # session's sync turn-worker. None = feature inert (no ApprovalGate
        # built in main.py, or a unit test that doesn't care).
        self._approval_gate: Optional[ApprovalGate] = approval_gate
        # Timeout config. 0 disables the timeout entirely (debug-only).
        self._approval_timeout_ms = max(0, int(approval_timeout_ms))
        # Retry budget for "voice didn't match" re-prompts, per request.
        # After `retries` failed attempts the banner stays and the user
        # uses the buttons / keyboard.
        self._approval_max_retries = max(0, int(approval_max_retries))
        # Guards the approval queue + current-request slot. Short-lived
        # critical sections only; held across neither TTS nor STT.
        self._approval_lock = threading.Lock()
        # FIFO of requests that have arrived but not yet been surfaced
        # (either because a turn is mid-flight or because another request
        # is currently being resolved).
        self._approval_queue: List[ApprovalRequest] = []
        # The request currently presented to the user (status ==
        # AWAITING_APPROVAL). None when no request is in flight.
        self._current_approval: Optional[ApprovalRequest] = None
        # Retries consumed so far for the current request.
        self._approval_retries_used = 0
        # Tracks the active timeout timer so we can cancel it when the
        # user resolves early (and replace it after a re-prompt).
        self._approval_timer: Optional[threading.Timer] = None
        # Status we were in when the first request arrived — we pin the
        # pre-approval status so we can restore it exactly on resolution.
        # For the "deferred until turn end" path this is LIVE_IDLE / IDLE;
        # for the mid-stream path it is usually THINKING or SPEAKING.
        self._pre_approval_status: Optional[Status] = None
        self._pre_approval_mode: Optional[Mode] = None

        # Wire the gate's "new request arrived" channel to our own
        # handler. Bound here so main.py / tests don't need to know
        # about the session's internal method name.
        if self._approval_gate is not None:
            self._approval_gate.set_on_request(
                self._on_approval_request_from_gate
            )

    # ---- public properties --------------------------------------------

    @property
    def status(self) -> Status:
        return self._status

    @property
    def mode(self) -> Mode:
        return self._mode

    # ---- public API ----------------------------------------------------

    def can_toggle(self) -> bool:
        """In toggle mode: True while IDLE or LISTENING (clicking during
        THINKING / SPEAKING is silently ignored, per spec).

        In live mode: the mic button toggles engagement. We accept clicks
        unless we're mid-THINKING (to avoid yanking the worker mid-query)
        — we DO accept clicks during LIVE_IDLE and LISTENING.
        """
        if self._mode is Mode.TOGGLE:
            return self._status in (Status.IDLE, Status.LISTENING)
        return self._status in (
            Status.IDLE,
            Status.LIVE_IDLE,
            Status.LISTENING,
            Status.SPEAKING,
        )

    def set_mode(self, mode: Mode) -> None:
        """Switch modes. Any in-progress capture is cancelled cleanly so
        buffered audio is discarded (we don't silently smuggle it into
        the next mode's flow).
        """
        with self._lock:
            if mode == self._mode:
                return
            # Reset in-flight capture in whichever mode we're leaving.
            self._cancel_capture_for_mode_switch()
            self._mode = mode
        if self._cb.on_mode_change is not None:
            try:
                self._cb.on_mode_change(mode)
            except Exception:
                log.exception("on_mode_change callback failed")
        # Land in the base idle state for the new mode.
        if mode is Mode.TOGGLE:
            self._set_status(Status.IDLE)
        else:
            self._set_status(Status.IDLE)  # explicit "not yet engaged"

    def handle_toggle(self) -> None:
        """Entry point for mic button / F9.

        TOGGLE mode: classic start/stop recording (unchanged from v1).
        LIVE mode: engage/disengage VAD. When disengaged we're Status.IDLE;
        when engaged we enter Status.LIVE_IDLE and let the VAD drive the
        state machine.
        """
        with self._lock:
            if self._mode is Mode.TOGGLE:
                self._handle_toggle_mode()
            else:
                self._handle_live_toggle()

    # ---- toggle-mode branch (pre-existing) -----------------------------

    def _handle_toggle_mode(self) -> None:
        # Voice-approval extension: while we're holding an approval open,
        # the mic is re-purposed for the approval grammar. Click starts
        # an approval-listening recording; second click stops it and
        # routes the transcript through match_approval_phrase (NOT the
        # ClaudeClient).
        if self._status == Status.AWAITING_APPROVAL:
            if not self._recorder.is_recording:
                # Re-use the normal recorder start — the only difference
                # is where the transcript gets routed at stop-time.
                self._start_recording_for_approval()
            else:
                self._stop_recording_and_match_approval()
            return
        if self._status == Status.IDLE:
            self._start_recording()
            return
        if self._status == Status.LISTENING:
            self._stop_recording_and_dispatch()
            return
        # THINKING / SPEAKING / ERROR — ignore.

    def _set_status(self, status: Status, message: Optional[str] = None) -> None:
        self._status = status
        self._cb.on_status(status, message)

    def _start_recording(self) -> None:
        if not self._recorder.device_available():
            self._set_status(Status.ERROR, "No microphone detected")
            return
        try:
            self._recorder.start()
        except Exception as exc:
            log.exception("Failed to start recorder")
            self._set_status(Status.ERROR, f"Recorder error: {exc}")
            return
        self._set_status(Status.LISTENING)

    def _stop_recording_and_dispatch(self) -> None:
        try:
            audio = self._recorder.stop()
        except Exception as exc:
            log.exception("Failed to stop recorder")
            self._set_status(Status.ERROR, f"Recorder error: {exc}")
            return
        self._set_status(Status.THINKING)
        self._turn_thread = threading.Thread(
            target=self._run_turn, args=(audio, Mode.TOGGLE),
            name="TurnWorker", daemon=True,
        )
        self._turn_thread.start()

    # ---- approval-mode recording helpers (Toggle) ---------------------

    def _start_recording_for_approval(self) -> None:
        """Kick off a mic recording whose output will be matched against
        the approval grammar (NOT sent to Claude). Called when the user
        clicks the mic while status == AWAITING_APPROVAL in Toggle mode."""
        if not self._recorder.device_available():
            # Keep AWAITING_APPROVAL status; surface the error message
            # via the standard channel. The banner stays, user can use
            # the buttons.
            self._cb.on_status(Status.AWAITING_APPROVAL, "No microphone detected")
            return
        try:
            self._recorder.start()
        except Exception as exc:
            log.exception("Failed to start recorder (approval)")
            self._cb.on_status(
                Status.AWAITING_APPROVAL, f"Recorder error: {exc}"
            )
            return
        # We do NOT push a Status.LISTENING — the UI is supposed to stay
        # on AWAITING_APPROVAL (amber banner). Instead we resend the
        # current status so the UI can optionally surface a "listening
        # for approval" hint. Keeping the label simple beats inventing
        # another status value.

    def _stop_recording_and_match_approval(self) -> None:
        """Stop a running approval-listening recording, transcribe it
        off-thread, run the matcher, and either resolve the request or
        re-prompt (within the retry budget)."""
        try:
            audio = self._recorder.stop()
        except Exception as exc:
            log.exception("Failed to stop recorder (approval)")
            self._cb.on_status(
                Status.AWAITING_APPROVAL, f"Recorder error: {exc}"
            )
            return
        threading.Thread(
            target=self._approval_worker,
            args=(audio,),
            name="ApprovalWorker",
            daemon=True,
        ).start()

    def _approval_worker(self, audio) -> None:  # noqa: ANN001
        """Off-thread STT + matcher for a Toggle-mode approval utterance.
        Mirrors the Live-mode `_handle_live_approval_utterance` except
        that the audio comes from `recorder.stop()` rather than
        `flush_utterance_buffer()`.
        """
        try:
            transcript = self._stt.transcribe(audio, self._recorder.sample_rate)
        except Exception:
            log.exception("STT failed during approval turn")
            transcript = ""
        transcript = (transcript or "").strip()
        self._handle_approval_transcript(transcript)

    # ---- live-mode branch ---------------------------------------------

    def _handle_live_toggle(self) -> None:
        if self._live_engaged:
            # Disengage.
            self._live_disengage(reason="user toggle")
            self._set_status(Status.IDLE)
            return
        # Engage.
        if not self._recorder.device_available():
            self._set_status(Status.ERROR, "No microphone detected")
            return
        self._ensure_vad()
        try:
            self._recorder.start_streaming(self._on_live_frame)
        except Exception as exc:
            log.exception("Failed to start live streaming")
            self._set_status(Status.ERROR, f"Recorder error: {exc}")
            return
        self._live_engaged = True
        self._turn_in_flight.clear()
        self._speaking_active = False
        if self._endpointer is not None:
            with self._ep_lock:
                self._endpointer.reset()
        self._set_status(Status.LIVE_IDLE)

    def _live_disengage(self, *, reason: str) -> None:
        log.info("Live mode disengaging: %s", reason)
        self._live_engaged = False
        try:
            self._recorder.stop_streaming()
        except Exception:
            log.exception("stop_streaming failed")
        self._recorder.discard_utterance_buffer()
        self._speaking_active = False
        # Voice-approval: disengaging Live mode while an approval is
        # pending is an implicit deny (spec §5.9). Fire the deny before
        # returning so the SDK side doesn't hang.
        self._deny_pending_approvals(origin="shutdown")

    def _cancel_capture_for_mode_switch(self) -> None:
        """Called under self._lock while changing modes. Drops any
        in-progress capture without dispatching a turn."""
        if self._status == Status.LISTENING and self._mode is Mode.TOGGLE:
            try:
                self._recorder.stop()
            except Exception:
                log.exception("recorder.stop failed on mode switch")
        if self._live_engaged:
            self._live_disengage(reason="mode switch")
        # Voice-approval: mode-switch while a prompt is open denies it
        # (spec §5.9). `_live_disengage` already does this for the live
        # path; for the Toggle → Live or other paths, call it explicitly.
        self._deny_pending_approvals(origin="shutdown")
        # Don't cancel a mid-turn THINKING/SPEAKING — let it finish; the
        # new mode will take effect once the worker ends. This matches the
        # spec intent: "Switching mode resets any in-progress recording
        # cleanly" (recording, not thinking/speaking).

    def _ensure_vad(self) -> None:
        if self._vad is None:
            self._vad = VoiceActivityDetector(
                aggressiveness=self._vad_aggressiveness
            )
        if self._endpointer is None:
            self._endpointer = SpeechEndpointer(
                silence_ms=self._silence_ms,
                min_speech_ms=self._min_speech_ms,
                barge_in_ms=self._barge_in_ms,
            )

    def _on_live_frame(self, frame: np.ndarray) -> None:
        """Invoked by the recorder consumer thread for every 20 ms frame.

        Classify with VAD, feed the endpointer, react to events. Kept
        small — heavy work (STT, Claude, TTS) is spawned on a turn
        worker. The VAD check itself is O(frame samples), safe here.
        """
        if not self._live_engaged:
            return
        try:
            is_speech = self._vad.is_speech_frame(frame)  # type: ignore[union-attr]
        except Exception:
            log.exception("VAD classification failed")
            return
        with self._ep_lock:
            assert self._endpointer is not None
            events = self._endpointer.process(
                is_speech, barge_in_mode=self._speaking_active
            )
            # Track frames during an active speech run so we can enforce
            # the 60 s hard cap. `started` == True only after the endpointer
            # has committed to the run (cleared coughs); we count from there.
            if self._endpointer.started:
                self._utt_frames += 1
            else:
                self._utt_frames = 0
            force_end = (
                self._endpointer.started
                and self._utt_frames >= self._max_utt_frames
                and not self._speaking_active
            )
            if force_end:
                # Synthesize an end-of-utterance and reset the endpointer
                # so the next frame starts clean. The session treats this
                # identically to a natural SpeechEnd.
                self._endpointer.reset()
                self._utt_frames = 0
                events = list(events) + [SpeechEnd()]
                log.info("Live utterance hit 60 s cap; forcing end.")
        for ev in events:
            if isinstance(ev, SpeechStart):
                self._on_speech_start()
            elif isinstance(ev, SpeechEnd):
                self._on_speech_end()
                self._utt_frames = 0
            elif isinstance(ev, BargeIn):
                self._on_barge_in()
                self._utt_frames = 0

    def _on_speech_start(self) -> None:
        """Fired once the user's speech run crosses min_speech_ms while in
        LIVE_IDLE. Transition to LISTENING."""
        if self._turn_in_flight.is_set():
            # A turn is already processing — ignore spurious starts. The
            # recorder is still buffering, but we won't dispatch again.
            return
        # Voice-approval: during AWAITING_APPROVAL the banner carries the
        # state signal; we don't want to clobber it with LISTENING. The
        # utterance buffer is still accumulating, which is what we want.
        if self._status == Status.AWAITING_APPROVAL:
            return
        self._set_status(Status.LISTENING)

    def _on_speech_end(self) -> None:
        """Fired once silence after a valid speech run crosses silence_ms.
        Grab the utterance buffer and dispatch a turn."""
        if self._turn_in_flight.is_set():
            return
        audio = self._recorder.flush_utterance_buffer()
        if audio.size == 0:
            # Endpointer said there was speech but buffer is empty —
            # shouldn't happen in practice. Fall back to LIVE_IDLE (or
            # stay in AWAITING_APPROVAL; the banner is what matters).
            if self._status != Status.AWAITING_APPROVAL:
                self._set_status(Status.LIVE_IDLE)
            return
        # Voice-approval fork: during AWAITING_APPROVAL we route the
        # utterance to the approval matcher, NOT to the ClaudeClient.
        # We deliberately do NOT set _turn_in_flight — approval turns are
        # lightweight (STT + regex) and don't need the same guard.
        if self._status == Status.AWAITING_APPROVAL:
            threading.Thread(
                target=self._approval_worker,
                args=(audio,),
                name="ApprovalWorker",
                daemon=True,
            ).start()
            return
        self._turn_in_flight.set()
        self._set_status(Status.THINKING)
        self._turn_thread = threading.Thread(
            target=self._run_turn,
            args=(audio, Mode.LIVE),
            name="TurnWorker", daemon=True,
        )
        self._turn_thread.start()

    def _on_barge_in(self) -> None:
        """Fired once barge-in-threshold speech is detected during TTS
        playback. Cut Claude off, flag history for interruption marking,
        transition back to LISTENING immediately (without an idle beep).

        Note: the assistant turn hasn't been appended to history yet —
        `ClaudeClient.stream_reply` appends on TurnDone, which arrives
        *after* barge-in (Claude is still streaming). We set a flag and
        let the turn worker apply the marker once the entry lands.
        """
        log.info("Barge-in detected")
        self._speaking_active = False
        self._interrupted_current_turn = True
        # Stop TTS cold. The SapiTTS worker drains and re-inits.
        try:
            self._tts.interrupt()
        except Exception:
            log.exception("TTS interrupt failed")
        # NOTE: we deliberately do NOT call _mark_last_assistant_interrupted()
        # here. At this point the current turn's assistant entry has NOT yet
        # been appended to history (ClaudeClient.stream_reply appends only
        # after the async generator drains). An eager call would walk history
        # backwards and corrupt the PRIOR clean turn. The authoritative
        # tagging happens post-stream_reply at line ~565 once the current
        # turn's history entry has definitively landed; the
        # `_interrupted_current_turn` flag carries the signal across.
        # Flash the interrupted status for the UI, then re-enter LISTENING
        # directly (spec: "no idle beep between").
        self._set_status(Status.LIVE_INTERRUPTED)
        # The recorder's utterance buffer has been accumulating this whole
        # time (we never stopped streaming). The endpointer is now in
        # speech-run-committed state (barge-in equivalent of SpeechStart).
        # We want the next turn to include these first words, so DO NOT
        # flush here — let the buffer carry over until SpeechEnd. But we
        # do want the endpointer to treat this run like a normal utterance
        # from here on, so reset barge_in bookkeeping to normal mode (the
        # run is already committed via _start_emitted in the endpointer;
        # we just need _speaking_active=False, done above).
        self._set_status(Status.LISTENING)

    def _mark_last_assistant_interrupted(self) -> None:
        """Append the interrupted marker to the most recent assistant turn
        in history, so Claude knows on the next turn that its reply was
        cut off."""
        history = self._claude.history
        if not history:
            return
        # Find the last assistant message.
        for i in range(len(history) - 1, -1, -1):
            msg = history[i]
            if msg.get("role") != "assistant":
                continue
            content = msg.get("content", "")
            if INTERRUPTED_MARKER.strip() in content:
                return  # already tagged; idempotent
            # The content is a raw JSON string; appending text after the
            # closing brace would break it. Instead, insert the marker
            # into the spoken_reply field if we can parse it; otherwise
            # append to the raw as a separate JSON-invalid suffix and
            # trust the model to treat the whole content as context.
            import json
            try:
                obj = json.loads(content)
                if isinstance(obj, dict) and "spoken_reply" in obj:
                    sr = obj.get("spoken_reply") or ""
                    if not sr.endswith(INTERRUPTED_MARKER):
                        obj["spoken_reply"] = sr + INTERRUPTED_MARKER
                    msg["content"] = json.dumps(obj)
                    return
            except Exception:
                pass
            # Fallback: the content isn't parseable JSON (placeholder
            # path). Just suffix the marker — the model will see it as
            # part of its prior reply either way.
            msg["content"] = content + INTERRUPTED_MARKER
            return

    # ---- voice-approval plumbing --------------------------------------

    def _on_approval_request_from_gate(self, request: ApprovalRequest) -> None:
        """Called from the SDK loop thread by `ApprovalGate.can_use_tool`.

        Contract: short, non-blocking. We marshal onto a worker thread to
        do the TTS interrupt + status transition so the SDK loop is
        freed immediately to continue awaiting the decision event.

        Deferral rule (spec §5.3): if the user is currently speaking
        (Status.LISTENING in live mode), we enqueue the request and let
        the current turn complete before surfacing the banner. Same goes
        for Toggle LISTENING — we don't yank the recorder out from under
        the user mid-press.
        """
        with self._approval_lock:
            self._approval_queue.append(request)
            # If something else is already presented, just queue.
            if self._current_approval is not None:
                return
            # If the session is busy with a user utterance, defer; the
            # end-of-turn epilogue will drain the queue.
            if self._status in (Status.LISTENING,) and not self._turn_in_flight.is_set():
                # LISTENING in Toggle mode → user is mid-record but we
                # haven't yet stopped; defer until the turn ends.
                return
            # Grab the head of the queue and present it.
            next_request = self._approval_queue.pop(0)
            self._current_approval = next_request
        # Drop the lock before heavy work. Spawn a worker so the SDK
        # loop thread returns immediately.
        threading.Thread(
            target=self._enter_awaiting_approval,
            args=(next_request,),
            name="ApprovalPresenter",
            daemon=True,
        ).start()

    def _enter_awaiting_approval(self, request: ApprovalRequest) -> None:
        """Transition into AWAITING_APPROVAL, interrupt any in-flight TTS,
        speak the prompt, schedule the timeout. Runs on a dedicated
        worker thread (NOT the SDK loop thread).
        """
        # Cache current state so we can restore on resolution if needed.
        self._pre_approval_status = self._status
        self._pre_approval_mode = self._mode

        # If TTS is playing, cut it cold. `SapiTTS.interrupt()` drains
        # the speak queue and re-inits the engine — same call barge-in
        # uses, no new teardown logic.
        try:
            self._tts.interrupt()
        except Exception:
            log.exception("TTS interrupt failed on approval entry")

        # Live mode: suspend barge-in so the user's approval utterance
        # doesn't register as barge-in against the approval-prompt TTS.
        if self._mode is Mode.LIVE:
            self._speaking_active = False
            # Reset the endpointer so any residual speech-run state from
            # the in-flight reply doesn't bleed in.
            if self._endpointer is not None:
                with self._ep_lock:
                    self._endpointer.reset()
            self._recorder.discard_utterance_buffer()

        # Surface to the UI.
        self._approval_retries_used = 0
        self._set_status(Status.AWAITING_APPROVAL)
        if self._cb.on_approval_request is not None:
            try:
                self._cb.on_approval_request(request)
            except Exception:
                log.exception("on_approval_request callback raised")

        # Speak the prompt. The spec's (§5.7) format: "Claude wants to
        # <tool> <target>. Approve, or deny?"
        self._speak_approval_prompt(request, is_retry=False)

        # Schedule the timeout.
        self._schedule_approval_timeout(request.request_id, first=True)

    def _speak_approval_prompt(
        self, request: ApprovalRequest, *, is_retry: bool
    ) -> None:
        """Compose + enqueue the TTS prompt line. Truncates long targets
        at 80 chars when spoken; full text stays in the UI banner."""
        if is_retry:
            line = "I didn't catch that. Approve, or deny?"
        else:
            tool = request.tool
            target = request.target or ""
            # Truncate extremely long targets when spoken. The banner has
            # the full version; TTS reads a readable portion.
            if len(target) > 80:
                # Prefer a basename-ish tail for path-like strings.
                sep_idx = max(target.rfind("/"), target.rfind("\\"))
                if sep_idx >= 0:
                    tail = target[sep_idx + 1:]
                    target = f"...{tail}" if tail else target[-40:]
                else:
                    target = target[-60:]
            if tool.lower() == "bash":
                line = (
                    f"Claude wants to run Bash: {target}. Approve, or deny?"
                )
            elif not target:
                line = (
                    f"Claude wants to use the {tool} tool. Approve, or deny?"
                )
            else:
                line = (
                    f"Claude wants to {tool} {target}. Approve, or deny?"
                )
        try:
            self._tts.speak(line)
        except Exception:
            log.exception("Failed to enqueue approval TTS prompt")

    def _schedule_approval_timeout(
        self, request_id: str, *, first: bool
    ) -> None:
        """Schedule the approval timeout. On the first expiry we re-prompt
        (up to retry budget) and rearm; on the final expiry we deny by
        default.

        `VOICE_APPROVAL_TIMEOUT_MS=0` disables the timeout entirely.
        """
        self._cancel_approval_timeout()
        if self._approval_timeout_ms <= 0:
            return
        delay_s = self._approval_timeout_ms / 1000.0
        self._approval_timer = threading.Timer(
            delay_s,
            self._on_approval_timeout,
            args=(request_id, first),
        )
        self._approval_timer.daemon = True
        self._approval_timer.start()

    def _cancel_approval_timeout(self) -> None:
        if self._approval_timer is not None:
            try:
                self._approval_timer.cancel()
            except Exception:
                pass
            self._approval_timer = None

    def _on_approval_timeout(self, request_id: str, first: bool) -> None:
        """Timer callback. Called on a Timer-owned thread.

        First expiry: re-prompt TTS ("Still waiting — approve, or
        deny?") and re-arm the timer for the second window.
        Second expiry: synthesize a default-deny decision.
        """
        # If the current request has already been resolved (or a
        # different one is presented) the timer is stale; bail.
        with self._approval_lock:
            current = self._current_approval
        if current is None or current.request_id != request_id:
            return
        if first:
            try:
                self._tts.speak("Still waiting. Approve, or deny?")
            except Exception:
                log.exception("approval re-prompt TTS failed")
            # Arm the second (final) timer.
            self._schedule_approval_timeout(request_id, first=False)
            return
        log.info("Approval %s timed out; defaulting to deny.", request_id)
        self._resolve_current_approval(
            ApprovalDecision(
                granted=False,
                scope=ApprovalScope.ONE_SHOT,
                origin="timeout_default_deny",
            ),
            speak_confirmation=True,
        )

    def _handle_approval_transcript(self, transcript: str) -> None:
        """Run the matcher on `transcript`. On unambiguous match, resolve
        the current request; on no match, re-prompt (until retries
        exhausted)."""
        with self._approval_lock:
            current = self._current_approval
        if current is None:
            # Arrived after the request was already resolved (e.g., user
            # clicked the button while STT was in flight). Drop.
            return
        decision = match_approval_phrase(transcript)
        if decision is not None:
            self._resolve_current_approval(decision, speak_confirmation=True)
            return
        # No match.
        self._approval_retries_used += 1
        if self._approval_retries_used > self._approval_max_retries:
            # Retries exhausted — stop re-prompting; the banner / hotkeys
            # carry the user the rest of the way. Stay in AWAITING_APPROVAL.
            log.info(
                "Approval %s: voice retries exhausted; awaiting UI.",
                current.request_id,
            )
            return
        # Re-prompt.
        self._speak_approval_prompt(current, is_retry=True)

    def _resolve_current_approval(
        self,
        decision: ApprovalDecision,
        *,
        speak_confirmation: bool,
    ) -> None:
        """Posts `decision` to the gate, tears down the listening window,
        optionally speaks "Approved" / "Denied", fires the resolved
        callback, and either presents the next queued request or
        restores the pre-approval status."""
        self._cancel_approval_timeout()
        with self._approval_lock:
            current = self._current_approval
            self._current_approval = None
        if current is None:
            return
        # Post back to the gate (unblocks the SDK-side await).
        if self._approval_gate is not None:
            try:
                self._approval_gate.post_decision(
                    current.request_id, decision
                )
            except Exception:
                log.exception("ApprovalGate.post_decision raised")
        # Surface the resolved event to the UI (banner clear +
        # transcript line).
        if self._cb.on_approval_resolved is not None:
            try:
                self._cb.on_approval_resolved(current, decision)
            except Exception:
                log.exception("on_approval_resolved callback raised")
        # Spoken acknowledgement — only for voice/timeout origins per
        # spec §5.7. UI / keyboard origins skip TTS because the click is
        # self-evident.
        if speak_confirmation and decision.origin in (
            "voice", "timeout_default_deny"
        ):
            try:
                if decision.origin == "timeout_default_deny":
                    self._tts.speak(
                        "Approval timed out. Denied by default."
                    )
                elif decision.granted:
                    self._tts.speak("Approved.")
                else:
                    self._tts.speak("Denied.")
            except Exception:
                log.exception("resolution TTS failed")
        # If the user was recording in Toggle mode during approval, make
        # sure the recorder is stopped.
        if self._mode is Mode.TOGGLE and self._recorder.is_recording:
            try:
                self._recorder.stop()
            except Exception:
                log.exception("stop() during approval resolution failed")
        # Either present the next queued request or restore status.
        with self._approval_lock:
            next_request = (
                self._approval_queue.pop(0)
                if self._approval_queue
                else None
            )
        if next_request is not None:
            # Re-present immediately; hand off to the worker thread so we
            # don't recurse deeply from a Timer / worker stack.
            self._current_approval_place(next_request)
            threading.Thread(
                target=self._enter_awaiting_approval,
                args=(next_request,),
                name="ApprovalPresenter",
                daemon=True,
            ).start()
            return
        # Queue empty — return to the pre-approval state.
        self._restore_post_approval_status()

    def _current_approval_place(self, request: ApprovalRequest) -> None:
        """Write-side helper to stash the next request under the lock.
        Separated so tests can introspect easily."""
        with self._approval_lock:
            self._current_approval = request

    def _restore_post_approval_status(self) -> None:
        """Put the session back where it was before the approval fired.

        If we entered from Live mode and the user hasn't disengaged,
        return to LIVE_IDLE. If from Toggle, return to IDLE. The turn
        that was in-flight (if any) continues via its own worker —
        nothing here cancels it.
        """
        if self._mode is Mode.LIVE and self._live_engaged:
            # Re-arm the endpointer so the next utterance isn't seen as
            # tail-of-previous.
            if self._endpointer is not None:
                with self._ep_lock:
                    self._endpointer.reset()
            self._set_status(Status.LIVE_IDLE)
        else:
            self._set_status(Status.IDLE)
        self._pre_approval_status = None
        self._pre_approval_mode = None

    # ---- UI / keyboard entry points ----------------------------------

    def handle_approval_decision(
        self,
        *,
        granted: bool,
        scope: ApprovalScope = ApprovalScope.ONE_SHOT,
        origin: str = "ui",
    ) -> None:
        """Called by AppWindow when the user clicks Approve / Deny or
        presses a hotkey. Thread-safe; fires on the GUI worker thread."""
        with self._approval_lock:
            if self._current_approval is None:
                return
        self._resolve_current_approval(
            ApprovalDecision(
                granted=granted,
                scope=scope if granted else ApprovalScope.ONE_SHOT,
                origin=origin,
            ),
            speak_confirmation=False,  # click is self-evident
        )

    # ---- teardown helpers used across mode-switch / shutdown --------

    def shutdown_approvals(self) -> None:
        """Public teardown hook. Call from `AppWindow`'s window-close
        handler (`WM_DELETE_WINDOW`) so any open approval request is
        denied before `ClaudeClient.close()` runs — otherwise the SDK
        disconnect blocks on the pending callback.

        Also calls `ApprovalGate.shutdown()` (if a gate is wired), which
        marks the gate closed so any callback currently suspended in
        the SDK loop wakes up with a deny.
        """
        self._deny_pending_approvals(origin="shutdown")
        self._cancel_approval_timeout()
        if self._approval_gate is not None:
            try:
                self._approval_gate.shutdown()
            except Exception:
                log.exception("ApprovalGate.shutdown raised")

    def _deny_pending_approvals(self, origin: str = "shutdown") -> None:
        """Synthesize deny decisions for the in-flight request + queue.
        Called when the session is tearing down a context where the
        approval can't be honoured (mode switch, live disengage, window
        close).

        Note: we don't fire `on_approval_resolved` for queue-only items
        because they were never surfaced to the UI (on_approval_request
        never fired for them). Just post the deny so the SDK side
        unblocks.
        """
        # Drain the queue first.
        with self._approval_lock:
            queued = list(self._approval_queue)
            self._approval_queue.clear()
        for q in queued:
            if self._approval_gate is not None:
                try:
                    self._approval_gate.post_decision(
                        q.request_id,
                        ApprovalDecision(granted=False, origin=origin),
                    )
                except Exception:
                    log.exception("post_decision failed during teardown")
        # Then resolve the currently-presented request (if any). This
        # path does fire the resolved callback so the UI clears its banner.
        with self._approval_lock:
            has_current = self._current_approval is not None
        if has_current:
            self._resolve_current_approval(
                ApprovalDecision(granted=False, origin=origin),
                speak_confirmation=False,
            )

    # ---- shared turn worker -------------------------------------------

    def _run_turn(self, audio, mode: Mode) -> None:  # noqa: ANN001
        """Process one utterance: STT → Claude stream → TTS.

        `mode` records whether this turn was dispatched in TOGGLE or LIVE
        mode so the post-turn state machine knows where to return:
          - TOGGLE: return to IDLE.
          - LIVE: return to LIVE_IDLE (if still engaged) or IDLE.
        """
        try:
            self._run_turn_inner(audio, mode)
        finally:
            self._turn_in_flight.clear()
            # Interrupted flag is per-turn; clear so the next turn starts
            # clean regardless of how this one ended.
            self._interrupted_current_turn = False

    def _run_turn_inner(self, audio, mode: Mode) -> None:  # noqa: ANN001
        try:
            transcript = self._stt.transcribe(audio, self._recorder.sample_rate)
        except Exception as exc:
            log.exception("STT failed")
            self._set_status(Status.ERROR, f"Transcription failed: {exc}")
            self._return_to_mode_idle(mode)
            return
        transcript = (transcript or "").strip()
        if not transcript:
            self._return_to_mode_idle(mode)
            return
        self._cb.on_transcript_user(transcript)

        sentence_buf = ""
        spoke_anything = False
        turn_done: Optional[TurnDone] = None
        parse_error = False

        try:
            for ev in self._claude.stream_reply(transcript):
                if isinstance(ev, SpokenDelta):
                    if not spoke_anything:
                        self._set_status(Status.SPEAKING)
                        # In live mode, entering SPEAKING arms the
                        # barge-in path on VAD frames.
                        if mode is Mode.LIVE:
                            self._speaking_active = True
                            if self._endpointer is not None:
                                with self._ep_lock:
                                    self._endpointer.reset()
                    spoke_anything = True
                    self._cb.on_transcript_assistant_delta(ev.text)
                    sentence_buf += ev.text
                    sentences, sentence_buf = split_into_sentences(sentence_buf)
                    for s in sentences:
                        self._tts.speak(s)
                elif isinstance(ev, SpokenDone):
                    tail = sentence_buf.strip()
                    sentence_buf = ""
                    if tail:
                        self._tts.speak(tail)
                    self._cb.on_transcript_assistant_done()
                elif isinstance(ev, TurnDone):
                    turn_done = ev
                elif isinstance(ev, ParseError):
                    parse_error = True
        except Exception as exc:
            log.exception("Claude call failed")
            err_msg = "Something went wrong, please try again."
            self._tts.speak(err_msg)
            self._cb.on_transcript_assistant_delta(err_msg)
            self._cb.on_transcript_assistant_done()
            self._tts.flush(timeout=10.0)
            self._set_status(Status.ERROR, str(exc))
            self._speaking_active = False
            self._return_to_mode_idle(mode)
            return

        # After the stream generator has fully drained, the ClaudeClient
        # has definitively appended the assistant entry to history (it
        # appends right before or just after yielding TurnDone, but the
        # generator-return guarantees any post-yield work has executed).
        # If barge-in fired at any point during this turn, tag the entry
        # now so the model sees the interruption on the next turn.
        if self._interrupted_current_turn:
            self._mark_last_assistant_interrupted()

        if parse_error and turn_done is None:
            fallback = "Sorry, I had trouble structuring that — can you repeat?"
            self._tts.speak(fallback)
            self._tts.flush(timeout=10.0)
            self._speaking_active = False
            self._return_to_mode_idle(mode)
            return

        if turn_done is not None:
            self._cb.on_pane_update(turn_done.brief, turn_done.generated_prompt)
            try:
                result = self._executor.handle(
                    action=turn_done.action,
                    project_name=turn_done.project_name,
                    brief=turn_done.brief,
                    generated_prompt=turn_done.generated_prompt,
                    history=self._claude.history,
                    target_repo=turn_done.target_repo,
                )
            except OSError as exc:
                log.exception("Execute write failed")
                self._set_status(Status.ERROR, f"Couldn't file it — {exc}")
                self._tts.flush(timeout=10.0)
                self._speaking_active = False
                self._return_to_mode_idle(mode)
                return
            self._cb.on_confirm_pending(self._executor.pending_confirm)
            if isinstance(result, Executed):
                # Fire on_execute_complete FIRST so the UI's "Filed under
                # <slug>" flash is already on screen by the time the
                # handoff's own callback (which may extend the flash)
                # arrives. Spec §5.5 + §6.10 acceptance criterion #10.
                self._cb.on_execute_complete(result.slug, str(result.path))
                self._dispatch_handoff(result)
            elif isinstance(result, Rejected):
                log.warning("Execute rejected: %s", result.reason)
            elif isinstance(result, (NoOp, ConfirmPending, Cancelled)):
                pass

        self._tts.flush(timeout=30.0)
        self._speaking_active = False
        self._return_to_mode_idle(mode)

    # ---- prompt-handoff ------------------------------------------------

    def _resolve_target_repo(
        self, executed_target_repo: Optional[str]
    ) -> Optional[Path]:
        """Implements the priority ladder in spec §5.2:
           1. Per-idea voice override (from Claude's JSON).
           2. Per-idea UI override (via callback, if wired).
           3. `.env` default (resolved at startup in main.py).
           4. None → `ClaudeCliHandoff` fails loudly.

        Bare names without path separators are treated as failed
        resolution per spec §5.6 — the v1 contract is exact-match path
        only; the handoff component then surfaces a clean "not found"
        error instead of the app silently inventing a location. Apart
        from that filter, we don't validate existence here; the handoff
        component does that so the error surfaces at the same moment the
        user sees the status label update.
        """
        # Priority 1: voice override.
        if executed_target_repo:
            candidate = executed_target_repo.strip()
            # Strip surrounding quotes the model may have echoed.
            if (
                (candidate.startswith('"') and candidate.endswith('"'))
                or (candidate.startswith("'") and candidate.endswith("'"))
            ) and len(candidate) >= 2:
                candidate = candidate[1:-1]
            if candidate and self._looks_like_path(candidate):
                return Path(candidate).expanduser()
            # A bare name without separators is NOT promoted to a path in
            # v1 (spec §5.6). Fall through to UI / env defaults.
            if candidate:
                log.info(
                    "Voice-named target_repo %r is a bare name without path "
                    "separators; falling through to UI/env defaults.",
                    candidate,
                )

        # Priority 2: UI override.
        if self._cb.get_ui_target_repo_override is not None:
            try:
                ui_value = self._cb.get_ui_target_repo_override()
            except Exception:
                log.exception("get_ui_target_repo_override callback raised")
                ui_value = None
            if ui_value:
                trimmed = ui_value.strip()
                if trimmed:
                    return Path(trimmed).expanduser()

        # Priority 3: `.env` default.
        return self._default_target_repo

    @staticmethod
    def _looks_like_path(value: str) -> bool:
        """Heuristic for spec §5.6: the voice-named target must look like
        a path, not a bare repo name. "C:\\repos\\MyProject" ✓, "/home/x" ✓,
        "~/repos/x" ✓, "./repo" ✓. "MyProject" ✗. We accept any string
        carrying a path separator OR a Windows drive-letter prefix OR a
        leading `~`, which covers every realistic user-spoken path."""
        if not value:
            return False
        if "/" in value or "\\" in value:
            return True
        if len(value) >= 2 and value[1] == ":":
            return True
        if value.startswith("~"):
            return True
        return False

    def _dispatch_handoff(self, executed: Executed) -> None:
        """Resolve the target repo and invoke the handoff component.

        All exceptions are caught — the handoff protocol contracts that
        failures map to `HandoffFailed`, but we defend against buggy
        impls by wrapping the call. Runs on the turn worker thread.
        """
        target_repo = self._resolve_target_repo(executed.target_repo)
        try:
            result = self._prompt_handoff.handoff(
                slug=executed.slug,
                project_dir=executed.path,
                target_repo=target_repo,
            )
        except Exception as exc:  # noqa: BLE001 — defensive
            log.exception("Prompt handoff raised (impl bug)")
            # Synthesize a failure so the UI still gets exactly-one
            # callback per Executed turn (spec §7.1 invariant).
            from .prompt_handoff import HandoffFailed as _HandoffFailed
            result = _HandoffFailed(reason=f"handoff error: {exc}")
        if self._cb.on_handoff_result is not None:
            try:
                self._cb.on_handoff_result(result)
            except Exception:
                log.exception("on_handoff_result callback failed")

    def _return_to_mode_idle(self, mode: Mode) -> None:
        """Post-turn state transition. TOGGLE → IDLE; LIVE → LIVE_IDLE (if
        still engaged) or IDLE (if user disengaged mid-turn, or if mode
        was switched during the turn).

        Voice-approval: if a request arrived while the user was
        mid-utterance (deferral path, spec §5.3), we drain the queue
        here BEFORE pushing the idle status so the banner takes the
        floor directly. `_on_approval_request_from_gate` has already
        enqueued the request; at this point the turn is done so we can
        present it.
        """
        # Check for deferred approval requests. Hold the lock briefly.
        with self._approval_lock:
            deferred = (
                self._approval_queue.pop(0)
                if (
                    self._current_approval is None
                    and self._approval_queue
                )
                else None
            )
            if deferred is not None:
                self._current_approval = deferred
        if deferred is not None:
            threading.Thread(
                target=self._enter_awaiting_approval,
                args=(deferred,),
                name="ApprovalPresenter",
                daemon=True,
            ).start()
            return
        if mode is Mode.LIVE and self._live_engaged and self._mode is Mode.LIVE:
            self._set_status(Status.LIVE_IDLE)
        else:
            self._set_status(Status.IDLE)
