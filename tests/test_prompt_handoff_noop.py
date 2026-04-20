"""NoOp handoff contract.

Validates spec §5.3 / §7.3: `NoOpHandoff.handoff(...)` returns
`HandoffSkipped` regardless of `target_repo` and does not validate or
spawn anything. Used whenever `PROMPT_HANDOFF=none`.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.prompt_handoff import HandoffSkipped, NoOpHandoff  # noqa: E402


def test_noop_returns_skipped_with_none_target(tmp_path):
    """Even with no target repo, the no-op impl skips cleanly; it does
    NOT surface "no target repo specified" like ClaudeCliHandoff would.
    This is deliberate — opt-out users should never see a handoff error."""
    h = NoOpHandoff()
    r = h.handoff(slug="x", project_dir=tmp_path, target_repo=None)
    assert isinstance(r, HandoffSkipped)
    assert "disabled" in r.reason.lower()


def test_noop_returns_skipped_with_valid_target(tmp_path):
    h = NoOpHandoff()
    r = h.handoff(slug="x", project_dir=tmp_path, target_repo=tmp_path)
    assert isinstance(r, HandoffSkipped)


def test_noop_returns_skipped_with_invalid_target(tmp_path):
    """Bad target? Still skipped. The opt-out path does no validation."""
    h = NoOpHandoff()
    bogus = tmp_path / "definitely-not-here"
    r = h.handoff(slug="x", project_dir=tmp_path, target_repo=bogus)
    assert isinstance(r, HandoffSkipped)
