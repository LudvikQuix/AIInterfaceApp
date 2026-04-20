from __future__ import annotations

import os
import threading
from typing import Optional

import numpy as np


class WhisperSTT:
    def __init__(self, model_size: Optional[str] = None) -> None:
        self._model_size = model_size or os.environ.get("WHISPER_MODEL_SIZE", "base.en")
        self._model = None
        self._lock = threading.Lock()

    def preload(self) -> None:
        """Load the model. Safe to call from a background thread before the
        first transcription so the user doesn't pay the cold-start cost on
        their first turn."""
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel

                # CPU + int8 is the broadly-portable default; users with a
                # decent GPU can edit env to swap.
                self._model = WhisperModel(
                    self._model_size, device="cpu", compute_type="int8"
                )

    def transcribe(self, audio: np.ndarray, sample_rate: int) -> str:
        if audio is None or audio.size == 0:
            return ""
        if sample_rate != 16_000:
            raise ValueError("WhisperSTT expects 16 kHz audio")
        self.preload()
        assert self._model is not None
        segments, _info = self._model.transcribe(audio, language="en")
        return "".join(seg.text for seg in segments).strip()
