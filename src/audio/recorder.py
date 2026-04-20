"""Microphone capture.

Two capture modes coexist on a single `MicRecorder` instance:

  1. Toggle mode (pre-existing): `start()` opens a stream, PortAudio pushes
     chunks onto an internal queue, `stop()` drains the queue and returns a
     single concatenated np.ndarray. Used by the default mic-button flow.

  2. Streaming mode (new, for Live Mode): `start_streaming(frame_callback)`
     opens a stream and splits incoming audio into fixed-size VAD frames
     (20 ms at 16 kHz = 320 samples). Each frame is passed to the callback
     on a dedicated consumer thread (NOT the PortAudio callback thread,
     which must never block). While streaming, the recorder also keeps a
     rolling buffer of all captured frames so the session can flush a
     complete utterance via `flush_utterance_buffer()` when the endpointer
     fires SpeechEnd.

Only one mode is active at a time — calling `start_streaming()` while a
toggle-mode `start()` is live will raise, and vice versa.
"""
from __future__ import annotations

import queue
import threading
from typing import Callable, Optional

import numpy as np

try:
    import sounddevice as sd
except OSError:
    # PortAudio missing — treat as no device available. The class still
    # imports cleanly so the rest of the app can boot and report the issue.
    sd = None  # type: ignore[assignment]


SAMPLE_RATE = 16_000
CHANNELS = 1
DTYPE = "float32"

# Live-mode frame alignment: 20 ms at 16 kHz = 320 samples. Must match the
# VAD module's VAD_FRAME_SAMPLES — we keep a local constant so the recorder
# doesn't import from `src.audio.vad` (avoids a cycle through any future
# caller that depends on recorder from inside vad helpers).
FRAME_SAMPLES = 320


# Stream-mode sentinel pushed onto the consumer queue to tell the worker
# thread to exit cleanly.
_STOP = object()


FrameCallback = Callable[[np.ndarray], None]


class MicRecorder:
    def __init__(self, sample_rate: int = SAMPLE_RATE) -> None:
        self._sample_rate = sample_rate
        self._stream = None
        # Toggle-mode state.
        self._chunks: "queue.Queue[np.ndarray]" = queue.Queue()
        self._is_recording = False
        # Streaming-mode state.
        self._is_streaming = False
        self._frame_cb: Optional[FrameCallback] = None
        self._stream_q: "queue.Queue[object]" = queue.Queue()
        self._stream_thread: Optional[threading.Thread] = None
        # Rolling buffer of frames captured while streaming, for flushing a
        # complete utterance when SpeechEnd fires. Guarded by a lock because
        # the consumer thread appends while the caller may concurrently
        # flush.
        self._utt_buffer: list[np.ndarray] = []
        self._utt_lock = threading.Lock()
        # Partial-frame carry between PortAudio callbacks so frames handed
        # to the VAD are always exactly FRAME_SAMPLES long.
        self._carry: np.ndarray = np.zeros(0, dtype=np.float32)

    # ---- observability -------------------------------------------------

    @property
    def is_recording(self) -> bool:
        return self._is_recording

    @property
    def is_streaming(self) -> bool:
        return self._is_streaming

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    def device_available(self) -> bool:
        if sd is None:
            return False
        try:
            sd.check_input_settings(
                samplerate=self._sample_rate, channels=CHANNELS, dtype=DTYPE
            )
            return True
        except Exception:
            return False

    # ---- toggle mode (pre-existing API; callers unchanged) -------------

    def _callback(self, indata, frames, time_info, status) -> None:  # noqa: ANN001
        # PortAudio reuses the buffer; copy.
        self._chunks.put(indata.copy())

    def start(self) -> None:
        if self._is_recording:
            return
        if self._is_streaming:
            raise RuntimeError(
                "Recorder is already in streaming mode; "
                "call stop_streaming() first."
            )
        if sd is None:
            raise RuntimeError("Audio backend unavailable")
        # Drain any stale data.
        while not self._chunks.empty():
            try:
                self._chunks.get_nowait()
            except queue.Empty:
                break
        self._stream = sd.InputStream(
            samplerate=self._sample_rate,
            channels=CHANNELS,
            dtype=DTYPE,
            callback=self._callback,
        )
        self._stream.start()
        self._is_recording = True

    def stop(self) -> np.ndarray:
        if not self._is_recording:
            return np.zeros(0, dtype=np.float32)
        assert self._stream is not None
        self._stream.stop()
        self._stream.close()
        self._stream = None
        self._is_recording = False
        pieces: list[np.ndarray] = []
        while not self._chunks.empty():
            try:
                pieces.append(self._chunks.get_nowait())
            except queue.Empty:
                break
        if not pieces:
            return np.zeros(0, dtype=np.float32)
        audio = np.concatenate(pieces, axis=0)
        # Flatten to 1-D mono.
        if audio.ndim > 1:
            audio = audio.reshape(-1)
        return audio.astype(np.float32, copy=False)

    # ---- streaming mode (new; used by live mode) -----------------------

    def _stream_callback(self, indata, frames, time_info, status) -> None:  # noqa: ANN001
        # PortAudio thread — copy and enqueue, don't block or allocate
        # beyond the copy. The consumer thread does the frame-alignment
        # and callback dispatch.
        self._stream_q.put(indata.copy())

    def start_streaming(self, frame_callback: FrameCallback) -> None:
        """Begin always-on capture; `frame_callback` is invoked with one
        aligned float32 frame (FRAME_SAMPLES long, 1-D) per 20 ms of audio.
        """
        if self._is_streaming:
            return
        if self._is_recording:
            raise RuntimeError(
                "Recorder is already in toggle mode; call stop() first."
            )
        if sd is None:
            raise RuntimeError("Audio backend unavailable")

        self._frame_cb = frame_callback
        # Clear stale state.
        while not self._stream_q.empty():
            try:
                self._stream_q.get_nowait()
            except queue.Empty:
                break
        with self._utt_lock:
            self._utt_buffer.clear()
        self._carry = np.zeros(0, dtype=np.float32)

        self._stream_thread = threading.Thread(
            target=self._stream_consumer, name="MicStreamConsumer", daemon=True
        )
        self._stream_thread.start()

        self._stream = sd.InputStream(
            samplerate=self._sample_rate,
            channels=CHANNELS,
            dtype=DTYPE,
            blocksize=FRAME_SAMPLES,  # request 20 ms blocks where possible
            callback=self._stream_callback,
        )
        self._stream.start()
        self._is_streaming = True

    def stop_streaming(self) -> None:
        """Stop always-on capture. The utterance buffer is left intact so
        the caller can still flush if there's anything queued."""
        if not self._is_streaming:
            return
        self._is_streaming = False
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        # Tell the consumer thread to exit.
        self._stream_q.put(_STOP)
        if self._stream_thread is not None:
            self._stream_thread.join(timeout=2.0)
            self._stream_thread = None
        self._frame_cb = None
        self._carry = np.zeros(0, dtype=np.float32)

    def _stream_consumer(self) -> None:
        """Worker that reads chunks off the PortAudio queue, aligns them
        into fixed-size frames, appends to the utterance buffer, and
        invokes the caller's frame callback."""
        while True:
            item = self._stream_q.get()
            if item is _STOP:
                return
            chunk = item
            # PortAudio may hand us mono as shape (N, 1); flatten to 1-D.
            if chunk.ndim > 1:
                chunk = chunk.reshape(-1)
            if self._carry.size:
                chunk = np.concatenate((self._carry, chunk))
                self._carry = np.zeros(0, dtype=np.float32)
            n_full = chunk.shape[0] // FRAME_SAMPLES
            for i in range(n_full):
                frame = chunk[i * FRAME_SAMPLES : (i + 1) * FRAME_SAMPLES]
                # Append to utterance buffer unconditionally — the endpointer
                # decides what to do with it. We copy so downstream mutation
                # can't clobber our buffer.
                with self._utt_lock:
                    self._utt_buffer.append(frame.copy())
                cb = self._frame_cb
                if cb is not None:
                    try:
                        cb(frame)
                    except Exception:
                        # A bad callback must not kill the consumer.
                        pass
            rem = chunk.shape[0] % FRAME_SAMPLES
            if rem:
                self._carry = chunk[-rem:].copy()

    def flush_utterance_buffer(self) -> np.ndarray:
        """Drain and return the rolling buffer as a single 1-D ndarray.

        Called by the session when the endpointer fires SpeechEnd — gives
        the caller a contiguous utterance from (approximately) the moment
        streaming began up through the end-of-speech cue. Note: because
        our endpointer doesn't do pre-roll trimming, the returned buffer
        may include leading silence; Whisper handles that gracefully.
        """
        with self._utt_lock:
            pieces = list(self._utt_buffer)
            self._utt_buffer.clear()
        if not pieces:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(pieces, axis=0).astype(np.float32, copy=False)

    def discard_utterance_buffer(self) -> None:
        """Throw away any buffered audio. Used on mode switch / reset."""
        with self._utt_lock:
            self._utt_buffer.clear()
