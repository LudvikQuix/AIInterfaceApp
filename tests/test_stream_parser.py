from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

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


def test_whole_object_one_chunk():
    raw = (
        '{"spoken_reply": "Hello there.", "brief": "# B", '
        '"generated_prompt": "# P", "action": null}'
    )
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw])
    deltas = [e for e in events if isinstance(e, SpokenDelta)]
    dones = [e for e in events if isinstance(e, SpokenDone)]
    assert "".join(d.text for d in deltas) == "Hello there."
    assert len(dones) == 1

    td = parse_full_response(raw)
    assert isinstance(td, TurnDone)
    assert td.brief == "# B"
    assert td.generated_prompt == "# P"
    assert td.action is None


def test_char_by_char():
    raw = (
        '{"spoken_reply": "Hi!", "brief": "b", "generated_prompt": "p"}'
    )
    ex = SpokenReplyExtractor()
    events = _collect(ex, list(raw))
    spoken = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken == "Hi!"
    assert any(isinstance(e, SpokenDone) for e in events)


def test_escape_sequences():
    s = 'line1\nline2\t"quoted"\\back'
    raw = json.dumps({"spoken_reply": s, "brief": "", "generated_prompt": ""})
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw])
    spoken = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken == s


def test_unicode_escape():
    raw = '{"spoken_reply": "caf\\u00e9", "brief": "", "generated_prompt": ""}'
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw])
    spoken = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken == "café"


def test_chunk_boundary_mid_escape():
    raw = '{"spoken_reply": "a\\nb", "brief": "", "generated_prompt": ""}'
    # Split right between the backslash and 'n'
    idx = raw.index("\\n")
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw[: idx + 1], raw[idx + 1 :]])
    spoken = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken == "a\nb"


def test_chunk_boundary_mid_unicode_escape():
    raw = '{"spoken_reply": "x\\u00e9y", "brief": "", "generated_prompt": ""}'
    # Split mid hex digits
    idx = raw.index("\\u") + 3
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw[:idx], raw[idx:]])
    spoken = "".join(e.text for e in events if isinstance(e, SpokenDelta))
    assert spoken == "xéy"


def test_action_and_project_name_tail():
    raw = (
        '{"spoken_reply": "Filing it.", "brief": "b", '
        '"generated_prompt": "p", "action": "execute", '
        '"project_name": "My Project"}'
    )
    td = parse_full_response(raw)
    assert isinstance(td, TurnDone)
    assert td.action == "execute"
    assert td.project_name == "My Project"


def test_confirm_execute_no_project_name():
    raw = (
        '{"spoken_reply": "Confirm?", "brief": "b", '
        '"generated_prompt": "p", "action": "confirm_execute"}'
    )
    td = parse_full_response(raw)
    assert isinstance(td, TurnDone)
    assert td.action == "confirm_execute"
    assert td.project_name is None


def test_parse_error_on_broken_json():
    bad = '{"spoken_reply": "oops'
    assert isinstance(parse_full_response(bad), ParseError)


def test_parse_error_on_invalid_action():
    bad = (
        '{"spoken_reply": "x", "brief": "", '
        '"generated_prompt": "", "action": "nope"}'
    )
    assert isinstance(parse_full_response(bad), ParseError)


def test_no_duplicate_done():
    raw = '{"spoken_reply": "Done.", "brief": "", "generated_prompt": ""}'
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw])
    dones = [e for e in events if isinstance(e, SpokenDone)]
    assert len(dones) == 1


def test_empty_spoken_reply():
    raw = '{"spoken_reply": "", "brief": "", "generated_prompt": ""}'
    ex = SpokenReplyExtractor()
    events = _collect(ex, [raw])
    deltas = [e for e in events if isinstance(e, SpokenDelta)]
    dones = [e for e in events if isinstance(e, SpokenDone)]
    assert deltas == []
    assert len(dones) == 1
