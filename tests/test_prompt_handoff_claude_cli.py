"""ClaudeCliHandoff validation + spawn behaviour.

Validates spec §5.4 / §6.2 / §7.3 / §11: every failure path returns
HandoffFailed with a user-readable reason and (for validation failures)
never spawns a subprocess. The happy path returns HandoffStarted and
the argv composition matches the spec's locked command shape.

All tests inject fakes for subprocess.Popen / shutil.which / time.sleep
via the ClaudeCliHandoff constructor's underscore-prefixed kwargs so no
real process is launched.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.prompt_handoff import (  # noqa: E402
    ClaudeCliHandoff,
    HandoffFailed,
    HandoffStarted,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakePopen:
    """Minimal Popen stand-in — records how it was called and exposes a
    controllable `poll()` so the liveness-probe branch can be exercised
    deterministically."""

    instances: List["FakePopen"] = []

    def __init__(self, argv, cwd=None, creationflags=0, exit_code=None):
        # Accumulate what the handoff called us with so tests can assert
        # the argv shape and cwd are right.
        self.argv = list(argv)
        self.cwd = cwd
        self.creationflags = creationflags
        self._exit_code = exit_code
        self.pid = 12345
        FakePopen.instances.append(self)

    def poll(self):
        """Returns None if the child is still "running", or the exit
        code if it "exited". The handoff's liveness probe treats None as
        success and non-zero as failure."""
        return self._exit_code


def _popen_factory(exit_code=None, raise_exc=None):
    """Build a _popen kwarg that constructs a FakePopen with a specific
    exit_code, or raises the given exception when called."""

    def _popen(argv, cwd=None, creationflags=0):
        if raise_exc is not None:
            raise raise_exc
        return FakePopen(argv, cwd=cwd, creationflags=creationflags,
                         exit_code=exit_code)

    return _popen


def _seed_project_dir(project_dir: Path, prompt_text: str = "# prompt body") -> None:
    """Write the three artifact files the execute handler would have
    written. Tests only need prompt.md for handoff, but we seed all three
    to stay close to the real post-execute state."""
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "brief.md").write_text("# brief", encoding="utf-8")
    (project_dir / "prompt.md").write_text(prompt_text, encoding="utf-8")
    (project_dir / "transcript.md").write_text("# transcript", encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset_fake_popen_instances():
    FakePopen.instances.clear()
    yield
    FakePopen.instances.clear()


# ---------------------------------------------------------------------------
# Validation failures (no spawn)
# ---------------------------------------------------------------------------


def test_none_target_fails_with_no_target_message(tmp_path):
    """Spec §5.2 / §5.4: None target → HandoffFailed; subprocess NOT called."""
    project = tmp_path / "slug"
    _seed_project_dir(project)
    popen = _popen_factory()
    h = ClaudeCliHandoff(_popen=popen, _which=lambda name: "claude", _sleep=lambda s: None)
    r = h.handoff(slug="slug", project_dir=project, target_repo=None)
    assert isinstance(r, HandoffFailed)
    assert "no target repo specified" in r.reason
    assert FakePopen.instances == []


def test_missing_target_fails_with_not_found(tmp_path):
    """Spec §5.4: target_repo doesn't exist → HandoffFailed."""
    project = tmp_path / "slug"
    _seed_project_dir(project)
    missing = tmp_path / "nope-repo"
    h = ClaudeCliHandoff(
        _popen=_popen_factory(), _which=lambda name: "claude",
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=missing)
    assert isinstance(r, HandoffFailed)
    assert "target repo not found" in r.reason
    assert str(missing) in r.reason
    assert FakePopen.instances == []


def test_target_is_file_fails_with_not_a_directory(tmp_path):
    """Spec §5.4: target exists but is a file → HandoffFailed (loud)."""
    project = tmp_path / "slug"
    _seed_project_dir(project)
    a_file = tmp_path / "its-a-file.txt"
    a_file.write_text("hello", encoding="utf-8")
    h = ClaudeCliHandoff(
        _popen=_popen_factory(), _which=lambda name: "claude",
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=a_file)
    assert isinstance(r, HandoffFailed)
    assert "not a directory" in r.reason
    assert FakePopen.instances == []


def test_claude_cli_missing_fails(tmp_path):
    """Spec §5.4: `shutil.which('claude')` returns None → HandoffFailed."""
    project = tmp_path / "slug"
    _seed_project_dir(project)
    target = tmp_path / "repo"
    target.mkdir()
    h = ClaudeCliHandoff(
        _popen=_popen_factory(), _which=lambda name: None,
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=target)
    assert isinstance(r, HandoffFailed)
    assert "claude CLI not found" in r.reason
    assert FakePopen.instances == []


def test_prompt_too_large_fails(tmp_path):
    """Spec §5.4 / §7.5: prompt > 30 000 bytes → HandoffFailed, no spawn."""
    project = tmp_path / "slug"
    # 40 KB > 30 KB cap.
    _seed_project_dir(project, prompt_text="x" * 40_000)
    target = tmp_path / "repo"
    target.mkdir()
    h = ClaudeCliHandoff(
        _popen=_popen_factory(), _which=lambda name: "claude",
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=target)
    assert isinstance(r, HandoffFailed)
    assert "too large" in r.reason.lower()
    assert FakePopen.instances == []


def test_prompt_file_missing_fails_cleanly(tmp_path):
    """Defensive — if somehow prompt.md isn't on disk at handoff time we
    surface a clean failure instead of crashing. Spec §5.4 error taxonomy."""
    project = tmp_path / "slug"
    project.mkdir()
    # No prompt.md written.
    target = tmp_path / "repo"
    target.mkdir()
    h = ClaudeCliHandoff(
        _popen=_popen_factory(), _which=lambda name: "claude",
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=target)
    assert isinstance(r, HandoffFailed)
    assert "prompt.md" in r.reason.lower() or "unreadable" in r.reason.lower()
    assert FakePopen.instances == []


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_happy_path_spawns_with_correct_argv_and_cwd(tmp_path):
    """Spec §5.4 / §11 AC1: argv includes `--add-dir <project_dir>` and
    the prompt text; cwd equals the target repo."""
    project = tmp_path / "my-new-thing"
    _seed_project_dir(project, prompt_text="# prompt body\nSecond line.")
    target = tmp_path / "MyProject"
    target.mkdir()
    resolved_claude = r"C:\fake\claude.exe"
    h = ClaudeCliHandoff(
        _popen=_popen_factory(),            # poll() returns None (alive)
        _which=lambda name: resolved_claude,
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="my-new-thing", project_dir=project, target_repo=target)
    assert isinstance(r, HandoffStarted)
    assert r.target == "claude-cli"
    assert r.target_repo == target
    assert r.pid == 12345
    assert len(FakePopen.instances) == 1
    spawned = FakePopen.instances[0]
    assert spawned.argv[0] == resolved_claude
    assert "--add-dir" in spawned.argv
    assert str(project) in spawned.argv
    # The last argv element is the prompt text.
    assert spawned.argv[-1] == "# prompt body\nSecond line."
    # cwd is the target repo (as a string, per Popen convention).
    assert spawned.cwd == str(target)


def test_happy_path_with_spaces_in_target_repo(tmp_path):
    """Spec §9 risk: "Target path with spaces / special characters."
    argv-list (not shell=True) preserves the path verbatim."""
    project = tmp_path / "slug"
    _seed_project_dir(project)
    target = tmp_path / "With Spaces Repo"
    target.mkdir()
    h = ClaudeCliHandoff(
        _popen=_popen_factory(),
        _which=lambda name: "claude",
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=target)
    assert isinstance(r, HandoffStarted)
    assert r.target_repo == target
    assert FakePopen.instances[0].cwd == str(target)


def test_happy_path_accepts_exit_code_zero_within_probe(tmp_path):
    """If the child exits cleanly (rc=0) within the 500 ms window we
    still treat it as success — the CLI may have printed a banner and
    returned. Spec §5.4: "If it's still running after 500 ms OR rc==0,
    return HandoffStarted"."""
    project = tmp_path / "slug"
    _seed_project_dir(project)
    target = tmp_path / "repo"
    target.mkdir()
    h = ClaudeCliHandoff(
        _popen=_popen_factory(exit_code=0),
        _which=lambda name: "claude",
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=target)
    assert isinstance(r, HandoffStarted)


# ---------------------------------------------------------------------------
# Liveness probe failures
# ---------------------------------------------------------------------------


def test_liveness_probe_detects_immediate_nonzero_exit(tmp_path):
    """Spec §5.4 liveness probe: child exits non-zero within 500 ms →
    HandoffFailed with the exit code in the reason. Models the
    "login expired" case (§9 risk)."""
    project = tmp_path / "slug"
    _seed_project_dir(project)
    target = tmp_path / "repo"
    target.mkdir()
    h = ClaudeCliHandoff(
        _popen=_popen_factory(exit_code=42),
        _which=lambda name: "claude",
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=target)
    assert isinstance(r, HandoffFailed)
    assert "exited immediately" in r.reason
    assert "42" in r.reason


# ---------------------------------------------------------------------------
# Spawn-time exceptions
# ---------------------------------------------------------------------------


def test_oserror_on_spawn_surfaces_as_failure(tmp_path):
    """Spec §5.4 error taxonomy: OSError on Popen (permission denied,
    binary corrupt) → HandoffFailed, not a crash."""
    project = tmp_path / "slug"
    _seed_project_dir(project)
    target = tmp_path / "repo"
    target.mkdir()
    h = ClaudeCliHandoff(
        _popen=_popen_factory(raise_exc=OSError("permission denied")),
        _which=lambda name: "claude",
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=target)
    assert isinstance(r, HandoffFailed)
    assert "spawn failed" in r.reason
    assert "permission denied" in r.reason


# ---------------------------------------------------------------------------
# Prompt size boundary
# ---------------------------------------------------------------------------


def test_prompt_exactly_at_cap_spawns(tmp_path):
    """Spec §5.4: cap is strict "greater than" — a prompt exactly at the
    30 000 byte threshold should still spawn."""
    project = tmp_path / "slug"
    _seed_project_dir(project, prompt_text="x" * 30_000)
    target = tmp_path / "repo"
    target.mkdir()
    h = ClaudeCliHandoff(
        _popen=_popen_factory(),
        _which=lambda name: "claude",
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=target)
    assert isinstance(r, HandoffStarted)
    assert len(FakePopen.instances) == 1


def test_prompt_one_byte_over_cap_fails(tmp_path):
    project = tmp_path / "slug"
    _seed_project_dir(project, prompt_text="x" * 30_001)
    target = tmp_path / "repo"
    target.mkdir()
    h = ClaudeCliHandoff(
        _popen=_popen_factory(),
        _which=lambda name: "claude",
        _sleep=lambda s: None,
    )
    r = h.handoff(slug="slug", project_dir=project, target_repo=target)
    assert isinstance(r, HandoffFailed)
    assert "too large" in r.reason.lower()
    assert FakePopen.instances == []
