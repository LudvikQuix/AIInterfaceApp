# Voice-Approvable Permission Prompts (with in-app fallback)

**Status:** Ready for ArchDev (SDK research locked 2026-04-20)
**Project:** AIInterfaceApp
**Parent spec:** `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\voice-claude\spec.md`
**Related:** `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\voice-claude\prompt-handoff\spec.md`
**Research:** `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\voice-claude\voice-approvals\sdk-research.md`
**Created:** 2026-04-20
**Planned with:** Buddy
**Owner:** Ludvík (ludvik@quix.io)

## 1. Summary

Voice Claude is only useful while the user stays in the voice loop. When the Claude Code harness behind the scenes raises a permission prompt (e.g. reading files outside the working directory, invoking a new tool, editing a file), today that prompt only accepts input in the host harness — it is not surfaced in the Voice Claude window at all, and the session silently stalls until the user realises no reply is coming, abandons voice mode, finds the host harness, and clicks Allow. That is a hard product-stop for a hands-free tool.

This feature closes the gap. Voice Claude detects pending permission requests from the Agent SDK, speaks them to the user via TTS, listens for an unambiguous approval or denial phrase, and passes the decision back so the underlying tool call proceeds or aborts. A fallback banner renders inside the Voice Claude window with `Approve` / `Deny` buttons and `A` / `D` / `Escape` hotkeys, so when voice fails (mis-transcription, ambient noise, ambiguity) the user still never has to leave the window. Scope choices (one-shot / session / persistent) are exposed through both surfaces. A new `AWAITING_APPROVAL` status sits distinct from the existing amber "Awaiting confirmation" (which is about the user's *own* execute-it confirmation, not the tool-call approval), and the state machine and Live Mode VAD behaviour are extended cleanly around it.

## 2. Goals

- Detect when the Claude Agent SDK has an active permission prompt waiting on a decision.
- Speak the prompt via TTS — what is being requested, on what path/tool — in the calm-listener persona.
- Accept a small set of explicit approval / denial voice phrases. Refuse vague assent.
- Pass the decision back to the SDK so the in-flight tool call proceeds or aborts cleanly.
- Render the pending approval inside the Voice Claude window as a fallback (banner + buttons + hotkeys) so voice failures are always recoverable without leaving the window.
- Expose scope (one-shot / session / persistent) through both voice and UI.
- Integrate cleanly with Live Mode: a pending approval must interrupt any in-flight TTS, suspend the VAD barge-in path while awaiting approval, and never race with the existing `execute-it` confirm flow.
- Preserve the JARVIS aesthetic (see `src/ui/app_window.py` design tokens): the approval surface reuses the existing amber ("pause and read") colour language and the existing flash-lock mechanism.
- Degrade gracefully: if the SDK exposes no hook for live permission prompts, the app falls back to a pre-approve-via-settings.json mode with a visible warning banner — the user never silently waits on a decision the app can't surface.

## 3. Non-goals

- **Not** changing the underlying Claude Code permission model itself (what triggers a prompt, what granularity it operates at, what `settings.json` fields mean). We only surface its decisions.
- **Not** auto-approving prompts without user input. Every prompt reaches the user; even the "always approve this tool" scope requires one explicit user-spoken decision to establish it for that session.
- **Not** fixing intermittent TTS dropouts (tracked separately in backlog).
- **Not** tuning VAD end-of-utterance sensitivity (tracked separately in backlog).
- **Not** a full tool-use UX — this spec only covers the permission-gate moment. Tool output streaming / visualisation in the Voice Claude transcript is a separate feature.
- **Not** multi-approval batching-by-default. Multiple prompts are queued and handled serially in v1; batch-approve is §8 Q-future.
- **Not** a new voice grammar engine. Phrases are fixed, hard-coded, and matched by simple substring / regex on the STT transcript in the approval-listening state (see §4.3).
- **Not** configurability of the grammar in v1. Power users get one fixed list (see §4.3); a settings panel is v2.
- **Not** changing the existing `"execute it"` two-turn handshake (parent spec §5, §7.3). The approval feature runs orthogonally and never hijacks that handshake.

## 4. User stories / scenarios

1. **Happy path — voice approve (Toggle mode).** User is mid-session. Claude Code decides to read a file outside the working directory. The underlying permission prompt fires. Voice Claude detects it, interrupts any in-flight TTS cleanly, flips status to "Awaiting approval" (amber), and speaks "Claude wants to read `C:\repos\Other\notes.md`. Approve, or deny?" A banner appears above the transcript with the same text and `[ Approve ]` / `[ Deny ]` buttons. User says "approve". STT matches, decision posted back, banner clears, status returns to SPEAKING / THINKING as the reply resumes.

2. **Happy path — voice approve (Live mode).** Same as above but in Live mode. TTS interrupt stops playback; the VAD barge-in path is suspended for the duration of the approval (so the user doesn't accidentally trigger barge-in by speaking their approval phrase). On "approve", the session returns to `LIVE_IDLE` → `SPEAKING` naturally.

3. **Voice deny.** User says "deny". Decision posted back; Claude Code aborts the tool call. Claude's next turn (in spoken_reply) acknowledges the denial ("Understood — I'll work without that."). No files were read.

4. **Scope — session-wide.** User says "approve for session". Decision posted back with session scope; the SDK remembers it for the rest of the process lifetime. Subsequent identical tool requests are not re-surfaced. Transcript shows `[permission granted: Read C:\repos\Other\notes.md (session)]`.

5. **Scope — persistent (write to settings.json).** User says "always approve". Decision posted back with persistent scope; the SDK (or app, pending research — see §5.1) writes the rule into the appropriate `settings.json`. Subsequent runs of the app honour it. Transcript shows `[permission granted: Read C:\repos\Other\notes.md (persistent)]`.

6. **Mis-transcription — user retries voice.** User says "aprrove" or "approve it" (mispronounced / trailing word). STT produces garbled text. The session does not match any approval phrase. Status stays "Awaiting approval"; TTS says "I didn't catch that — approve, or deny?" The banner remains. User retries, matches, decision posted.

7. **Mis-transcription — user falls back to button.** After a second failed voice attempt (the app retries once and then stops retrying), the user clicks `Approve` (or presses `A`). Decision posted; banner clears.

8. **Keyboard fallback.** Without speaking, user presses `A` to approve / `D` to deny / `Escape` to deny. Same outcome as voice.

9. **Ambient noise / false trigger refusal.** In Live mode, the approval-listening state deliberately disables barge-in. If the user coughs during the TTS prompt, nothing fires. The user must speak a recognised phrase to approve, otherwise the state persists.

10. **Multiple prompts stacked.** Claude Code requests three permissions in quick succession (e.g. reading three files). They are queued; Voice Claude handles them serially, one full TTS-prompt/listen cycle per item. The banner shows "(2 of 3)" in its header so the user knows more are coming.

11. **App close while pending.** User closes the Voice Claude window while an approval is pending. The app sends a `deny` to the SDK on shutdown (safe default), then exits. No hung subprocess; no lingering prompt.

12. **Timeout.** User neither approves nor denies within the configured window (default `60s`). TTS re-prompts once ("Still waiting — approve, or deny?") and extends the window by another `60s`. If a second full timeout elapses, the app **denies by default**, surfaces a status warning "Approval timed out — denied", and Claude Code's tool call aborts. The user can then talk to Claude normally and retry intent if they meant to approve.

13. **Graceful degradation — SDK doesn't expose live prompts.** (Pending research outcome, §5.1.) If the research reveals that the Agent SDK has no callback surface for mid-stream permission prompts, the app enters "pre-approve" mode: it documents and provides a one-click UI for common tool allowances (Read, Write, Bash) via a pre-seeded `settings.json` template. A persistent warning banner surfaces at the top of the window: "Live approval unavailable — pre-approve tools in Settings to run this session." Voice Claude still works; it just can't interactively approve.

14. **Live Mode — user speaking when prompt arrives.** The user is mid-utterance (VAD has detected speech start, waiting for end-of-utterance). A permission prompt fires from the SDK. The app does NOT cut the user off mid-sentence; it finishes consuming the utterance (the endpointer reports `SpeechEnd` as normal, the turn dispatches). The approval prompt queues and fires *after* that turn completes its `TurnDone` (or after `ParseError` / error surfaces). Rationale: the tool prompt came from Claude's in-flight reply; interrupting the user's next turn to surface it would make the user re-speak. This behaviour is specced explicitly in §5.3.

## 5. Proposed design

### 5.1 SDK permission-prompt surface — **LOCKED: optimistic path (can_use_tool callback)**

Research landed 2026-04-20 (full findings in `sdk-research.md`). The Agent SDK exposes `ClaudeAgentOptions.can_use_tool` — an async callback fired at tool-invocation time that receives the request and returns an allow/deny decision, with optional scope persistence via the return payload. All pessimistic-path scaffolding in earlier drafts is discarded; §6.8 (pre-approve settings dialog) is **not built in v1**.

**Signature:**

```python
CanUseTool = Callable[
    [str, dict[str, Any], ToolPermissionContext],
    Awaitable[PermissionResult],
]
```

- `tool_name: str` — `"Bash"` / `"Read"` / `"Write"` / etc.
- `input: dict` — tool arguments. The allow response may mutate them (`updated_input`); v1 does not use this.
- `context: ToolPermissionContext` — carries `suggestions`, `tool_use_id`, `agent_id`.

**Decision is the return value.** Two dataclasses:

```python
PermissionResultAllow(
    behavior="allow",
    updated_input=None,                      # v1: leave args unchanged
    updated_permissions=[...] | None,        # v1: used for session/persistent scope
)

PermissionResultDeny(
    behavior="deny",
    message="User denied via Voice Claude",
    interrupt=False,                         # let Claude adapt in spoken_reply
)
```

**Scope persistence is SDK-native — Voice Claude never writes `settings.json` by hand.** The `updated_permissions: list[PermissionUpdate]` field carries rule mutations; `destination` is one of `"session"` (in-memory, process lifetime), `"userSettings"` (`~/.claude/settings.json`), `"projectSettings"` (`.claude/settings.json` under CWD), or `"localSettings"` (`.claude/settings.local.json`, uncommitted). Voice Claude's scope grammar maps:

| Voice phrase           | `updated_permissions`                                             |
|------------------------|-------------------------------------------------------------------|
| `approve`              | `None` (omit)                                                     |
| `approve for session`  | `[PermissionUpdate(type="addRules", destination="session", rules=[...])]`       |
| `always approve`       | `[PermissionUpdate(type="addRules", destination="userSettings", rules=[...])]`  |

**Why `userSettings` for "always":** Voice Claude's conversations aren't bound to any single project (the SDK runs in Voice Claude's own cwd, not the user's dev project). `projectSettings` would land rules in Voice Claude's own repo — wrong scope. `localSettings` is per-directory and uncommitted; same problem. Only `userSettings` matches the semantic "everywhere, forever".

**Wiring.** In `src/llm/claude_client.py`'s `_default_client_factory`, pass `can_use_tool=approval_gate.can_use_tool` into `ClaudeAgentOptions` when an `ApprovalGate` is wired. The callback method shape lives on the gate (see §7.4). The SDK auto-enables `--permission-prompt-tool "stdio"` when this is set; we don't pass the flag manually.

**`permission_mode`.** Voice Claude uses the default (`"default"`) so the callback fires on dangerous tools. The SDK exposes runtime change via `await client.set_permission_mode(mode)` — not used v1; worth noting for a future "trust this session" affordance.

**Timing constraint.** The async callback must return within a single event-loop iteration. Awaiting on an `asyncio.Event` / `asyncio.Future` that the session thread resolves is the supported pattern; matches the existing thread-bridge already in `claude_client.py`. See §7.4 for the exact gate contract.

**Prerequisite: `allowed_tools` must be non-empty.** Currently `src/llm/claude_client.py` passes `allowed_tools=[]`, so the callback never fires. The feature ships as activated scaffolding in v1 — the gate, grammar, UI, transcript integration, callbacks all land — but `allowed_tools` remains `[]` (per parent spec §1.1 — the main chat is pure conversation). The moment tools are opened in any future iteration (e.g., letting Claude read a local context file), the feature is live with no further wiring. See §5.10 and §8 Q1.

### 5.2 Where this lives in the pipeline

A new orchestration surface: `src/core/approvals.py`. Not a free module — it's owned by `ConversationSession` and lives on the same worker thread as the turn loop. It holds:

- A thread-safe `ApprovalRequest` channel (the SDK callback — or the post-hoc detector — posts requests here).
- A small state machine (see §5.3) that processes one request at a time.
- The voice-phrase matcher.
- The timeout / re-prompt scheduler.
- The decision channel back to the SDK callback (one decision per request).

The module is small (target ~200 LOC). Pure logic — no I/O, no Tk calls, no SDK types in the public interface. It communicates with the session via existing callback shapes (`SessionCallbacks`) plus two new callbacks (§7.1).

ClaudeClient (`src/llm/claude_client.py`) gains a new optional constructor arg `approval_gate: ApprovalGate | None = None`. When wired, its `_default_client_factory` passes the gate's `can_use_tool` bound method (or the TBD-equivalent) into `ClaudeAgentOptions`. Otherwise the client behaves exactly as today (back-compat for tests that construct a bare `ClaudeClient`).

### 5.3 Status state machine extension

**Lock: add a new `Status.AWAITING_APPROVAL` value**, distinct from `Status.LIVE_INTERRUPTED` (barge-in flash) and distinct from the orthogonal `pending_confirm` flag (which drives the existing amber "Awaiting confirmation" UI for the execute-it handshake). The new value lives alongside the existing `Status` enum in `src/core/session.py`:

```python
class Status(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    ERROR = "error"
    LIVE_IDLE = "live_idle"
    LIVE_INTERRUPTED = "live_interrupted"
    AWAITING_APPROVAL = "awaiting_approval"   # NEW
```

Why a separate status value (not an orthogonal boolean like `pending_confirm`):

- It has a distinct audio (TTS prompt) and listening posture (approval-phrase grammar, not free-form STT).
- It blocks the rest of the conversation — the session cannot move to `SPEAKING` / `LIVE_IDLE` until resolved.
- The UI needs a distinct banner rendering (not just a badge), so a dedicated status makes the render branching cleaner.
- The existing `pending_confirm` is deliberately orthogonal so it can overlay IDLE or LIVE_IDLE; approval is not orthogonal — it is the primary state.

**Entry transitions:**

- `THINKING → AWAITING_APPROVAL`: the most common path. Claude's reply has dispatched a tool call mid-turn; the SDK callback fires while we're still waiting for the first `SpokenDelta`. The session interrupts nothing (there is no TTS yet), transitions to `AWAITING_APPROVAL`, speaks the prompt, enters approval-listening.
- `SPEAKING → AWAITING_APPROVAL`: also possible — Claude streams some spoken_reply, then decides to use a tool mid-stream. The session calls `tts.interrupt()` to stop the in-flight TTS, transitions to `AWAITING_APPROVAL`, speaks the approval prompt. **This path reuses the barge-in TTS-interrupt plumbing already in `SapiTTS.interrupt()` — no new teardown code.**
- `LIVE_IDLE → AWAITING_APPROVAL`: rare but possible if a tool call somehow fires during an idle moment (shouldn't happen in the current architecture since the SDK only fires tool calls during an active turn, but defensively handled). Transitions directly.
- `IDLE → AWAITING_APPROVAL`: same rare case in Toggle mode.

**Exit transitions:**

- On voice or UI approve: `AWAITING_APPROVAL → THINKING` (Claude's reply resumes; we wait for the next delta). If the turn had already emitted some spoken_reply before the interrupt, we do NOT re-speak it; Claude continues from where it was.
- On voice or UI deny: `AWAITING_APPROVAL → THINKING`. The denial is returned to the SDK; Claude's in-flight reply will handle it (typically by acknowledging and adapting, per the system prompt's tool-disabled guidance — in practice the SDK aborts the tool call and Claude emits a spoken_reply acknowledging the lack of access).
- On timeout (default deny): same as deny.
- On app shutdown while pending: the session posts a `deny` before teardown (safety default).

**Interaction with Live Mode VAD:**

While in `AWAITING_APPROVAL`, the session suspends the barge-in path (`_speaking_active = False`), and the endpointer remains armed for *approval listening only* (see §5.3.1). VAD `BargeIn` events are ignored; `SpeechStart` / `SpeechEnd` events during approval listening feed a separate turn worker that runs STT on the utterance and matches against the approval phrase grammar — it does NOT dispatch as a normal Claude turn. This gives us clean separation: approval listening is structured recognition, not open-ended conversation.

In **Toggle Mode**, the user must click the mic (or press F9) to speak the approval phrase — same semantics as a normal toggle turn. The worker receives the audio, STT-transcribes, matches against the approval grammar, posts decision. If no phrase matches, the turn is discarded (no normal Claude call happens) and TTS re-prompts once.

**User speaking when prompt arrives (Live Mode):** if the user is mid-utterance (`LISTENING` in Live mode) when the approval request posts, we do NOT interrupt the user. The request sits in the approval queue. The current utterance completes normally (`SpeechEnd` fires, turn dispatches, STT runs, Claude query fires). The `AWAITING_APPROVAL` transition happens after the turn's own `TurnDone` / `ParseError` resolves — i.e., in the session's `_run_turn_inner` epilogue, after `_return_to_mode_idle` would have fired, the session checks the approval queue and enters `AWAITING_APPROVAL` if anything's there. This is specced in §5.6.

#### 5.3.1 Approval-listening state specifics

- TTS for the approval prompt is flushed via the same `SapiTTS.speak()` pipeline as normal replies. It queues behind any in-flight interrupt.
- After TTS finishes (or immediately in Toggle mode once entered), the session opens an approval-listening window:
  - **Live mode:** endpointer remains armed at the normal thresholds (300ms min, 1200ms silence); no barge-in. Any completed utterance is STT-transcribed and fed to the approval matcher.
  - **Toggle mode:** the user clicks the mic; the existing `_stop_recording_and_dispatch` path is reused but the per-turn worker branches to the approval matcher instead of calling ClaudeClient.
- Matcher result paths:
  - **Unambiguous approve** → post decision, exit `AWAITING_APPROVAL`.
  - **Unambiguous deny** → post decision, exit.
  - **Unambiguous approve-with-scope** ("approve for session" / "always approve") → post decision with scope, exit.
  - **No match** → decrement retry counter; if retries remain, TTS says "I didn't catch that — approve, or deny?" and re-enters listening. If retries exhausted (default: 1 retry, so 2 total attempts), stay in `AWAITING_APPROVAL`, stop retrying voice, surface a persistent banner hint "Voice didn't catch it — use the buttons" and wait for UI / keyboard decision or timeout.
- UI is always active during `AWAITING_APPROVAL`: the banner with `Approve` / `Deny` / scope controls is visible and keyboard-responsive from the moment the state entered. The voice flow runs alongside it.

### 5.4 Fallback UI — **lock: status-row banner above the transcript**

**Lock: a status-row banner below the mic/status widgets and above the transcript in the left pane.** The banner replaces the transcript-divider row (`divider` at `left.grid(row=4, …)` in `src/ui/app_window.py`) for the duration of `AWAITING_APPROVAL`, then hides (divider returns) on exit.

**Why this placement over the alternatives:**

- **Modal overlay (rejected).** Would block the window entirely until resolved, violating the JARVIS "never leave the window" goal (ironically — we chose voice-approval precisely because modals elsewhere are the problem). It also fights the existing flash-lock mechanism in `_render_status`; we'd be introducing a parallel blocking UI layer.
- **Persistent side panel in the right column (rejected).** The right column carries the brief and generated-prompt artifacts. Inserting approval UI there would crowd those artifacts and create layout reflow pain. Those panes are the product; they should not yield space to transient controls.
- **In-line prompt-pane takeover (rejected).** Replacing the prompt pane with the approval UI hides the generated prompt at exactly the moment the user might want to glance at it (to decide whether to approve). Also reverses the visual semantics — the prompt pane is a *thing the user is building*, not a place for interruptions.
- **Status-row banner (chosen).** Sits exactly where the user's eye already looks for status. Inherits the amber colour language from `pending_confirm`'s "Awaiting confirmation" amber (same `AMBER = "#d29922"` from the design tokens) so the aesthetic is consistent. Small enough not to occlude the transcript; prominent enough to read. Its placement (left pane, above transcript) also keeps it above the fold on all reasonable window sizes (the min window size is `960x640`).

**Banner structure (visual):**

```
╭─────────────────────────────────────────────────────────╮
│  APPROVAL REQUEST                             (2 of 3)  │
│                                                          │
│  Claude wants to Read                                    │
│    C:\repos\Other\notes.md                               │
│                                                          │
│  [ Approve (A) ]  [ Deny (D) ]  ▸ Scope: [one-shot ▾]   │
╰─────────────────────────────────────────────────────────╯
```

**Widget details (in `src/ui/app_window.py`):**

- A new `CTkFrame` `self.approval_banner` (hidden by default; only grid'd during `AWAITING_APPROVAL`).
- Amber `border_color=AMBER`, `border_width=2` — matches the prompt-pane pending_confirm border treatment exactly.
- Uses `BG_SURFACE` fill (same as the other panes) for visual continuity.
- Title row: "APPROVAL REQUEST" in `_font_ui_sm_b` (small caps style already used for pane headers), with a right-aligned `(N of M)` counter when the queue depth > 1 (suppressed for single requests).
- Body row: the request text in `_font_ui_md`. Format: `Claude wants to <action> <target>` (e.g., "Claude wants to Read `C:\repos\Other\notes.md`"). The target is shown monospace (`_font_pane`) on its own line if it's a path, inline otherwise.
- Button row:
  - `Approve (A)` — `CTkButton`, accent fg, bold; `A` hotkey calls its command.
  - `Deny (D)` — `CTkButton`, muted fg; `D` hotkey calls its command.
  - Scope dropdown (`CTkOptionMenu`) values: `one-shot`, `for session`, `always`. Default `one-shot`. Reuses `BG_SURFACE_HI` / `ACCENT` tokens. Clicking Approve applies the selected scope; Deny ignores the scope (always one-shot).
- Banner is aria-ish keyboard-responsive: `self.bind("<Key-a>", …)`, `<Key-A>`, `<Key-d>`, `<Key-D>`, `<Escape>`. `Escape` denies. Only bound when the banner is live; unbound on exit so normal typing never accidentally approves.

**Flash-lock interaction.** The existing flash-lock (`_flash_until_ms` in `app_window.py`) is for short transient flashes (Filed-under, handoff failures, barge-in). It is NOT used for `AWAITING_APPROVAL`; instead, `_render_status` gains a new branch that pins the status label to "Awaiting approval" (amber) for the duration and leaves the banner to do the heavy lifting. This avoids timer races.

**Status label mapping:**

- `AWAITING_APPROVAL` → "Awaiting approval" (amber dot, amber text, no pulse). The banner below carries the request detail.

**Mic button state during `AWAITING_APPROVAL`:**

- **Toggle mode:** button is enabled and clicking it starts a recording; the recording is routed to the approval matcher, not the Claude client. Button text stays "MIC"; border colour is amber during this state so the user understands a click means "say approval", not "start normal turn".
- **Live mode:** button stays in its engaged visual (`live_engaged` breathing pulse). Clicking it disengages Live mode as usual — which also resolves the approval as an implicit deny (user is abandoning this session flow), see §5.6.

### 5.5 Voice grammar — **locked**

**Lock: a small fixed phrase list, no prefix word required, with an explicit "uncertain assent is not approval" rule.** No user-configurable grammar in v1.

Rationale. The parent spec already uses plain verbs for execute intent ("yes", "do it", "ship it"), detected by the model itself from context. But *approval* is a one-shot matcher running outside the LLM — we can't afford ambiguity, and we specifically said we want to "guard against accidental approval: require a clear explicit phrase; do not approve on vague assent". So the grammar is stricter than normal conversational intent detection.

**Phrase list (the only matches that count):**

| Intent | Accepted phrases |
|---|---|
| Approve (one-shot) | `approve`, `allow`, `grant`, `grant it`, `approved`, `allow it`, `go ahead with that` |
| Approve (session) | `approve for session`, `allow for session`, `approve for this session`, `allow for the session`, `allow for now` |
| Approve (persistent) | `always approve`, `approve always`, `allow always`, `always allow`, `approve this tool`, `always approve this` |
| Deny | `deny`, `cancel`, `reject`, `decline`, `no deny`, `deny it`, `skip it` |

**Phrases deliberately NOT accepted:**

- **Bare `yes` / `no` / `ok` / `sure`.** Too ambiguous — the user could be responding to themselves mid-thought or to something outside the session. This is the load-bearing accidental-approval guard. The parent spec's execute-handshake does accept "yes" because it's mediated by Claude's intent detection on a full turn's context; we have no such mediation here.
- **`right`, `go`, `do it`, `ship it`.** These appear in the execute grammar but are too easily spoken as conversational filler. Approval requires a word whose only common usage is granting/denying permission.
- **`let's do that`, `sounds good`, `seems fine`.** Conversational assent — explicitly excluded.

**No prefix word required ("Claude approve" / "approve please").** Considered and rejected. Requiring a prefix like "Claude approve" to disambiguate from content breaks the voice ergonomic — users would forget the prefix under pressure. The chosen phrases are rare enough in normal conversation that a false approval from conversational content is implausible, especially since:
  - The matcher only runs during `AWAITING_APPROVAL` (not always-on).
  - TTS speaks the prompt first, so the user is primed to respond in-grammar.

**Matcher implementation.** Case-insensitive substring / regex match on the STT transcript, checked in priority order: persistent scope phrases > session scope phrases > one-shot approve phrases > deny phrases. If the transcript matches both an approve phrase AND a deny phrase (e.g., "deny — wait, approve"), the matcher treats it as no match (retry). This is rare but a valid safety behaviour. See §7.3 for the exact matcher contract.

**First-attempt no-match behaviour.** The matcher gets one retry (TTS re-prompt + second listen). After two failed attempts the voice flow stops; the banner stays and the user uses buttons / keyboard. This caps the patience hole.

### 5.6 Scope options — **locked**

**Lock: bare "approve" defaults to `one-shot` (single tool call only).** The scope grammar (§5.5) is the only path to session or persistent scope. The UI dropdown mirrors this exactly.

Rationale. One-shot is the most conservative default and has the lowest blast radius if the STT mis-hears. Session-wide feels too-far-reaching from a single spoken word (the user says "approve" without realising it carries through the rest of the session, then is surprised when identical tool calls stop asking). Persistent-wide is even worse — a single mis-transcribed word could write a rule to disk that silently affects future sessions.

**Scope levels (aligned to the SDK's `PermissionUpdate.destination` values, per §5.1):**

- `one-shot` — return `PermissionResultAllow` with `updated_permissions=None`. Decision applies only to this exact tool-call request.
- `for session` — return `updated_permissions=[PermissionUpdate(destination="session", …)]`. The SDK remembers the rule for the remaining process lifetime; not persisted across app restarts.
- `persistent` — return `updated_permissions=[PermissionUpdate(destination="userSettings", …)]`. The SDK writes the rule into `~/.claude/settings.json`. Future runs honour it. (See §5.1 for why `userSettings` over `projectSettings` / `localSettings`.)

**UI scope dropdown** — default `one-shot`. Clicking `Approve` applies the currently-selected scope. Clicking `Deny` always uses one-shot (a denial with "session" or "persistent" scope would make no sense — the tool call isn't running, there's nothing to remember).

**Voice → scope mapping (one-to-one):**

- Bare "approve" / "allow" / "grant" → one-shot.
- "approve for session" / "allow for now" → session.
- "always approve" / "approve always" → persistent.

**No "deny for session" / "always deny" grammar in v1.** A denial is never cached; every new prompt of the same kind re-asks. Rationale: (a) denial is already the safe default (on timeout / abandon), so persistent denial adds nothing; (b) caching denials silently blocks future tool calls and is surprising; (c) the user can `Ctrl+C` / close the app if they want to hard-stop a session.

### 5.7 TTS behaviour

**When an approval prompt enters:**

1. If TTS is mid-playback (Status `SPEAKING`), call `SapiTTS.interrupt()`. This is the same call the Live Mode barge-in path uses (`src/tts/sapi_tts.py::interrupt`). It drains the speak queue, purges the SAPI engine, and the worker re-arms. This is safe to call from the orchestrator thread — no new teardown logic needed. Any spoken_reply text already flushed into the transcript stays visible; the approval banner renders below.
2. If TTS is not playing, proceed directly.
3. Compose the TTS line from the request metadata:
   - `{"tool": "Read", "target": "C:\\repos\\Other\\notes.md"}` → "Claude wants to Read `C:\\repos\\Other\\notes.md`. Approve, or deny?"
   - `{"tool": "Bash", "target": "git status"}` → "Claude wants to run Bash: `git status`. Approve, or deny?"
   - `{"tool": "Write", "target": "C:\\repos\\MyProject\\new_file.py"}` → "Claude wants to Write `C:\\repos\\MyProject\\new_file.py`. Approve, or deny?"
   - Generic fallback when the target is complex / long: "Claude wants to use the `<tool>` tool. Approve, or deny?"
4. Truncate `target` at 80 chars when spoken (full text stays in the UI banner). Beyond 80, TTS reads only the basename + ellipsis ("...notes.md").
5. TTS enqueues the line via `SapiTTS.speak()` as normal. No new SAPI flag.
6. In **Live mode**, `_speaking_active = False` (no barge-in on the TTS prompt itself — users hearing "…approve?" already have their VAD input primed).

**When the decision resolves (approve / deny / timeout):**

- Approve (voice): a short confirmatory TTS line — "Approved." Speech-synth ~400ms. Then transition to `THINKING` (Claude's in-flight reply resumes naturally). Rationale: the user needs audible confirmation that their voice was heard and the decision posted; silent return would feel like the app ignored them.
- Deny (voice): "Denied." Same pattern.
- Approve / Deny (UI button): no TTS acknowledgement — the button click is self-evident feedback. Rationale: don't speak over someone who's already clicking buttons.
- Timeout: TTS "Approval timed out. Denied by default." (full line even from UI-originated timeout, because the user may have walked away from the keyboard).

**Re-prompt TTS (no-match retry):** "I didn't catch that. Approve, or deny?" enqueued once only (retry budget = 1).

**Rationale on "interrupts in-flight reply":** yes, always. The permission blocks the reply anyway — continuing to speak the pre-permission spoken_reply while the user needs to decide is pointless noise. The interrupt is the right call.

### 5.8 History / transcript

**Lock: approval events land in the visible transcript as dim secondary lines, consistent with the existing YOU / CLAUDE styling but visually subordinate.** The user wants a record; they don't want approval lines to dominate the scroll.

**Format:**

```
YOU:  talk me through the approach to X
CLAUDE:  sure — let me read your notes first
        [permission granted: Read C:\repos\Other\notes.md (one-shot)]
CLAUDE:  the notes suggest…
```

**Details:**

- New transcript tag `speaker_system` configured with `foreground=TEXT_DIM` (from design tokens) and a leading indent (4 spaces via text prefix, since Tk `Text.tag_configure` doesn't cleanly do left-margin without a Tcl fight).
- Line prefix: `[permission granted: ...]` or `[permission denied: ...]` or `[permission timed out: ...]` with the tool + target in plain text.
- Scope suffix: `(one-shot)`, `(session)`, `(persistent)`. Always present for `granted` lines; omitted for `denied` / `timed out`.
- Bracketed to match the existing `[interrupted]` marker pattern used by barge-in (parent spec §7.10, `transcript.md` file layout). Visually in the same family.
- Added to `transcript.md` on execute (parent spec §7.10): the same markdown-formatted line is written into the exported transcript. Keeps the audit trail complete.

### 5.9 Error paths

- **SDK doesn't expose live prompts (pessimistic path, §5.1).** The app enters degraded mode on startup. A persistent warning banner appears at the top of the transcript: "Live approval unavailable — pre-approve tools in Settings to run this session." The banner has a `Settings` button that opens a minimal pre-approval dialog (tool toggles). Voice-approval still works for post-hoc "pre-approve Read always" style settings mutations, but not for mid-turn interception.
- **STT mis-hears approval phrase.** See §5.5 no-match path. TTS re-prompts once; if still no match, UI buttons are the expected next move. The banner shows a subtle hint "Voice didn't match — use the buttons" below the title row.
- **Multiple prompts stacked quickly.** Queue, not batch. The session processes requests serially; each gets its own full TTS-prompt/listen/decision cycle. The banner shows `(N of M)` so the user knows there's a queue. Rationale: batching ("approve all 3") is surprising and error-prone — one could contain a genuinely risky tool call that the user would have denied individually. Serial keeps each decision explicit. Future enhancement (§10 Alt): batch-approve via voice ("approve all three") — not in v1.
- **App close while pending.** The window-close handler (`protocol("WM_DELETE_WINDOW", …)` — currently the default) gets extended to: if `status == AWAITING_APPROVAL`, post a `deny` decision to unblock the SDK callback (otherwise the async task hangs and the SDK client's `close()` times out), then proceed with normal shutdown. Fails safely — the tool call aborts and Claude Code cleans up.
- **SDK approval callback raises.** Wrapped in a try/except in `ApprovalGate`; on exception, we log and post a synthetic `deny` (fail-closed) so the SDK doesn't wait forever.
- **User disengages Live mode while `AWAITING_APPROVAL`.** Implicit deny (`_live_disengage` also posts deny on the current pending request). Banner clears; state returns to IDLE.
- **Mode switch while `AWAITING_APPROVAL`.** Session's `set_mode` already calls `_cancel_capture_for_mode_switch`; extend it to also post deny on any pending approval. Then proceed with normal mode-switch logic.
- **TTS failed to speak the prompt.** Log and continue; the banner and keyboard path are sufficient. The matcher opens its listening window immediately (since there was nothing to wait on).
- **Timeout.** See §4 scenario 12 and §5.3.1 timing. Default: 60s initial window, one re-prompt TTS at expiry adds another 60s, final expiry denies. `VOICE_APPROVAL_TIMEOUT_MS` env var (default `60000`) tunes the window; setting to `0` disables timeout (useful for debugging; dangerous in production).

### 5.10 Claude-side behaviour after approve/deny

This is the SDK's concern, not ours, but worth documenting:

- **Approve (one-shot):** the tool call proceeds; the response feeds back into Claude's turn; Claude's spoken_reply continues from where it was. The user experiences a brief pause (the approval moment), then the reply resumes.
- **Approve (session / persistent):** same, plus the SDK updates its in-memory or disk-persisted permission state.
- **Deny:** the tool call is aborted. Claude sees an error or a "permission denied" signal and either adapts (spoken_reply describes why it can't proceed, offers an alternative) or fails that turn. Per the existing `src/llm/system_prompt.py` the model already knows `allowed_tools=[]` in the main chat — but when tool mode is later enabled (§10), the system prompt will need an addendum that teaches the model to handle "permission denied" gracefully in spoken_reply.

**Important:** this feature does NOT enable tool-use for the main Voice Claude chat itself. That remains `allowed_tools=[]` (parent spec §1.1 — "pure chat model that speaks through our JSON-output contract"). This feature is specifically about tool calls that arise from *other* execution contexts where the Agent SDK is used — most realistically, the downstream Claude Code session spawned by the prompt-handoff feature (sibling spec), where the downstream session has unrestricted tools and its own permission prompts need surfacing. (v1 scope question — see §8 Q1.) If v1 lands without the downstream integration, the feature still plumbs through for future activation.

## 6. Sub-features / work breakdown

### 6.1 Research: SDK permission-prompt surface — **COMPLETE (2026-04-20)**

- Output: `dev-planning/voice-claude/voice-approvals/sdk-research.md` (landed).
- Finding: optimistic path. `ClaudeAgentOptions.can_use_tool` is a first-class async callback; `PermissionResultAllow`/`PermissionResultDeny` dataclasses; scope persistence via `PermissionUpdate(destination=…)` in the return payload. Full details in §5.1.
- Consequence: the pessimistic branch (pre-approve settings dialog, §6.8) is NOT built in v1. ArchDev proceeds straight to §6.2 onward.
- Dependencies: none (was research; now resolved).

### 6.2 `ApprovalGate` + request/decision types — **ArchDev**

- File: `src/core/approvals.py` (new).
- Define `ApprovalRequest`, `ApprovalDecision`, `ApprovalScope` dataclasses.
- Define `ApprovalGate` class with:
  - `submit_request(request)` — called from the SDK callback (or post-hoc detector); enqueues for the session.
  - `await_decision(request)` — called from the SDK callback; blocks until the session posts a decision for this request.
  - `post_decision(request_id, decision)` — called by the session after user resolution.
  - Internal map from `request_id` to `threading.Event` (or `asyncio.Event` — TBD per SDK shape) + decision slot.
- Thread-safe. No Tk, no SDK imports in the public interface.
- Dependencies: 6.1.

### 6.3 Voice grammar matcher — **ArchDev**

- Same file: `src/core/approvals.py`.
- `match_approval_phrase(transcript: str) -> ApprovalDecision | None`.
- Implements §5.5 grammar: case-insensitive, priority-ordered, rejects mixed approve/deny.
- Pure function; trivial unit tests.
- Dependencies: none.

### 6.4 `ConversationSession` integration — **ArchDev**

- File: `src/core/session.py`.
- Add `Status.AWAITING_APPROVAL` to the `Status` enum.
- Add `approval_gate: ApprovalGate` to `__init__`.
- Add two new callbacks to `SessionCallbacks`:
  - `on_approval_request(request: ApprovalRequest)` — surface the incoming request to the UI (banner render).
  - `on_approval_resolved(request: ApprovalRequest, decision: ApprovalDecision)` — signal banner clear + transcript line.
- Wire the gate's request channel: when a request arrives, transition to `AWAITING_APPROVAL`, interrupt TTS if speaking, speak the approval line, enter approval-listening.
- In Live mode: suspend barge-in (`_speaking_active = False`); route `SpeechEnd` utterances through the approval matcher instead of the ClaudeClient.
- In Toggle mode: extend `_handle_toggle_mode` to branch on `Status.AWAITING_APPROVAL` — clicking the mic starts/stops an approval-turn worker.
- Approval-turn worker: STT → `match_approval_phrase` → post decision OR re-prompt OR wait for UI. Does NOT call `ClaudeClient`.
- Timeout scheduler: one `threading.Timer` per pending request; fires at `VOICE_APPROVAL_TIMEOUT_MS` and triggers the re-prompt / default-deny sequence per §5.9.
- User-speaking-when-prompt-arrives path: if status is `LISTENING` when a request posts, defer the transition to `AWAITING_APPROVAL` until after the current turn's `_run_turn_inner` epilogue (a new `_pending_approval_queue` list on the session, checked in `_return_to_mode_idle`).
- Mode-switch / disengage / window-close: post deny on any pending request before tearing down.
- Dependencies: 6.2, 6.3.

### 6.5 `ClaudeClient` hook — **ArchDev**

- File: `src/llm/claude_client.py`.
- Add `approval_gate: ApprovalGate | None = None` constructor kwarg.
- In `_default_client_factory`, when `approval_gate` is set, pass `can_use_tool=approval_gate.can_use_tool` into `ClaudeAgentOptions`. The SDK auto-enables `--permission-prompt-tool "stdio"` on the CLI process as a side effect; no manual flag.
- The gate's `can_use_tool` method (see §7.4 extension) is the async callback: it `submit_request`s, `await_decision`s on the paired `asyncio.Event`/`Future`, then returns `PermissionResultAllow(behavior="allow", updated_input=None, updated_permissions=…)` or `PermissionResultDeny(behavior="deny", message=…, interrupt=False)`. Import these from `claude_agent_sdk` at the module top.
- Must NOT break existing tests — the gate is optional; when `None`, behaviour is identical to today (no `can_use_tool` passed).
- Dependencies: 6.1 (done), 6.2.

### 6.6 UI banner + keyboard bindings + transcript line — **ArchDev + FrontEndEsthetic**

- File: `src/ui/app_window.py`.
- Build `self.approval_banner` frame per §5.4 visual. Hidden by default (`grid_forget`); shown on `on_approval_request`.
- Wire buttons: `Approve (A)`, `Deny (D)`, scope dropdown.
- Bind `<Key-a>` / `<Key-A>` / `<Key-d>` / `<Key-D>` / `<Escape>` to the banner's button commands while the banner is visible; unbind on hide.
- Add `_render_status` branch for `Status.AWAITING_APPROVAL`: amber dot, amber text "Awaiting approval", no pulse, banner visible.
- Extend `_configure_transcript_tags` with `speaker_system` (dim colour, indented).
- Implement `_append_permission_line(action: str, target: str, scope: str | None, granted: bool)` that writes the bracketed transcript line.
- In the mic-click handler, route clicks during `Status.AWAITING_APPROVAL` through `session.handle_toggle()` as today — the session internally routes to the approval worker. No UI-side branching.
- Amber mic border during Toggle-mode `AWAITING_APPROVAL` per §5.4.
- FrontEndEsthetic: aesthetic polish on the banner (exact spacing, hover states, focus rings for the Approve/Deny buttons). Re-use design tokens — no new palette entries needed.
- Dependencies: 6.4.

### 6.7 Env vars + `main.py` wiring — **ArchDev**

- File: `main.py`.
- New env: `VOICE_APPROVAL_TIMEOUT_MS` (default `60000`), `VOICE_APPROVAL_MAX_RETRIES` (default `1`).
- Build `ApprovalGate` in `main.py` and pass into both `ConversationSession` and `ClaudeClient`.
- Log at startup: "Voice approval: enabled (timeout=60s, retries=1)" or "disabled" per research outcome.
- Dependencies: 6.2, 6.4, 6.5.

### 6.8 Pre-approve settings dialog — **NOT BUILT IN v1**

- Optimistic path (`can_use_tool` callback) landed per §6.1 research. This subtask is discarded.
- Power users who want to hand-edit allowlists can still edit `~/.claude/settings.json` directly (documented in README per §6.11). The SDK respects these rules natively.
- Dependencies: n/a.

### 6.9 System prompt addendum (conditional) — **ArchDev (text)**

- File: `src/llm/system_prompt.py`.
- **Only if the feature activates tool-use for the main chat in the future.** For v1, the main chat stays `allowed_tools=[]` and this is a no-op. Documented here so the next iteration knows the prompt-update surface exists.
- Dependencies: none.

### 6.10 Tests — **Tester**

- `tests/test_approval_gate.py` — gate request/decision flow, thread-safe submit + await.
- `tests/test_approval_matcher.py` — full grammar coverage (§5.5 table), negative cases ("yes" / "ok" / conversational filler not matching), mixed approve+deny rejection, scope priority.
- `tests/test_session_approval_flow.py` — drives `ConversationSession` with a fake `ApprovalGate` through approve / deny / timeout / retry scenarios. Verifies state transitions and callback ordering.
- `tests/test_approval_live_mode.py` — Live Mode specifics: VAD suspension during approval, user-mid-utterance deferral, mode-switch-cancels-approval.
- `tests/test_approval_ui_banner.py` (light) — banner render/hide, keyboard bindings, button → callback wiring. Uses the existing smoke-test pattern (patched mainloop).
- Existing tests: no changes required; `ApprovalGate` default-None preserves all prior behaviour.
- Dependencies: 6.2–6.6.

### 6.11 README + user-facing docs — **DocuGuy**

- File: `README.md`.
- New section "Voice approval of Claude Code permissions": explain what the feature does, the exact voice phrases (table from §5.5), scope options, timeout behaviour, the banner fallback.
- Note the headphone requirement carries over to Live-mode approvals (same AEC concern).
- `.env` block: document `VOICE_APPROVAL_TIMEOUT_MS` and `VOICE_APPROVAL_MAX_RETRIES`.
- Dependencies: 6.4, 6.5, 6.7.

### 6.12 Presenter walkthrough — **Presenter**

- A 60-second demo script exercising: happy path voice approve, TTS mis-hear retry, keyboard fallback, Live-mode user-mid-utterance deferral, queue with N-of-M banner.
- Dependencies: 6.11.

## 7. Data & interface contracts

### 7.1 New callbacks on `SessionCallbacks`

```python
on_approval_request: Optional[Callable[["ApprovalRequest"], None]] = None
on_approval_resolved: Optional[Callable[["ApprovalRequest", "ApprovalDecision"], None]] = None
```

- `on_approval_request`: fired when the session has transitioned to `AWAITING_APPROVAL` and the UI should render the banner. Carries full request metadata.
- `on_approval_resolved`: fired after the user (or timeout) resolves a request. UI clears banner and appends the transcript line.
- Both optional — callers that don't wire them get no approval UI but the session still functions (voice-only).

### 7.2 Core dataclasses

```python
from enum import Enum
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional

class ApprovalScope(str, Enum):
    ONE_SHOT = "one_shot"
    SESSION = "session"
    PERSISTENT = "persistent"

@dataclass(frozen=True)
class ApprovalRequest:
    request_id: str          # stable uuid used to match decision back to request
    tool: str                # e.g. "Read", "Write", "Bash", "Task"
    target: str              # path, command, or description; already string-normalised
    raw_metadata: dict       # full SDK-side blob for logging / future features
    queue_position: int      # 1-based position when banner shows "N of M"
    queue_total: int

@dataclass(frozen=True)
class ApprovalDecision:
    granted: bool
    scope: ApprovalScope     # scope is meaningful only on granted=True; on deny it's ONE_SHOT by convention
    origin: str              # "voice" | "ui" | "keyboard" | "timeout_default_deny" | "shutdown"
```

### 7.3 Voice matcher contract

```python
def match_approval_phrase(transcript: str) -> Optional[ApprovalDecision]:
    """Return a decision if transcript unambiguously matches, else None.

    - Case-insensitive.
    - Matches are priority-ordered: persistent > session > one-shot > deny.
    - If transcript contains both an approve phrase AND a deny phrase, return None (ambiguous).
    - Whitespace-tolerant (multiple spaces, leading/trailing punctuation tolerated).
    """
```

Input is the raw STT transcript. Output is `None` on no-match (caller handles retry / UI fallback).

### 7.4 `ApprovalGate` contract

```python
class ApprovalGate:
    async def can_use_tool(
        self,
        tool_name: str,
        tool_input: dict,
        context: "ToolPermissionContext",
    ) -> "PermissionResult":
        """SDK entry point. Wraps submit_request + await_decision and
        translates ApprovalDecision → PermissionResultAllow/Deny (with
        updated_permissions for session/persistent scope)."""
    def submit_request(self, request: ApprovalRequest) -> None: ...
    # called internally from can_use_tool; routes to session.
    async def await_decision(self, request_id: str) -> ApprovalDecision: ...
    # called internally from can_use_tool; blocks until post_decision fires.
    def post_decision(self, request_id: str, decision: ApprovalDecision) -> None: ...
    # called from session thread after user resolution.
    def shutdown(self) -> None: ...
    # called on app close; synthesises deny decisions for any pending requests.
```

All methods thread-safe. `can_use_tool` is the SDK-facing async surface; it calls `submit_request` + `await_decision` internally and converts the resulting `ApprovalDecision` into the SDK's `PermissionResultAllow` (with `updated_permissions=[PermissionUpdate(destination=…)]` when scope is SESSION / PERSISTENT) or `PermissionResultDeny(message=…, interrupt=False)`. `post_decision` fires from the session's turn worker thread.

### 7.5 Env vars

| Key | Required | Default | Purpose |
|---|---|---|---|
| `VOICE_APPROVAL_TIMEOUT_MS` | no | `60000` | Initial listening window after TTS prompt. `0` disables timeout. |
| `VOICE_APPROVAL_MAX_RETRIES` | no | `1` | Number of TTS re-prompts after a no-match before giving up on voice and relying on UI. |

### 7.6 Status enum extension

Already specified in §5.3. Summary:

- New value: `Status.AWAITING_APPROVAL = "awaiting_approval"`.
- UI label: "Awaiting approval" (amber).
- Entry / exit transitions: see §5.3.

## 8. Risks, constraints, and open questions

### Risks

- **SDK research lands pessimistic.** The feature becomes a pre-approve-only tool, and the primary product value (interactive in-loop approval) is lost. Mitigation: the fallback path (§5.1.a–c) still ships something useful — a voice-settable `settings.json` editor — but the spec's primary promise is diminished. If the research is clearly negative, Buddy should re-plan scope with Ludvík before ArchDev builds.
- **Accidental approval via STT false positive.** The phrase list is designed to minimise this, but a heard "approve" in conversational content ("I don't approve of that") during the `AWAITING_APPROVAL` window would trigger a false approve. Mitigation: the window is bounded (user must already be in `AWAITING_APPROVAL`, entered via an explicit tool request); "approve" in normal conversation outside this state does nothing.
- **TTS bleedthrough on speakers re-triggering matcher.** In Live mode without headphones, the TTS approval prompt could be picked up by the mic and STT could transcribe "approve, or deny" from the app's own voice. Mitigation: same as the existing Live-mode headphone assumption (parent spec §11.10). Additionally: the approval listener ignores utterances shorter than 500ms to discourage short echoes, and checks that the matched phrase did NOT appear in the immediately-preceding TTS line (trivial deduplication). Documented in README.
- **Multiple SDK contexts.** If Voice Claude eventually runs multiple Agent SDK sessions concurrently (unlikely in v1), the gate needs per-session namespacing. v1 assumes one session at a time; the `request_id` uuid makes namespacing trivial later.
- **Approval state leak across mode switches.** A pending approval at mode-switch time must deny cleanly — else the SDK thread hangs. Covered by 6.4 and tested explicitly.
- **Thread-model mismatch with async SDK.** The gate's `await_decision` is async; the session's `post_decision` is sync. Implementation uses `asyncio.run_coroutine_threadsafe` + `loop.call_soon_threadsafe` as the existing ClaudeClient already does (`src/llm/claude_client.py`). Low novel risk — the plumbing pattern is already established.
- **Window-close race with shutdown handler.** The `ApprovalGate.shutdown` must synthesise denies before `ClaudeClient.close()` runs; otherwise the SDK disconnect will hang on the pending await. Ordering specced in 6.4's shutdown path.
- **Scope dropdown desync with voice.** If the user says "approve for session" but the dropdown is still on "one-shot", the voice overrides. The UI dropdown is source of truth *only when the button is clicked*; voice carries its own scope. UI reflects the effective decision in the resolved-transcript line.

### Open questions

- **Q1. Scope of tool approvals in v1: main chat (currently `allowed_tools=[]`) or downstream Claude Code only?** The main Voice Claude chat disables tools per parent spec §1.1. Tool approvals in v1 are most relevant for the prompt-handoff downstream session, but that runs as an independent subprocess — we don't control its permission flow from Voice Claude. If the intent is to interactively approve on behalf of the downstream session, that's a separate IPC feature. **Lock for v1: approvals apply to whatever Agent SDK context Voice Claude itself owns.** If the main chat ever gains tools (e.g. to read local files for context) this feature activates there. Downstream session permissions remain outside scope.
- **Q2. Grammar customisation.** Fixed list in v1 per §5.5. Would the user want to add their own aliases (e.g. "yeah approve that")? Deferred to v2 settings panel; trivial to add later without breaking v1 semantics.
- **Q3. "Approve all in queue" voice phrase.** Considered and rejected for v1 (§5.9). If the queue commonly reaches 3+ requests, revisit in v1.1 — a single "approve all three" phrase is a plausible UX win. Data first.
- **Q4. Persistent-scope write location — ANSWERED.** The SDK owns the write. Voice Claude returns `PermissionUpdate(type="addRules", destination="userSettings", rules=[…])` in the allow payload; the SDK writes into `~/.claude/settings.json` itself. Voice Claude never touches the file. Rationale for `userSettings` (not `projectSettings` / `localSettings`): Voice Claude's cwd is its own repo, not the user's dev project — a project-scoped rule would land in the wrong place. `userSettings` matches the "everywhere, forever" semantics of "always approve". See §5.1 scope table.
- **Q5. Show the prompt-originating spoken_reply-so-far in the banner?** When a prompt interrupts a mid-stream `SPEAKING`, the user has heard some of Claude's reply. Should the banner include "…Claude was saying: '<last-sentence>'"? Probably not — the transcript already has it, and crowding the banner slows the decision. Lock: no. Banner stays minimal.
- **Q6. Approval log file.** Should approvals be logged to a local file for audit? Low cost to add (`~/.voice-claude/approvals.log`). v1 answer: no; the transcript line is the user-facing record, and `logging` already captures events. Revisit if compliance / audit needs surface.

## 9. Acceptance criteria

Numbered so Tester can turn them into scenarios and ArchDev can check implementation against the list.

1. **Basic voice approve (Toggle mode).** With an approval request injected into the `ApprovalGate` mid-turn, Voice Claude enters `AWAITING_APPROVAL`, interrupts any in-flight TTS, speaks the approval prompt, renders the banner. User says "approve"; STT matches; decision posted; banner clears; transcript shows `[permission granted: Read <target> (one-shot)]`; status returns to `THINKING` then `SPEAKING`.
2. **Basic voice deny.** Same setup; user says "deny"; decision posted with `granted=False`; transcript shows `[permission denied: Read <target>]`; Claude's reply adapts (this is SDK-side, just verify `granted=False` was posted).
3. **Scope — session.** User says "approve for session"; decision posted with `ApprovalScope.SESSION`; transcript suffix `(session)`.
4. **Scope — persistent.** User says "always approve"; decision posted with `ApprovalScope.PERSISTENT`; transcript suffix `(persistent)`.
5. **Voice no-match, retry, success.** Mis-transcribed transcript ("aprov"); no match; TTS re-prompt "I didn't catch that…"; user re-speaks; matches; resolved.
6. **Voice no-match, retry exhausted, UI success.** Two failed voice attempts; banner persists; user presses `A`; decision posted with `origin="keyboard"`.
7. **Keyboard Escape denies.** Banner visible; user presses `Escape`; decision posted as deny.
8. **Ambient noise doesn't trigger.** During `AWAITING_APPROVAL` in Live mode, a cough + silence produces no approval decision. State stays `AWAITING_APPROVAL` until timeout or explicit action.
9. **Multiple prompts queue.** Three requests submitted in quick succession. They're handled serially. Banner shows `(1 of 3)`, `(2 of 3)`, `(3 of 3)` as each resolves. Transcript has three permission lines.
10. **App close while pending denies.** With a pending request, call the window-close handler; the gate's `shutdown` posts deny; Claude client disconnects cleanly (no hang >5s).
11. **Timeout default-deny.** With `VOICE_APPROVAL_TIMEOUT_MS=2000` (test override), no input: first timeout triggers re-prompt "Still waiting…"; second timeout resolves as deny with `origin="timeout_default_deny"`.
12. **User mid-utterance (Live mode) deferral.** Submit a request while the user is speaking. The current utterance completes, STT runs, Claude query dispatches. ONLY THEN does the session transition to `AWAITING_APPROVAL`. (Tester fakes the VAD `SpeechEnd` after the request arrives.)
13. **Mode switch cancels.** Submit a request, then call `session.set_mode(...)` mid-approval. The request resolves as deny with `origin="shutdown"` (or a dedicated `origin="mode_switch"` if we decide to distinguish — flag in test; low stakes).
14. **Callback ordering.** `on_approval_request` fires before the first TTS line; `on_approval_resolved` fires exactly once per request, after the decision is posted.
15. **Existing tests unchanged.** `test_session_state.py`, `test_stream_parser.py`, `test_execute_handler.py`, `test_vad.py` all pass without modification.
16. **(Pessimistic path only — conditional on §5.1 research.)** If live approval is unavailable, the persistent "Live approval unavailable" banner appears on startup; the Settings dialog's pre-approve toggles mutate a verifiable `settings.json` path; voice phrases ("always approve read") fire the same mutation.
17. **Ambiguous phrase rejected.** "deny — wait, approve" does not match; retry fires.
18. **Scope dropdown + button.** With scope dropdown set to "for session", clicking `Approve` posts decision with `ApprovalScope.SESSION`. Voice grammar overrides: with the same dropdown setting, saying "approve" posts `ONE_SHOT` (voice is source-of-truth for voice-originated decisions).
19. **Amber-on-amber separation.** `Awaiting confirmation` (pending_confirm for execute-it) and `Awaiting approval` (this feature) never fire simultaneously in a Tester-driven trace. If they would, pending_confirm's amber badge is suppressed while `AWAITING_APPROVAL` is live; the pending_confirm state itself is preserved and re-surfaces after approval resolves.

## 10. Alternatives considered

- **Auto-approve everything in Voice Claude.** Rejected — user explicitly wants a decision gate, and the whole point is to not surprise the user with silent tool usage.
- **Auto-deny everything + require pre-approval.** The pessimistic-path fallback, essentially. Rejected as the primary v1 design because it makes the feature a settings editor, not an interactive approval gate.
- **Modal overlay UI.** Rejected in §5.4. Blocks the window and fights the existing flash-lock.
- **Side panel / takeover of prompt pane.** Rejected in §5.4. Crowds the artifact panes.
- **Require a prefix word ("Claude approve").** Rejected in §5.5. Breaks ergonomics; adds false-deny rate.
- **Accept bare "yes" as approve.** Rejected in §5.5. Far too ambiguous — the safety argument is load-bearing.
- **Session-wide as the default scope.** Rejected in §5.6. Too-far-reaching from a single spoken word.
- **Batch-approve-all for stacked prompts.** Deferred (§8 Q3). One explicit decision per tool call is safer v1.
- **IPC integration with the downstream Claude Code session** (spawned by the prompt-handoff feature) so Voice Claude can approve on the downstream's behalf. Out of scope v1 (§8 Q1). Would require a new IPC channel the downstream session doesn't currently expose.
- **A single "Approve" button with a long-press for session / persistent scope.** Considered; rejected for accessibility (long-press is hard to discover) and for clarity (explicit dropdown is more obvious).
- **Speech-to-text with a restricted vocabulary model** (instead of matching against the full Whisper transcript). Would be more robust but adds a second STT stack. Rejected for v1; the phrase-matcher approach is simpler and the retry budget covers STT noise.

## 11. Open questions

(Deliberately near-empty; anything load-bearing should have been locked above.)

- **Q-Final-1. ANSWERED.** Persistent-scope write location resolved by SDK research: `destination="userSettings"` → SDK writes `~/.claude/settings.json`. See §5.1 scope table and §8 Q4.
- **Q-Final-2.** Whether `origin="mode_switch"` deserves a distinct value from `origin="shutdown"` on the `ApprovalDecision` (§9 AC13). Low stakes; ArchDev's call at implementation time.

## 12. References

- Parent spec: `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\voice-claude\spec.md`
  - §6.7 orchestrator / state machine (entry point for `Status` and `Mode`)
  - §7.7 status events (Status enum lives here in concept; code in `src/core/session.py`)
  - §8 edge cases / live mode interactions
- Architecture: `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\voice-claude\architecture.md`
  - §1.1 Claude Agent SDK backend details
  - §11 Live Mode — barge-in / VAD contracts
- Sibling spec (same folder tree): `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\voice-claude\prompt-handoff\spec.md` — establishes the folder-and-README convention used for this spec.
- Source touchpoints:
  - `C:\repos\InterfaceApp\AIInterfaceApp\src\core\session.py` — `ConversationSession`, `Status`, `Mode`, `SessionCallbacks`.
  - `C:\repos\InterfaceApp\AIInterfaceApp\src\llm\claude_client.py` — SDK wrapper; `ClaudeAgentOptions` site.
  - `C:\repos\InterfaceApp\AIInterfaceApp\src\tts\sapi_tts.py` — `interrupt()`, speak queue.
  - `C:\repos\InterfaceApp\AIInterfaceApp\src\ui\app_window.py` — design tokens (`AMBER`, `ACCENT`, etc), flash-lock, `_render_status`.
  - `C:\repos\InterfaceApp\AIInterfaceApp\src\audio\vad.py` — VAD / endpointer (interaction with Live Mode approval-listening).
  - `C:\repos\InterfaceApp\AIInterfaceApp\src\llm\system_prompt.py` — addendum target if tools are ever enabled on the main chat.
- SDK surface research (COMPLETE, 2026-04-20): `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\voice-claude\voice-approvals\sdk-research.md`.
- External: `claude-agent-sdk` source at `.venv/Lib/site-packages/claude_agent_sdk/` — `ClaudeAgentOptions.can_use_tool`, `PermissionResultAllow`, `PermissionResultDeny`, `PermissionUpdate` types.
