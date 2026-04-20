"""Additional stream-parser coverage — gaps identified during formal validation.

These tests supplement `test_stream_parser.py` and exercise edge cases explicitly
called out in spec §5.1 (JSON-aware streaming parser) that were not already
covered: fields out of order, extra fields, naked multi-byte unicode content,
whitespace variation, surrogate pairs, finalize-without-close, and the
`parse_full_response` type-validation branches.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.llm.stream_parser import (  # noqa: E402
    ParseError,
    SpokenDelta,
    SpokenDone,
    SpokenReplyExtractor,
    TurnDone,
    parse_full_response,
)


def _collect(extractor: SpokenReplyExtractor, chunks):
    events = []
    for c in chunks:
        events.extend(extractor.feed(c))
    events.extend(extractor.finalize())
    return events


# --- §5.1: fields out of order --------------------------------------------


def test_spoken_reply_not_first_still_found():
    """Validates spec §5.1: the incremental parser must locate the literal
    `"spoken_reply"` key even if the model violates field order. The system
    prompt mandates spoken_reply first, but a defensive parser should still
    cope if the model emits brief/action/project_name earlier in the object.
    """
    raw = (
        '{"brief": "B", "action": null, '
        '"spoken_reply": "Hello.", "generated_prompt": "P"}'
    )
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw])
    spoken = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken == "Hello."
    # Full-response parser is field-order-agnostic (it uses json.loads).
    td = parse_full_response(raw)
    assert isinstance(td, TurnDone)


# --- §5.1: extra fields ----------------------------------------------------


def test_extra_fields_ignored_by_full_parser():
    """Validates spec §7.2: the model output contract names five fields, but
    unexpected extra fields should not cause a hard parse error. The full
    parser only validates the fields it consumes.
    """
    raw = (
        '{"spoken_reply": "x", "brief": "b", "generated_prompt": "p", '
        '"action": null, "project_name": null, "unexpected_extra": 42}'
    )
    td = parse_full_response(raw)
    assert isinstance(td, TurnDone)
    assert td.brief == "b"


# --- §5.1: naked multi-byte unicode content (not \u escapes) --------------


def test_naked_multibyte_unicode_in_spoken_reply():
    """Validates spec §5.1 (multi-byte character handling): when the JSON
    string contains real multi-byte UTF-8 characters (not `\\uXXXX` escapes),
    the incremental parser must pass them through unchanged.
    """
    s = "héllo — wörld"  # mixed multi-byte chars
    raw = json.dumps({"spoken_reply": s, "brief": "", "generated_prompt": ""},
                     ensure_ascii=False)
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw])
    spoken = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken == s


def test_naked_multibyte_split_across_chunks():
    """Validates spec §5.1: multi-byte chars already decoded to str work
    regardless of where the chunk boundary falls (Python str operates on code
    points so there's no mid-byte split hazard at the parser level)."""
    s = "café"
    raw = json.dumps({"spoken_reply": s, "brief": "", "generated_prompt": ""},
                     ensure_ascii=False)
    # Split right after the accented char.
    idx = raw.index("é") + 1
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw[:idx], raw[idx:]])
    spoken = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken == s


# --- §5.1: whitespace variation around the key/colon/value ---------------


def test_whitespace_around_key_colon_value():
    """Validates spec §5.1: the parser should be tolerant of extra whitespace
    between the key, colon, and opening quote of the value."""
    raw = (
        '{ "spoken_reply"  :  "Hi."  ,  '
        '"brief": "", "generated_prompt": "" }'
    )
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw])
    spoken = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken == "Hi."


# --- §5.1: surrogate pair handling ----------------------------------------


def test_surrogate_pair_emoji():
    """Validates spec §5.1 ("surrogate pairs"): a high-surrogate \\uD83D
    followed by a low-surrogate \\uDE00 should decode to U+1F600 (grinning
    face emoji), not two replacement characters."""
    # U+1F600 GRINNING FACE — high: D83D, low: DE00
    raw = (
        '{"spoken_reply": "hi \\uD83D\\uDE00!", '
        '"brief": "", "generated_prompt": ""}'
    )
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw])
    spoken = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken == "hi 😀!"


# --- §5.1: finalize without seeing the closing quote ----------------------


def test_finalize_without_close_emits_done():
    """Validates spec §5.1: if the upstream stream ends mid-string (truncated
    response), `finalize()` should still emit exactly one SpokenDone so the
    orchestrator can flush its sentence buffer."""
    # Unclosed spoken_reply string.
    raw = '{"spoken_reply": "truncated'
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw])
    dones = [e for e in events if isinstance(e, SpokenDone)]
    assert len(dones) == 1
    deltas = [e for e in events if isinstance(e, SpokenDelta)]
    # The delta emitted before finalize should contain what was received.
    assert "".join(d.text for d in deltas) == "truncated"


def test_finalize_idempotent_when_already_done():
    """Validates spec §5.1: `finalize()` must not double-emit SpokenDone if
    the closing quote was already consumed."""
    raw = '{"spoken_reply": "ok.", "brief": "", "generated_prompt": ""}'
    ex = SpokenReplyExtractor()
    # Feed + finalize twice (second should be a no-op).
    events = []
    events.extend(ex.feed(raw))
    events.extend(ex.finalize())
    events.extend(ex.finalize())
    dones = [e for e in events if isinstance(e, SpokenDone)]
    assert len(dones) == 1


# --- parse_full_response: type-validation branches ------------------------


def test_parse_error_on_non_dict_top_level():
    """Validates spec §7.2: the JSON object contract requires a dict; an
    array or primitive at the top level should surface as a ParseError."""
    for bad in ("[1, 2, 3]", '"just a string"', "42", "true", "null"):
        result = parse_full_response(bad)
        assert isinstance(result, ParseError), f"expected ParseError for {bad!r}"


def test_parse_error_on_non_string_brief():
    """Validates spec §7.2: `brief` must be a markdown string. A non-string
    value (e.g., number, null, list) is a contract violation."""
    bad = '{"spoken_reply": "x", "brief": 42, "generated_prompt": "p"}'
    assert isinstance(parse_full_response(bad), ParseError)


def test_parse_error_on_non_string_generated_prompt():
    """Validates spec §7.2: `generated_prompt` must be a markdown string."""
    bad = '{"spoken_reply": "x", "brief": "b", "generated_prompt": null}'
    assert isinstance(parse_full_response(bad), ParseError)


def test_parse_error_on_non_string_project_name():
    """Validates spec §7.2: `project_name`, when present, must be a string."""
    bad = (
        '{"spoken_reply": "x", "brief": "b", "generated_prompt": "p", '
        '"action": "execute", "project_name": 7}'
    )
    assert isinstance(parse_full_response(bad), ParseError)


def test_project_name_null_is_allowed():
    """Validates spec §7.2: `project_name` is optional; an explicit null is
    tolerated (equivalent to omitting it)."""
    raw = (
        '{"spoken_reply": "x", "brief": "b", "generated_prompt": "p", '
        '"action": null, "project_name": null}'
    )
    td = parse_full_response(raw)
    assert isinstance(td, TurnDone)
    assert td.project_name is None


def test_missing_brief_defaults_to_empty_string():
    """Validates spec §7.2: if `brief` is missing entirely from the JSON,
    the parser treats it as an empty string rather than erroring (defensive
    — the UI can render an empty brief)."""
    raw = '{"spoken_reply": "x", "generated_prompt": "p"}'
    td = parse_full_response(raw)
    assert isinstance(td, TurnDone)
    assert td.brief == ""


def test_invalid_json_with_trailing_garbage():
    """Validates spec §7.2: trailing non-JSON content after a valid object
    should surface as a ParseError (json.loads is strict about trailing data)."""
    bad = '{"spoken_reply":"x","brief":"","generated_prompt":""} EXTRA TEXT'
    assert isinstance(parse_full_response(bad), ParseError)


def test_markdown_fences_cause_parse_error():
    """Validates spec §7.2 ("No markdown fences around the JSON"): if the
    model wraps the JSON in ```json fences the parser should surface a
    ParseError so the fallback path runs."""
    bad = '```json\n{"spoken_reply":"x","brief":"","generated_prompt":""}\n```'
    assert isinstance(parse_full_response(bad), ParseError)
