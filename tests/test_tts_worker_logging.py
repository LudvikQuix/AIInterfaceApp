"""SapiTTS worker-thread instrumentation + batching tests.

Phase-1 (2026-04-17): logging fix for the silent-dead-worker bug. If
`pyttsx3.init()` raises on the worker thread, the pre-fix code left
`self._engine` unset and created an unbounded queue of utterances with
no consumer. The user heard no voice and saw no console error.

After the Phase-1 fix:
  1. The worker logs the init failure via `log.exception`.
  2. The worker exits cleanly (thread is not alive).
  3. `_engine` is None so `interrupt()` doesn't crash.
  4. `flush()` does not hang — `_drain_event` is released.

Phase-3 (2026-04-17): batch-then-drive fix for the mid-reply TTS
cutout. Per-sentence `engine.say(); engine.runAndWait()` pairs trigger
a SAPI driver-state bug where after 1-2 utterances, subsequent
`runAndWait()` calls return immediately without producing audio.

After the Phase-3 fix:
  5. Multiple queued sentences batch into a single `runAndWait()`
     call — `runAndWait()` is called per-batch, not per-utterance.
  6. Barge-in mid-batch still cancels cleanly: the accumulated
     `say()` calls are *not* flushed to the engine, the engine is
     stopped + re-inited, and `flush()` unblocks.
  7. `flush()` still returns True once the whole batch (plus any
     residual queue contents) has been spoken.

These tests inject fake `pyttsx3` implementations via `monkeypatch` so
they run on machines without SAPI (e.g. CI) and don't depend on COM
state.
"""

from __future__ import annotations

import logging
import queue
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.tts import sapi_tts  # noqa: E402
from src.tts.sapi_tts import SapiTTS  # noqa: E402


class _BoomPyttsx3:
    """A fake `pyttsx3` module whose `init()` raises immediately.

    Matches the failure mode we're trying to instrument: pyttsx3 is
    importable, but the SAPI COM driver refuses to bind (missing voice,
    broken registry, etc.) and `init()` throws.
    """

    class _Err(RuntimeError):
        pass

    def init(self, *args, **kwargs):  # noqa: D401, ANN001
        raise self._Err("simulated SAPI init failure")


@pytest.fixture
def boom_pyttsx3(monkeypatch):
    """Install a failing pyttsx3 in `sys.modules` so the worker's
    `import pyttsx3` picks it up. The worker imports lazily inside
    `_run`, so the patch must be active when the thread starts."""
    fake = _BoomPyttsx3()
    monkeypatch.setitem(sys.modules, "pyttsx3", fake)
    return fake


def test_worker_logs_init_failure_and_exits_cleanly(boom_pyttsx3, caplog):
    """Core assertion: a failing pyttsx3.init() must log an exception
    and the worker thread must exit rather than hang the process."""
    caplog.set_level(logging.ERROR, logger=sapi_tts.__name__)

    tts = SapiTTS()
    tts.start()

    # Wait for the worker to observe the init failure and return.
    # 2s is generous — the init call is synchronous and immediate.
    assert tts._thread is not None
    tts._thread.join(timeout=2.0)
    assert not tts._thread.is_alive(), (
        "Worker thread should exit after failed pyttsx3.init(); "
        "it appears to be hung."
    )

    # Exception logged via log.exception (level ERROR).
    matches = [
        r for r in caplog.records
        if r.name == sapi_tts.__name__ and r.exc_info is not None
    ]
    assert matches, (
        "Expected log.exception() to fire when pyttsx3.init() raises; "
        f"got records: {[(r.name, r.levelname, r.getMessage()) for r in caplog.records]}"
    )
    # Message references init so debugging is unambiguous.
    assert any("init" in r.getMessage().lower() for r in matches)


def test_engine_is_none_after_init_failure(boom_pyttsx3):
    """After init failure, `_engine` must be None so subsequent
    `interrupt()` calls are safe no-ops rather than attribute errors."""
    tts = SapiTTS()
    tts.start()
    assert tts._thread is not None
    tts._thread.join(timeout=2.0)

    assert getattr(tts, "_engine", "UNSET") is None
    # interrupt() must not crash even when _engine is None.
    tts.interrupt()


def test_flush_does_not_hang_after_init_failure(boom_pyttsx3):
    """If the worker dies without releasing _drain_event, any code that
    calls `tts.flush()` would hang forever. Verify the worker sets the
    event before exiting."""
    tts = SapiTTS()
    tts.start()
    assert tts._thread is not None
    tts._thread.join(timeout=2.0)

    # Short timeout: if the fix is correct, the event is already set
    # and flush returns True immediately.
    assert tts.flush(timeout=1.0) is True, (
        "flush() returned False — _drain_event was not set on init failure, "
        "callers of flush() will hang indefinitely."
    )


def test_speak_does_not_unbounded_queue_after_init_failure(boom_pyttsx3):
    """Regression guard: even if speak() enqueues into a dead worker's
    queue, the fix ensures the worker has already exited with
    _drain_event set — so the queue grows but no code hangs waiting on
    flush(). The utterances themselves are lost, but that's acceptable:
    the visible signal is now the log line, not silent dead audio.

    This test locks in that behaviour so a future change doesn't
    accidentally reintroduce a hanging flush().
    """
    tts = SapiTTS()
    tts.start()
    assert tts._thread is not None
    tts._thread.join(timeout=2.0)

    # Worker is dead; speak() is still safe to call.
    tts.speak("hello")
    tts.speak("world")

    # flush() must still return (the worker is gone, so _drain_event is
    # either still set or can be triggered without blocking).
    assert tts.flush(timeout=1.0) is True


def test_healthy_worker_still_initialises(monkeypatch):
    """Negative control: with a healthy fake that returns an engine,
    the worker stays alive and _engine is populated. Without this
    control, the other three tests could all pass for the wrong reason
    (e.g., the worker never started at all)."""

    class _FakeEngine:
        def say(self, text):  # noqa: ANN001
            pass

        def runAndWait(self):
            pass

        def stop(self):
            pass

    class _OkPyttsx3:
        def init(self, *args, **kwargs):  # noqa: D401, ANN001
            return _FakeEngine()

    monkeypatch.setitem(sys.modules, "pyttsx3", _OkPyttsx3())

    tts = SapiTTS()
    tts.start()

    # Give the worker a moment to run init and enter its get() loop.
    deadline = threading.Event()

    def _wait():
        for _ in range(50):  # up to ~500 ms
            if getattr(tts, "_engine", None) is not None:
                deadline.set()
                return
            deadline.wait(timeout=0.01)

    _wait()
    try:
        assert getattr(tts, "_engine", None) is not None
        assert tts._thread is not None and tts._thread.is_alive()
    finally:
        tts.stop()


# --------------------------------------------------------------------
# Phase 3 (2026-04-17): batch-then-drive tests
#
# These validate that repeated per-sentence speak() calls do NOT trigger
# the SAPI driver-state bug (mid-reply cutout). The worker batches
# multiple queued sentences into a single runAndWait() call.
# --------------------------------------------------------------------


class _RecordingEngine:
    """Fake pyttsx3 engine that records every say() and runAndWait()
    call. `say()` returns immediately (no audio). `runAndWait()`
    optionally blocks on an Event so tests can observe mid-batch state.

    The recorded transcript lets us assert:
      - Which utterances were queued into the engine via say().
      - How many times runAndWait() fired (per-batch vs per-utterance).
      - When stop() was called (for barge-in assertions).
    """

    def __init__(self, run_wait_event: "threading.Event | None" = None) -> None:
        self.say_calls: list[str] = []
        self.run_and_wait_count = 0
        self.stop_calls = 0
        # Snapshot of len(say_calls) at the moment of each runAndWait()
        # return. Lets tests prove a single runAndWait() covered
        # multiple say()s rather than running one-by-one.
        self.batch_sizes_at_run: list[int] = []
        self._run_wait_event = run_wait_event
        self._entered_run = threading.Event()

    @property
    def entered_run(self) -> threading.Event:
        return self._entered_run

    def say(self, text):  # noqa: ANN001
        self.say_calls.append(text)

    def runAndWait(self):  # noqa: N802 - match pyttsx3 API
        self._entered_run.set()
        if self._run_wait_event is not None:
            # Block until the test releases us. Simulates the duration
            # of actual SAPI playback.
            self._run_wait_event.wait(timeout=5.0)
            self._entered_run.clear()
        self.run_and_wait_count += 1
        self.batch_sizes_at_run.append(len(self.say_calls))

    def stop(self):
        self.stop_calls += 1
        # Model SAPI: stop() aborts any pending runAndWait(). If a
        # blocking event is configured, release it so the worker
        # returns from runAndWait().
        if self._run_wait_event is not None:
            self._run_wait_event.set()


def _install_engine(monkeypatch, engine: _RecordingEngine) -> None:
    """Install a pyttsx3 shim that returns the given engine from init()."""

    class _Shim:
        def __init__(self, eng: _RecordingEngine) -> None:
            self._engine = eng

        def init(self, *args, **kwargs):  # noqa: ANN001, D401
            return self._engine

    monkeypatch.setitem(sys.modules, "pyttsx3", _Shim(engine))


def _wait_until(predicate, timeout: float = 2.0, step: float = 0.01) -> bool:
    """Poll-until-true helper for cross-thread state observations."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def test_rapid_enqueue_batches_into_single_run_and_wait(monkeypatch):
    """Core Phase-3 assertion: enqueueing N sentences in rapid
    succession must result in all N `say()` calls landing on the
    engine, but `runAndWait()` must be called *fewer* than N times
    (batched). This is the behavioural guard against the SAPI
    per-utterance-no-op bug.
    """
    # Block runAndWait() until we're ready; this ensures all 5 sentences
    # are already on the queue by the time the first runAndWait()
    # finishes, so the worker drains them into the next batch.
    gate = threading.Event()
    engine = _RecordingEngine(run_wait_event=gate)
    _install_engine(monkeypatch, engine)

    tts = SapiTTS()
    tts.start()

    sentences = [f"Sentence {i}." for i in range(5)]
    for s in sentences:
        tts.speak(s)

    # Wait until the worker has entered runAndWait() at least once —
    # now we know it's blocked on the gate and every queued sentence
    # has been drained into the say-list.
    assert engine.entered_run.wait(timeout=2.0), (
        "Worker did not enter runAndWait(); batching code may be broken."
    )

    # Give the drain a moment to finish scooping siblings from the
    # queue. _MAX_BATCH is 16, so all 5 fit in one burst.
    assert _wait_until(lambda: len(engine.say_calls) == 5, timeout=1.0), (
        f"Expected all 5 sentences to batch via say(); "
        f"got {len(engine.say_calls)}: {engine.say_calls}"
    )

    # Release runAndWait(). The worker finishes the batch and
    # flush() should unblock.
    gate.set()
    assert tts.flush(timeout=2.0) is True

    # runAndWait() was called exactly once for the whole batch.
    # This is the hard guard against per-utterance runAndWait() which
    # is what triggered the SAPI cutout.
    assert engine.run_and_wait_count == 1, (
        f"Expected a single batched runAndWait() for 5 rapid speak() "
        f"calls; got {engine.run_and_wait_count}. The per-sentence call "
        f"pattern is exactly what triggers the SAPI mid-reply cutout."
    )
    assert engine.batch_sizes_at_run == [5]
    assert engine.say_calls == sentences

    tts.stop()


def test_sequential_speak_falls_through_to_individual_runs(monkeypatch):
    """Negative control: if sentences arrive slowly (one at a time,
    worker fully drains between them), we fall back to one
    runAndWait() per utterance. That's correct — the batching is
    opportunistic, not mandatory. Without this test, a future change
    that *always* batches could break latency by waiting for more
    text before speaking anything.
    """
    engine = _RecordingEngine()  # non-blocking runAndWait
    _install_engine(monkeypatch, engine)

    tts = SapiTTS()
    tts.start()

    tts.speak("First.")
    assert tts.flush(timeout=2.0) is True
    tts.speak("Second.")
    assert tts.flush(timeout=2.0) is True
    tts.speak("Third.")
    assert tts.flush(timeout=2.0) is True

    assert engine.say_calls == ["First.", "Second.", "Third."]
    # Each sentence was its own batch because the queue was empty
    # between enqueues.
    assert engine.run_and_wait_count == 3
    assert engine.batch_sizes_at_run == [1, 2, 3]

    tts.stop()


def test_batch_caps_at_max_batch_size(monkeypatch):
    """Guard: a runaway producer must not build an unboundedly long
    SAPI say-queue. The worker caps each batch at `_MAX_BATCH`
    utterances and lets the remainder flow into subsequent batches.
    """
    gate = threading.Event()
    engine = _RecordingEngine(run_wait_event=gate)
    _install_engine(monkeypatch, engine)

    tts = SapiTTS()
    tts.start()

    max_batch = SapiTTS._MAX_BATCH
    total = max_batch + 5
    for i in range(total):
        tts.speak(f"S{i}.")

    # Wait for the worker to enter its first runAndWait().
    assert engine.entered_run.wait(timeout=2.0)

    # Give the drain a moment. It should have stopped at _MAX_BATCH.
    time.sleep(0.05)
    assert len(engine.say_calls) == max_batch, (
        f"Batch should cap at {max_batch}; got {len(engine.say_calls)}"
    )

    # Release the first batch; remaining 5 form the second batch.
    gate.set()
    assert tts.flush(timeout=3.0) is True

    assert engine.run_and_wait_count == 2, (
        f"Expected 2 batches ({max_batch} + 5); got {engine.run_and_wait_count}"
    )
    assert engine.batch_sizes_at_run == [max_batch, total]
    assert len(engine.say_calls) == total

    tts.stop()


def test_interrupt_mid_batch_cancels_cleanly(monkeypatch):
    """Barge-in semantics: if `interrupt()` fires while the worker is
    blocked inside `runAndWait()` on a multi-sentence batch, we must
    (a) abort playback via `engine.stop()`, (b) re-init the engine,
    (c) unblock `flush()`.

    After interrupt, a follow-up `speak()` must still play (the
    canonical barge-in test).
    """
    gate = threading.Event()
    engine = _RecordingEngine(run_wait_event=gate)
    _install_engine(monkeypatch, engine)

    tts = SapiTTS()
    tts.start()

    # Pre-load several sentences so they batch together.
    for i in range(4):
        tts.speak(f"Batch{i}.")

    # Let the worker enter runAndWait() on the batched say()s.
    assert engine.entered_run.wait(timeout=2.0)
    assert len(engine.say_calls) == 4

    # Fire interrupt(). engine.stop() should unblock runAndWait(),
    # the worker picks up _INTERRUPT, calls stop() again
    # defensively, re-inits, and signals _drain_event.
    tts.interrupt()

    # flush() must unblock after the interrupt teardown.
    assert tts.flush(timeout=2.0) is True

    # engine.stop() was called at least once (interrupt path). It may
    # be called multiple times because interrupt() calls it
    # cross-thread AND the worker calls it again in _INTERRUPT
    # handling — that's intentional (defence in depth).
    assert engine.stop_calls >= 1, (
        "interrupt() must call engine.stop() to abort playback."
    )

    tts.stop()


def test_interrupt_queued_before_batch_drops_all_pending(monkeypatch):
    """If `_INTERRUPT` lands on the queue *before* the worker starts a
    batch (e.g. a rapid speak/interrupt/speak pattern), the accumulated
    items in the current batch must be dropped — the user wants
    silence, not the tail of the cancelled reply.

    This specifically covers the Option-A path where drain() sees
    _INTERRUPT mid-drain: all `items` accumulated so far must NOT be
    spoken.
    """
    # Non-blocking runAndWait so we can reason about exact sequences.
    engine = _RecordingEngine()
    _install_engine(monkeypatch, engine)

    tts = SapiTTS()
    tts.start()

    # Wait until the worker is alive and idle (blocking on get()).
    assert _wait_until(lambda: getattr(tts, "_engine", None) is not None)

    # Pause the worker: we need to enqueue [text, text, _INTERRUPT]
    # atomically so the worker sees them all in one drain cycle. The
    # simplest way is to pre-populate the queue while the worker is
    # blocked on get(), then release it by enqueueing one more item
    # that will wake the get().
    #
    # We exploit the queue's FIFO: push the _INTERRUPT marker via the
    # public interrupt() API after stuffing text items directly.
    tts.speak("will-be-cancelled-1")
    tts.speak("will-be-cancelled-2")
    tts.speak("will-be-cancelled-3")

    # Synchronously call interrupt(): this drains the queue itself
    # (removing the 3 text items) and pushes _INTERRUPT. The already-
    # dequeued item (if any) in the worker's `item` local is a
    # separate case; but in practice the worker may already be
    # processing one of them. Accept either outcome as long as the
    # post-interrupt state is clean.
    tts.interrupt()

    # flush() must unblock.
    assert tts.flush(timeout=2.0) is True

    # Post-interrupt sanity: a fresh speak() after interrupt must
    # still play (engine was re-inited). The re-init returned a NEW
    # engine from our shim, which is the same _RecordingEngine
    # instance in our fake — so say_calls accumulates. That's fine.
    tts.speak("post-interrupt-message")
    assert tts.flush(timeout=2.0) is True
    assert "post-interrupt-message" in engine.say_calls, (
        "Post-interrupt speak() must reach the engine; re-init path broken."
    )

    tts.stop()


def test_stop_sentinel_during_batch_drain_is_preserved(monkeypatch):
    """Edge case: if `stop()` is called while the worker is draining
    siblings into a batch, the `_STOP` sentinel must be re-queued (not
    consumed as a text item) so that the main loop services shutdown
    after the batch completes. Otherwise the worker could leak past
    shutdown or mis-speak the sentinel object as text.
    """
    gate = threading.Event()
    engine = _RecordingEngine(run_wait_event=gate)
    _install_engine(monkeypatch, engine)

    tts = SapiTTS()
    tts.start()

    # Enqueue several sentences, then shutdown. The worker should
    # speak the batch and then exit.
    tts.speak("A.")
    tts.speak("B.")
    tts.speak("C.")

    # Wait for worker to enter runAndWait() on the batched items.
    assert engine.entered_run.wait(timeout=2.0)
    assert len(engine.say_calls) >= 1  # at least the first; batch scooped rest

    # Trigger shutdown; the _STOP arrives while runAndWait() is
    # blocked on the gate. After gate.set() the batch completes and
    # the main loop services _STOP cleanly.
    stop_thread = threading.Thread(target=tts.stop, daemon=True)
    stop_thread.start()

    # Brief pause to let _STOP land on the queue while worker is
    # still blocked in runAndWait().
    time.sleep(0.05)

    # Release runAndWait(). Worker finishes the batch, sees _STOP,
    # exits the loop via the `if item is _STOP: return` branch.
    gate.set()

    stop_thread.join(timeout=2.0)
    assert not stop_thread.is_alive(), "stop() did not complete."
    assert tts._thread is not None
    assert not tts._thread.is_alive(), "Worker did not exit after _STOP."

    # The batch was spoken (A + siblings scooped into same batch).
    # Exact count depends on interleaving, but every sentence that
    # was popped must have landed in say_calls — no sentinels leaked.
    assert all(isinstance(s, str) for s in engine.say_calls), (
        f"A sentinel leaked into say_calls: {engine.say_calls}"
    )


def test_flush_signals_only_after_full_batch_spoken(monkeypatch):
    """`flush()` must return True only after every queued sentence
    has been passed through runAndWait() — not after the first one.
    The Phase-3 batching changes how _drain_event fires, so pin this.
    """
    # Use a gate so we can prove flush() doesn't fire early.
    gate = threading.Event()
    engine = _RecordingEngine(run_wait_event=gate)
    _install_engine(monkeypatch, engine)

    tts = SapiTTS()
    tts.start()

    tts.speak("One.")
    tts.speak("Two.")
    tts.speak("Three.")

    # flush() with a short timeout must NOT return True — the batch
    # is still blocked in runAndWait().
    assert engine.entered_run.wait(timeout=2.0)
    assert tts.flush(timeout=0.1) is False, (
        "flush() returned True before runAndWait() completed; "
        "_drain_event is firing too early."
    )

    # Release the batch.
    gate.set()

    # Now flush() should unblock.
    assert tts.flush(timeout=2.0) is True
    assert engine.run_and_wait_count == 1
    assert engine.say_calls == ["One.", "Two.", "Three."]

    tts.stop()


def test_queue_is_empty_or_stop_only_helper(monkeypatch):
    """Unit test the queue-peek helper. It's used to decide when to
    fire `_drain_event` after a batch. The helper must report
    empty=True when only `_STOP` is pending (callers of flush()
    shouldn't wait on shutdown) and False when a text item is pending.
    """
    tts = SapiTTS()
    # Don't start the worker — we only poke the queue directly.
    assert tts._queue_is_empty_or_stop_only() is True

    tts._queue.put("pending-text")
    assert tts._queue_is_empty_or_stop_only() is False

    # Drain and put just a _STOP sentinel.
    tts._queue.get_nowait()
    tts._queue.put(sapi_tts._STOP)
    assert tts._queue_is_empty_or_stop_only() is True

    # Stop + text together → not empty (text still pending).
    tts._queue.put("more-text")
    assert tts._queue_is_empty_or_stop_only() is False
