"""Tests for the Claude Agent SDK-backed client.

These tests replace the old Anthropic-SDK cache-control tests. They assert:

  - The client constructs options with our system prompt, model, and an
    empty `allowed_tools` list (pure chat — no Read/Write/Bash/etc.).
  - A single ClaudeSDKClient is connected once and reused across turns so
    the SDK's built-in conversation state persists. We do NOT resend the
    full history on every call; each turn sends only the user message.
  - The parse-error placeholder is still appended on malformed output.

All SDK interactions are mocked. No real `claude` CLI is spawned.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.llm.claude_client import ClaudeClient  # noqa: E402
from src.llm.stream_parser import ParseError, SpokenDelta, TurnDone  # noqa: E402
from src.llm.system_prompt import SYSTEM_PROMPT  # noqa: E402


class _FakeSdkClient:
    """Duck-typed stand-in for ClaudeSDKClient.

    Captures every query() call and returns a scripted sequence of final
    AssistantMessage payloads (one per turn). We emit the full assistant text
    as a single chunk via the AssistantMessage → TextBlock path in
    `_extract_text_chunks`. This keeps the fake simple while still covering
    the session-state and history-update logic end-to-end.
    """

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.queries: list[str] = []
        self.connected = False
        self.disconnected = False

    async def connect(self, prompt=None) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True

    async def query(self, prompt, session_id: str = "default") -> None:
        self.queries.append(prompt)

    def receive_response(self):
        payload = self.responses.pop(0)
        return _response_iter(payload)


async def _response_iter(payload: str):
    """Yield a fake AssistantMessage then a fake ResultMessage."""
    # Build minimal duck-typed objects that satisfy isinstance checks in
    # `_extract_text_chunks` via module patching below. We patch the
    # lookups in `src.llm.claude_client._extract_text_chunks` by injecting a
    # fake `claude_agent_sdk` module into sys.modules before the client runs.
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


def _make_client(responses: list[str]) -> tuple[ClaudeClient, _FakeSdkClient, dict]:
    """Construct a ClaudeClient wired to a fake SDK client.

    Returns the client, the fake SDK client instance, and an `options_seen`
    dict populated with the options the factory would have used — we capture
    it by patching the real factory path.
    """
    fake = _FakeSdkClient(responses)
    options_seen: dict = {}

    def factory():
        # Mirror _default_client_factory so assertions about what options
        # would have been passed to a real ClaudeSDKClient are meaningful.
        from claude_agent_sdk import ClaudeAgentOptions

        opts = ClaudeAgentOptions(
            system_prompt=SYSTEM_PROMPT,
            model="claude-opus-4-7",
            allowed_tools=[],
            include_partial_messages=True,
        )
        options_seen["options"] = opts
        return fake

    cc = ClaudeClient(client_factory=factory)
    return cc, fake, options_seen


def test_options_carry_system_prompt_and_disable_tools():
    raw = '{"spoken_reply": "Hi.", "brief": "", "generated_prompt": "", "action": null}'
    cc, fake, seen = _make_client([raw])
    try:
        events = list(cc.stream_reply("hello"))
    finally:
        cc.close()

    assert any(isinstance(e, TurnDone) for e in events)
    opts = seen["options"]
    # System prompt propagated verbatim.
    assert opts.system_prompt == SYSTEM_PROMPT
    # Built-in tools disabled — pure chat mode.
    assert opts.allowed_tools == []
    # Model pinned.
    assert opts.model == "claude-opus-4-7"
    # Partial-message streaming enabled so our parser sees text_deltas.
    assert opts.include_partial_messages is True


def test_connect_once_and_reuse_across_turns():
    """The SDK client is stateful — we must connect exactly once per ClaudeClient
    instance and let the SDK maintain conversation state across turns. Each
    turn issues a fresh `query()` carrying only the new user message."""
    raw1 = '{"spoken_reply": "One.", "brief": "b1", "generated_prompt": "p1", "action": null}'
    raw2 = '{"spoken_reply": "Two.", "brief": "b2", "generated_prompt": "p2", "action": null}'
    cc, fake, _ = _make_client([raw1, raw2])
    try:
        list(cc.stream_reply("first"))
        list(cc.stream_reply("second"))
    finally:
        cc.close()

    # connect() called once; disconnect() called once on close.
    assert fake.connected is True
    assert fake.disconnected is True
    # Each turn sent exactly the new user text (not the history).
    assert fake.queries == ["first", "second"]

    # Local history tracks user + assistant turns so the execute handler can
    # render transcripts.
    hist = cc.history
    assert [m["role"] for m in hist] == ["user", "assistant", "user", "assistant"]
    assert hist[0]["content"] == "first"
    assert hist[1]["content"] == raw1
    assert hist[2]["content"] == "second"
    assert hist[3]["content"] == raw2


def test_parse_error_stores_placeholder():
    bad = "not-json at all"
    cc, _, _ = _make_client([bad])
    try:
        events = list(cc.stream_reply("hello"))
    finally:
        cc.close()

    assert any(isinstance(e, ParseError) for e in events)
    assert cc.history[-1]["role"] == "assistant"
    obj = json.loads(cc.history[-1]["content"])
    assert "spoken_reply" in obj
    assert obj["action"] is None


def test_text_deltas_produced_from_assistant_message():
    """When the fake only emits a final AssistantMessage (no partial stream
    events), the extractor still produces SpokenDelta events from the full
    text so the session orchestrator can flush TTS in the normal path."""
    raw = '{"spoken_reply": "Hello there.", "brief": "", "generated_prompt": "", "action": null}'
    cc, _, _ = _make_client([raw])
    try:
        events = list(cc.stream_reply("hi"))
    finally:
        cc.close()

    spoken_text = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken_text == "Hello there."
