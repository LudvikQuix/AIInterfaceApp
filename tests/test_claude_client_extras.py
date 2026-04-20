"""Additional ClaudeClient coverage — gaps identified during formal validation.

These tests supplement `test_claude_client_cache.py` and exercise:
  - close() idempotency (safe to call twice).
  - stream_reply() propagating SDK exceptions back to the sync caller.
  - MAX_TOKENS env var is now a no-op (flagged in arch §6.7) — verify the
    attribute is set but not forwarded to ClaudeAgentOptions.
  - `_extract_text_chunks` divergence branch (final AssistantMessage text
    disagrees with streamed deltas — arch.md §3.1 notes this is defensive).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.llm.claude_client import ClaudeClient, _extract_text_chunks  # noqa: E402
from src.llm.stream_parser import ParseError, SpokenDelta, TurnDone  # noqa: E402
from src.llm.system_prompt import SYSTEM_PROMPT  # noqa: E402


class _FakeSdkClient:
    """Reused from test_claude_client_cache but parameterisable for these
    extra scenarios. Supports scripted exceptions and missing-response."""

    def __init__(self, responses, raise_exc=None):
        self.responses = list(responses)
        self.raise_exc = raise_exc
        self.queries = []
        self.connected = False
        self.disconnected = False
        self.disconnect_calls = 0

    async def connect(self, prompt=None):
        self.connected = True

    async def disconnect(self):
        self.disconnected = True
        self.disconnect_calls += 1

    async def query(self, prompt, session_id="default"):
        self.queries.append(prompt)

    def receive_response(self):
        if self.raise_exc is not None:
            exc = self.raise_exc
            # Reset so subsequent turns don't keep throwing.
            self.raise_exc = None
            return _raising_iter(exc)
        payload = self.responses.pop(0)
        return _response_iter(payload)


async def _raising_iter(exc):
    raise exc
    yield  # pragma: no cover — unreachable but makes this an async gen


async def _response_iter(payload):
    from claude_agent_sdk import AssistantMessage, TextBlock, ResultMessage
    yield AssistantMessage(
        content=[TextBlock(text=payload)],
        model="claude-opus-4-7",
    )
    yield ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="test",
    )


def _make_client(responses, raise_exc=None):
    fake = _FakeSdkClient(responses, raise_exc=raise_exc)

    def factory():
        from claude_agent_sdk import ClaudeAgentOptions
        ClaudeAgentOptions(
            system_prompt=SYSTEM_PROMPT,
            model="claude-opus-4-7",
            allowed_tools=[],
            include_partial_messages=True,
        )
        return fake

    return ClaudeClient(client_factory=factory), fake


# --- close() idempotency --------------------------------------------------


def test_close_is_idempotent():
    """Validates architecture §2.2 and main.py's finally-block: calling
    close() twice must not raise. The second call is a no-op."""
    raw = '{"spoken_reply": "x", "brief": "", "generated_prompt": "", "action": null}'
    cc, fake = _make_client([raw])
    list(cc.stream_reply("hi"))
    cc.close()
    # Second close should be a no-op, not raise.
    cc.close()
    assert fake.disconnect_calls == 1


def test_close_without_ever_starting_is_safe():
    """Validates that close() works even if stream_reply was never called
    (the loop was never started). main.py relies on this in the case where
    the app is closed before any turn runs."""
    cc = ClaudeClient(client_factory=lambda: None)
    # Should not raise.
    cc.close()


# --- exception propagation ------------------------------------------------


def test_sdk_exception_propagates_to_sync_caller():
    """Validates architecture §2.2: an SDK exception on the loop thread must
    propagate to the sync generator caller so session.py can catch it and
    render a user-facing error."""
    raw = '{"spoken_reply": "x", "brief": "", "generated_prompt": "", "action": null}'
    cc, fake = _make_client([raw], raise_exc=RuntimeError("network down"))
    try:
        with pytest.raises(RuntimeError, match="network down"):
            list(cc.stream_reply("hi"))
    finally:
        cc.close()


# --- MAX_TOKENS is a no-op -----------------------------------------------


def test_max_tokens_attribute_present_but_not_in_options():
    """Validates architecture §6.7: "max_tokens is a no-op env var. We kept
    `MAX_TOKENS` readable by the client so the attribute still exists but
    it isn't sent anywhere." ClaudeAgentOptions should not carry
    max_tokens."""
    # Default construction reads from env (MAX_TOKENS=2048 in .env).
    cc = ClaudeClient()
    try:
        # Attribute is accessible.
        assert isinstance(cc._max_tokens, int)
    finally:
        cc.close()

    # Inspect ClaudeAgentOptions constructor signature — max_tokens must not
    # be a valid keyword. (If the SDK ever adds it, this test will break and
    # prompt a review.)
    from claude_agent_sdk import ClaudeAgentOptions
    import dataclasses
    fields = {f.name for f in dataclasses.fields(ClaudeAgentOptions)}
    assert "max_tokens" not in fields, (
        "ClaudeAgentOptions now has a max_tokens field; re-enable "
        "plumbing in ClaudeClient._default_client_factory and revisit arch §6.7."
    )


def test_custom_max_tokens_does_not_error():
    """Explicit max_tokens argument to ClaudeClient must not raise, even
    though it's currently ignored (backward compat per arch §6.7)."""
    cc = ClaudeClient(max_tokens=500)
    try:
        assert cc._max_tokens == 500
    finally:
        cc.close()


# --- model override -------------------------------------------------------


def test_model_override_via_argument():
    """Validates spec §7.6 environment variable contract: CLAUDE_MODEL
    overrides the default, but an explicit constructor arg wins."""
    cc = ClaudeClient(model="claude-sonnet-4-5")
    try:
        assert cc.model == "claude-sonnet-4-5"
    finally:
        cc.close()


# --- history bookkeeping --------------------------------------------------


def test_parse_error_placeholder_is_valid_json():
    """Validates spec §8 "Store a minimal safe placeholder in history so
    subsequent turns don't choke on a malformed prior." The placeholder
    itself must be valid JSON and parseable."""
    cc, _ = _make_client(["this is not JSON"])
    try:
        list(cc.stream_reply("hi"))
    finally:
        cc.close()
    placeholder = cc.history[-1]["content"]
    parsed = json.loads(placeholder)
    assert "spoken_reply" in parsed
    assert parsed["action"] is None


def test_user_turn_always_appended_even_on_parse_error():
    """Validates history consistency: the user turn is appended to history
    BEFORE stream_reply sees the bad output. The transcript renderer depends
    on the user/assistant alternation being preserved."""
    cc, _ = _make_client(["garbage"])
    try:
        list(cc.stream_reply("hello there"))
    finally:
        cc.close()
    roles = [m["role"] for m in cc.history]
    assert roles == ["user", "assistant"]
    assert cc.history[0]["content"] == "hello there"


# --- _extract_text_chunks edge cases --------------------------------------


def test_extract_text_chunks_ignores_unknown_message_types():
    """Validates architecture §3.1: "Other message types (UserMessage,
    SystemMessage, RateLimitEvent) are ignored by the extractor." """
    from claude_agent_sdk import UserMessage
    # UserMessage has a different constructor; just try an object with
    # no content we care about.
    msg = UserMessage(content="ignored")
    text_so_far: list = []
    out = _extract_text_chunks(msg, text_so_far)
    assert out == []


def test_extract_text_chunks_divergence_falls_back_to_full():
    """Validates architecture §3.1: "If we saw no deltas (caller disabled
    partial messages, or the CLI didn't emit any), emit the full text as
    a single chunk." Also verifies the divergence path: if streamed deltas
    don't match the final message, fall back to the full text."""
    from claude_agent_sdk import AssistantMessage, TextBlock
    msg = AssistantMessage(
        content=[TextBlock(text="Hello world.")],
        model="claude-opus-4-7",
    )
    # Case 1: nothing seen yet — emit full.
    tsf1: list = []
    assert _extract_text_chunks(msg, tsf1) == ["Hello world."]
    assert tsf1 == ["Hello world."]

    # Case 2: already seen the full prefix — no new chunk.
    tsf2 = ["Hello world."]
    assert _extract_text_chunks(msg, tsf2) == []

    # Case 3: already seen a proper prefix — emit only the tail.
    tsf3 = ["Hello "]
    assert _extract_text_chunks(msg, tsf3) == ["world."]

    # Case 4: divergence — seen differs and is not a prefix of final.
    # Per arch §3.1 this falls back to emitting the full text.
    tsf4 = ["totally different"]
    out = _extract_text_chunks(msg, tsf4)
    assert out == ["Hello world."]
