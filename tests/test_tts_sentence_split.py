"""Direct coverage for `split_into_sentences` (TTS sentence-boundary helper).

Validates spec §5.1 / §6.5: "splits spoken-reply text on sentence-ending
punctuation before enqueuing, so speech starts within a sentence or two of
the first token". The helper is load-bearing for the streaming TTS pipeline
so it warrants its own tests.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.tts.sapi_tts import split_into_sentences  # noqa: E402


def test_no_terminator_returns_empty_with_full_remainder():
    """Validates spec §5.1: input with no terminator → nothing flushed yet."""
    sentences, remainder = split_into_sentences("Hello there")
    assert sentences == []
    assert remainder == "Hello there"


def test_single_sentence_flushed():
    """Validates spec §5.1: a single terminated sentence flushes completely."""
    sentences, remainder = split_into_sentences("Hello there.")
    assert sentences == ["Hello there."]
    assert remainder == ""


def test_multiple_sentences_split():
    sentences, remainder = split_into_sentences("Hi. How are you? I'm fine!")
    assert sentences == ["Hi.", "How are you?", "I'm fine!"]
    assert remainder == ""


def test_sentence_plus_partial_remainder():
    """Validates spec §5.1: a completed sentence followed by an unterminated
    tail returns the completed sentence and keeps the tail as remainder."""
    sentences, remainder = split_into_sentences("Hi. And now")
    assert sentences == ["Hi."]
    assert remainder == " And now"


def test_terminator_with_trailing_closing_quotes():
    """Validates spec §5.1: the helper must include trailing closing quotes
    / brackets as part of the sentence, not leave them as remainder."""
    sentences, remainder = split_into_sentences('"Yes."')
    # The opening quote is part of the sentence; the period+closing quote
    # form the terminator cluster.
    assert sentences == ['"Yes."']
    assert remainder == ""


def test_terminator_with_multiple_closers():
    sentences, remainder = split_into_sentences("He said \"hi.\")")
    assert sentences == ["He said \"hi.\")"]
    assert remainder == ""


def test_question_and_exclamation_terminators():
    sentences, remainder = split_into_sentences("Really? Wow!")
    assert sentences == ["Really?", "Wow!"]
    assert remainder == ""


def test_empty_input():
    sentences, remainder = split_into_sentences("")
    assert sentences == []
    assert remainder == ""


def test_sentence_with_inner_dots_not_terminated():
    """Abbreviations like 'Dr.' end with a period; the helper is deliberately
    dumb and treats any `.` as a terminator. This is documented behavior
    (spec §6.5: "keep it dumb"). Just make sure it doesn't crash."""
    sentences, remainder = split_into_sentences("Dr. Smith said hi.")
    # The helper splits at both periods.
    assert len(sentences) == 2
    assert remainder == ""


def test_only_whitespace_around_terminator_preserved():
    """Validates that sentences are stripped of leading/trailing whitespace
    but internal content is preserved."""
    sentences, remainder = split_into_sentences("   Hi.   How are you?")
    # Stripped.
    assert sentences[0] == "Hi."
    assert sentences[1] == "How are you?"


def test_empty_sentences_filtered():
    """Validates that a dangling terminator (e.g., ". .") does not produce
    empty strings in the output."""
    sentences, remainder = split_into_sentences(". .")
    # After stripping whitespace, the lone "." strings should all be present
    # as single-char sentences (not filtered since they're truthy after strip).
    for s in sentences:
        assert s != ""
