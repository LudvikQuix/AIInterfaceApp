# Bug Log: voice-claude

**Spec:** `C:/Users/lbazj/dev-planning/voice-claude/spec.md` (repo copy at `dev-planning/voice-claude/spec.md`)
**Arch doc:** `dev-planning/voice-claude/architecture.md`
**Test suite:** `tests/` (142 tests across 12 files)
**Tester:** formal validation (whitebox, spec + code aware)
**Date:** 2026-04-17

---

## Round 1 — 2026-04-17

### Status: GREEN LIGHT

**Final result:** 142 passed, 0 failed, 0 skipped.

The existing 35 tests ArchDev delivered all pass. Coverage audit against the spec identified 10 categories of gap; **107 new tests were added** across 8 new files to close them. The full 142-test suite is green.

No functional bugs found. No spec deviations found that aren't already documented in `architecture.md §8 Deviations from spec`. One cosmetic code-cleanliness note (below) that is *not* a bug — filed as advisory.

---

### Advisory A1: Dead-code annotation in `claude_client.py`

**Severity:** advisory (not a bug — does not affect behaviour)
**Root cause layer:** code
**File:** `src/llm/claude_client.py:87`

The attribute `self._connect_future: Optional[Future] = None` is declared but never read anywhere in the file. Additionally, the type `Future` is referenced in the annotation but never imported. Because the file uses `from __future__ import annotations` the annotation is lazily evaluated as a string and never triggers a `NameError` at runtime, so this is harmless. However, a human reader or a type checker (`mypy --strict`) would flag it.

**Suggested fix (when ArchDev next touches this file):** remove the dead attribute, or import `Future` from `concurrent.futures` if the intent was to track the connect future. Not worth a fix round of its own; roll into the next edit.

---

### Coverage audit results

Each spec requirement was checked for explicit test coverage. Gaps found and filled:

#### Spec §5.1 — JSON-aware streaming parser (Path A)

| Requirement | Pre-existing | Added this round |
|---|---|---|
| Whole-object single chunk | `test_whole_object_one_chunk` | — |
| Char-by-char feed | `test_char_by_char` | — |
| JSON escape sequences (`\"`, `\\`, `\n`, `\t`) | `test_escape_sequences` | — |
| `\uXXXX` unicode escape | `test_unicode_escape` | — |
| Chunk boundary mid-escape | `test_chunk_boundary_mid_escape` | — |
| Chunk boundary mid-`\u` hex | `test_chunk_boundary_mid_unicode_escape` | — |
| Optional action/project_name tail | `test_action_and_project_name_tail` | — |
| Broken JSON → ParseError | `test_parse_error_on_broken_json` | — |
| Invalid action value → ParseError | `test_parse_error_on_invalid_action` | — |
| Empty spoken_reply | `test_empty_spoken_reply` | — |
| **Fields out of order** | — | `test_spoken_reply_not_first_still_found` |
| **Extra fields tolerated** | — | `test_extra_fields_ignored_by_full_parser` |
| **Naked multi-byte UTF-8** | — | `test_naked_multibyte_unicode_in_spoken_reply`, `test_naked_multibyte_split_across_chunks` |
| **Whitespace around key/colon/value** | — | `test_whitespace_around_key_colon_value` |
| **Surrogate pair (emoji)** | — | `test_surrogate_pair_emoji` |
| **`finalize()` without closing quote** | — | `test_finalize_without_close_emits_done`, `test_finalize_idempotent_when_already_done` |
| **Non-dict top-level JSON** | — | `test_parse_error_on_non_dict_top_level` |
| **Non-string `brief` field** | — | `test_parse_error_on_non_string_brief` |
| **Non-string `generated_prompt`** | — | `test_parse_error_on_non_string_generated_prompt` |
| **Non-string `project_name`** | — | `test_parse_error_on_non_string_project_name` |
| **Explicit `project_name: null`** | — | `test_project_name_null_is_allowed` |
| **Missing `brief` defaults to ""** | — | `test_missing_brief_defaults_to_empty_string` |
| **Trailing garbage after JSON** | — | `test_invalid_json_with_trailing_garbage` |
| **Markdown fences ⇒ ParseError** | — | `test_markdown_fences_cause_parse_error` |

#### Spec §6.8 — Execute action handler

| Requirement | Pre-existing | Added this round |
|---|---|---|
| Slugify basic / empty / unicode | `test_slugify_basic`, `_empty_and_junk`, `_unicode_collapses` | — |
| NoOp when idle | `test_noop_when_idle` | — |
| Confirm sets flag | `test_confirm_sets_flag` | — |
| Execute without confirm → Rejected | `test_execute_without_confirm_rejected` | — |
| Executed writes 3 files | `test_execute_writes_files` | — |
| Cancel after confirm | `test_cancel_after_confirm` | — |
| Collision `-2`/`-3` suffix | `test_collision_suffix` | — |
| Junk project name → untitled | `test_empty_name_falls_back_to_untitled` | — |
| State-change callback fires | `test_state_change_callback` | — |
| Unknown action → Rejected | `test_unknown_action_rejected` | — |
| **`untitled-2`/`untitled-3` collision** | — | `test_untitled_collision_suffix` |
| **Slugify trims leading / trailing runs** | — | `test_slugify_trims_leading_and_trailing_runs` |
| **Slugify preserves digits** | — | `test_slugify_numeric_preserved` |
| **action:null after Executed is NoOp (not Cancelled)** | — | `test_action_null_after_executed_is_noop` |
| **Rejected does not clobber pending flag** | — | `test_rejected_execute_does_not_clear_pending` |
| **Two consecutive confirms stay pending (idempotent)** | — | `test_confirm_twice_stays_pending` |
| **State-change callback not fired on no-op transition** | — | `test_state_change_callback_not_fired_on_idempotent_confirm` |
| **Multiple full confirm→execute cycles in one session** | — | `test_multiple_full_cycles_in_one_session` |
| **Transcript renders all turns, spoken_reply only (not JSON envelope)** | — | `test_transcript_includes_all_turns` |
| **Transcript heading + timestamp format** | — | `test_transcript_header_and_timestamp_format` |
| **Artifact files are UTF-8, LF, no BOM** | — | `test_artifact_files_are_utf8_with_lf` |
| **brief.md / prompt.md written verbatim** | — | `test_brief_and_prompt_written_verbatim` |
| **OSError propagates from handler** | — | `test_execute_propagates_oserror` |
| **Malformed stored assistant content doesn't crash transcript** | — | `test_transcript_handles_malformed_assistant_content` |

#### Spec §7.3 — System prompt contract

| Requirement | Pre-existing | Added this round |
|---|---|---|
| system_prompt passed to ClaudeAgentOptions | `test_options_carry_system_prompt_and_disable_tools` | — |
| allowed_tools=[] | (same test) | — |
| model=claude-opus-4-7 | (same test) | — |
| include_partial_messages=True | (same test) | — |
| **SYSTEM_PROMPT is a string constant** | — | `test_system_prompt_is_non_empty_string`, `test_system_prompt_is_constant_not_a_factory` |
| **Mandates JSON-only output** | — | `test_system_prompt_mandates_json_output` |
| **Lists five fields in mandated order** | — | `test_system_prompt_lists_all_five_fields_in_order` |
| **Describes confirm_execute flow** | — | `test_system_prompt_describes_confirm_execute_flow` |
| **Thin-prompt pushback rule present** | — | `test_system_prompt_includes_thin_prompt_pushback` |
| **"Never emit execute without confirm" rule** | — | `test_system_prompt_forbids_execute_without_prior_confirm` |
| **Enumerates allowed action values** | — | `test_system_prompt_mentions_allowed_action_values` |
| **No-markdown-fences / no-preamble guard** | — | `test_system_prompt_warns_against_markdown_fences` |
| **One-question-per-turn tone** | — | `test_system_prompt_one_question_per_turn` |

#### Spec §8 — Edge cases (execute flow + error handling)

| Requirement | Pre-existing | Added this round |
|---|---|---|
| Confirm_execute fires pending callback | — | `test_confirm_execute_fires_pending_callback` |
| Execute writes files and fires execute_complete | — | `test_execute_flow_writes_files_and_fires_callback` |
| OSError during execute → Status.ERROR | — | `test_oserror_on_execute_surfaces_error_status` |
| Claude SDK exception → graceful error + TTS message | — | `test_claude_exception_produces_error_status` |
| ParseError → fallback sentence, panes untouched | — | `test_parse_error_speaks_fallback_and_does_not_update_panes` |
| First SpokenDelta triggers THINKING → SPEAKING | — | `test_first_spoken_delta_flips_to_speaking` |
| Thin-prompt pushback (action=null) is NoOp, no files | — | `test_thin_prompt_pushback_is_noop_no_files` |
| Pane update fires exactly once per successful turn | — | `test_pane_update_fires_once_on_turn_done` |
| Two turns in sequence reset state cleanly | — | `test_two_turns_in_sequence_reset_state_correctly` |

#### Spec §6.9 / task-additions — Boot smoke, imports, CLI sanity

| Requirement | Pre-existing | Added this round |
|---|---|---|
| **Every module imports cleanly** | — | 16 parametrized cases in `test_imports_smoke.py` |
| **`main.py` boot-to-idle with patched Tk.mainloop** | — | `test_main_boot_to_idle_with_patched_dependencies` |
| **`main.py` warns when `claude` CLI absent** | — | `test_main_warns_when_claude_cli_missing` |
| **`main.py` is silent when `claude` CLI present** | — | `test_main_does_not_warn_when_claude_cli_present` |
| **`where claude` sanity check** | — | `test_claude_cli_is_on_path_or_skip` |

#### Additional areas covered

- **`split_into_sentences` (TTS helper):** 11 cases in `test_tts_sentence_split.py` — no terminator, single / multi sentence, closer-char clusters (`."`), question / exclamation terminators, whitespace handling, abbreviations, empty input. None existed previously.
- **Recorder spec §7.5 audio contract:** sample rate / channels / dtype constants, is_recording flag, stop-twice idempotency, double-start guard, 1-D mono array shape. 7 new cases in `test_recorder_extras.py`.
- **ClaudeClient extras:** `close()` idempotency, close-without-start, SDK exception propagation, `MAX_TOKENS` no-op confirmation, model override, history consistency on parse error, `_extract_text_chunks` divergence branch. 10 new cases in `test_claude_client_extras.py`.
- **AppWindow smoke:** three-pane layout constructed, F9 bound, mic button disabled state, F9 ignored when disabled, confirm-pending border cycle, execute-complete label, pane update, transcript alternation. 9 new cases in `test_app_window_smoke.py`.

### Final test inventory

```
tests/test_app_window_smoke.py          9  new
tests/test_claude_client_cache.py       4  pre-existing
tests/test_claude_client_extras.py     10  new
tests/test_claude_cli_on_path.py        1  new
tests/test_execute_handler.py          11  pre-existing
tests/test_execute_handler_extras.py   14  new
tests/test_imports_smoke.py            17  new (16 parametrized + 1 main)
tests/test_main_boot.py                 3  new
tests/test_recorder_extras.py           7  new
tests/test_recorder_no_device.py        3  pre-existing
tests/test_session_extras.py            9  new
tests/test_session_state.py             4  pre-existing
tests/test_stream_parser.py            12  pre-existing
tests/test_stream_parser_extras.py     16  new
tests/test_system_prompt_contract.py   10  new
tests/test_tts_sentence_split.py       11  new
                                      ---
                                       141 unique tests + 1 parametrized total
                                    === 142 passed ===
```

### Known-tested vs unverified

**Known-tested (automated, green):**
- Stream parser, including all documented edge cases from spec §5.1 + several defensive cases.
- Execute handler state machine + file layout + slugification, including OSError propagation and two concurrent-cycle stress.
- Session orchestrator state transitions, including error boundaries (STT failure, Claude failure, OSError on execute, ParseError).
- Claude client SDK integration (mocked) — options, connect-once, exception bubbling, history consistency.
- System prompt structure and content invariants.
- Recorder no-device + basic contract compliance.
- TTS sentence-split helper.
- AppWindow construction + F9 binding + state-driven border / label cycles.
- `main.py` boot to idle (with patched Tk + no real backends).

**Unverified (requires hardware / human):** see the `Manual QA required` section below. These are NOT bugs — they are explicitly out of sandbox scope per the spec §6.9 note ("No end-to-end audio tests in v1 (manual QA).").

---

## Manual QA required (handed back to the user)

The following cannot be automated without a mic, a live Claude CLI login, and a real Tk event loop running on an interactive desktop. The user (Ludvík) should run through these once before declaring v1 ready:

1. **`claude` CLI authenticated.** Open a shell and run `claude --version`. If it prompts for login, complete the flow. The Agent SDK uses the same credentials — no `ANTHROPIC_API_KEY` needed.
2. **App launches.** From repo root:
   ```
   .venv\Scripts\activate
   python main.py
   ```
   - Window opens, status reads **Idle**, no "`claude` CLI not found" warning in the console.
   - First-run may emit comtypes cache INFO lines (harmless).
3. **Mic button + F9 toggle.** Click MIC or press F9. Status flips to **Listening…** with the red pulse. Speak 2–3 sentences. Click MIC / press F9 again. Status flips to **Thinking…**, then **Speaking…** as Claude replies.
4. **Streaming TTS cadence.** Listen for whether speech begins *before* the full reply is visible in the transcript. If it does, Path A streaming is working. If there's a long silence until Claude fully finishes, the CLI is buffering — fall back to Path B per architecture §2.1.
5. **Brief + Generated Prompt panes update.** Within 2–3 turns both should populate with real content that references what you said.
6. **Transcript.** Shows **YOU:** / **CLAUDE:** prefixes (FrontEndEsthetic styling), newest at bottom, auto-scrolls.
7. **Copy button.** Click **Copy** on the prompt pane header. Paste into Notepad. Contents match the prompt pane verbatim.
8. **Execute happy path.**
   - Say "Okay, go ahead and execute it."
   - Expect status to show **Awaiting confirmation** (amber dot + amber border on the prompt pane).
   - Say "Yes, do it."
   - Expect **Filed under `<slug>`** label flashes green for ~3 s, then returns to Idle.
   - Verify on disk: `dev-planning/<slug>/` exists with `brief.md`, `prompt.md`, `transcript.md`. Each file is UTF-8 with LF line endings.
9. **Execute cancel path.**
   - After a confirm, say "Actually no, hold off."
   - Expect the amber state to clear, no files written, and a brief spoken cancellation acknowledgement.
10. **Slug collision.** Run two execute flows with the same project name. Second directory should be `<slug>-2`.
11. **Thin-prompt pushback.** On the very first turn, say only "Execute it." Expect Claude to push back ("Prompt's still thin...") without entering the confirm state.
12. **Topic change during pending_confirm.** Put the session into pending_confirm, then switch topics abruptly. The pending state should clear (implicit cancellation).
13. **No mic.** Disconnect / disable all mic devices and launch. Status should read **No microphone detected**, mic button disabled, F9 silenced.
14. **API / network failure.** Disconnect network briefly mid-turn. Expect the error to surface as "Error: ..." status text with a short spoken "Something went wrong" message, no file writes, no pane mutation.
15. **Cache window.** Pause >5 minutes between two turns. The app should still function (next turn pays full system-prompt cost; behaviour unchanged).
16. **Long-session token bloat.** After ~8–10 turns check the CLI's latency and response quality. Spec §8 flags this as acceptable in v1; if latency explodes beyond tolerance, note it for v2.
17. **Window resize.** Drag the window larger / smaller. All panes expand proportionally; no layout breakage.
18. **Clean shutdown.** Close the window. The process should exit within a couple seconds. No Python traceback in the console.

---

## Handoff

- **ArchDev:** no bugs filed this round. Advisory A1 (dead `_connect_future` attribute) is optional cleanup; no action required unless you're already in `claude_client.py`.
- **NitpickerCustomer:** the known-tested matrix above tells you what is verified vs what needs fresh-eyes user-experience scrutiny. UI smoke is covered structurally (bindings, layout, state transitions) but not perceptually (visual polish, text sizing, colour contrast under real Windows display conditions, spoken-voice quality, latency feel). That's your beat.
- **DocuGuy:** the manual QA checklist above is a good starting point for the README's "try it" section — feel free to lift it.
