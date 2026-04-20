"""Post-execute prompt handoff.

Spec: `dev-planning/voice-claude/prompt-handoff/spec.md`.

After `ExecuteHandler.handle(...)` returns `Executed(slug, path)`, the
orchestrator invokes `PromptHandoff.handoff(...)` to forward the generated
prompt to a downstream target. v1 ships two concrete impls:

- `NoOpHandoff`: returned when `PROMPT_HANDOFF=none`; skips cleanly.
- `ClaudeCliHandoff`: spawns a fresh Claude Code CLI in the user-designated
  target repository, passing the audit-trail folder via ``--add-dir`` and
  the generated prompt as the first positional argv (interactive mode).

Locked design decisions captured in spec §8 (D1', D5, D7, D8, D10, D11):
- No silent fallback. Missing/invalid target → `HandoffFailed` surfaced to
  the user via UI + canned TTS line; files are not rolled back.
- Argv-only delivery (not stdin / not temp file). 30 KB hard cap because
  Windows `CreateProcess` caps argv at ~32 KB.
- Spawn `cwd` is the target repo so `.claude/` and `CLAUDE.md` resolve and
  file edits land in the right place; `--add-dir <project_dir>` gives the
  new session access to `brief.md` / `prompt.md` / `transcript.md`.
- Non-blocking with a 500 ms liveness probe so silent immediate exits
  (expired login, corrupt binary) are surfaced as failures.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Protocol, Union


log = logging.getLogger(__name__)


# --- config surface -------------------------------------------------------

# Hard cap on the prompt payload when delivered via argv. Spec §9 risk +
# §5.4. 30 000 bytes leaves headroom under Windows' ~32 KB CreateProcess
# ceiling without cutting it so fine we start hitting it on realistic
# prompts. If a prompt exceeds this we fail loudly; the user can still
# Copy manually.
_MAX_PROMPT_BYTES = 30_000

# How long after Popen we poll the child for an immediate non-zero exit.
# Long enough to catch "login expired" messages that exit within a few
# hundred ms, short enough that the worker-thread stall is imperceptible
# to the user (the orchestrator is already in a post-execute, pre-flash
# moment; a 500 ms pause here is well-hidden).
_LIVENESS_PROBE_S = 0.5

# Windows-only flag that tells CreateProcess to give the child its own
# console window instead of inheriting ours. On non-Windows platforms
# this flag doesn't exist in `subprocess`; we treat CREATE_NEW_CONSOLE as
# a Windows-first feature and gate its use accordingly. Defined at module
# load so tests can monkeypatch _spawn_creationflags without touching the
# subprocess module's constants.
_CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)


# --- result types ---------------------------------------------------------


@dataclass(frozen=True)
class HandoffSkipped:
    """The feature is disabled or the active impl opted out. No TTS, no
    status change in the UI — the user shouldn't notice a thing."""

    reason: str


@dataclass(frozen=True)
class HandoffStarted:
    """A subprocess was successfully spawned and was still alive after the
    liveness probe. `target_repo` is the absolute path the CLI was spawned
    in; the UI uses its basename in the success flash."""

    pid: int
    target: str
    target_repo: Path


@dataclass(frozen=True)
class HandoffFailed:
    """The handoff was attempted but failed. `reason` is short and
    user-readable (shown verbatim in the status label); the substring is
    matched in the UI to pick the appropriate canned TTS line."""

    reason: str


HandoffResult = Union[HandoffSkipped, HandoffStarted, HandoffFailed]


# --- protocol -------------------------------------------------------------


class PromptHandoff(Protocol):
    """Post-execute handoff contract.

    The call must not raise — all failures are mapped to `HandoffFailed`.
    It runs on the session worker thread and may block for up to ~600 ms
    (argv-assembly + Popen + liveness probe).
    """

    def handoff(
        self,
        slug: str,
        project_dir: Path,
        target_repo: Optional[Path],
    ) -> HandoffResult: ...


# --- NoOp impl ------------------------------------------------------------


class NoOpHandoff:
    """Silent opt-out. Returned by the factory when `PROMPT_HANDOFF=none`
    (or an unknown value). Ignores `target_repo` entirely — the user asked
    to skip the feature, we don't validate anything."""

    def handoff(
        self,
        slug: str,
        project_dir: Path,
        target_repo: Optional[Path],
    ) -> HandoffResult:
        return HandoffSkipped(reason="disabled by config")


# --- Claude CLI impl ------------------------------------------------------


class ClaudeCliHandoff:
    """Spawns a fresh Claude Code CLI session in the target repo with the
    generated prompt preloaded as the first user message.

    The command shape is locked by spec §5.4 / D10:
      ``claude --add-dir <project_dir> "<prompt.md contents>"``
    spawned with `cwd=target_repo`. Argv (not stdin) because the CLI's
    documented stdin path is `-p` / non-interactive, and we want the user
    to keep iterating in the spawned window.
    """

    def __init__(
        self,
        *,
        _popen=None,            # injectable for tests
        _which=None,            # injectable for tests
        _sleep=None,            # injectable for tests
        _liveness_s: float = _LIVENESS_PROBE_S,
    ) -> None:
        self._popen = _popen if _popen is not None else subprocess.Popen
        self._which = _which if _which is not None else shutil.which
        self._sleep = _sleep if _sleep is not None else time.sleep
        self._liveness_s = _liveness_s

    def handoff(
        self,
        slug: str,
        project_dir: Path,
        target_repo: Optional[Path],
    ) -> HandoffResult:
        # 1. Resolve the target repo. Priority lives in the orchestrator;
        #    we get the *resolved* value here and either validate or fail.
        if target_repo is None:
            return HandoffFailed(
                reason=(
                    "no target repo specified — set PROMPT_HANDOFF_TARGET "
                    "in .env, or say 'execute into <path>'"
                )
            )
        if not target_repo.exists():
            return HandoffFailed(reason=f"target repo not found: {target_repo}")
        if not target_repo.is_dir():
            return HandoffFailed(
                reason=f"target path is not a directory: {target_repo}"
            )

        # 2. Locate the `claude` CLI. Use the same lookup we used at
        #    startup (see main.py's claude-on-PATH warning) so we surface
        #    the same auth story.
        claude_path = self._which("claude")
        if claude_path is None:
            return HandoffFailed(reason="claude CLI not found on PATH")

        # 3. Read the prompt. Defensive — if the file is missing, the
        #    execute handler's own contract was violated upstream; map to
        #    a failure rather than crashing.
        prompt_file = project_dir / "prompt.md"
        try:
            prompt_size = prompt_file.stat().st_size
        except OSError as exc:
            return HandoffFailed(reason=f"prompt.md unreadable: {exc}")
        if prompt_size > _MAX_PROMPT_BYTES:
            return HandoffFailed(
                reason=(
                    f"prompt too large for command-line handoff "
                    f"(>{_MAX_PROMPT_BYTES // 1000} KB)"
                )
            )
        try:
            prompt_text = prompt_file.read_text(encoding="utf-8")
        except OSError as exc:
            return HandoffFailed(reason=f"prompt.md unreadable: {exc}")

        # 4. Assemble argv. No shell=True — subprocess does its own
        #    quoting so backticks, quotes, newlines, $, ! inside the prompt
        #    survive untouched (spec §9 risk).
        argv = [
            str(claude_path),
            "--add-dir",
            str(project_dir),
            prompt_text,
        ]

        # 5. Spawn. CREATE_NEW_CONSOLE on Windows so the CLI owns its own
        #    terminal; the flag is 0 elsewhere so behaviour collapses to
        #    an inherited console (acceptable for dev/test on non-Windows).
        try:
            proc = self._popen(
                argv,
                cwd=str(target_repo),
                creationflags=_CREATE_NEW_CONSOLE,
            )
        except OSError as exc:
            log.exception("Claude CLI spawn failed")
            return HandoffFailed(reason=f"spawn failed: {exc}")

        # 6. Liveness probe. If the child has already exited non-zero
        #    within the probe window (expired login, corrupt binary,
        #    bad argv), surface it. If it's still running we trust that
        #    it's healthy; we don't keep the handle.
        try:
            self._sleep(self._liveness_s)
            rc = proc.poll()
        except Exception as exc:  # noqa: BLE001 — defensive
            log.exception("Liveness probe failed after spawn")
            return HandoffFailed(reason=f"post-spawn probe failed: {exc}")

        if rc is not None and rc != 0:
            return HandoffFailed(reason=f"claude exited immediately with code {rc}")

        # If rc == 0 the child already cleanly exited within 500 ms —
        # treat as success (edge-case: the user's CLI config may print a
        # banner and exit; we trust their setup).
        pid = getattr(proc, "pid", 0) or 0
        return HandoffStarted(
            pid=pid,
            target="claude-cli",
            target_repo=target_repo,
        )


# --- factory --------------------------------------------------------------


def build_prompt_handoff(env: Mapping[str, str]) -> PromptHandoff:
    """Select a `PromptHandoff` impl from the environment.

    Spec §5.3 / §7.4:
      - unset or "claude-cli" → `ClaudeCliHandoff`
      - "none" → `NoOpHandoff`
      - anything else → `NoOpHandoff` with a warning log (don't break
        execute just because `.env` has a typo).
    """
    raw = env.get("PROMPT_HANDOFF", "").strip().lower()
    if raw == "" or raw == "claude-cli":
        return ClaudeCliHandoff()
    if raw == "none":
        return NoOpHandoff()
    log.warning(
        "Unknown PROMPT_HANDOFF=%r; treating as 'none' (handoff disabled).",
        raw,
    )
    return NoOpHandoff()


def resolve_default_target_repo(env: Mapping[str, str]) -> Optional[Path]:
    """Parse `PROMPT_HANDOFF_TARGET` from the environment.

    Spec §5.8 / §7.5:
      - unset / empty → None
      - otherwise: strip whitespace, expand `%VARS%` and `~`, wrap in Path.
      - No existence check. The user might legitimately run the app with
        the target repo on a removable drive; we validate at handoff time
        so the error fires in context.
    """
    raw = env.get("PROMPT_HANDOFF_TARGET")
    if raw is None:
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    # Strip surrounding quotes that users sometimes paste into .env files.
    if (
        (trimmed.startswith('"') and trimmed.endswith('"'))
        or (trimmed.startswith("'") and trimmed.endswith("'"))
    ) and len(trimmed) >= 2:
        trimmed = trimmed[1:-1]
    expanded = os.path.expandvars(trimmed)
    return Path(expanded).expanduser()
