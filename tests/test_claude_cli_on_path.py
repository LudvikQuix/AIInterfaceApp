"""`claude` CLI must be on PATH for the Agent SDK backend to authenticate.

Validates architecture §1.1: "authentication is whatever the `claude` CLI
is already logged in with...`main.py` logs a warning at launch if `claude`
is not found on PATH." This test is a environment sanity check: it passes
when the CLI is present and is skipped (not failed) when it isn't, since
CI environments without the CLI are a valid use case.
"""

from __future__ import annotations

import shutil

import pytest


def test_claude_cli_is_on_path_or_skip():
    """Environment sanity: `where claude` should find the CLI on this host.
    Skip gracefully if absent (CI / fresh clone) with a clear message."""
    claude = shutil.which("claude")
    if claude is None:
        pytest.skip(
            "`claude` CLI not on PATH — required for live Agent SDK calls. "
            "Install Claude Code and run `claude login`. "
            "(This test is a host sanity check; the app's unit tests all "
            "mock the SDK and will still pass.)"
        )
    # If found, assert it's an absolute path to a file/exe.
    import os
    assert os.path.isabs(claude), f"shutil.which returned a non-absolute path: {claude}"
