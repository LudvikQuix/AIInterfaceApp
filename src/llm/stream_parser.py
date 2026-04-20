from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Iterator, Optional


@dataclass(frozen=True)
class SpokenDelta:
    text: str


@dataclass(frozen=True)
class SpokenDone:
    pass


@dataclass(frozen=True)
class TurnDone:
    brief: str
    generated_prompt: str
    action: Optional[str]
    project_name: Optional[str]
    raw_json: str
    # Optional sixth field per spec §7.6 (handoff feature). Emitted by
    # Claude only on `action == "execute"` turns when the user named a
    # target repo by voice. `None` on every other turn (including
    # confirm_execute) — the UI / `.env` default take over from there.
    target_repo: Optional[str] = None


@dataclass(frozen=True)
class ParseError:
    raw: str


StreamEvent = SpokenDelta | SpokenDone | TurnDone | ParseError


# Parser states.
_S_PRE_VALUE = "pre_value"
_S_IN_STRING = "in_string"
_S_DONE = "done"


_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


class SpokenReplyExtractor:
    """Incremental parser that extracts the first JSON string value associated
    with the key `spoken_reply` from a streamed JSON object.

    The contract (enforced by the system prompt) is that `spoken_reply` is the
    first key in the object. We don't validate that here beyond looking for the
    key by name; if the model emits something earlier, we just keep scanning.
    The parser emits `SpokenDelta` events for unescaped chunks of the value
    string and a `SpokenDone` when the closing quote is consumed.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._state = _S_PRE_VALUE
        self._key_seen = False
        # When inside a string we need a tiny sub-state to handle escape
        # sequences that may span chunks. Carry the partial escape forward.
        self._pending_escape = ""  # "" | "\\" | "\\u" | "\\u1" ...
        self._done_emitted = False

    def feed(self, chunk: str) -> Iterator[StreamEvent]:
        if self._state == _S_DONE:
            return
        self._buf += chunk
        # The pre-value scan is done over self._buf so we can re-scan once new
        # data arrives. Once we transition to IN_STRING we trim _buf and
        # operate purely on per-chunk content.
        if self._state == _S_PRE_VALUE:
            idx = self._find_value_start()
            if idx is None:
                return
            self._state = _S_IN_STRING
            remaining = self._buf[idx:]
            self._buf = ""  # we don't need history anymore
            yield from self._consume_string(remaining)
            return
        if self._state == _S_IN_STRING:
            yield from self._consume_string(chunk)

    def _find_value_start(self) -> Optional[int]:
        """Return the index just past the opening quote of the spoken_reply
        value, or None if not yet found."""
        # Look for the literal "spoken_reply" key. The model is contractually
        # bound to put it first. We scan defensively though — if it's preceded
        # by whitespace, an opening brace, etc., that's fine.
        key_marker = '"spoken_reply"'
        kpos = self._buf.find(key_marker)
        if kpos < 0:
            return None
        # After the key, find a colon, then the opening quote.
        i = kpos + len(key_marker)
        n = len(self._buf)
        # Skip whitespace + colon.
        while i < n and self._buf[i] in " \t\r\n":
            i += 1
        if i >= n:
            return None
        if self._buf[i] != ":":
            # Malformed; bail by treating as done.
            self._state = _S_DONE
            return None
        i += 1
        while i < n and self._buf[i] in " \t\r\n":
            i += 1
        if i >= n:
            return None
        if self._buf[i] != '"':
            self._state = _S_DONE
            return None
        return i + 1  # position of first char of the string value

    def _consume_string(self, chunk: str) -> Iterator[StreamEvent]:
        out: list[str] = []
        i = 0
        n = len(chunk)
        # Resume any pending escape from the previous chunk.
        pending = self._pending_escape
        self._pending_escape = ""

        def flush() -> Optional[SpokenDelta]:
            if out:
                ev = SpokenDelta("".join(out))
                out.clear()
                return ev
            return None

        # Helper to advance through a fresh escape starting at i (chunk[i]
        # currently equals the char just AFTER a backslash, OR pending may
        # already hold "\\u..." accumulated chars).
        while i < n or pending:
            if pending:
                # We're mid-escape. Consume chars from chunk until the escape
                # is complete or chunk runs out.
                if pending == "\\":
                    if i >= n:
                        self._pending_escape = pending
                        break
                    c = chunk[i]
                    i += 1
                    if c == "u":
                        pending = "\\u"
                        continue
                    if c in _ESCAPES:
                        out.append(_ESCAPES[c])
                        pending = ""
                        continue
                    # Invalid escape — pass through literally.
                    out.append(c)
                    pending = ""
                    continue
                # Unicode escape: need 4 hex digits after the "u".
                hex_collected = pending[2:]  # chars after "\u"
                while len(hex_collected) < 4 and i < n:
                    hex_collected += chunk[i]
                    i += 1
                if len(hex_collected) < 4:
                    self._pending_escape = "\\u" + hex_collected
                    break
                try:
                    code = int(hex_collected, 16)
                    # Surrogate pair handling: high surrogate must be followed
                    # by a low-surrogate \uXXXX escape.
                    if 0xD800 <= code <= 0xDBFF:
                        # Need another \uXXXX. Stash high surrogate and look
                        # for the next escape.
                        pending = f"\\U{code:04X}_HIGH"
                        # Now we need to consume "\uXXXX" next.
                        # Loop will handle when we re-enter the pending block,
                        # but we need a distinct state — see below.
                        # For simplicity, recurse manually here.
                        if i + 6 <= n and chunk[i] == "\\" and chunk[i + 1] == "u":
                            low_hex = chunk[i + 2 : i + 6]
                            if len(low_hex) == 4:
                                try:
                                    low = int(low_hex, 16)
                                    if 0xDC00 <= low <= 0xDFFF:
                                        combined = 0x10000 + (
                                            ((code - 0xD800) << 10) | (low - 0xDC00)
                                        )
                                        out.append(chr(combined))
                                        i += 6
                                        pending = ""
                                        continue
                                except ValueError:
                                    pass
                        # Couldn't resolve low surrogate inline; emit the high
                        # surrogate replacement char and move on. The 5-min
                        # cache and JSON validity contract make this vanishingly
                        # rare.
                        out.append("\ufffd")
                        pending = ""
                        continue
                    out.append(chr(code))
                except ValueError:
                    out.append("\ufffd")
                pending = ""
                continue

            c = chunk[i]
            i += 1
            if c == "\\":
                pending = "\\"
                continue
            if c == '"':
                # End of spoken_reply string.
                self._state = _S_DONE
                ev = flush()
                if ev is not None:
                    yield ev
                if not self._done_emitted:
                    self._done_emitted = True
                    yield SpokenDone()
                return
            out.append(c)

        ev = flush()
        if ev is not None:
            yield ev

    def finalize(self) -> Iterator[StreamEvent]:
        """Called once the upstream stream is fully consumed without seeing the
        closing quote. Emits SpokenDone defensively so callers can flush."""
        if not self._done_emitted:
            self._done_emitted = True
            yield SpokenDone()


def parse_full_response(raw: str) -> TurnDone | ParseError:
    """Validate and extract structured fields from a fully-received response."""
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return ParseError(raw=raw)
    if not isinstance(obj, dict):
        return ParseError(raw=raw)
    brief = obj.get("brief", "")
    generated_prompt = obj.get("generated_prompt", "")
    action = obj.get("action")
    project_name = obj.get("project_name")
    target_repo = obj.get("target_repo")
    if not isinstance(brief, str) or not isinstance(generated_prompt, str):
        return ParseError(raw=raw)
    if action is not None and action not in ("confirm_execute", "execute"):
        return ParseError(raw=raw)
    if project_name is not None and not isinstance(project_name, str):
        return ParseError(raw=raw)
    # Spec §7.6: target_repo, when present, is a string; null / missing
    # are both acceptable and map to None. A non-string value is a
    # contract violation — surface as ParseError so the fallback path
    # runs (same treatment as a bad project_name).
    if target_repo is not None and not isinstance(target_repo, str):
        return ParseError(raw=raw)
    return TurnDone(
        brief=brief,
        generated_prompt=generated_prompt,
        action=action,
        project_name=project_name,
        raw_json=raw,
        target_repo=target_repo,
    )
