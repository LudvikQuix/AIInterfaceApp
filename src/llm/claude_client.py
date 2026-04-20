from __future__ import annotations

import asyncio
import logging
import os
import threading
from queue import Queue
from typing import Any, Iterator, List, Optional, Protocol

from .stream_parser import (
    ParseError,
    SpokenReplyExtractor,
    StreamEvent,
    TurnDone,
    parse_full_response,
)
from .system_prompt import SYSTEM_PROMPT

# Typing-only import to avoid a runtime dependency from ClaudeClient on the
# approvals module when callers don't wire an ApprovalGate.
from typing import TYPE_CHECKING
if TYPE_CHECKING:  # pragma: no cover — typing only
    from ..core.approvals import ApprovalGate


log = logging.getLogger(__name__)

Message = dict  # {"role": "user" | "assistant", "content": str}


# End-of-stream sentinel for the per-turn delta queue.
_SENTINEL = object()


class _AsyncClientProto(Protocol):
    """The subset of ClaudeSDKClient we rely on.

    Declared as a Protocol so tests can pass a duck-typed fake without having
    to import the real SDK and without triggering a subprocess spawn.
    """

    async def connect(self, prompt: Any = None) -> None: ...
    async def disconnect(self) -> None: ...
    async def query(self, prompt: Any, session_id: str = "default") -> None: ...
    def receive_response(self) -> Any: ...


class ClaudeClient:
    """Streaming Claude client backed by the Claude Agent SDK.

    Authentication uses the `claude` CLI on PATH (the user's existing Claude
    Code login). No ANTHROPIC_API_KEY required.

    Threading model:
      - A single dedicated background thread owns an asyncio event loop for
        the session's lifetime.
      - A single long-lived ClaudeSDKClient is connected on that loop and
        persists conversation state across user turns (the SDK's
        ClaudeSDKClient is stateful — no need to resend history on every
        call; just call query() again).
      - `stream_reply` is a sync generator: it submits the turn coroutine
        to the loop via run_coroutine_threadsafe and yields deltas pulled
        from a thread-safe queue as the async task feeds it.

    History note: the SDK maintains conversation state server-side, so we
    only send each user turn (not the full history list). We keep a local
    `history` list purely so the execute handler can render transcripts and
    so tests can introspect what was sent.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,  # kept for signature stability; unused
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        client_factory: Optional[Any] = None,
        approval_gate: "Optional[ApprovalGate]" = None,
    ) -> None:
        self._model = model or os.environ.get("CLAUDE_MODEL", "claude-opus-4-7")
        # max_tokens is not a ClaudeAgentOptions parameter (the Agent SDK does
        # not expose an equivalent knob — the CLI controls response sizing).
        # We keep the attribute so callers that inspect it don't break.
        self._max_tokens = max_tokens or int(os.environ.get("MAX_TOKENS", "2048"))
        self._history: List[Message] = []

        # Optional voice-approval gate. When None we don't pass `can_use_tool`
        # to ClaudeAgentOptions, so the behaviour is identical to pre-feature.
        # When wired we hand the gate's async callback to the SDK; the SDK
        # auto-enables `--permission-prompt-tool stdio` as a side effect.
        self._approval_gate = approval_gate

        # client_factory lets tests inject a fake. In production it is the
        # lazy constructor for a real ClaudeSDKClient built from our options.
        self._client_factory = client_factory or self._default_client_factory

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._loop_ready = threading.Event()
        self._client: Optional[_AsyncClientProto] = None
        self._connect_future: Optional[Future] = None
        self._closed = False

    # ------------------------------------------------------------------
    # Public API consumed by the session orchestrator and tests.
    # ------------------------------------------------------------------

    @property
    def history(self) -> List[Message]:
        return self._history

    @property
    def model(self) -> str:
        return self._model

    def append_assistant_raw(self, raw_json: str) -> None:
        self._history.append({"role": "assistant", "content": raw_json})

    def append_user(self, text: str) -> None:
        self._history.append({"role": "user", "content": text})

    def stream_reply(self, user_text: str) -> Iterator[StreamEvent]:
        """Append the user turn, stream a structured reply, and yield events.

        On TurnDone the raw JSON is appended to history. On ParseError a safe
        placeholder JSON envelope is appended so subsequent turns don't choke.
        """
        self.append_user(user_text)
        self._ensure_started()

        extractor = SpokenReplyExtractor()
        deltas: Queue = Queue()  # items: str chunk | _SENTINEL | Exception

        assert self._loop is not None
        asyncio.run_coroutine_threadsafe(
            self._run_turn(user_text, deltas), self._loop
        )

        raw_chunks: list[str] = []
        try:
            while True:
                item = deltas.get()
                if item is _SENTINEL:
                    break
                if isinstance(item, BaseException):
                    raise item
                # item is a text chunk.
                raw_chunks.append(item)
                for ev in extractor.feed(item):
                    yield ev
        finally:
            for ev in extractor.finalize():
                yield ev

        raw = "".join(raw_chunks)
        result = parse_full_response(raw)
        if isinstance(result, TurnDone):
            self.append_assistant_raw(result.raw_json)
            yield result
        else:
            placeholder = (
                '{"spoken_reply": "Sorry, I had trouble structuring that.", '
                '"brief": "", "generated_prompt": "", "action": null}'
            )
            self.append_assistant_raw(placeholder)
            yield ParseError(raw=raw)

    def close(self) -> None:
        """Shut down the async client and background loop."""
        if self._closed:
            return
        self._closed = True
        loop = self._loop
        if loop is not None and self._client is not None:
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    self._client.disconnect(), loop
                )
                fut.result(timeout=10.0)
            except Exception:
                log.exception("Error disconnecting Claude Agent SDK client")
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=5.0)

    # ------------------------------------------------------------------
    # Internals.
    # ------------------------------------------------------------------

    def _default_client_factory(self) -> _AsyncClientProto:
        """Build a ClaudeSDKClient with our options. Imported lazily so tests
        that never touch the real backend don't need the package installed."""
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

        option_kwargs: dict = dict(
            system_prompt=SYSTEM_PROMPT,
            model=self._model,
            # Pure chat — no Read/Write/Bash/etc. We drive output format via
            # our own JSON contract enforced in the system prompt. The voice-
            # approval feature (see `voice-approvals/spec.md` §5.1 / §5.10)
            # deliberately keeps this empty in v1: the `can_use_tool` callback
            # below is wired as activated scaffolding and will fire the moment
            # `allowed_tools` is opened in a future iteration.
            allowed_tools=[],
            # include_partial_messages=True asks the CLI to emit raw Anthropic
            # streaming events (content_block_delta) so we can feed the
            # incremental parser with text deltas as they arrive, rather than
            # waiting for the full AssistantMessage.
            include_partial_messages=True,
        )
        if self._approval_gate is not None:
            # Wire the async permission callback. The SDK auto-enables
            # `--permission-prompt-tool stdio` on the CLI process as a side
            # effect — no manual flag required. With `allowed_tools=[]` in
            # v1 this never actually fires at runtime, but the plumbing is
            # ready the moment tools are opened.
            option_kwargs["can_use_tool"] = self._approval_gate.can_use_tool
        options = ClaudeAgentOptions(**option_kwargs)
        return ClaudeSDKClient(options=options)

    def _ensure_started(self) -> None:
        if self._loop is not None and self._client is not None:
            return
        if self._closed:
            raise RuntimeError("ClaudeClient is closed.")

        self._loop_thread = threading.Thread(
            target=self._run_loop, name="ClaudeSDKLoop", daemon=True
        )
        self._loop_thread.start()
        self._loop_ready.wait(timeout=10.0)
        if self._loop is None:
            raise RuntimeError("Failed to start Claude Agent SDK event loop.")

        # Construct the client ON the loop thread so its internal anyio task
        # group is bound to that loop.
        async def _build_and_connect() -> _AsyncClientProto:
            client = self._client_factory()
            await client.connect()
            return client

        fut = asyncio.run_coroutine_threadsafe(_build_and_connect(), self._loop)
        self._client = fut.result(timeout=30.0)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        self._loop_ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                # Cancel any remaining tasks so loop.close() doesn't warn.
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            except Exception:
                pass
            loop.close()

    async def _run_turn(self, user_text: str, deltas: Queue) -> None:
        """Submit the user turn, stream deltas into `deltas`, terminate with
        _SENTINEL on clean completion or an Exception on failure."""
        assert self._client is not None
        try:
            await self._client.query(user_text)
            text_so_far: list[str] = []
            async for msg in self._client.receive_response():
                chunks = _extract_text_chunks(msg, text_so_far)
                for chunk in chunks:
                    deltas.put(chunk)
        except BaseException as exc:  # noqa: BLE001 — propagate to sync side
            deltas.put(exc)
            return
        deltas.put(_SENTINEL)


def _extract_text_chunks(message: Any, text_so_far: list[str]) -> list[str]:
    """Pull text deltas out of an Agent SDK message.

    Handles three cases:
      1. `StreamEvent` with `event['type'] == 'content_block_delta'` carrying
         a `text_delta` — the preferred streaming path. Returns the delta.
      2. Final `AssistantMessage`. If we've already accumulated text from
         deltas, compare and emit only the unseen tail (defensive; usually
         equal). If we saw no deltas (caller disabled partial messages, or
         the CLI didn't emit any), emit the full text as a single chunk.
      3. Anything else (UserMessage, SystemMessage, ResultMessage) — ignored.
    """
    # Lazy imports so a bare ClaudeClient() construction in tests doesn't
    # require the SDK to be present.
    try:
        from claude_agent_sdk import (
            AssistantMessage,
            StreamEvent as SdkStreamEvent,
            TextBlock,
        )
    except ImportError:  # pragma: no cover — tests that hit this path mock it
        return []

    out: list[str] = []

    if isinstance(message, SdkStreamEvent):
        event = getattr(message, "event", None) or {}
        if event.get("type") == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                text = delta.get("text", "")
                if text:
                    text_so_far.append(text)
                    out.append(text)
        return out

    if isinstance(message, AssistantMessage):
        full = "".join(
            block.text for block in message.content if isinstance(block, TextBlock)
        )
        already = "".join(text_so_far)
        if full and full != already:
            # Emit only the unseen tail. If deltas were not forwarded (edge
            # case — `include_partial_messages=False`), `already` is empty and
            # the whole assistant text is emitted as one chunk.
            if full.startswith(already):
                tail = full[len(already):]
                if tail:
                    out.append(tail)
                    text_so_far.append(tail)
            else:
                # Unexpected divergence — trust the final message and re-emit
                # the whole thing. The parser is idempotent on redundant
                # feeds only after a clean reset; in practice this branch is
                # vanishingly rare. Log and move on.
                log.warning(
                    "AssistantMessage text diverges from streamed deltas; "
                    "falling back to final text."
                )
                out.append(full)
                text_so_far.append(full)
        return out

    return out


