"""Voice-approvable permission-prompt gate.

Spec: `dev-planning/voice-claude/voice-approvals/spec.md`.

This module owns three responsibilities:

1. The data contracts for an approval round-trip (`ApprovalRequest`,
   `ApprovalDecision`, `ApprovalScope`).
2. The voice-grammar matcher (`match_approval_phrase`) — pure function
   turning an STT transcript into a decision or `None`.
3. The `ApprovalGate` — thread-safe bridge between the Claude Agent SDK's
   async `can_use_tool` callback (runs on the SDK loop thread) and the
   `ConversationSession`'s sync turn-worker thread (runs on its own
   daemon thread). The gate exposes a `can_use_tool` coroutine the SDK
   calls directly; internally it submits the request to a caller-wired
   sink (the session), awaits an `asyncio.Event` the session resolves,
   then translates the domain decision into the SDK's
   `PermissionResultAllow` / `PermissionResultDeny` dataclass.

Design notes:

- The public Python interface of `ApprovalGate` does NOT leak SDK types
  to its consumer (the session hands in an `on_request` callable and
  calls `post_decision(request_id, ApprovalDecision)` to resolve). Only
  the `can_use_tool` method — which is the SDK's own entry point —
  imports from `claude_agent_sdk`. That import is deferred to call time
  so bare `ApprovalGate()` construction in a test environment without
  the SDK installed still works.
- `threading.Lock` guards the pending-requests map. The map holds
  `asyncio.Event`s, which are mutated only via `loop.call_soon_threadsafe`
  — that way the SDK-loop thread (which owns the event) is the only
  thread that flips the flag, preserving event-loop semantics.
- `post_decision` is sync and is called from the session thread. It
  writes the decision into a slot, then schedules `event.set()` on the
  SDK loop. `can_use_tool`'s `await event.wait()` then unblocks inside
  the event loop, reads the decision, and returns it.
- `shutdown()` synthesises a `deny` for every pending request so the
  SDK disconnect doesn't hang on the open callback.

Target: ~200 LOC. Grammar stays dirt-simple (case-insensitive substring
match on a small fixed list); nothing here should be dynamic.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Optional


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data contracts (spec §7.2).
# ---------------------------------------------------------------------------


class ApprovalScope(str, Enum):
    ONE_SHOT = "one_shot"
    SESSION = "session"
    PERSISTENT = "persistent"


@dataclass(frozen=True)
class ApprovalRequest:
    """One pending tool-call approval. `queue_position` / `queue_total`
    are filled in by the session when it surfaces the request to the UI
    (the gate itself doesn't know about siblings)."""

    request_id: str
    tool: str
    target: str
    raw_metadata: dict = field(default_factory=dict)
    queue_position: int = 1
    queue_total: int = 1


@dataclass(frozen=True)
class ApprovalDecision:
    """Result of a single approval round-trip.

    `scope` is meaningful only when `granted=True`; on deny the scope is
    conventionally `ONE_SHOT` (a "deny for session" concept doesn't exist
    in v1 — every new prompt re-asks).
    """

    granted: bool
    scope: ApprovalScope = ApprovalScope.ONE_SHOT
    origin: str = "voice"  # "voice" | "ui" | "keyboard" | "timeout_default_deny" | "shutdown"


# ---------------------------------------------------------------------------
# Voice grammar matcher (spec §5.5, §7.3).
# ---------------------------------------------------------------------------


# Order matters — first match in a priority-ordered list wins. We check
# persistent-scope phrases first because they're longer and contain "approve"
# / "allow" as substrings that would otherwise match the one-shot bucket.
_PERSISTENT_PHRASES = (
    "always approve",
    "approve always",
    "allow always",
    "always allow",
    "approve this tool",
    "always approve this",
)

_SESSION_PHRASES = (
    "approve for session",
    "allow for session",
    "approve for this session",
    "allow for the session",
    "allow for now",
)

_ONE_SHOT_PHRASES = (
    "approve",
    "allow",
    "grant",
    "grant it",
    "approved",
    "allow it",
    "go ahead with that",
)

_DENY_PHRASES = (
    "deny",
    "cancel",
    "reject",
    "decline",
    "no deny",
    "deny it",
    "skip it",
)


def _normalise(transcript: str) -> str:
    """Lower-case, collapse whitespace, strip leading/trailing punctuation.

    We deliberately keep internal punctuation (e.g. "approve, please")
    intact because the matcher uses substring search; the punctuation
    doesn't change the phrase hit.
    """
    # Strip common leading / trailing punctuation + whitespace.
    cleaned = transcript.strip().strip(".,!?;:\"' \t\n")
    # Collapse internal whitespace runs so "approve  for session" matches.
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.lower()


def _contains_phrase(haystack: str, phrase: str) -> bool:
    """Whole-word-boundaries substring match. Protects against
    "unapproved" triggering "approve"."""
    # Build a regex that anchors on word boundaries on both sides.
    # re.escape handles the space inside multi-word phrases.
    pattern = r"(?<![\w])" + re.escape(phrase) + r"(?![\w])"
    return re.search(pattern, haystack) is not None


def match_approval_phrase(transcript: str) -> Optional[ApprovalDecision]:
    """Return an `ApprovalDecision` if `transcript` unambiguously matches
    the approval / denial grammar; otherwise `None`.

    Rules (spec §5.5 / §7.3):
      - Case-insensitive.
      - Priority order: persistent > session > one-shot approve > deny.
      - If the transcript contains BOTH an approve phrase AND a deny
        phrase (e.g. "deny — wait, approve"), return None (ambiguous).
      - Whitespace and surrounding punctuation are tolerated.
      - Empty / whitespace-only input → None.
    """
    if not transcript or not transcript.strip():
        return None
    normalised = _normalise(transcript)
    if not normalised:
        return None

    # Detect mixed approve+deny before priority matching — a transcript
    # containing both should not pass as either.
    has_deny = any(_contains_phrase(normalised, p) for p in _DENY_PHRASES)
    has_any_approve = (
        any(_contains_phrase(normalised, p) for p in _PERSISTENT_PHRASES)
        or any(_contains_phrase(normalised, p) for p in _SESSION_PHRASES)
        or any(_contains_phrase(normalised, p) for p in _ONE_SHOT_PHRASES)
    )
    if has_deny and has_any_approve:
        return None

    # Priority-ordered match.
    for phrase in _PERSISTENT_PHRASES:
        if _contains_phrase(normalised, phrase):
            return ApprovalDecision(
                granted=True, scope=ApprovalScope.PERSISTENT, origin="voice"
            )
    for phrase in _SESSION_PHRASES:
        if _contains_phrase(normalised, phrase):
            return ApprovalDecision(
                granted=True, scope=ApprovalScope.SESSION, origin="voice"
            )
    for phrase in _ONE_SHOT_PHRASES:
        if _contains_phrase(normalised, phrase):
            return ApprovalDecision(
                granted=True, scope=ApprovalScope.ONE_SHOT, origin="voice"
            )
    for phrase in _DENY_PHRASES:
        if _contains_phrase(normalised, phrase):
            return ApprovalDecision(
                granted=False, scope=ApprovalScope.ONE_SHOT, origin="voice"
            )
    return None


# ---------------------------------------------------------------------------
# ApprovalGate (spec §7.4).
# ---------------------------------------------------------------------------


# Type alias for the session's "new request arrived" callback. Kept as a
# plain Callable here so the gate doesn't import from session.py (the
# session imports from approvals.py).
OnRequest = Callable[[ApprovalRequest], None]


@dataclass
class _PendingEntry:
    """Internal record tracking one in-flight request.

    `event` is an asyncio.Event bound to the SDK loop; it's set when the
    session posts a decision. `decision` is the slot the session writes
    into before the set. `loop` is the asyncio loop the SDK callback is
    running on — captured when `can_use_tool` is invoked so
    `post_decision` (sync, foreign thread) can safely call
    `call_soon_threadsafe` back onto the right loop.
    """

    event: asyncio.Event
    loop: asyncio.AbstractEventLoop
    decision: Optional[ApprovalDecision] = None


class ApprovalGate:
    """Thread-safe bridge between the SDK's async tool-permission callback
    and the session's sync worker.

    Wire-up (typical):
        gate = ApprovalGate()
        gate.set_on_request(session.on_approval_request_from_gate)
        claude = ClaudeClient(approval_gate=gate)
        session = ConversationSession(claude=claude, approval_gate=gate, ...)

    On tool invocation the SDK awaits `gate.can_use_tool(...)`. That call
    builds an `ApprovalRequest`, delivers it to the session via the
    on-request callback, then awaits an `asyncio.Event`. The session's
    turn worker eventually calls `gate.post_decision(request_id, ...)`
    which writes the decision and schedules `event.set()`. The awaiting
    coroutine wakes up, converts the domain decision to an SDK
    `PermissionResultAllow` / `PermissionResultDeny`, and returns.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: Dict[str, _PendingEntry] = {}
        self._on_request: Optional[OnRequest] = None
        self._closed = False

    # ---- configuration -------------------------------------------------

    def set_on_request(self, callback: OnRequest) -> None:
        """Wire the session's "new request" sink. The session calls this
        exactly once at construction time. Thread-safe."""
        with self._lock:
            self._on_request = callback

    # ---- SDK-facing async surface -------------------------------------

    async def can_use_tool(
        self,
        tool_name: str,
        tool_input: dict,
        context: Any,
    ) -> Any:
        """Coroutine passed to `ClaudeAgentOptions.can_use_tool`.

        Must return within a single event-loop iteration — we achieve
        that by awaiting on an asyncio.Event that another thread
        resolves. No blocking sync calls.

        Exception safety: if anything below raises, we fall back to a
        synthetic deny so the SDK never hangs on the open future. The
        SDK's own wire format requires a decision; raising here would
        propagate as a protocol error.
        """
        request_id = uuid.uuid4().hex
        request = ApprovalRequest(
            request_id=request_id,
            tool=tool_name,
            target=_summarise_target(tool_name, tool_input),
            raw_metadata={
                "tool_name": tool_name,
                "input": tool_input,
                "tool_use_id": getattr(context, "tool_use_id", None),
                "agent_id": getattr(context, "agent_id", None),
            },
        )
        loop = asyncio.get_running_loop()
        entry = _PendingEntry(event=asyncio.Event(), loop=loop)

        with self._lock:
            if self._closed:
                # Shutdown already ran — deny immediately. No session to
                # notify, no event to wait on.
                return _build_deny_result(
                    ApprovalDecision(
                        granted=False,
                        scope=ApprovalScope.ONE_SHOT,
                        origin="shutdown",
                    )
                )
            self._pending[request_id] = entry
            on_request = self._on_request

        if on_request is None:
            # No session wired yet — treat as deny rather than hang.
            # Shouldn't happen in practice; main.py wires the callback
            # before the first query() can fire.
            log.warning(
                "ApprovalGate.can_use_tool invoked with no on_request "
                "callback wired; auto-denying %s", tool_name
            )
            self._remove_pending(request_id)
            return _build_deny_result(
                ApprovalDecision(
                    granted=False, origin="shutdown"
                )
            )

        try:
            on_request(request)
        except Exception:
            log.exception(
                "ApprovalGate on_request callback raised; auto-denying"
            )
            self._remove_pending(request_id)
            return _build_deny_result(
                ApprovalDecision(granted=False, origin="shutdown")
            )

        try:
            await entry.event.wait()
        except asyncio.CancelledError:
            # SDK turn was cancelled mid-await. Treat as deny so the
            # session's state machine doesn't hold a phantom request.
            self._remove_pending(request_id)
            raise

        decision = entry.decision or ApprovalDecision(
            granted=False, origin="shutdown"
        )
        self._remove_pending(request_id)

        if decision.granted:
            return _build_allow_result(decision, tool_name)
        return _build_deny_result(decision)

    # ---- sync-side surface consumed by the session --------------------

    def post_decision(
        self, request_id: str, decision: ApprovalDecision
    ) -> None:
        """Resolve a pending request. Safe to call from any thread.

        Idempotent: posting twice for the same request_id is a no-op on
        the second call (the entry has already been removed).
        """
        with self._lock:
            entry = self._pending.get(request_id)
        if entry is None:
            log.debug(
                "post_decision: no pending entry for %s (already resolved?)",
                request_id,
            )
            return
        # Write the decision slot BEFORE scheduling event.set so the
        # awaiting coroutine reads the final value.
        entry.decision = decision
        try:
            entry.loop.call_soon_threadsafe(entry.event.set)
        except RuntimeError:
            # Loop is closed — the SDK must have torn down while we
            # were still waiting. Nothing to do; the awaiter will be
            # cancelled by the loop.
            log.debug(
                "post_decision: loop already closed for %s", request_id
            )

    def shutdown(self) -> None:
        """Deny every pending request and mark the gate closed. Call on
        app shutdown before `ClaudeClient.close()` so the SDK doesn't
        block on an open callback."""
        with self._lock:
            self._closed = True
            pending = list(self._pending.items())
        for request_id, entry in pending:
            entry.decision = ApprovalDecision(
                granted=False,
                scope=ApprovalScope.ONE_SHOT,
                origin="shutdown",
            )
            try:
                entry.loop.call_soon_threadsafe(entry.event.set)
            except RuntimeError:
                pass

    # ---- introspection helpers (used by tests) ------------------------

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def _remove_pending(self, request_id: str) -> None:
        with self._lock:
            self._pending.pop(request_id, None)


# ---------------------------------------------------------------------------
# SDK conversion helpers. Imports deferred so bare construction works in
# environments without claude_agent_sdk installed.
# ---------------------------------------------------------------------------


def _summarise_target(tool_name: str, tool_input: dict) -> str:
    """Derive a compact target string from the tool input for display.

    Different tools carry different argument keys; pick the most
    informative one. Fall back to a short JSON dump.
    """
    if not isinstance(tool_input, dict):
        return str(tool_input)
    # Common cases.
    for key in ("file_path", "path", "command", "url", "pattern"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value
    # Fall back to the first string value in the dict.
    for value in tool_input.values():
        if isinstance(value, str) and value:
            return value
    return tool_name


def _build_allow_result(
    decision: ApprovalDecision, tool_name: str
) -> Any:
    """Translate a granted ApprovalDecision into an SDK PermissionResultAllow.

    Scope handling:
      - ONE_SHOT → updated_permissions=None (default behaviour).
      - SESSION → `PermissionUpdate(type="addRules", destination="session", rules=[PermissionRuleValue(tool_name=...)])`.
      - PERSISTENT → same as SESSION but `destination="userSettings"`.
    """
    from claude_agent_sdk import PermissionResultAllow, PermissionUpdate  # type: ignore
    from claude_agent_sdk.types import PermissionRuleValue  # type: ignore

    updated_permissions = None
    if decision.scope is ApprovalScope.SESSION:
        updated_permissions = [
            PermissionUpdate(
                type="addRules",
                destination="session",
                behavior="allow",
                rules=[PermissionRuleValue(tool_name=tool_name)],
            )
        ]
    elif decision.scope is ApprovalScope.PERSISTENT:
        updated_permissions = [
            PermissionUpdate(
                type="addRules",
                destination="userSettings",
                behavior="allow",
                rules=[PermissionRuleValue(tool_name=tool_name)],
            )
        ]
    return PermissionResultAllow(
        behavior="allow",
        updated_input=None,
        updated_permissions=updated_permissions,
    )


def _build_deny_result(decision: ApprovalDecision) -> Any:
    """Translate a deny ApprovalDecision into PermissionResultDeny.

    `interrupt=False` lets Claude adapt inside spoken_reply; `interrupt=True`
    would hard-stop the current turn. Spec §5.1: the softer landing is
    the right default.
    """
    from claude_agent_sdk import PermissionResultDeny  # type: ignore

    message = {
        "voice": "User denied via Voice Claude",
        "ui": "User denied via Voice Claude UI",
        "keyboard": "User denied via Voice Claude keyboard",
        "timeout_default_deny": "Voice Claude approval timed out",
        "shutdown": "Voice Claude shut down",
    }.get(decision.origin, "User denied via Voice Claude")
    return PermissionResultDeny(
        behavior="deny",
        message=message,
        interrupt=False,
    )
