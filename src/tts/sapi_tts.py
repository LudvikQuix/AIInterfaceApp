from __future__ import annotations

import logging
import queue
import threading
from typing import Optional

log = logging.getLogger(__name__)

# Sentinel used to signal queue shutdown.
_STOP = object()
# Sentinel used for barge-in: drain the queue, kill the current utterance,
# and leave the voice ready for a fresh `speak()`.
_INTERRUPT = object()

# SAPI ISpVoice::Speak flags (SpeechVoiceSpeakFlags).
_SVSF_ASYNC = 1
_SVSF_PURGE = 2

# WaitUntilDone poll interval. Short enough that barge-in feels immediate
# if the cross-thread purge didn't reach SAPI; long enough that polling is
# cheap. 250 ms pairs well with the 300 ms barge-in VAD threshold.
_POLL_MS = 250


class SapiTTS:
    """Threaded wrapper around Windows SAPI, driven via ``comtypes``.

    We keep all voice interaction on a single dedicated worker thread and
    feed it via a Queue so the rest of the app can call ``speak()`` freely.

    Why ``comtypes`` directly (2026-04-20): the previous implementation
    used ``pyttsx3.init()`` + ``engine.runAndWait()``. Each ``runAndWait``
    call spins up pyttsx3's own driver polling loop, which on Windows SAPI5
    accumulates state across calls. After several turns the loop starts
    returning before audio actually plays — no exception, just silent no-op.
    The prior 2026-04-17 batching fix collapsed multi-sentence replies into
    one ``runAndWait`` which delayed the symptom, but a new ``runAndWait``
    still fires every turn, so the accumulated-state bug re-surfaced as
    intermittent mid-session dropouts ("audio works, then silent for
    several turns, briefly returns, silent again").

    Driving SAPI directly via ``ISpVoice::Speak`` sidesteps pyttsx3's loop
    entirely. SAPI maintains its own speech queue internally; we dispatch
    utterances with SVSFlagsAsync and block on ``WaitUntilDone``. There is
    no per-call loop state that can wedge.

    Barge-in note (Live Mode): ``interrupt()`` does two things — (a)
    best-effort cross-thread call to ``voice.Speak("", ASYNC|PURGE)`` to
    cancel SAPI's queue immediately, and (b) enqueue an ``_INTERRUPT``
    sentinel so the worker purges anything still in-flight on its next
    poll tick. Both paths are safe; the worker is the source of truth.

    Batching note (carried forward from 2026-04-17): the worker
    opportunistically drains multiple queued sentences before dispatching
    them as a single burst of async Speak calls. Streaming cadence is
    preserved — the blocking ``get()`` still fires as soon as the first
    sentence arrives; the drain just scoops up whatever Claude has already
    produced. SAPI queues the batch internally.
    """

    # Cap per-batch utterance count so a runaway producer can't build an
    # unboundedly long SAPI queue. In practice Claude streams a few
    # sentences ahead of playback, so 16 is comfortable headroom.
    _MAX_BATCH = 16

    def __init__(self) -> None:
        self._queue: "queue.Queue[object]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._drain_event = threading.Event()
        self._drain_event.set()
        self._started = False
        # Set by the worker once the SpVoice is live; consumed by
        # interrupt() for best-effort cross-thread purge.
        self._voice = None

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._thread = threading.Thread(target=self._run, name="SapiTTS", daemon=True)
        self._thread.start()

    def speak(self, text: str) -> None:
        if not text or not text.strip():
            return
        if not self._started:
            self.start()
        # Bug-fix (Phase 1, 2026-04-17): if the worker has already died
        # (e.g. SpVoice creation failed on startup), drop the utterance
        # rather than clearing _drain_event and enqueueing into a queue
        # with no consumer — that combination causes flush() callers to
        # hang forever. The init-failure log line is the visible signal;
        # losing late utterances is the acceptable trade-off.
        if self._thread is not None and not self._thread.is_alive():
            log.warning(
                "TTS worker is not alive; dropping utterance (first 80 chars): %r",
                text[:80],
            )
            return
        self._drain_event.clear()
        self._queue.put(text)

    def flush(self, timeout: Optional[float] = None) -> bool:
        """Block until the queue is empty and the current utterance is done."""
        return self._drain_event.wait(timeout=timeout)

    def interrupt(self) -> None:
        """Hard-stop current playback and drop any queued utterances.

        Safe to call from any thread. We (a) synchronously drain the public
        queue here (the caller may have just enqueued a big utterance),
        (b) enqueue an ``_INTERRUPT`` sentinel so the worker services it
        on its next poll, and (c) best-effort call
        ``voice.Speak("", ASYNC|PURGE)`` cross-thread to make SAPI abort
        the current utterance immediately. SAPI.SpVoice is typically
        apartment-agnostic so the cross-thread call usually lands, but we
        don't rely on it — the worker's _INTERRUPT handling is the
        correctness path.
        """
        if not self._started:
            return
        # Drain pending text items so they don't play after the interrupt.
        try:
            while True:
                item = self._queue.get_nowait()
                if item is _STOP:
                    self._queue.put(item)  # don't swallow shutdown
                    break
        except queue.Empty:
            pass
        self._queue.put(_INTERRUPT)
        voice = self._voice
        if voice is not None:
            try:
                voice.Speak("", _SVSF_ASYNC | _SVSF_PURGE)
            except Exception:
                log.exception("Cross-thread SAPI purge during interrupt() failed")

    def stop(self) -> None:
        if not self._started:
            return
        self._queue.put(_STOP)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._started = False

    def _run(self) -> None:
        # COM must be initialized on this worker thread. MTA keeps cross-
        # thread voice.Speak("", PURGE) calls from interrupt() well-defined
        # without needing explicit interface marshalling.
        import comtypes
        import comtypes.client

        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            # Already initialized on this thread with a different mode.
            # Proceed anyway — SAPI objects tolerate either apartment.
            pass

        try:
            try:
                voice = comtypes.client.CreateObject("SAPI.SpVoice")
            except Exception:
                log.exception(
                    "SAPI.SpVoice creation failed on TTS worker thread; TTS is disabled"
                )
                self._voice = None
                self._drain_event.set()
                return
            self._voice = voice

            while True:
                item = self._queue.get()
                if item is _STOP:
                    return
                if item is _INTERRUPT:
                    self._purge_voice(voice)
                    self._drain_text_items()
                    self._drain_event.set()
                    continue

                # Batch drain: scoop up siblings already sitting in the
                # queue so we dispatch them as one SAPI burst.
                items: list[str] = [item]  # type: ignore[list-item]
                interrupt_seen = False
                while len(items) < self._MAX_BATCH:
                    try:
                        nxt = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is _STOP:
                        self._queue.put(nxt)
                        break
                    if nxt is _INTERRUPT:
                        interrupt_seen = True
                        break
                    items.append(nxt)  # type: ignore[arg-type]

                if interrupt_seen:
                    self._purge_voice(voice)
                    self._drain_text_items()
                    self._drain_event.set()
                    continue

                # Dispatch the whole batch asynchronously; SAPI queues
                # them internally and plays them back-to-back.
                dispatched = True
                try:
                    for text in items:
                        voice.Speak(text, _SVSF_ASYNC)
                except Exception:
                    dispatched = False
                    preview = items[0] if isinstance(items[0], str) else repr(items[0])
                    log.exception(
                        "SAPI Speak dispatch failed for batch of %d utterance(s); "
                        "first preview: %r",
                        len(items),
                        preview[:80],
                    )

                if dispatched:
                    # Poll until SAPI finishes, or until an _INTERRUPT
                    # sentinel arrives. _POLL_MS is short enough that
                    # barge-in feels immediate even if the cross-thread
                    # purge in interrupt() didn't land.
                    while True:
                        try:
                            done = bool(voice.WaitUntilDone(_POLL_MS))
                        except Exception:
                            log.exception(
                                "SAPI WaitUntilDone raised; treating batch as complete"
                            )
                            done = True
                        if done:
                            break
                        if self._peek_has_interrupt():
                            self._purge_voice(voice)
                            self._drain_text_items()
                            break

                if self._queue_is_empty_or_stop_only():
                    self._drain_event.set()
        finally:
            self._voice = None
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass

    def _purge_voice(self, voice) -> None:  # noqa: ANN001
        """Ask SAPI to abort current + queued speech."""
        try:
            voice.Speak("", _SVSF_ASYNC | _SVSF_PURGE)
        except Exception:
            log.exception("SAPI purge (Speak empty + PURGE) failed")

    def _drain_text_items(self) -> None:
        """Drop every remaining text item from the queue.

        ``_STOP`` is preserved (re-queued) so shutdown still happens.
        ``_INTERRUPT`` sentinels are consumed — calling this after we
        already recognised an interrupt means the signal is spent.
        """
        try:
            while True:
                nxt = self._queue.get_nowait()
                if nxt is _STOP:
                    self._queue.put(nxt)
                    break
        except queue.Empty:
            pass

    def _peek_has_interrupt(self) -> bool:
        """Non-destructive: True if ``_INTERRUPT`` is anywhere in the queue."""
        with self._queue.mutex:
            return _INTERRUPT in list(self._queue.queue)

    def _queue_is_empty_or_stop_only(self) -> bool:
        """True if the queue is empty, or the only residual item is
        ``_STOP``. Used to decide when to signal ``_drain_event`` —
        callers of ``flush()`` want to know all *text* is spoken, not to
        block on a pending shutdown."""
        if self._queue.empty():
            return True
        with self._queue.mutex:
            pending = list(self._queue.queue)
        return len(pending) == 1 and pending[0] is _STOP


def split_into_sentences(text: str) -> tuple[list[str], str]:
    """Split a buffer into completed sentences + a remainder.

    A 'completed' sentence ends in `.`, `!`, or `?` (optionally followed by
    closing quotes/brackets). The remainder is text after the last terminator.
    """
    sentences: list[str] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c in ".!?":
            j = i + 1
            while j < n and text[j] in '"\')]}':
                j += 1
            sentences.append(text[start:j].strip())
            start = j
            i = j
            continue
        i += 1
    remainder = text[start:]
    return [s for s in sentences if s], remainder
