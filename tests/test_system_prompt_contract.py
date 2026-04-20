"""System-prompt content contract.

Validates spec §7.3: the system prompt exists, is a module-level constant
(byte-identical across turns — important for implicit caching), and contains
the load-bearing clauses that the app's behaviour depends on. These checks
are not a prose audit; they confirm that the cheap structural invariants
are in place.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.llm import system_prompt as sp_mod  # noqa: E402
from src.llm.system_prompt import SYSTEM_PROMPT  # noqa: E402


def test_system_prompt_is_non_empty_string():
    """Validates spec §7.3: SYSTEM_PROMPT is a module-level string constant."""
    assert isinstance(SYSTEM_PROMPT, str)
    assert len(SYSTEM_PROMPT.strip()) > 0


def test_system_prompt_is_constant_not_a_factory():
    """Validates spec §7.4: "SYSTEM_PROMPT must be a module-level constant
    — any runtime formatting would break cache hits." Ensure it's an actual
    string constant and not, say, a property or a lambda produced lazily."""
    assert type(sp_mod.SYSTEM_PROMPT) is str
    # Access twice — must be identical object for cache stability.
    a = sp_mod.SYSTEM_PROMPT
    b = sp_mod.SYSTEM_PROMPT
    assert a is b


def test_system_prompt_mandates_json_output():
    """Validates spec §7.3 "OUTPUT FORMAT — STRICT": the prompt must
    tell the model to output a JSON object only."""
    assert "JSON" in SYSTEM_PROMPT
    # Explicit "no prose outside JSON" instruction per spec.
    lowered = SYSTEM_PROMPT.lower()
    assert "no prose outside" in lowered or "single json object" in lowered


def test_system_prompt_lists_all_five_fields_in_order():
    """Validates spec §7.3: the JSON contract names five fields in a fixed
    order. The prompt must include a literal JSON example block where the
    keys appear in the mandated order: spoken_reply, brief, generated_prompt,
    action, project_name.

    We search for the first JSON-example occurrence of each key — the one
    preceded by a quote and followed by a quote-colon pattern — so that
    narrative mentions of the word "brief" earlier in the prompt don't
    fool the test.
    """
    # The JSON example block contains lines like `"spoken_reply": "..."`.
    # Use the quoted key form to find the example mentions.
    markers = [
        '"spoken_reply"',
        '"brief"',
        '"generated_prompt"',
        '"action"',
        '"project_name"',
    ]
    positions = []
    for m in markers:
        idx = SYSTEM_PROMPT.find(m)
        assert idx >= 0, f"{m} not mentioned as a quoted JSON key in system prompt"
        positions.append((m, idx))
    # Positions must be strictly increasing — i.e. the JSON example lists
    # them in the mandated order.
    for i in range(1, len(positions)):
        prev_m, prev_idx = positions[i - 1]
        curr_m, curr_idx = positions[i]
        assert prev_idx < curr_idx, (
            f"Field order violation in system prompt: {prev_m} at {prev_idx} "
            f"appears AFTER {curr_m} at {curr_idx}. Spec §7.3 mandates: "
            f"spoken_reply, brief, generated_prompt, action, project_name."
        )


def test_system_prompt_describes_confirm_execute_flow():
    """Validates spec §7.3: the two-turn confirm→execute flow must be
    described in the prompt (intent detection lives in the model, not the
    app). The string "confirm_execute" and the word "execute" must both be
    referenced."""
    assert "confirm_execute" in SYSTEM_PROMPT
    assert "execute" in SYSTEM_PROMPT


def test_system_prompt_includes_thin_prompt_pushback():
    """Validates spec §7.3 HARD RULES: "If the user says 'execute' but the
    `generated_prompt` is still thin or mostly empty, do NOT emit
    `confirm_execute`." — this guard must be present in the prompt. Without
    it the model would gate execute on nothing, producing bad files."""
    lowered = SYSTEM_PROMPT.lower()
    assert "thin" in lowered or "mostly empty" in lowered


def test_system_prompt_forbids_execute_without_prior_confirm():
    """Validates spec §7.3 HARD RULES: "Never emit `action: 'execute'`
    without a prior `confirm_execute` turn and a user affirmation." """
    lowered = SYSTEM_PROMPT.lower()
    assert "never emit" in lowered


def test_system_prompt_mentions_allowed_action_values():
    """Validates spec §7.2 / §7.3: action must be one of the three allowed
    values. The prompt must enumerate them."""
    assert '"confirm_execute"' in SYSTEM_PROMPT or "confirm_execute" in SYSTEM_PROMPT
    assert '"execute"' in SYSTEM_PROMPT or "execute" in SYSTEM_PROMPT
    assert "null" in SYSTEM_PROMPT


def test_system_prompt_warns_against_markdown_fences():
    """Validates spec §7.3: "No markdown fences around the JSON. No preamble."
    """
    lowered = SYSTEM_PROMPT.lower()
    assert "fence" in lowered or "preamble" in lowered or "no markdown" in lowered


def test_system_prompt_one_question_per_turn():
    """Validates spec §7.3 PERSONA AND TONE: "Exactly ONE good question per
    turn at most — never a barrage." """
    lowered = SYSTEM_PROMPT.lower()
    assert "one" in lowered and "question" in lowered
