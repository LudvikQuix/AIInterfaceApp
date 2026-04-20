"""Factory dispatch tests for `build_prompt_handoff` + `resolve_default_target_repo`.

Validates spec §6.1 / §7.4 / §7.5: the env-var-driven factory must pick
the right concrete impl and gracefully degrade on unknown values.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.prompt_handoff import (  # noqa: E402
    ClaudeCliHandoff,
    NoOpHandoff,
    build_prompt_handoff,
    resolve_default_target_repo,
)


def test_unset_defaults_to_claude_cli():
    """Spec §7.4: unset `PROMPT_HANDOFF` defaults to `claude-cli`."""
    impl = build_prompt_handoff({})
    assert isinstance(impl, ClaudeCliHandoff)


def test_explicit_claude_cli_returns_claude_cli():
    impl = build_prompt_handoff({"PROMPT_HANDOFF": "claude-cli"})
    assert isinstance(impl, ClaudeCliHandoff)


def test_none_returns_noop():
    impl = build_prompt_handoff({"PROMPT_HANDOFF": "none"})
    assert isinstance(impl, NoOpHandoff)


def test_case_insensitive():
    """Values are compared lower-case so `.env` typos like `None` / `NONE`
    don't silently break into the default path."""
    assert isinstance(build_prompt_handoff({"PROMPT_HANDOFF": "NONE"}), NoOpHandoff)
    assert isinstance(
        build_prompt_handoff({"PROMPT_HANDOFF": "Claude-CLI"}), ClaudeCliHandoff
    )


def test_unknown_degrades_to_noop_with_warning(caplog):
    """Spec §7.4 / §5.3: unknown values degrade to `none` with a warning."""
    with caplog.at_level(logging.WARNING):
        impl = build_prompt_handoff({"PROMPT_HANDOFF": "clipboard"})
    assert isinstance(impl, NoOpHandoff)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("PROMPT_HANDOFF" in w for w in warnings), (
        f"Expected a warning naming the env var; got {warnings!r}"
    )


def test_whitespace_tolerant():
    """Users sometimes have trailing whitespace in .env values."""
    impl = build_prompt_handoff({"PROMPT_HANDOFF": "  none  "})
    assert isinstance(impl, NoOpHandoff)


# --- resolve_default_target_repo ------------------------------------------


def test_default_target_unset_returns_none():
    """Spec §7.5: unset env var → None (no error at startup)."""
    assert resolve_default_target_repo({}) is None


def test_default_target_empty_string_returns_none():
    assert resolve_default_target_repo({"PROMPT_HANDOFF_TARGET": ""}) is None
    assert resolve_default_target_repo({"PROMPT_HANDOFF_TARGET": "   "}) is None


def test_default_target_plain_path(tmp_path):
    result = resolve_default_target_repo({"PROMPT_HANDOFF_TARGET": str(tmp_path)})
    assert result == Path(str(tmp_path))


def test_default_target_strips_whitespace(tmp_path):
    raw = f"  {tmp_path}  "
    result = resolve_default_target_repo({"PROMPT_HANDOFF_TARGET": raw})
    assert result == Path(str(tmp_path))


def test_default_target_strips_surrounding_quotes(tmp_path):
    """Users paste paths with quotes into .env occasionally. Strip one
    matching pair on either side."""
    raw = f'"{tmp_path}"'
    result = resolve_default_target_repo({"PROMPT_HANDOFF_TARGET": raw})
    assert result == Path(str(tmp_path))


def test_default_target_expands_home(monkeypatch, tmp_path):
    """Spec §7.5: `~` and `%VARS%` are expanded."""
    monkeypatch.setenv("HOME", str(tmp_path))
    # On Windows os.path.expanduser also reads USERPROFILE; set both.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    result = resolve_default_target_repo({"PROMPT_HANDOFF_TARGET": "~/myrepo"})
    assert result == Path(str(tmp_path)) / "myrepo"


def test_default_target_expands_env_vars(monkeypatch, tmp_path):
    """On Windows `%USERPROFILE%` is the canonical var; we support it."""
    monkeypatch.setenv("MY_BASE", str(tmp_path))
    result = resolve_default_target_repo(
        {"PROMPT_HANDOFF_TARGET": "%MY_BASE%/subrepo"}
    )
    # os.path.expandvars uses the ACTUAL process env, not the mapping we
    # pass to resolve_default_target_repo. So the mapping's value is
    # expanded only if it references names set on the process env. That's
    # the spec's intent (§7.5 says "expanded at startup") and the
    # production path is os.environ, which is always the process env.
    assert result == Path(str(tmp_path)) / "subrepo"


def test_default_target_does_not_validate_existence(tmp_path):
    """Spec §7.5: validation runs at handoff time, not startup. A
    nonexistent path resolves cleanly (returns a Path); failure surfaces
    later when the user actually tries to hand off."""
    missing = str(tmp_path / "definitely-not-a-real-dir")
    result = resolve_default_target_repo({"PROMPT_HANDOFF_TARGET": missing})
    assert result == Path(missing)
    # Existence check is for the next layer, not this one.
    assert not result.exists()
