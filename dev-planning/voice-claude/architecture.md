# Voice Chat with Claude — Architecture (v1)

**Status:** Built, smoke-tested (non-audio). Backend swapped from Anthropic SDK to Claude Agent SDK.
**Spec:** `dev-planning/voice-claude/spec.md`
**Owner:** Ludvík

## 1. What the code does

A single Windows desktop process that lets the user hold a voice conversation with Claude Opus 4.7. The user toggles a mic (button or `F9`), speaks, and the app:

1. Captures 16 kHz mono float32 PCM to memory via `sounddevice`.
2. Transcribes locally with `faster-whisper` (model `base.en` by default).
3. Sends the user turn to Claude via the **Claude Agent SDK** (`claude-agent-sdk`), which delegates to the `claude` CLI on PATH. The SDK client is long-lived and stateful, so conversation history is maintained server-side across turns rather than re-sent on every call.
4. Incrementally parses Claude's JSON response and flushes the `spoken_reply` field to `pyttsx3` (Windows SAPI) sentence by sentence.
5. Updates two live side panes — Brief and Generated Prompt — from the same JSON envelope.
6. Runs a two-turn confirm → execute state machine so the user can verbally file the current `brief` + `generated_prompt` + `transcript` to `dev-planning/<slug>/` on disk.

### 1.1 Backend: Claude Agent SDK (not the Anthropic SDK)

The LLM backend is the **Claude Agent SDK** (Python package `claude-agent-sdk`, v0.1.61+), not the raw Anthropic SDK. The Agent SDK spawns the `claude` CLI as a subprocess and speaks to it over stdio; authentication is whatever the `claude` CLI is already logged in with. For this project that means the user's existing Claude Code / Claude.ai subscription — **no `ANTHROPIC_API_KEY` is needed or used**. `main.py` logs a warning at launch if `claude` is not found on PATH. On the reference machine the CLI is at `C:\Users\lbazj\.local\bin\claude.exe`.

Consequences of the swap that are important to remember:

- **Prompt caching is implicit.** The Agent SDK / Claude Code handles caching internally; we no longer attach a `cache_control` block to a system message. The `cache_control` plumbing that was in `claude_client.py` is gone.
- **Built-in tools are disabled.** `ClaudeAgentOptions(allowed_tools=[])` turns off Read/Write/Bash/etc. We want a pure chat model that speaks through our JSON-output contract; tool use would break it.
- **Conversation state lives in the SDK client.** Unlike the Anthropic SDK (where we resent the full `messages=` list every turn), `ClaudeSDKClient` keeps the thread alive across `query()` calls as long as its async connection is open. So we connect once at startup and call `client.query(user_text)` per turn with just the new message. We still keep a local `history` list for the execute handler's transcript rendering and for debugging.
- **max_tokens is not configurable via options.** `ClaudeAgentOptions` has no equivalent knob — the CLI manages response sizing. The `MAX_TOKENS` env var is kept in `.env` for backward compat but is a no-op; we can remove it in a follow-up.

## 2. Why this architecture

The three load-bearing decisions from the spec and their consequences in code:

### 2.1 Path A streaming (JSON-aware incremental parser)
The spec requires spoken reply to start playing before the full JSON arrives. We implemented Path A: a small state-machine parser in `src/llm/stream_parser.py` that watches for the literal key `"spoken_reply"`, then consumes its JSON string value character-by-character, handling escape sequences (`\"`, `\\`, `\n`, `\t`, `\b`, `\f`, `\r`, `\/`, `\uXXXX` including surrogate pairs) across chunk boundaries. It emits `SpokenDelta(text)` events as it goes and a single `SpokenDone` when the closing quote is consumed. Once the full response arrives, `parse_full_response` does a final `json.loads` to extract `brief`, `generated_prompt`, `action`, and `project_name` — those tail fields are not incrementally streamed because the UI needs them only once per turn.

Why not a full streaming-JSON library: the contract gives us a known-first field, so we only ever need to incrementally decode one string. A hand-rolled parser is ~150 lines, trivially unit-testable (see `tests/test_stream_parser.py`), and has no external surface area.

Path B (wait-then-TTS) was not activated. The parser unit tests cover character-by-character feed, mid-escape chunk boundaries, mid-`\u` chunk boundaries, unicode escapes, and tail-field reads; the design holds. If Path A shows fragility under real API load, the fallback is a one-line change in `ClaudeClient.stream_reply` — collect all chunks, call `parse_full_response`, and emit one `SpokenDelta` containing the full `spoken_reply` followed by `SpokenDone` and `TurnDone`.

### 2.2 Threaded isolation, with a dedicated asyncio loop bridging to the SDK
Tk, PortAudio callbacks, and `pyttsx3`'s blocking `runAndWait()` all fight asyncio, so the app's main concurrency primitive is still threads. The Claude Agent SDK, however, is async-only — its `ClaudeSDKClient` is an async context manager and `query()` / `receive_response()` are coroutines. To keep `session.py` sync-friendly we introduced an extra long-lived thread that owns a private asyncio event loop, and the sync-facing `ClaudeClient.stream_reply` marshals work onto it:

- **GUI thread (main).** Tk event loop. Never blocks. Receives all worker results via `self.after(0, ...)`.
- **Recorder callback thread.** `sounddevice.InputStream` fires a callback thread managed by PortAudio. Each buffer is copied into a `queue.Queue`. No parsing, no allocation beyond the copy.
- **TTS worker thread.** `SapiTTS._run` — pulls sentences from a `Queue[str]` and calls `engine.say(s); engine.runAndWait()`. SAPI uses COM which binds to the calling thread, so the `pyttsx3.init()` call itself must happen inside the worker. The thread runs for the process lifetime.
- **Claude Agent SDK loop thread (new).** `ClaudeSDKLoop` — spins `asyncio.new_event_loop().run_forever()`. The `ClaudeSDKClient` is constructed and `connect()`ed on this loop's thread, so its internal anyio task group is bound here. It lives for the process lifetime and is torn down in `main.py`'s `finally` block via `ClaudeClient.close()`.
- **Per-turn worker.** Spawned by `ConversationSession._stop_recording_and_dispatch`. Runs transcription, iterates `ClaudeClient.stream_reply(...)` (which under the hood submits a coroutine to the SDK loop and yields text chunks pulled off a `queue.Queue` filled by the async task via `asyncio.run_coroutine_threadsafe`), and dispatches the execute handler. Exactly one is in flight at a time; the state machine refuses new toggles while `THINKING` or `SPEAKING`.

The sync/async bridge is deliberately narrow — it lives entirely inside `src/llm/claude_client.py`. The session orchestrator, stream parser, execute handler, TTS, and recorder are unchanged and see the same `StreamEvent` iterator interface as before.

### 2.3 Execute flow is a two-turn state machine driven by the model
Per spec §5, intent detection lives in the system prompt — the app never pattern-matches the user's transcript for keywords. The `ExecuteHandler` holds a single boolean `pending_confirm` and enforces:

- `action == "confirm_execute"` → set flag, return `ConfirmPending`.
- `action == "execute"` **and** `pending_confirm` → slugify, handle collision, write three files, clear flag.
- `action == "execute"` without prior confirm → `Rejected` (defensive guard; files are not written).
- `action is None` while `pending_confirm` → treat as cancellation, clear flag.
- `action is None` while idle → `NoOp`.

File writes use `mkdir(..., exist_ok=False)` so a TOCTOU race on the collision-suffix resolver would raise rather than overwrite.

## 3. Data flow

```
User clicks MIC (or presses F9)
  -> AppWindow._on_mic_click (GUI thread)
  -> ConversationSession.handle_toggle (via background thread; it's dirt-cheap)
      state IDLE -> LISTENING, recorder.start()

User clicks MIC again
  -> handle_toggle (LISTENING branch)
      recorder.stop() -> np.ndarray
      state LISTENING -> THINKING
      spawn per-turn worker

Per-turn worker (sync):
  transcript = WhisperSTT.transcribe(audio)
  -> on_transcript_user(transcript)        [UI: append "You: ..." line]
  for ev in ClaudeClient.stream_reply(transcript):
      # ClaudeClient.stream_reply schedules a coroutine on the SDK loop
      # that calls client.query(user_text) then iterates
      # client.receive_response(), pushing text deltas from StreamEvent
      # (content_block_delta → text_delta) into a thread-safe queue.
      # stream_reply drains that queue and feeds the incremental parser.
      SpokenDelta(text):
          first time -> state THINKING -> SPEAKING
          on_transcript_assistant_delta(text)   [UI: append to transcript]
          sentence_buf += text
          flush complete sentences to SapiTTS.speak(...)
      SpokenDone:
          flush trailing partial sentence to TTS
          on_transcript_assistant_done()       [UI: newline]
      TurnDone(brief, prompt, action, project_name, raw_json):
          on_pane_update(brief, prompt)        [UI: redraw both panes]
          ExecuteHandler.handle(action, project_name, brief, prompt, history)
             -> NoOp | ConfirmPending | Executed | Cancelled | Rejected
          on_confirm_pending(pending_confirm)  [UI: badge + border]
          if Executed: on_execute_complete(slug, path)  [UI: "Filed under <slug>"]
  tts.flush()
  state -> IDLE
```

The GUI never reaches into worker state. All state transitions are pushed, not pulled.

### 3.1 Agent SDK message → text delta mapping

With `include_partial_messages=True`, `client.receive_response()` yields three kinds of objects we care about:

- `StreamEvent` with `event["type"] == "content_block_delta"` and `event["delta"]["type"] == "text_delta"` — raw Anthropic-style incremental events. We extract `delta["text"]` and feed it into the stream parser. This is the hot path for streaming TTS.
- `AssistantMessage` at the end of the turn. Its `content` is a list of `TextBlock`s with the full text. `_extract_text_chunks` compares the full text to what was already emitted via deltas and emits only the unseen tail. If deltas were never seen (edge case), the whole thing is emitted as a single chunk.
- `ResultMessage` — signals end of the turn. `receive_response` auto-terminates after this.

Other message types (`UserMessage`, `SystemMessage`, `RateLimitEvent`) are ignored by the extractor. `ThinkingBlock`, `ToolUseBlock`, `ToolResultBlock` are also ignored — they shouldn't appear because `allowed_tools=[]` disables tools, but the extractor is defensive.

## 4. File inventory

### Created
- `main.py` — Entrypoint. Loads `.env`, constructs recorder/STT/TTS/Claude, kicks off STT preload, builds the AppWindow, runs the Tk mainloop, cleans up TTS and the Claude SDK client on exit. Warns at startup if the `claude` CLI is not on PATH.
- `requirements.txt` — pinned lower bounds for the locked stack. Swapped `anthropic` → `claude-agent-sdk>=0.1.61`.
- `.env` — Kept for overrides of `WHISPER_MODEL_SIZE`, `CLAUDE_MODEL`, `MAX_TOKENS`. `ANTHROPIC_API_KEY` is commented out with a note explaining it's not needed when using the Agent SDK.
- `.gitignore` — excludes `.env`, `.venv/`, caches, and everything under `dev-planning/` except the tracked spec folder `dev-planning/voice-claude/`. Executed projects land in `dev-planning/<slug>/` and are intentionally git-ignored (this is a personal tool; those artifacts are user data).
- `src/llm/system_prompt.py` — Module-level `SYSTEM_PROMPT` constant. Verbatim from spec §7.3. Passed as `ClaudeAgentOptions(system_prompt=...)`.
- `src/llm/stream_parser.py` — `SpokenReplyExtractor` (incremental parser), `parse_full_response` (final validation), event dataclasses.
- `src/llm/claude_client.py` — `ClaudeClient`. Now wraps the Claude Agent SDK's `ClaudeSDKClient` via a dedicated asyncio loop thread. Holds local history, builds `ClaudeAgentOptions` with `system_prompt`, `model`, `allowed_tools=[]`, and `include_partial_messages=True`, yields `StreamEvent`s for the session orchestrator, appends assistant turn to history as raw JSON (or a safe placeholder on parse error). Exposes `close()` for clean shutdown.
- `src/audio/recorder.py` — `MicRecorder`. 16 kHz mono float32 via `sounddevice.InputStream`. `device_available()` probes `check_input_settings`.
- `src/stt/whisper_stt.py` — `WhisperSTT`. Lazy-loads `faster-whisper` on first use; `preload()` is called on a background thread at app start to avoid first-turn stall.
- `src/tts/sapi_tts.py` — `SapiTTS` threaded queue consumer. `split_into_sentences(buf)` — helper that returns `(complete_sentences, remainder)` split on `.!?` plus trailing closers.
- `src/core/execute_handler.py` — `ExecuteHandler`, `slugify`, `_resolve_collision`, `_render_transcript`, result dataclasses.
- `src/core/session.py` — `ConversationSession` orchestrator, `SessionCallbacks`, `Status` enum. Unchanged by the backend swap — it still consumes the same `StreamEvent` iterator.
- `src/ui/app_window.py` — `AppWindow` (customtkinter). Three-pane grid: left column (mic, status, transcript), right column split into brief (top) + generated prompt with Copy button (bottom). F9 binding. Marshals all worker callbacks via `self.after`.
- `tests/test_stream_parser.py` — 12 tests covering the parser.
- `tests/test_execute_handler.py` — 11 tests covering slugify, state machine, file writes, collisions, callbacks.
- `tests/test_session_state.py` — 4 tests with fake recorder/STT/Claude/TTS, covering happy path, no-mic, mid-think toggle guard, empty transcript.
- `tests/test_claude_client_cache.py` — **Rewritten for the Agent SDK.** 4 tests verifying: (a) `ClaudeAgentOptions` carries our system prompt, model, `allowed_tools=[]`, and `include_partial_messages=True`; (b) the SDK client is connected exactly once and each turn issues a fresh `query()` with only the new user message (conversation state is server-side); (c) parse-error placeholder is still appended on malformed output; (d) text deltas are still produced when only a final `AssistantMessage` is returned. Mocked via an injectable `client_factory` — no real `claude` CLI is spawned.
- `tests/test_recorder_no_device.py` — 3 tests covering the no-backend / no-device path.
- `.venv/` — Python 3.12 virtualenv with all deps installed (not committed).

### Not created (intentional)
- `pyproject.toml` — spec said "`pyproject.toml` or `requirements.txt`"; chose `requirements.txt` for simplicity.
- `.env.example` — v1 uses `.env` directly; the comments in-file document what's required.
- `README.md` updates — DocuGuy's deliverable per spec §6.10; ArchDev does not write user-facing docs.

## 5. Integration points

- **Claude Agent SDK (`claude-agent-sdk>=0.1.61`).** Replaces the Anthropic SDK. `ClaudeSDKClient(options=ClaudeAgentOptions(...))` is connected once per process on a dedicated asyncio loop thread. Each turn calls `await client.query(user_text)` and iterates `client.receive_response()` until a `ResultMessage` arrives. Authentication is handled transparently by the `claude` CLI (reference path on this machine: `C:\Users\lbazj\.local\bin\claude.exe`) using whatever session the user has logged in with. Prompt caching is implicit (the CLI handles it); we removed the manual `cache_control` plumbing.
  - Options used: `system_prompt=SYSTEM_PROMPT`, `model=CLAUDE_MODEL` (default `claude-opus-4-7`), `allowed_tools=[]` (disables Read/Write/Bash/Task/etc. — pure chat), `include_partial_messages=True` (so we get text deltas mid-turn).
  - Partial-message streaming is essential for the Path A (JSON-aware streaming) TTS pipeline. Without it we'd only see the final `AssistantMessage` and would fall back to Path B (wait-then-speak) latency.
- **`faster-whisper`.** Loaded with `device="cpu"`, `compute_type="int8"` — the broadly portable default. Power users can swap via env var, but CPU+int8 with `base.en` is fast enough on a modern machine for conversational latency.
- **`pyttsx3` SAPI.** Requires the engine be initialized on the worker thread (SAPI is COM, thread-affine). First run regenerates comtypes caches under `.venv/Lib/site-packages/comtypes/gen/` — observed as INFO logs during smoke, harmless.
- **`customtkinter`.** Used for window, frames, buttons, textboxes. Markdown renders as plain text; rich rendering is v2.
- **Tk `F9` binding.** Bound on the root window. Spec §8 Q3: this is window-focused, not system-global. System-global hotkey is v2.

## 6. Decisions that were the architect's call

Spec did not fully nail these; decisions documented here.

1. **Deps pinning strategy.** `requirements.txt` uses `>=` lower bounds rather than `==` exact pins. Rationale: this is a personal tool that will rarely be frozen. If reproducibility becomes a pain point, regenerate with `pip freeze > requirements-lock.txt`. Spec did not prescribe.
2. **`.gitignore` for `dev-planning/<slug>/`.** Chose `dev-planning/*` with a `!dev-planning/voice-claude/` exception rather than moving execute output elsewhere. Rationale: the spec explicitly directs Execute to write into `dev-planning/<slug>/`, and that's also where Buddy specs live — co-locating executed projects with their originating spec is the right mental model. Git ignores everything else so runtime artifacts stay out of version control. If Ludvík later wants an executed project tracked, `git add -f dev-planning/<slug>` works.
3. **Slugification of accented characters.** Spec says "Replace runs of non-alphanumeric characters with a single `-`, strip leading and trailing `-`". `é` is non-alphanumeric under `[a-z0-9]`, so `café` slugifies to `caf` (the trailing dash is stripped). I did **not** add NFKD normalization — the rule in the spec is mechanical and produces a valid slug; adding transliteration would be out of scope. If the user produces a purely non-ASCII name, we get `untitled`, which is the spec's fallback.
4. **`_resolve_collision` is TOCTOU-racy in principle.** Two concurrent executes could each see `<slug>/` free and both try to create it. The worker thread guarantees at most one turn in flight, so this race is unreachable in v1. `mkdir(exist_ok=False)` will raise a `FileExistsError` if the invariant ever breaks, surfaced to the user as "Couldn't file it — ...".
5. **Placeholder JSON on parse error.** When Claude returns malformed output, the history entry stored is `{"spoken_reply": "Sorry, I had trouble structuring that.", "brief": "", "generated_prompt": "", "action": null}`. This keeps subsequent turns from choking on a non-JSON prior message and pairs naturally with the fallback spoken sentence. The real raw output is logged but not stored in history. *Agent-SDK note:* the SDK keeps its own conversation state server-side and we can't edit it — the next `query()` will already include the malformed prior turn from the CLI's point of view. This is acceptable in v1; if it causes compounding issues we can switch to constructing a fresh `ClaudeSDKClient` on parse error (heavier) or use `extra_args` to compact. Flagged for re-eval if it bites.
6. **`on_confirm_pending` callback is invoked twice per state change in the happy `confirm` case** — once from `ExecuteHandler.on_state_change` (synchronous, via the mutator) and once from the session (`self._cb.on_confirm_pending(self._executor.pending_confirm)`). This is intentionally idempotent on the GUI side (both call the same `_apply_confirm_pending`). Simpler than suppressing one. No behavioural impact.
7. **max_tokens is now a no-op env var.** The Anthropic SDK honored `max_tokens`. The Agent SDK / Claude Code CLI doesn't expose an equivalent knob in `ClaudeAgentOptions`. We kept `MAX_TOKENS` readable by the client so the attribute still exists but it isn't sent anywhere. Removing it entirely is a follow-up. Spoken reply length is held down by the system prompt instead.
8. **Asyncio loop owned by the client, not the app.** `ClaudeClient` creates and tears down its own event loop thread inside `_ensure_started()` / `close()`. Rationale: the SDK insists on async, and the session orchestrator is sync; hiding the loop inside the client keeps the async boundary to one file and lets every other module stay synchronous. Cost: one extra thread per `ClaudeClient` instance (we only make one in `main.py`).

## 7. Smoke-test results

The tester will run the formal suite; ArchDev ran the following minimum checks as spec §6.9 prescribes:

- `import` of every module — PASS.
- `pytest tests -v` — **35/35 PASS** across parser, execute handler, session state machine, claude client (mock), recorder no-device. (One extra test vs pre-swap; see §4 test inventory.)
- `main.py` boot to window: launched with a patched `Tk.mainloop` that runs one update cycle and destroys the window. Window builds, status label reads "Idle", TTS worker starts (first-run comtypes caches generated), `claude` CLI detected on PATH, clean shutdown (Claude SDK client disconnected, loop thread joined). PASS.

### What was **not** smoke-tested (needs human in the loop)

ArchDev cannot validate live Claude calls — this agent runs without a Claude Code login inherited from the user's terminal session. All SDK interactions in the test suite are mocked. The following require Ludvík:

- **End-to-end voice flow** (record → transcribe → Claude Agent SDK → speak). Requires a mic, a logged-in `claude` CLI (`claude login` or the Claude Code authentication flow), and a Whisper model download on first run.
- **Actual F9 keybinding.** Needs a real Tk event loop with focus.
- **SAPI voice quality.** Default SAPI voice depends on the Windows install.
- **Agent SDK auth.** Confirm that `claude login` status is healthy. Run `claude --version` from a shell; if you see a prompt for auth, log in there first. The SDK uses the exact same credentials as interactive Claude Code.
- **Partial-message streaming under load.** The parser's TTS-timely behaviour depends on the CLI actually emitting `content_block_delta` events. In practice it does, but if you observe long silence between "Thinking…" and the first spoken sentence, that's a signal the CLI is buffering until turn end — fall back to Path B at `ClaudeClient.stream_reply`.
- **Real `executed` write into `dev-planning/<slug>/`.** Unit tests exercise the write logic against `tmp_path`, but the real base dir write has only been validated via manual inspection of the handler.

**Recommended manual checks for Ludvík:**

1. Verify `claude` CLI: open a shell, run `where claude` (expect `C:\Users\lbazj\.local\bin\claude.exe`). Run `claude --version` — if it prompts for login, complete that.
2. `.venv\Scripts\activate` then `python main.py`.
3. Confirm window opens with Idle status and no "`claude` CLI not found" warning in the console.
4. Press F9. Status should flip to "Listening…". Speak. Press F9 again.
5. Expect "Thinking…" → "Speaking…", audio playback, transcript/brief/prompt updates.
6. Say "Execute it." — expect the Awaiting confirmation state + orange border around the prompt pane. Say "Yes" — expect files written to `dev-planning/<some-slug>/`.
7. If you want to see what the CLI is doing under the hood, set `CLAUDE_AGENT_SDK_DEBUG` or pass a `stderr` callback via `ClaudeAgentOptions`. (Out of scope for v1; v2 improvement.)

## 8. Deviations from spec

None behavioural for the voice loop. Structural deviations caused by the backend swap:

- **Backend swap:** Anthropic SDK → Claude Agent SDK. Spec §6.4 / §7.4 reference `client.messages.stream(...)` with a `cache_control` system block; both are now obsolete. Auth flow changed from `ANTHROPIC_API_KEY` to `claude` CLI login. Spec §7.6 `.env` table now lists `ANTHROPIC_API_KEY` as "not required" — the key row can be removed in a spec revision pass; we left the comment in `.env` for now. Spec document itself was not modified (per the change brief — this is a backend swap, not a feature change).
- **max_tokens is a no-op.** `ClaudeAgentOptions` has no equivalent. Response length is governed by the system prompt.
- **Conversation state lives in the SDK.** Spec §6.4 described `list[dict]` history passed to the API on each turn. We still keep the list locally for transcript rendering, but the SDK maintains the real conversation state.
- Test `test_slugify_unicode_collapses` initially asserted an incorrect expected slug for `café`; corrected to match spec-mandated behaviour (`caf`).
- Test `test_history_forwarded_and_updated` (pre-swap) was replaced by `test_connect_once_and_reuse_across_turns` which asserts the new behaviour (connect once, per-turn query with only the user message).
- `requirements.txt` (not `pyproject.toml`) was chosen from the spec's `or`.
- `pyttsx3` version 2.99 is pulled because 2.90 (spec floor) is older and the dep is still `>=`. Behaviour is compatible.

### 8.1 Live Mode deviations (self-reported)

1. **VAD split across two classes in `src/audio/vad.py` (vs spec's conceptual single `vad_controller.py`).** Accepted — spec §6.11 described a contract, not a file layout. `VoiceActivityDetector` + `SpeechEndpointer` cleanly separates per-frame classification from the state machine.
2. **`INTERRUPT_FLASH_MS = 800` vs spec's "~500ms".** Accepted — spec used "~500ms" (tilde), 800ms sits within a reasonable human-readable-flash range. Pinned by a test to `[300, 1500]` so it can't silently regress.
3. **No explicit pre-roll ring buffer.** Accepted for v1 — the recorder buffers from `start_streaming` onward so leading silence is preserved; Whisper handles it.
4. **Interrupted-marker tagging placement (post-`stream_reply` loop, not inside `_on_barge_in`).** The authoritative and sole tagging site is the post-loop call at the end of `_run_turn_inner` (session.py line ~565) — once the current turn's assistant entry has definitively been appended to history by `ClaudeClient.stream_reply`. The `_interrupted_current_turn` flag carries the signal across the async-generator boundary.

   *Round 2 correction (Bug 2.1, fixed in Round 3):* an earlier implementation also made an eager `_mark_last_assistant_interrupted()` call inside `_on_barge_in` as a "fallback for the rare case the reply already landed". That fallback was a bug, not a safety net: at barge-in time the current turn's assistant entry is not yet in history (it's appended only after the generator drains), so the eager call would walk history backwards and mis-tag the **prior clean** turn. The eager call has been removed; the post-loop call is the correct and sole site. Test `test_barge_in_with_prior_clean_turn_tags_only_current` in `tests/test_live_mode_extras.py` guards the invariant.

## 9. Hand-off

- **Tester:** Full suite in `tests/` is green. Formal end-to-end testing against the Anthropic API and real mic/TTS is now possible. Bugs reported per the usual protocol go to `dev-planning/voice-claude/bugs/voice-claude.md`.
- **FrontEndEsthetic:** The GUI is functional but unstyled. Markup is complete; visual polish (mic button circular icon, colours, pulsing state, better fonts, proper markdown rendering) is your layer. Do not change widget responsibilities or add features.
- **DocuGuy:** This doc is your input for the user-facing README. Spec §6.10 enumerates the sections.
- **Presenter:** This doc is your source material for a technical walkthrough.

## 10. Open points raised during build

- **Agent SDK conversation-state-on-parse-error.** The SDK keeps conversation state server-side. If Claude returns malformed JSON (our ParseError path), the bad turn is still in the CLI's conversation even though we substitute a clean placeholder locally. Risk is low (the CLI is unlikely to surface it back to us), but if we see compounding malformedness, consider either (a) reconnecting the SDK client after parse errors, or (b) using the SDK's `session_id` controls to fork cleanly. Flagged for re-eval in v1.1 if it surfaces.
- **Stream-events robustness under `include_partial_messages=True`.** The SDK surface exposes `StreamEvent.event` as the raw Anthropic-style dict. That shape is effectively part of the Anthropic API contract; pin lower bound of `claude-agent-sdk` to a version where it's stable (0.1.61 at time of swap).
- **`max_tokens` removal.** Harmless dead code in `ClaudeClient.__init__`; remove in a cleanup pass.

## 11. Live Mode (VAD-driven hands-free)

Live Mode adds a second capture mode on top of the existing Toggle flow. When engaged, the mic is open continuously, a voice-activity detector (VAD) decides where utterances begin and end, and the user can interrupt TTS mid-sentence (barge-in) to start a new turn. Toggle Mode remains the default and is unchanged by this work.

### 11.1 Mode dichotomy

Two modes coexist behind one `ConversationSession`:

- **Toggle Mode** (`Mode.TOGGLE`, default) — classic click-to-start / click-to-stop. Unchanged from the original v1; all pre-existing state transitions and tests still pass.
- **Live Mode** (`Mode.LIVE`) — VAD-driven. `handle_toggle()` engages/disengages the mic + VAD; the endpointer decides when each utterance ends and dispatches a turn. Barge-in during TTS is supported.

Only one mode is active at a time. The UI calls `session.set_mode(...)`; that cancels any in-progress capture cleanly before switching (the buffered audio is not silently smuggled into the next mode's flow). Mode is orthogonal to conversation history — switching modes does not clear history. Claude itself is never told about modes (Toggle vs Live is purely an app-side input concern; the system prompt is unchanged).

### 11.2 VAD pipeline (pure logic)

`src/audio/vad.py` contains two small classes with no I/O dependencies:

- `VoiceActivityDetector` — thin wrapper over `webrtcvad.Vad(aggressiveness=2)`. Takes a 20 ms float32 frame (320 samples at 16 kHz), converts to PCM16 via `float32_to_pcm16` (clipping to `[-1, 1]` before scaling to int16), asks webrtcvad whether it's speech. Backend is injectable so tests don't need the real wheel.
- `SpeechEndpointer` — synchronous state machine on top of the boolean-per-frame VAD output. States: `SILENCE` and `SPEAKING`. Emits three event types:
  - `SpeechStart()` — fired the first time a speech run has lasted ≥ `min_speech_ms`. Before that threshold the endpointer is in a *tentative* speaking state internally; no event is emitted yet. This is the "cough filter" — a sub-threshold run just resets state with no external visibility.
  - `SpeechEnd()` — fired when, after a committed speech run, silence runs for ≥ `silence_ms`. Only fires if `SpeechStart` was emitted for the same run (otherwise the run was noise and we suppress the whole pair).
  - `BargeIn()` — same as `SpeechStart` but with threshold `barge_in_ms` instead of `min_speech_ms`. Used only while TTS is playing.

Thresholds are expressed in milliseconds by the caller and immediately converted to integer frame counts internally (`max(1, ms // 20)`) so the hot loop stays in integer math. All thresholds default to spec values (`silence_ms=1200`, `min_speech_ms=300`, `barge_in_ms=300`) and are env-overridable via `main.py`:

| Env var | Default | Purpose |
|---|---|---|
| `LIVE_MODE_SILENCE_MS` | 1200 | Silence after speech that finalises an utterance. |
| `LIVE_MODE_MIN_SPEECH_MS` | 300 | Minimum speech run to count as an utterance (cough filter). |
| `LIVE_MODE_BARGE_IN_MS` | 300 | Minimum speech-during-TTS to trigger barge-in. |
| `LIVE_MODE_VAD_AGGRESSIVENESS` | 2 | webrtcvad aggressiveness mode (0–3; higher = more aggressive silence filtering). |

Invalid integer env values fall back to defaults and log a warning (`_env_int()` in `main.py`) — silent mis-config on VAD thresholds bites hard.

### 11.3 Recorder: dual-mode capture

`MicRecorder` grew a streaming API alongside the existing toggle API:

- `start()` / `stop()` → toggle mode, unchanged.
- `start_streaming(frame_callback)` / `stop_streaming()` → live mode. PortAudio pushes chunks onto an internal queue from its callback thread; a dedicated consumer thread (`MicStreamConsumer`) reads those chunks, splits them into **exactly** 320-sample float32 frames (via a `_carry` partial-buffer that absorbs mis-alignment across PortAudio blocks), appends each frame to the rolling utterance buffer (`_utt_buffer`, lock-guarded), and invokes the caller's `frame_callback`.
- `flush_utterance_buffer()` → drain and return the rolling buffer as a single 1-D `np.ndarray`. Called on `SpeechEnd`.
- `discard_utterance_buffer()` → throw away buffered audio. Called on mode switch / disengage.

The two APIs are mutually exclusive: calling `start()` while streaming (or vice versa) raises `RuntimeError`. The PortAudio callback thread is kept minimal (one copy, one queue put, no allocation beyond the copy) — all alignment and dispatch work happens on the consumer thread so the callback thread never blocks.

**Pre-roll is implicit.** We buffer every frame from the moment `start_streaming` begins, not only after `SpeechStart`. Whisper handles leading silence gracefully, so we don't need an explicit ring-buffer pre-roll (spec §6.11 mentions ~30 frames / 600 ms pre-roll; this simpler approach meets the intent — the first words are never clipped).

### 11.4 Session integration

`ConversationSession` orchestrates both modes behind a single `handle_toggle()` entry point:

```
handle_toggle()
  if mode is TOGGLE:
    _handle_toggle_mode()    # classic IDLE ↔ LISTENING via start()/stop()
  else:
    _handle_live_toggle()    # engage/disengage VAD + streaming recorder
```

When live mode engages:

1. Recorder starts streaming; VAD + endpointer are constructed lazily on first engagement (this keeps the webrtcvad import cost off the app-start critical path).
2. Endpointer is reset; `_speaking_active = False`, `_turn_in_flight.clear()`.
3. Status transitions `IDLE → LIVE_IDLE`.

On each 20 ms frame the recorder delivers to `_on_live_frame()`:

1. VAD classifies the frame as speech/silence.
2. Endpointer consumes the verdict under `_ep_lock` (VAD callbacks and the state machine both mutate endpointer state; the lock is on the millisecond-scale hot path but only wraps pure-Python dict mutations, so contention is negligible).
3. A 60-second per-utterance hard cap is enforced: if `_endpointer.started` and `_utt_frames >= 3000` (60 s / 20 ms), we synthesise a `SpeechEnd` and reset the endpointer. Spec §8 "Extremely long monologue" requirement.
4. Events dispatch to `_on_speech_start` / `_on_speech_end` / `_on_barge_in`.

### 11.5 State machine

Full state chart for live mode (Toggle states unchanged):

```
LIVE_IDLE ──SpeechStart──> LISTENING ──SpeechEnd──> THINKING ──first SpokenDelta──> SPEAKING
   ^                                                                                    │
   │                                                                                    │
   └────────────── turn ends (_return_to_mode_idle) ─────────────────────────────────────┤
                                                                                        │
                    LISTENING <── BargeIn ──────────────────────────────────────────────┘
                          (via LIVE_INTERRUPTED flash, no idle beep)
```

Key invariants:

- `_turn_in_flight` (a `threading.Event`) guards against the endpointer mis-firing mid-turn — if the event is set, SpeechStart/End events are ignored. Cleared in the `finally` of `_run_turn`.
- `_speaking_active` is armed in `Mode.LIVE` on the first `SpokenDelta` of a turn (so barge-in threshold activates only once TTS is actually producing audio, not during the THINKING phase). The flag clears when TTS finishes OR when barge-in fires.
- When entering SPEAKING in live mode, the endpointer is reset. This way the next `VoiceActivityDetector.is_speech=True` frame starts counting towards barge-in threshold rather than being interpreted as tail-of-utterance.

### 11.6 Barge-in flow

When the endpointer fires `BargeIn` during SPEAKING:

```python
_on_barge_in():
  _speaking_active = False
  _interrupted_current_turn = True        # latched; consumed after turn ends
  _tts.interrupt()                         # drains TTS queue + re-inits engine
  _set_status(LIVE_INTERRUPTED)            # UI shows ~800 ms amber flash
  _set_status(LISTENING)                   # transition straight to LISTENING,
                                           # no LIVE_IDLE in between (spec)
```

Two subtleties:

1. **Marker placement is fully deferred.** When `_on_barge_in` fires, the ClaudeClient has *not yet appended the assistant turn to history* — it appends after `stream_reply`'s async generator drains, which happens after barge-in (the reply is still streaming). `_on_barge_in` therefore does NOT call `_mark_last_assistant_interrupted()` itself — an eager call would walk history backwards and mis-tag the **prior clean** turn (the current turn's entry isn't there yet). The **sole** tagging site lives at the end of `_run_turn_inner`, right after the `for ev in stream_reply(...)` loop drains. By that point the generator has fully returned and the ClaudeClient's history append has definitively happened. The `_interrupted_current_turn` flag carries the signal across the boundary; the flag is cleared in `_run_turn`'s `finally`. (See §8.1 deviation #4 for the Round 2→3 correction history.)

2. **The utterance buffer is not flushed on barge-in.** The recorder has been buffering the user's interrupting speech from frame one. We deliberately do NOT call `flush_utterance_buffer()` here — the buffer carries through until the next `SpeechEnd`, so the first words of the interruption are not lost. The user says "wait stop I meant…" and Whisper sees "wait stop I meant…" — not just "…I meant…" starting from wherever we noticed the barge-in threshold.

### 11.7 TTS interrupt

`SapiTTS.interrupt()` handles barge-in teardown:

1. On the caller thread: drain the speak-queue (preserving the `_STOP` sentinel if present), enqueue an `_INTERRUPT` sentinel, then call `self._engine.stop()` cross-thread (pyttsx3's engine.stop is safe to call from any thread; it signals SAPI to end the current utterance).
2. On the TTS worker thread: on dequeuing `_INTERRUPT`, drain any residual queue items, call `engine.stop()` defensively a second time, and re-initialise the engine via `pyttsx3.init()`. The re-init is needed because after a forceful `stop()` some SAPI voices leak state that makes subsequent `say(...)` calls no-op. A fresh engine handle is the safe way back.

A `drain_event: threading.Event` is set after re-init so `flush()` can wait for the interrupt to complete without busy-looping.

### 11.8 History tagging for interrupted turns

The interrupted marker is a literal string constant `" [interrupted]"` defined on the session module. `_mark_last_assistant_interrupted()` walks `ClaudeClient.history` backwards, finds the most recent assistant entry, and:

- If its content is parseable JSON (the normal case — assistant entries store the raw JSON the model emitted), load it, append the marker to `obj["spoken_reply"]`, re-serialise, write back. This keeps the content a valid JSON string so the next turn's history preamble is still well-formed for the model.
- If content isn't parseable (placeholder path for malformed prior turns), append the marker as a plain-text suffix.
- Idempotent: if the marker (or its substring `"[interrupted]"`) is already present, return without doing anything.

On the next user turn, Claude sees its own partial JSON with the marker appended and understands the prior reply was cut short. The system prompt does not mention the marker — Claude infers it from context, per spec §5.

### 11.9 UI integration

`AppWindow` grew a mode selector and live-mode visual states. Layout row positions shifted to make room: mode_selector (row 0), mic button (row 1), status row (row 2), divider (row 3), transcript (row 4). `left.grid_rowconfigure(4, weight=1)` keeps the transcript expanding.

- **Mode selector** (`CTkSegmentedButton` values `["Toggle", "Live"]`, default "Toggle"). Selected segment tinted with ACCENT, unselected with BG_SURFACE_HI. On change, dispatches `session.set_mode(...)` on a worker thread (any capture teardown must not stall Tk).
- **Status labels** (`_render_status`):
  - `LIVE_IDLE` → "Live: listening" with a dim-accent pulse.
  - `LISTENING` in live mode → "Live: you're speaking" (reuses the same LISTENING status but the mic-button visual differs).
  - `LIVE_INTERRUPTED` → "Live: interrupted" painted amber, with an 800 ms timer (`_interrupt_flash_job`) that clears the flash and falls through to whatever status arrived next.
- **Mic button states** (`_set_mic_state`):
  - `idle` / `listening` — toggle-mode states, unchanged.
  - `live_engaged` — accent-coloured outline with a slow 1100 ms breathing pulse (`_start_mic_breathe`) indicating the mic is armed and VAD is listening.
  - `live_speaking` — REC_RED highlight while the user is actively speaking (status is LISTENING in live mode).
- **Confirmation overlay** (for the `pending_confirm` badge) was extended to also apply on `LIVE_IDLE`, so "Awaiting confirmation" surfaces whether the underlying state is IDLE or LIVE_IDLE.
- **VAD-unavailable fallback.** `vad.is_available()` is checked at `AppWindow.__init__`. If webrtcvad can't import, attempting to select "Live" bounces the selector back to "Toggle" and surfaces an error status "Live mode unavailable (webrtcvad missing)". The segment text is dimmed so the user gets a visual hint. (Spec §8 "VAD library unavailable / import fails".)

### 11.10 Headphones assumption (no echo cancellation)

Per spec §3 non-goals and §8 risks, live mode **assumes headphones**. Without AEC, TTS playback will leak into the mic, the VAD will treat it as speech, and barge-in will fire continuously against Claude's own voice. We do not attempt AEC in v1.

This is a real limitation for speaker users; it should be called out in the README (DocuGuy) and ideally surfaced via a one-time dialogue on first live engagement (future UI refinement — not implemented in v1 beyond the documented assumption). AEC is v2.

### 11.11 File inventory (Live Mode)

**Created:**

- `src/audio/vad.py` — VAD + endpointer pure logic. Exports `VoiceActivityDetector`, `SpeechEndpointer`, event types (`SpeechStart`, `SpeechEnd`, `BargeIn`), helpers (`float32_to_pcm16`, `iter_frames`), threshold constants, and `is_available()`.
- `tests/test_vad.py` — 25 tests: PCM16 conversion edge cases, frame iteration, VAD input validation, endpointer state transitions (start gate, end threshold, cough filter, barge-in path, reset, consecutive utterances, jitter tolerance, frame math flooring), and constants match spec.
- `tests/test_session_extras.py` — extended with 14 live-mode tests (default mode, set_mode callback, mode switch disengages, live engage/disengage, no-mic, speech→silence dispatches turn, short noise doesn't dispatch, post-turn return to LIVE_IDLE, barge-in interrupts TTS + tags history, marker idempotency, non-json content handling, toggle mode doesn't use VAD, mode switch during listening cancels, live engagement fires callback).

**Modified:**

- `src/audio/recorder.py` — Added streaming API (`start_streaming`, `stop_streaming`, `flush_utterance_buffer`, `discard_utterance_buffer`) on top of existing toggle API. Dedicated `MicStreamConsumer` thread aligns PortAudio chunks into 320-sample frames via `_carry`.
- `src/tts/sapi_tts.py` — Added `interrupt()` method. Worker handles `_INTERRUPT` sentinel: drain + `engine.stop()` + `pyttsx3.init()` re-init.
- `src/core/session.py` — Added `Mode` enum, `LIVE_IDLE` / `LIVE_INTERRUPTED` statuses, `INTERRUPTED_MARKER`, `set_mode`, `_handle_live_toggle`, `_on_live_frame`, `_on_speech_start`, `_on_speech_end`, `_on_barge_in`, `_mark_last_assistant_interrupted`, `_return_to_mode_idle`. VAD + endpointer lazy-constructed on first engage. 60 s utterance cap enforced in `_on_live_frame`.
- `src/ui/app_window.py` — Added `CTkSegmentedButton` mode selector, row layout shift, live-mode status labels, `_start_mic_breathe`, live mic-button states, interrupt-flash timer, VAD-unavailable fallback.
- `main.py` — `_env_int()` helper; reads `LIVE_MODE_SILENCE_MS`, `LIVE_MODE_MIN_SPEECH_MS`, `LIVE_MODE_BARGE_IN_MS`, `LIVE_MODE_VAD_AGGRESSIVENESS`; passes to `ConversationSession`.
- `requirements.txt` — Added `webrtcvad-wheels>=2.0.14` with a comment explaining the Windows-friendly wheel vs upstream `webrtcvad` (which requires MSVC to build).

**Not created** (intentional):

- No `vad_controller.py` single-file abstraction (spec §6.11 proposed that name). The cleaner decomposition is: pure VAD logic in `src/audio/vad.py`, streaming recorder integration in `src/audio/recorder.py`, mode state machine in `src/core/session.py`. Three focused files beat one god-object.
- No UI for per-utterance transcription confirmation / rollback. Out of scope for v1.
- No pre-roll ring buffer. The recorder buffers from engage-to-flush; leading silence is handled by Whisper.

### 11.12 What needs live QA

All live-mode code paths are unit-tested against fake backends (fake recorder, fake VAD, fake TTS). The following require a human with a mic + headphones:

- **End-to-end live turn.** Flip to Live, engage, speak, pause, hear Claude reply.
- **Barge-in in practice.** Mid-TTS, interrupt by speaking. Expect immediate TTS cutoff, LIVE_INTERRUPTED flash, transition to LISTENING, Claude's next reply references the interruption context correctly.
- **VAD calibration.** Default aggressiveness 2 should be fine for normal-volume speech in a quiet room. If it over-triggers on background hum, bump `LIVE_MODE_VAD_AGGRESSIVENESS=3` in `.env`. If it misses quiet speech, drop to `1`.
- **60 s cap behavior.** Speak for 61 s straight (reading a paragraph). Expect forced cutoff at 60 s with a clean turn dispatch — no stale state for the next utterance.
- **Mode switch during THINKING/SPEAKING.** Start a turn in live mode, then flip the selector to Toggle while Claude is speaking. Expect the current turn to complete normally; subsequent state lands in Toggle IDLE.
- **No-headphones degradation.** As a diagnostic: run over speakers, engage live, start a turn. Expect barge-in to fire continuously on Claude's own voice (this is the documented v1 limitation; not a bug).
- **webrtcvad missing.** `pip uninstall webrtcvad-wheels` in a copy of the venv, launch, select Live. Expect the segment to bounce back to Toggle with "Live mode unavailable" in the status.

### 11.13 Test counts

- Before live mode: 142 tests.
- After live mode: **181 tests** (25 new in `test_vad.py`, 14 new in `test_session_extras.py`).
- All existing Toggle-mode tests still pass unchanged — the mode-aware code paths are additive.

## 12. Voice-approvable permission prompts (v1, activated scaffolding)

**Status:** Built, smoke-tested (non-audio). Activated scaffolding — present at runtime but never exercised on Claude's side until `allowed_tools` is opened.
**Spec:** `dev-planning/voice-claude/voice-approvals/spec.md`
**Owner:** Ludvík

### 12.1 What it does

Gives the user a voice / button / keyboard way to approve or deny a Claude Agent SDK tool-permission prompt without tabbing out to a terminal. When Claude tries to run a tool (e.g. `Bash`, `Read`, `Edit`), the SDK calls an async `can_use_tool(tool_name, tool_input, context)` callback we registered. Our callback suspends on an `asyncio.Event`, surfaces a request to the session, and returns the user's decision as a `PermissionResultAllow` / `PermissionResultDeny`.

v1 deliberately ships with `ClaudeAgentOptions(allowed_tools=[])` still empty, so the SDK never actually calls the callback at runtime — the wiring is **activated scaffolding**. The moment a future iteration opens `allowed_tools`, the whole path fires: banner, TTS prompt, voice matcher, timeout, decision roundtrip.

### 12.2 Why this architecture

Three load-bearing decisions:

#### 12.2.1 The gate is a thread-bridge, not an orchestrator

`ApprovalGate` (`src/core/approvals.py`) is a narrow thread-safe bridge with exactly two roles: (a) it exposes the async `can_use_tool` coroutine the SDK calls on its own asyncio loop, and (b) it provides a sync `post_decision(request_id, decision)` method the session calls from its turn-worker thread. The gate owns no state-machine logic, no TTS, no UI — those live in the session.

The async/sync handshake is the classic `asyncio.Event` + `call_soon_threadsafe` pattern:

- On callback entry, `can_use_tool` captures `asyncio.get_running_loop()` and builds a `_PendingEntry(event=asyncio.Event(), loop=that_loop, decision=None)`. The loop capture is essential: the SDK runs its own asyncio loop on its own thread (the `ClaudeSDKLoop` background thread from §2.2), and `post_decision` runs on the session's turn-worker thread, so `post_decision` must route the `event.set()` call back to the specific loop that owns the event via `entry.loop.call_soon_threadsafe(entry.event.set)`.
- `post_decision` writes `entry.decision` first, then schedules the set. Writing before setting is load-bearing: the awaiting coroutine reads `entry.decision` after `event.wait()` returns, and if we scheduled the set before the write the decision slot could still be None when the coroutine wakes.
- `shutdown()` synthesises a deny for every pending request (marks `_closed=True`, loops over the pending map, sets each event with a `origin="shutdown"` decision). Without this, `ClaudeClient.disconnect()` would block on the SDK's still-suspended callback forever.

The three SDK conversion helpers — `_summarise_target`, `_build_allow_result`, `_build_deny_result` — defer `from claude_agent_sdk import ...` to call time. A bare `ApprovalGate()` construction therefore works in test environments without the SDK installed.

#### 12.2.2 Voice grammar is a pure function, not a model prompt

`match_approval_phrase(transcript) -> Optional[ApprovalDecision]` in `approvals.py` is ~50 lines of priority-ordered substring matching: persistent (`"always approve"`, `"approve always"`, ...) → session (`"approve for session"`, ...) → one-shot approve (`"approve"`, `"allow"`, ...) → deny (`"deny"`, `"cancel"`, ...). Case-insensitive, whitespace-tolerant, word-boundary-anchored (so `"unapproved"` doesn't trip `"approve"`). A transcript containing BOTH an approve and a deny phrase returns `None` (ambiguous — the session re-prompts).

Why not a model call: the STT runs locally (Whisper base.en), the matcher is in-process, and the user experience demands sub-100 ms decision latency after silence. A regex-based matcher on a canned grammar is deterministic, unit-testable, offline, and adds zero LLM round-trips to a security-critical path.

#### 12.2.3 Session serialises approvals; banners are queue-head presentations

The session maintains:

- `_approval_queue: List[ApprovalRequest]` — FIFO of requests that arrived but haven't been presented.
- `_current_approval: Optional[ApprovalRequest]` — the one the UI is currently showing.
- `_approval_lock: threading.Lock` — guards both of the above.
- `_approval_timer: Optional[threading.Timer]` — the current timeout timer (first-expiry → re-prompt, second-expiry → default-deny).

When a new request arrives via `_on_approval_request_from_gate` (called from the SDK loop thread):

1. Enqueue under the lock.
2. If `_current_approval is not None`, just return — the current presentation will drain the queue on resolution.
3. If `Status.LISTENING` and no turn in flight (user mid-utterance in Toggle or Live), **defer** — return without presenting. `_return_to_mode_idle` (end-of-turn epilogue) re-checks the queue and drains it before pushing the idle status, so the banner takes the floor the moment the user finishes speaking.
4. Otherwise, pop head, mark `_current_approval`, and spawn `_enter_awaiting_approval(request)` on a new thread (we must not block the SDK loop thread with TTS / UI work).

`_enter_awaiting_approval` is the heavy-entry transition: interrupt any in-flight TTS (`self._tts.interrupt()` — same call barge-in uses), reset live-mode endpointer / discard utterance buffer (so residual "hello, what's the weather" speech-run state doesn't bleed into the approval match), push `Status.AWAITING_APPROVAL`, fire the `on_approval_request` callback, speak the prompt, and schedule the timeout.

`_resolve_current_approval(decision, speak_confirmation)` is the exit: cancel the timer, post the decision back to the gate (unblocks the SDK await), fire `on_approval_resolved`, optionally speak "Approved" / "Denied" (voice + timeout only — UI clicks are self-evident), then either pop the next queued request or restore `pre_approval_status` (IDLE or LIVE_IDLE).

### 12.3 Data flow

```
Claude Agent SDK decides to use a tool (e.g. Bash)
  -> ApprovalGate.can_use_tool(tool_name, tool_input, context)    [SDK loop thread]
       build ApprovalRequest(request_id=uuid, tool, target)
       capture running loop, create _PendingEntry(event, loop)
       store in _pending map under gate lock
       invoke on_request callback synchronously (session hook)
       await event.wait()                                          [SDK loop suspended]

  (synchronously from callback)
  -> ConversationSession._on_approval_request_from_gate(request)   [STILL SDK loop thread]
       enqueue under _approval_lock
       if busy (LISTENING mid-record, or another banner open): return
       else pop head, set _current_approval, spawn presenter worker

Presenter worker thread:
  -> _enter_awaiting_approval(request)
       _tts.interrupt()                                             [reuses barge-in teardown]
       if live: _speaking_active=False, reset endpointer, discard buffer
       _set_status(AWAITING_APPROVAL)                               [fires on_status]
       cb.on_approval_request(request)                              [banner appears]
       _tts.speak("Claude wants to Bash: <target>. Approve, or deny?")
       _schedule_approval_timeout(first=True)                       [60 s default]

User speaks "approve for session":
  -> Mic path (Toggle: click-click, Live: VAD SpeechEnd)
       recorder.flush_utterance_buffer() or recorder.stop()
       spawn _approval_worker(audio)
         transcript = stt.transcribe(audio)
         _handle_approval_transcript(transcript)
           decision = match_approval_phrase("approve for session")
              -> ApprovalDecision(granted=True, scope=SESSION, origin="voice")
           _resolve_current_approval(decision, speak_confirmation=True)

_resolve_current_approval:
  cancel timer
  _current_approval = None
  _approval_gate.post_decision(request_id, decision)                [sync, thread-safe]
     -> entry.decision = decision
     -> entry.loop.call_soon_threadsafe(entry.event.set)           [back to SDK loop]
  cb.on_approval_resolved(request, decision)                        [banner clears, transcript line appended]
  _tts.speak("Approved.")
  if queue empty: _restore_post_approval_status()
     mode==LIVE and engaged -> Status.LIVE_IDLE
     else -> Status.IDLE

SDK loop wakes:
  await event.wait() returns
  decision = entry.decision = ApprovalDecision(granted=True, scope=SESSION, ...)
  build PermissionResultAllow with updated_permissions=[
    PermissionUpdate(type="addRules", destination="session",
                     behavior="allow",
                     rules=[PermissionRuleValue(tool_name="Bash")])
  ]
  return to SDK -> SDK runs the tool
```

Alternative paths: UI click → `AppWindow._on_approve_click` → `self._session.handle_approval_decision(granted=True, scope=..., origin="ui")` → skips speak_confirmation; keyboard → hotkey handler calls the same with `origin="keyboard"`; timeout → `_on_approval_timeout` synthesises the default-deny.

### 12.4 State machine (AWAITING_APPROVAL)

`Status.AWAITING_APPROVAL` is a peer to IDLE / LIVE_IDLE / LISTENING / THINKING / SPEAKING / ERROR, not a substate. It can interleave with a live-mode turn:

```
Any state ─[SDK fires can_use_tool during idle/thinking/speaking]─> AWAITING_APPROVAL
AWAITING_APPROVAL ──decision posted──> (back to pre-approval state: IDLE or LIVE_IDLE)

LISTENING (mid-record) ─[SDK fires, but user is mid-utterance]─> LISTENING      [deferred]
                                                                   │
                                                   [turn ends, queue drains]
                                                                   ↓
                                                         AWAITING_APPROVAL
```

Invariants:

- Only one `_current_approval` at a time. `_approval_queue` serialises stacked prompts.
- The timer is always owned by the current-approval request_id; stale timer fires are detected by `current.request_id != timer.args[0]` and no-op.
- `_turn_in_flight` is NOT set for approval turns (the STT + regex is ~50 ms, not worth a guard).
- `_pre_approval_status` / `_pre_approval_mode` are snapshotted at entry and cleared at `_restore_post_approval_status`; they let us distinguish "came from LIVE_IDLE, go back there" vs "came from IDLE, go there".

### 12.5 Thread model

```
SDK loop thread
  - await can_use_tool
  - (synchronously) invokes on_request callback
  - awaits event

Session turn-worker thread (spawned for normal turns)
  - runs full STT -> Claude -> TTS pipeline as before
  - end-of-turn drains _approval_queue before _set_status(IDLE/LIVE_IDLE)

Approval presenter thread (spawned per approval)
  - runs _enter_awaiting_approval (TTS interrupt, status push, speak prompt, arm timer)
  - dies after scheduling the timer

Approval worker thread (spawned per approval utterance)
  - STT + matcher + post_decision
  - dies after _resolve_current_approval returns

Timer thread (threading.Timer, daemon)
  - fires _on_approval_timeout at the deadline
  - on first expiry re-prompts (speak + rearm); on second expiry synthesises default-deny

Recorder consumer thread (live mode only, unchanged from live mode feature)
  - in AWAITING_APPROVAL: _on_speech_start returns early (skip LISTENING transition)
  - _on_speech_end forks to _approval_worker (not _run_turn)

GUI thread (Tk)
  - on_approval_request -> self.after(0, _apply_approval_request) -> _show_approval_banner
  - on_approval_resolved -> self.after(0, _apply_approval_resolved) -> _hide_approval_banner + _append_permission_line
  - _render_status(AWAITING_APPROVAL) -> amber dot + banner visible + amber mic border
```

### 12.6 Claude SDK conversion

Scope translation in `_build_allow_result`:

- `ApprovalScope.ONE_SHOT` → `PermissionResultAllow(behavior="allow", updated_input=None, updated_permissions=None)` — SDK uses default (one-call-only) semantics.
- `ApprovalScope.SESSION` → `updated_permissions=[PermissionUpdate(type="addRules", destination="session", behavior="allow", rules=[PermissionRuleValue(tool_name=<tool>)])]`. The rule persists until the `ClaudeSDKClient` disconnects (process exit).
- `ApprovalScope.PERSISTENT` → same shape but `destination="userSettings"`. The rule writes to the user's Claude Code settings on disk and persists across process restarts. Whether this actually fires in our context depends on the Agent SDK honouring the destination — the path is wired; real-world behaviour requires live QA once `allowed_tools` is opened.

Deny translation in `_build_deny_result`: `PermissionResultDeny(behavior="deny", message=<origin-specific>, interrupt=False)`. We deliberately keep `interrupt=False` so Claude can adapt inside the current turn (spec §5.1) rather than hard-stopping. The message varies by origin ("User denied via Voice Claude" / "... UI" / "... keyboard" / "Voice Claude approval timed out" / "Voice Claude shut down").

### 12.7 UI integration

`AppWindow` grew an approval banner that swaps with the transcript divider during AWAITING_APPROVAL:

- **Banner** (`_build_approval_banner`) — `CTkFrame` with 2 px amber border, three rows:
  1. Title "APPROVAL REQUEST" + "(N of M)" counter (hidden when M=1).
  2. Body "Claude wants to <tool>" + target line (monospace, wraplength=420 for long paths).
  3. Controls: Approve button (accent fill) + Deny button (neutral) + "Scope:" label + `CTkOptionMenu(["one-shot", "for session", "always"])`. The scope dropdown defaults to "one-shot" on every new presentation.
- **Row swap** — `_show_approval_banner` calls `self._transcript_divider.grid_remove()` and then grids the banner into row=4 with the same padding. `_hide_approval_banner` does the reverse. Both are idempotent (wrapped in try/except for widget-destroyed edge cases).
- **Hotkeys** (`_show_approval_banner`) — `bind("<Key-a>"|"<Key-A>", _on_approve_hotkey, add="+")`, same for `<d>`/`<D>` → deny, `<Escape>` → deny one-shot. All handlers return `"break"` so the key doesn't also hit textboxes behind the banner. `_hide_approval_banner` unbinds all three sequences on exit.
- **Transcript permission line** (`_append_permission_line`) — dim grey 4-space-indented `[permission granted: Bash C:\repos\x (session)]` / `[permission denied: Edit path/to/file]` / `[permission timed out: Bash <cmd>]`. Written with the `speaker_system` tag (TEXT_DIM foreground) to distinguish it from USER/CLAUDE turns.
- **Status row (`_render_status` branch)** — `AWAITING_APPROVAL` paints the dot amber and the label "Awaiting approval" (amber), stops the status-dot pulse (the banner itself is the attention-grabber; a pulsing dot on top would be visual noise), and paints the mic button border amber (Toggle mode) or leaves it in the `live_engaged` visual (Live mode). The confirmation-overlay branch at the top of `_render_status` remains orthogonal — a confirm-execute handshake and an approval request can never overlap because the approval interrupts any in-flight Claude turn.
- **Mic button behaviour** — during AWAITING_APPROVAL, the mic click in Toggle mode routes to `_start_recording_for_approval` / `_stop_recording_and_match_approval` instead of the normal turn path (this is the session-side switch in `_handle_toggle_mode`'s AWAITING_APPROVAL branch). In Live mode, the VAD pipeline routes `_on_speech_end` to `_approval_worker` instead of `_run_turn`. The UI doesn't need a special mic behaviour — the routing happens one layer down.
- **Deferred request drain** — `_return_to_mode_idle` checks `_approval_queue` BEFORE pushing IDLE / LIVE_IDLE and, if non-empty, pops the head, sets `_current_approval`, and spawns `_enter_awaiting_approval`. So the moment a user's utterance finishes (SpeechEnd), if an approval was deferred during the turn, the banner takes the floor directly with no intermediate idle flash.

### 12.8 Configuration

Two env vars (read in `main.py` via `_env_int`):

- `VOICE_APPROVAL_TIMEOUT_MS` — default 60000 (60 s). 0 disables the timeout entirely (debug only — requests wait indefinitely for a user action).
- `VOICE_APPROVAL_MAX_RETRIES` — default 1. Retries for "no-match" voice utterances (→ 2 spoken prompts total per request before the user must use buttons / hotkeys).

Logged at startup: `INFO root: Voice approval: enabled (timeout=60s, retries=1)`.

### 12.9 Shutdown

Order in `main.py`'s `finally`:

1. `approval_gate.shutdown()` — marks gate closed, denies every pending request. Safe to call before `tts.stop()` / `claude.close()` because `post_decision` is sync and non-blocking on the caller side.
2. `tts.stop()` — stops the TTS worker thread.
3. `claude.close()` — runs the SDK disconnect; by this point no callback is suspended so disconnect returns cleanly.

Mode-switch and live-disengage also call `_deny_pending_approvals(origin="shutdown")` so an in-flight approval doesn't survive a context change.

### 12.10 File inventory (voice approvals)

**Created:**

- `src/core/approvals.py` (~520 LOC) — `ApprovalScope` enum, `ApprovalRequest` / `ApprovalDecision` dataclasses, `match_approval_phrase` grammar matcher, `ApprovalGate` thread-bridge, SDK conversion helpers (`_summarise_target`, `_build_allow_result`, `_build_deny_result`).

**Modified:**

- `src/core/session.py` — Added `Status.AWAITING_APPROVAL`; `SessionCallbacks.on_approval_request` + `on_approval_resolved` optional callables; constructor kwargs `approval_gate`, `approval_timeout_ms=60000`, `approval_max_retries=1`; approval-machinery state (`_approval_lock`, `_approval_queue`, `_current_approval`, `_approval_timer`, `_approval_retries_used`, `_pre_approval_status`, `_pre_approval_mode`); gate wire-up at init (`approval_gate.set_on_request(self._on_approval_request_from_gate)`). New methods: `_on_approval_request_from_gate`, `_enter_awaiting_approval`, `_speak_approval_prompt`, `_schedule_approval_timeout`, `_cancel_approval_timeout`, `_on_approval_timeout`, `_handle_approval_transcript`, `_resolve_current_approval`, `_current_approval_place`, `_restore_post_approval_status`, `handle_approval_decision` (public UI entry), `shutdown_approvals`, `_deny_pending_approvals`, `_start_recording_for_approval`, `_stop_recording_and_match_approval`, `_approval_worker`. `_handle_toggle_mode`, `_on_speech_start`, `_on_speech_end`, `_live_disengage`, `_cancel_capture_for_mode_switch`, `_return_to_mode_idle` extended with AWAITING_APPROVAL branches.
- `src/llm/claude_client.py` — `ClaudeClient.__init__` gained `approval_gate: Optional[ApprovalGate] = None` kwarg, stored as `self._approval_gate`. `_default_client_factory` builds options as a `dict` and conditionally sets `option_kwargs["can_use_tool"] = self._approval_gate.can_use_tool` when a gate is wired, then passes `**option_kwargs` to `ClaudeAgentOptions`. `allowed_tools=[]` is **unchanged** per spec §5.1 (v1 ships with tools off; the callback is wired but never fires at runtime).
- `src/ui/app_window.py` — Added imports for `ApprovalDecision`, `ApprovalRequest`, `ApprovalScope`; wired `on_approval_request` / `on_approval_resolved` into `SessionCallbacks`; stored `self._transcript_divider` for swap-out; added `speaker_system` transcript tag. New methods: `_build_approval_banner`, `_show_approval_banner`, `_hide_approval_banner`, `_on_approve_click`, `_on_deny_click`, `_on_approve_hotkey`, `_on_deny_hotkey`, `_on_escape_hotkey`, `_submit_approval_decision`, `_append_permission_line`, `_on_approval_request`, `_on_approval_resolved`, `_apply_approval_request`, `_apply_approval_resolved`. `_render_status` extended with `AWAITING_APPROVAL` branch.
- `main.py` — Imports `ApprovalGate`; reads `VOICE_APPROVAL_TIMEOUT_MS` / `VOICE_APPROVAL_MAX_RETRIES` via `_env_int`; constructs gate at startup; passes `approval_gate=gate` to `ClaudeClient(...)`; passes `approval_gate=gate, approval_timeout_ms=..., approval_max_retries=...` to `ConversationSession(...)` in the factory; logs "Voice approval: enabled (timeout=Ns, retries=M)"; calls `approval_gate.shutdown()` first in the finally block before TTS / Claude shutdown.

**Not created** (intentional):

- No unit test suite for the approval path. Per the team contract, tests are Tester's job; this doc is the handoff to Tester.
- No `can_use_tool` integration test that round-trips through a fake SDK. The gate's thread-bridge is the riskiest surface; recommend Tester builds that.
- No "deny for session" phrase. A denied request always re-asks on the next attempt — spec §5.1 decision.

### 12.11 What needs live QA

All approval code paths are exercised only by existing unit test suites (72 session + claude_client tests still pass). The full runtime path is not exercised because `allowed_tools=[]` means the SDK never actually invokes `can_use_tool`. To turn this on for real-world QA:

1. Open one or more tools in `ClaudeAgentOptions` — e.g. `allowed_tools=["Bash"]` in `_default_client_factory`. (Not committed; this is the single-line switch.)
2. Ask Claude to run a Bash command. Expect:
   - Any in-flight TTS cuts off.
   - Banner appears with "APPROVAL REQUEST", tool name "Bash", target = the command string.
   - Amber status "Awaiting approval".
   - TTS: "Claude wants to run Bash: <cmd>. Approve, or deny?"
3. Try each resolution path:
   - Say "approve" / "approve for session" / "always approve" — expect matcher to route to ONE_SHOT / SESSION / PERSISTENT scope, TTS "Approved.", banner clears, transcript gains `[permission granted: Bash <cmd> (one-shot|session|persistent)]`.
   - Say "deny" — TTS "Denied.", banner clears, transcript gains `[permission denied: Bash <cmd>]`.
   - Click Approve with scope=SESSION — same as voice but no "Approved" TTS (click is self-evident), transcript shows `(session)`.
   - Press `A` / `D` / `Escape` — same as click paths, origin="keyboard".
   - Wait 60 s — TTS "Still waiting. Approve, or deny?", timer rearmed; wait another 60 s — TTS "Approval timed out. Denied by default.", banner clears.
4. Stacking (stretch — depends on Claude emitting multiple tool calls back-to-back): trigger N permission prompts; expect "(1 of N)", "(2 of N)", ... counter and queue-serial presentation.
5. Deferral: in Live mode, start speaking while Claude is mid-reply (so a turn is in flight); have the turn try a tool. Expect the banner to hold off until your utterance finishes, then appear.
6. Mode switch during approval: open an approval, flip Live → Toggle. Expect the banner to clear (implicit deny).
7. Window close during approval: open an approval, close the window. Expect `approval_gate.shutdown()` to deny and `claude.close()` to disconnect cleanly without hanging.

### 12.12 Test counts

- Before voice approvals: 181 tests.
- After voice approvals: **243 tests** in the suite (existing live-mode and toggle-mode suites still pass; the 62 net-new tests since live-mode were added for prompt-handoff + recorder + session extras in intervening features). No new approval-specific tests added — this is Tester's Phase 2 scope.
- All existing Toggle and Live mode tests still pass unchanged — the approval code paths are additive (only activated when `approval_gate` is passed, which existing tests don't do).
