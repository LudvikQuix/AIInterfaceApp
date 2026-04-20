from __future__ import annotations

import logging
import os
import shutil
import threading
from pathlib import Path

from dotenv import load_dotenv

from src.audio.recorder import MicRecorder
from src.audio.vad import (
    DEFAULT_AGGRESSIVENESS,
    DEFAULT_BARGE_IN_MS,
    DEFAULT_MIN_SPEECH_MS,
    DEFAULT_SILENCE_MS,
)
from src.core.approvals import ApprovalGate
from src.core.execute_handler import ExecuteHandler
from src.core.prompt_handoff import (
    build_prompt_handoff,
    resolve_default_target_repo,
)
from src.core.session import ConversationSession, SessionCallbacks
from src.llm.claude_client import ClaudeClient
from src.stt.whisper_stt import WhisperSTT
from src.tts.sapi_tts import SapiTTS
from src.ui.app_window import AppWindow


BASE_DIR = Path(r"C:\repos\InterfaceApp\AIInterfaceApp\dev-planning")


def _env_int(name: str, default: int) -> int:
    """Parse an integer env var with a fallback. Invalid values log a
    warning and fall back to default — silent mis-config bites hard
    when VAD thresholds get stuck at garbage values."""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        logging.warning(
            "Invalid int for %s=%r; using default %d", name, raw, default
        )
        return default


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    load_dotenv()

    # The Claude Agent SDK authenticates through the `claude` CLI on PATH
    # (same login used by Claude Code). Warn early if it's missing so the
    # user sees the problem at launch rather than on first turn.
    if shutil.which("claude") is None:
        logging.warning(
            "`claude` CLI not found on PATH — Claude Agent SDK calls will fail. "
            "Install Claude Code and run `claude login`."
        )

    # Live-mode VAD thresholds (env-overridable per spec locked decisions §4).
    silence_ms = _env_int("LIVE_MODE_SILENCE_MS", DEFAULT_SILENCE_MS)
    min_speech_ms = _env_int("LIVE_MODE_MIN_SPEECH_MS", DEFAULT_MIN_SPEECH_MS)
    barge_in_ms = _env_int("LIVE_MODE_BARGE_IN_MS", DEFAULT_BARGE_IN_MS)
    vad_aggressiveness = _env_int(
        "LIVE_MODE_VAD_AGGRESSIVENESS", DEFAULT_AGGRESSIVENESS
    )

    recorder = MicRecorder()
    mic_available = recorder.device_available()

    stt = WhisperSTT()
    # Warm up STT in the background so first turn isn't slow.
    threading.Thread(target=stt.preload, name="STTPreload", daemon=True).start()

    tts = SapiTTS()
    tts.start()

    # Voice-approval wiring (spec voice-approvals §6.1–§6.2).
    # Defaults: 60 s timeout, 1 retry (→ 2 total prompts per request).
    # Set VOICE_APPROVAL_TIMEOUT_MS=0 to disable the timeout entirely.
    # The gate is constructed unconditionally; in v1 `allowed_tools=[]`
    # on the ClaudeAgentOptions means the SDK will never actually invoke
    # the `can_use_tool` callback at runtime, so this is activated
    # scaffolding — the moment tools are opened upstream it fires.
    approval_timeout_ms = _env_int("VOICE_APPROVAL_TIMEOUT_MS", 60_000)
    approval_max_retries = _env_int("VOICE_APPROVAL_MAX_RETRIES", 1)
    approval_gate = ApprovalGate()
    logging.info(
        "Voice approval: enabled (timeout=%ds, retries=%d)",
        approval_timeout_ms // 1000 if approval_timeout_ms else 0,
        approval_max_retries,
    )

    claude = ClaudeClient(approval_gate=approval_gate)

    # Prompt-handoff wiring (spec §6.8). Built once at startup from the
    # environment; same instance shared across session turns. Logged so
    # the effective config is visible in every boot.
    prompt_handoff = build_prompt_handoff(os.environ)
    default_target_repo = resolve_default_target_repo(os.environ)
    logging.info(
        "PROMPT_HANDOFF=%s, PROMPT_HANDOFF_TARGET=%s",
        os.environ.get("PROMPT_HANDOFF", "claude-cli"),
        str(default_target_repo) if default_target_repo is not None else "unset",
    )

    def session_factory(callbacks: SessionCallbacks) -> ConversationSession:
        executor = ExecuteHandler(
            base_dir=BASE_DIR,
            on_state_change=callbacks.on_confirm_pending,
        )
        return ConversationSession(
            recorder=recorder,
            stt=stt,
            claude=claude,
            tts=tts,
            executor=executor,
            callbacks=callbacks,
            silence_ms=silence_ms,
            min_speech_ms=min_speech_ms,
            barge_in_ms=barge_in_ms,
            vad_aggressiveness=vad_aggressiveness,
            prompt_handoff=prompt_handoff,
            default_target_repo=default_target_repo,
            approval_gate=approval_gate,
            approval_timeout_ms=approval_timeout_ms,
            approval_max_retries=approval_max_retries,
        )

    app = AppWindow(
        session_factory=session_factory,
        mic_available=mic_available,
        default_target_repo=default_target_repo,
    )
    try:
        app.mainloop()
    finally:
        # Order matters: synthesise deny for any in-flight approvals
        # BEFORE closing the Claude client so the SDK-side coroutine
        # returns cleanly rather than getting cut off mid-await.
        try:
            approval_gate.shutdown()
        except Exception:
            logging.exception("ApprovalGate.shutdown raised")
        tts.stop()
        claude.close()


if __name__ == "__main__":
    main()
