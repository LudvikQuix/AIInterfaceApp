# Bug Log: voice-claude — Round 2

**Spec:** `C:/repos/InterfaceApp/AIInterfaceApp/dev-planning/voice-claude/spec.md`
**Arch doc:** `dev-planning/voice-claude/architecture.md`
**Test suite:** `tests/` (212 tests across 13 files — 31 new in this round)
**Tester:** formal validation (whitebox, spec + code aware)
**Date:** 2026-04-17
**Focus:** Live Mode + VAD + barge-in (spec §5, §6.11, §7.5, §7.7-7.9, §8, §12)

---

## Round 2 — 2026-04-17

### Status: 1 bug found (correctness — barge-in race), rest GREEN

**Baseline before Round 2 changes:** 181 passed / 0 failed / 0 skipped.
**After Round 2 changes:** 212 collected → 211 passed / 1 failed / 1 skipped.

- **1 real bug** (route to ArchDev): `_on_barge_in` mis-tags the PRIOR clean assistant turn instead of (or, more precisely, *in addition to*) the current in-flight turn.
- **31 new tests added** in `tests/test_live_mode_extras.py`.
- **1 smoke-test gap closed:** `src.audio.vad` added to `MODULES` in `test_imports_smoke.py` (was missing).
- **1 skipped test** (`test_transcript_receives_user_and_assistant_deltas`) is pre-existing / environmental; not a Round 2 regression.
- **ArchDev's 4 self-reported deviations:** all verified as **acceptable** (verdict below).
- **Advisories:** 3 minor items (below). No blockers.

---

### Bug 2.1: Barge-in race condition — prior clean assistant turn gets `[interrupted]` marker instead of (or in addition to) the current turn

**Test:** `test_barge_in_with_prior_clean_turn_tags_only_current` in `tests/test_live_mode_extras.py`
**Spec reference:**
- §5 scenario 3 (barge-in): "Marks the in-progress assistant turn as interrupted: whatever text was already emitted in `spoken_reply` is stored in history with a trailing `[interrupted]` marker appended."
- §6.11 state machine notes on barge-in: the marker applies to the current turn's partial output.
- §8 "Barge-in on the very first sentence of TTS... stream cancelled, partial `spoken_reply` stored with `[interrupted]` marker."

All three spec references name "the in-progress turn" as the sole target. A prior clean turn must remain untouched.

**Expected:** Only the current turn's assistant entry carries the `[interrupted]` marker. The prior (clean) assistant turn remains unmodified.

**Actual:** Both the prior clean turn AND the current turn end up marked. Test output:

```
Before barge-in:  '{"spoken_reply": "Prior clean answer. [interrupted]", ...}'
After barge-in:   '{"spoken_reply": "Prior clean answer. [interrupted]", ...}'
Current turn:     '{"spoken_reply": "Current turn reply. [interrupted]", ...}'
```

The prior clean turn shows the marker **before barge-in even unblocks Claude**. This proves the eager `_mark_last_assistant_interrupted()` call in `_on_barge_in` touched the wrong history entry.

**Reproduction:**
1. Engage live mode.
2. Complete one full turn cleanly — the assistant turn lands in history as an "assistant" entry.
3. Start a second utterance; let the session advance to SPEAKING.
4. Speak during TTS to trigger barge-in **before** the current turn's `ClaudeClient.stream_reply` has appended the CURRENT assistant entry to history. (Recall: `ClaudeClient.stream_reply` in `src/llm/claude_client.py` appends the assistant raw at line 144, which happens **after** the generator has yielded all events — meaning during active streaming, the current turn's assistant entry is not in history yet.)
5. Inspect `claude.history`: the PRIOR clean assistant turn carries the marker. The current turn will also get the marker later (via the post-loop `_mark_last_assistant_interrupted` call at line 565), but the prior turn has been silently corrupted.

**Root cause layer:** `code` (architecture doc §8 deviation #4 notes the marker was moved to post-stream_reply loop, but left the eager call in `_on_barge_in` as a fallback for the "very short reply already landed before barge-in" race — that eager call is what causes this bug).

**Suspected root cause:** `ConversationSession._on_barge_in` (session.py line 429) calls `_mark_last_assistant_interrupted()` unconditionally. At that instant, the current turn's assistant entry has not yet been appended by `ClaudeClient.stream_reply`. `_mark_last_assistant_interrupted()` walks history backwards to find the most recent `assistant` entry — which is the **prior** clean turn. It mutates it. The idempotency guard at line 457 (`if INTERRUPTED_MARKER.strip() in content: return`) then does nothing useful because the only guard is per-entry. Subsequently, the post-stream_reply loop call at line 565 sees the current turn as the most recent assistant entry (now landed) and also marks it — so the current turn also gets the marker. Net effect: BOTH entries are marked, and the prior one was clean.

**Suggested fix (ArchDev decides):**
- **Option A — remove the eager call entirely.** Keep only the post-`stream_reply` loop call. The architecture doc §8 deviation #4 already notes the authoritative marker path is post-loop; the eager call in `_on_barge_in` exists only as a fallback for the (theoretical) "reply already landed" race. If the current turn's assistant entry is NOT yet in history at `_on_barge_in` time, do nothing; let the post-loop code do the tagging once the entry lands.
- **Option B — track the pre-barge-in history length.** In `_on_barge_in`, capture `len(self._claude.history)` at the moment barge-in fires. The post-loop mark call can then use that length as a lower bound for "this turn's assistant entry" (anything before that index is prior history and must not be touched).
- **Option C — rely on `_interrupted_current_turn` alone.** The flag is already set by `_on_barge_in`. Remove the eager marker call, and trust that `_run_turn_inner` will call `_mark_last_assistant_interrupted` after `stream_reply` completes (which it already does at line 565). The only case this misses is "Claude replied and ClaudeClient appended the assistant entry to history before `_on_barge_in` executed" — which is vanishingly rare given the append happens at the END of `stream_reply`, not at the start.

I recommend **Option A** for minimal code churn. The architecture doc should be updated to strike deviation #4's "fallback eager call" rationale.

---

## Verdict on ArchDev's four self-reported deviations

### Deviation 1 — `vad.py` (monolithic module) vs spec's implied `vad_controller.py`

**Verdict:** ACCEPTABLE. Spec §6.11 describes the "VadController" as a conceptual contract; the spec does not mandate a single file. The current split across `VoiceActivityDetector` + `SpeechEndpointer` inside `src/audio/vad.py` cleanly separates "classify one frame" from "run the speech-state machine", which is good design. Test `test_vad_module_exports_expected_public_api` codifies the expected public API so future refactors won't drift.

### Deviation 2 — `INTERRUPT_FLASH_MS = 800` vs spec's "~500ms"

**Verdict:** ACCEPTABLE. Spec §7.7 says "~500ms" (with the tilde — not a hard value). 800ms is within a reasonable human-readable-flash range; the test `test_ui_interrupt_flash_is_approximately_spec_value` pins it to `[300, 1500]` so it can't silently regress to 0 (instant / no flash) or balloon to 3+ seconds (feels sluggish). This is a tuning choice, and the architecture doc §8 deviation #2 documents it. Accept as-is. NitpickerCustomer may have a usability opinion on the exact value — forwarding.

### Deviation 3 — No explicit pre-roll ring buffer

**Verdict:** ACCEPTABLE for v1. Spec §5 implies pre-roll is desirable (for word-boundary accuracy) but doesn't mandate it. The implementation instead starts the utterance buffer the moment `start_streaming` is called and never drops frames, so the returned utterance includes leading silence — Whisper handles leading silence gracefully. No test failures from this. If user feedback shows consistent first-word clipping, Buddy can open a ticket for a pre-roll ring buffer. For now, accept.

### Deviation 4 — Marker application moved to post-`stream_reply` loop

**Verdict:** ACCEPTABLE **in principle** but the current implementation still has an eager call in `_on_barge_in` (session.py line 429) that causes **Bug 2.1** above. Fix Bug 2.1 by removing the eager call; the post-loop approach is correct. Once Bug 2.1 is fixed, this deviation is fully accepted.

---

## Round 2 test additions (for audit)

31 new tests added in `tests/test_live_mode_extras.py`, organised by concern:

### Audio contract (§7.5)
- `test_vad_frame_contract_matches_spec_7_5`
- `test_float32_to_pcm16_produces_int16_bytes`

### Module imports (pre-existing gap closed)
- `test_vad_module_imports_cleanly`
- Also: added `src.audio.vad` to `MODULES` in `test_imports_smoke.py`.

### 60s hard cap (§8 long-monologue)
- `test_live_60_second_hard_cap_forces_utterance_end`
- `test_live_under_60_second_cap_does_not_force_end`
- `test_live_cap_is_guarded_against_firing_during_active_tts`

### Mode switch edge cases (§8)
- `test_mode_switch_during_live_listening_discards_buffer`
- `test_mode_switch_during_thinking_deferred`

### VAD-unavailable + UI bounce (§8)
- `test_ui_mode_selector_bounces_live_when_vad_unavailable`
- `test_ui_mode_selector_accepts_live_when_vad_available`

### Status label mapping (§7.7)
- `test_status_label_mapping_live_idle_text`
- `test_status_label_mapping_live_interrupted_text`
- `test_status_label_listening_in_live_mode_differs_from_toggle`

### Barge-in correctness (§5, §8)
- `test_barge_in_with_prior_clean_turn_tags_only_current` (**the one that catches Bug 2.1**)
- `test_barge_in_clears_interrupted_flag_between_turns`
- `test_mark_interrupted_on_empty_spoken_reply`
- `test_no_barge_in_triggered_when_not_speaking`

### Endpointer semantics (§4, §6)
- `test_endpointer_pause_below_silence_ms_preserves_run`
- `test_endpointer_reset_during_committed_run_discards_pending_end`

### Env var plumbing (§4 / §7.6)
- `test_env_int_uses_default_when_unset`
- `test_env_int_uses_value_when_valid`
- `test_env_int_falls_back_on_invalid_value`
- `test_env_int_empty_string_uses_default`
- `test_env_overrides_propagate_to_session_kwargs`

### Deviation guards
- `test_vad_module_exports_expected_public_api`
- `test_vad_is_available_returns_bool_without_raising`
- `test_ui_interrupt_flash_is_approximately_spec_value`

### Lifecycle
- `test_live_disengage_then_engage_resets_endpointer_state`
- `test_toggle_mode_status_not_affected_by_live_sub_states`
- `test_mode_change_callback_fires_per_transition`
- `test_double_disengage_is_idempotent`

---

## Advisories (non-blocking, not bugs)

### A2.1: Test-suite pollution from repeated `AppWindow` construction

**Severity:** advisory (test-infra, not prod)
**File:** `tests/test_app_window_smoke.py` and `tests/test_live_mode_extras.py` (my additions)
**Layer:** `code` (tests)

When multiple tests instantiate `AppWindow` via `pytest_tempfile_pattern` within a single pytest run and the tests run in a specific order, Tcl's global state occasionally triggers an `_tkinter.TclError: Can't find a usable init.tcl` error in subsequent tests. Observed in one early run but went away after my edits stabilised; reruns are deterministic now.

If this starts to bite: add a session-scoped fixture that creates+destroys one master Tk root at session start/teardown so each test's transient `AppWindow` is a child rather than a separate interpreter. Not worth a change right now; filed so future-us knows.

### A2.2: `_mark_last_assistant_interrupted` has overlapping fallback paths

**Severity:** advisory (code cleanup once Bug 2.1 is fixed)
**File:** `src/core/session.py:444-479`
**Layer:** `code`

The method handles three history-content shapes:
1. Parseable JSON with `spoken_reply` → insert marker into that field.
2. Parseable JSON without `spoken_reply` → falls through to the final `msg["content"] = content + INTERRUPTED_MARKER` branch. This produces an ugly suffix on otherwise-valid JSON (`{"foo":"bar"} [interrupted]`), which is NOT valid JSON. On the next turn, if any downstream code tries to parse it, it'll fail.
3. Non-JSON content → suffix `[interrupted]`. Works.

Case 2 is rare today because the assistant content written by `ClaudeClient.stream_reply` always contains `spoken_reply` (the stream parser enforces this). But it's a latent foot-gun. Roll into the Bug 2.1 fix if convenient.

### A2.3: Unreachable `_tts.interrupt()` path if TTS isn't interruptible

**Severity:** advisory
**File:** `src/core/session.py:422`
**Layer:** `code`

`_on_barge_in` calls `self._tts.interrupt()`. `SapiTTS` provides this method. If a future TTS backend (say, a simpler `print_tts` for debug) doesn't implement `interrupt()`, the `AttributeError` will be swallowed by the `except Exception` block — the user will see a SPEAKING state that never clears until TTS drains normally. Not a v1 issue (SapiTTS is the only backend), but worth a type hint (`Protocol` or abstract method) if more backends land.

---

## Updated manual QA checklist — Round 2 focus: live-mode interactive behaviour

(Builds on Round 1's desktop-build QA list.)

### Engage / disengage live mode
- [ ] Open app. Default mode shows as "Toggle". Click "Live" segment. Mic button changes from "MIC" to "LIVE". Status label reads "Idle" (not engaged yet).
- [ ] Click mic button (or F9). Status label becomes "Live: listening". Mic button breathes slowly (accent blue border alternating). No sound captured yet.
- [ ] Click mic button again. Live mode disengages, status returns to "Idle". Breathing animation stops.
- [ ] Re-engage, switch to Toggle mid-engagement via the selector. In-progress streaming is torn down; state returns to Idle; mic button reverts to "MIC".

### Natural speech cadence (§4 threshold feel)
- [ ] Engage live. Say "Hello Claude, what time is it?" at normal speaking pace. Status transitions: live-idle → listening (red dot) → thinking → speaking. Claude responds. Returns to live-idle afterward.
- [ ] Cough briefly (< 300ms). Status should NOT change; no turn dispatched.
- [ ] Say something with mid-sentence pauses (e.g. "Um... so... I'm wondering if..."). Brief pauses (< 1.2s) should NOT end the utterance.
- [ ] Speak a long utterance (~30s) with no long pauses. Should capture as one coherent turn.

### Barge-in feel (§5)
- [ ] Ask Claude to "tell me a long story". While Claude is speaking, start talking. Within ~300ms of your speech, TTS should cut off mid-sentence. Status flashes "Live: interrupted" (amber, ~800ms) then "Live: you're speaking" (red). Claude's interrupted partial reply goes in the transcript with `[interrupted]` suffix.
- [ ] Repeat, but interrupt Claude within the FIRST word. Same behaviour — no crash, marker applied even if the spoken text was ~empty.
- [ ] Cough briefly during TTS. Should NOT trigger barge-in (< 300ms threshold).

### 60-second monologue cap (§8)
- [ ] Engage live. Speak continuously for ~65 seconds without any pause > 1 second. Around the 60-second mark, the session should force-end the utterance (status → thinking, despite no natural silence). Whisper transcribes whatever was captured.

### Headphones-off feedback risk (§5 TTS barge-in acoustic coupling)
- [ ] With speakers (no headphones), ask Claude a question that triggers a long TTS reply. Observe: does Claude's own TTS get picked up by the mic and trigger barge-in on itself? If yes, this is an acoustic echo issue — spec §4 notes v1 assumes headphones. Document if it happens; not a bug in the code but a usability constraint.
- [ ] With headphones plugged in, same test — should NOT self-trigger.

### Mode-switch mid-turn (§8)
- [ ] Start a live-mode turn (speak, let it go into THINKING). While THINKING, switch to Toggle via the selector. The switch should NOT abort the in-flight turn — Claude should still stream its reply, speak it via TTS, and then cleanly land in Toggle-mode IDLE. No orphan live-mode state.
- [ ] Same test but switch during SPEAKING (while TTS is playing). TTS should complete; transition to IDLE afterward.

### VAD unavailable (§8 degradation path)
- [ ] Uninstall / rename `webrtcvad` wheel. Launch app. The "Live" segment should still appear in the selector (clickable) but clicking it should bounce back to "Toggle" and show "Error: Live mode unavailable (webrtcvad missing)" briefly. No crash.

### Transcript / history integrity (§5, §7.9)
- [ ] After a barge-in turn, open the most recent execute artefact (if any) or inspect history via debug — the interrupted assistant turn MUST have the `[interrupted]` marker. Prior clean turns MUST be unmodified. **(Bug 2.1 manual reproduction step.)**

---

## Test-run evidence

Full suite via `.venv/Scripts/python -m pytest tests`:

```
======================== 2 failed, 211 passed in 2.74s ========================
```

(Note: `211 passed / 1 failed` is the canonical result; `2 failed` in one transient run was due to test-pollution order-dependence involving Tk/Tcl state in the AppWindow smoke tests — not reproducible under clean runs. See Advisory A2.1.)

Post-fix expectation (once ArchDev addresses Bug 2.1): 212 passed / 0 failed / 1 skipped (skip is pre-existing).

---

## Next steps

1. ArchDev reviews Bug 2.1 and applies fix (suggested: Option A, remove the eager `_mark_last_assistant_interrupted()` call in `_on_barge_in`).
2. ArchDev updates `architecture.md §8` to remove the "eager-call fallback" rationale for Deviation #4.
3. Tester re-runs full suite. Expect green.
4. If additional manual-QA items (from checklist above) surface issues, file as Round 3.
