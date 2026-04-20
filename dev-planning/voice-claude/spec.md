# Voice Chat with Claude — Desktop App (v1)

**Status:** Draft
**Project:** AIInterfaceApp
**Created:** 2026-04-17
**Planned with:** Buddy
**Owner:** Ludvík (ludvik@quix.io)

## 1. Summary

A local Python desktop app that lets the user have a hands-free voice conversation with Claude Opus 4.7, designed around a specific purpose: helping the user talk through a half-formed idea and, turn by turn, develop it into (a) a **structured brief** and (b) an **executable prompt** that another AI can be handed to act on. The user picks between **Toggle** mode (click/`F9` to start and stop) and **Live** mode (mic always open; VAD decides utterance boundaries; barge-in supported). Captured audio is transcribed locally with Whisper, sent to Claude via the Anthropic Python SDK with streaming enabled, and the streamed reply is spoken back through the system text-to-speech engine. On every turn, Claude also emits two living artifacts — a brief and a generated prompt — which the app renders in side panels that update incrementally as the conversation progresses. When the user verbally signals they want to hand the prompt off ("execute it"), Claude asks for confirmation in-voice; on affirmation, the app files the brief + prompt + transcript to disk under a slugified project name. Conversation is multi-turn within a single app session. The v1 runs offline except for the Claude API call — no paid STT/TTS services.

## 2. Goals (v1)

- Single-window desktop app on Windows 11.
- Voice-only conversational loop: click-to-start, click-to-stop (or press `F9`) in Toggle mode; always-open mic with VAD-driven utterance endpointing in Live mode; transcribe, send, hear reply.
- Local Whisper STT (no cloud dependency for transcription).
- System TTS (Windows SAPI via `pyttsx3`) for spoken reply.
- Streaming responses from Claude so TTS can begin before the full answer arrives (see §5 for the JSON-aware streaming approach).
- Multi-turn conversation memory held in process for the app's lifetime.
- Visible status indicator (idle / listening / thinking / speaking / awaiting-confirmation / live-idle / live-listening / live-interrupted) and scrolling transcript of the conversation.
- **Live-updating structured brief** in a side panel (markdown render).
- **Live-updating generated prompt** in a side panel (markdown render) with a one-click "Copy" button.
- **Voice-driven "Execute" handoff** — the user verbally signals "execute it" (or similar); Claude asks for spoken confirmation; on yes, the app writes `brief.md`, `prompt.md`, and `transcript.md` to a slugified project folder under `dev-planning/`.
- **Input mode selector** (Toggle / Live) at the top of the left pane, above the mic button. Default Toggle. Switching mid-session cleanly resets any in-progress recording.
- **Barge-in (Live mode only)** — user can interrupt TTS by speaking; TTS stops immediately and the next utterance starts recording.
- Prompt caching on the system prompt (`cache_control: {"type": "ephemeral"}`, 5-minute TTL) so costs stay flat as the conversation grows. The system prompt is now substantial, so caching matters more than before.
- API key loaded from a local `.env` file; key never committed.

## 3. Non-goals (v1)

- Push-to-talk / hold-to-speak (v1 is a latching toggle in Toggle mode; Live mode is always-on while engaged).
- Persistent conversation history across app restarts.
- Image or drawing-tablet input.
- Paid TTS (ElevenLabs) or cloud STT (Whisper API).
- Multi-user, networked, or packaged/installer distribution.
- Echo cancellation / AEC — v1 assumes headphone use (see §8).
- Wake-word detection.
- Custom VAD thresholds in the UI (configurable only via env var in v1).
- Cross-platform packaging (macOS / Linux) — Windows only for v1.
- Manual "export now" UI button for brief / generated prompt (the voice-triggered Execute handoff is the v1 export path; a File > Save menu is v2).
- Multi-project / named-session history (v2).

## 4. User stories / scenarios

1. **Happy path — single turn (Toggle mode).** User launches the app, sees idle state, mode selector defaulted to Toggle, empty transcript, empty brief/prompt panes. Clicks the mic button (or presses `F9`); status flips to "Listening" and the button visually latches. User describes a rough idea out loud. Clicks the mic button again (or presses `F9`); status flips to "Thinking", audio is transcribed and the user turn appears in the transcript. Claude starts streaming a reply; status flips to "Speaking" and the reply is spoken aloud while the text scrolls in. As the rest of the JSON arrives, the brief pane and generated-prompt pane update. When speech finishes, status returns to "Idle".
2. **Live-mode happy path.** User flips the mode selector to "Live" and clicks the mic button (or presses `F9`) to engage live mode. Status shows "Live: listening" and the mic button shows a slow breathing pulse. User starts speaking; status flips to "Live: you're speaking". User pauses for ~1.2s; VAD finalises the utterance, status flips to "Thinking", Claude streams back, status flips to "Speaking" and TTS plays. TTS finishes; status returns to "Live: listening" (mic still open). User speaks the next turn without touching anything.
3. **Live-mode barge-in.** Mid-TTS, user starts talking. VAD detects ≥300ms of speech while SPEAKING; TTS is flushed instantly, the assistant turn is stored in history with an appended `[interrupted]` marker on whatever was emitted so far, status flashes "Live: interrupted" briefly, then flips to LISTENING, and the incoming utterance is recorded. No intermediate idle state.
4. **Mode switch mid-session.** User is in Live mode, currently LIVE_IDLE. They flip the mode selector to Toggle. Any in-progress recording is discarded cleanly; state returns to IDLE. The mic button reverts to Toggle behaviour. Conversation history is preserved.
5. **Multi-turn idea refinement.** User speaks again to add context or answer Claude's single follow-up question. Brief and generated prompt mature with each turn — sections get filled in, the prompt sharpens. The assistant asks at most one focused follow-up per turn.
6. **Copy-out.** User is satisfied with the generated prompt, clicks "Copy" on the generated-prompt pane, pastes it into another AI tool.
7. **Voice-driven execute handoff.** User, satisfied with how the brief and prompt look, says "Okay, go ahead and execute it." Claude detects execute intent, does not save yet — its next turn speaks "Confirm execution, sir?" (or equivalent calm phrasing) and sets `action: "confirm_execute"` in the JSON. The UI shows an "Awaiting confirmation" badge on the status indicator and highlights the Generated Prompt pane. User says "Yes, do it." Claude's next turn sets `action: "execute"` with a `project_name` field (either inferred from the conversation or asked for on the confirm turn). The app slugifies the name, creates `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\<slug>\`, writes `brief.md`, `prompt.md`, `transcript.md`, flashes a success status ("Filed under `<slug>`"), and Claude confirms verbally.
8. **Execute cancelled.** After Claude asks for confirmation, the user says "Actually no, hold off." Claude drops back to `action: null`, speaks a brief cancellation acknowledgement, and the UI badge clears. No files are written.
9. **Execute with no prompt yet.** Very early in the conversation the user says "Execute it" before the generated_prompt is substantive. Claude pushes back gently in `spoken_reply` ("Prompt's still thin — give me a bit more to work with, sir.") and does NOT emit `confirm_execute`.
10. **Slug collision.** User executes a second idea and picks a project name that already has a directory. The app appends a numeric suffix (`-2`, `-3`, …) rather than overwriting.
11. **Mid-thought correction.** User clicks mic, speaks, then clicks off. Doesn't like how the transcript came out — in v1 there's no edit; they just clarify in the next turn. (Edit/retry is v2.)
12. **Missing mic.** User launches with no input device. App shows a clear status message ("No microphone detected"), disables the mic button and mode selector, and ignores `F9`.
13. **API failure.** Claude call errors (network drop, 529, auth). The user-turn stays in the transcript, an assistant turn with an error message is appended, TTS reads "Something went wrong, please try again", brief/prompt panes are unchanged, status returns to idle (or LIVE_IDLE in live mode).
14. **Malformed model output.** Claude returns text that fails to parse as the expected JSON. App speaks a fallback ("Sorry, I had trouble structuring that — can you repeat?"), keeps brief/prompt panes unchanged, logs the raw response, returns to idle / LIVE_IDLE.

## 5. Proposed design

One Python process. A GUI thread owns the window, the mode selector, the toggle button, and the `F9` global-ish hotkey binding (tk key binding on the focused window suffices for v1; system-wide hotkey is v2). The input pipeline supports **two modes** behind a common interface:

- **Toggle mode:** when the user latches the button on, a dedicated **audio capture thread** streams 16 kHz mono PCM from `sounddevice` into a bounded in-memory buffer. When the user latches off, the capture thread stops and hands the concatenated buffer to the worker. This is unchanged from the previous draft.
- **Live mode:** when engaged, the audio capture thread runs continuously. Incoming 16 kHz mono PCM is fed into a **VAD processor** (webrtcvad, aggressiveness mode 2) frame-by-frame. The VAD processor emits utterance events: `utterance_start` (first speech frame in a run), `utterance_end` (1200ms of sustained silence after speech), and `speech_detected_during_tts` (used for barge-in). On `utterance_end`, if the utterance was at least 300ms of actual speech, the buffered PCM is handed to the worker exactly as in Toggle mode. Utterances shorter than 300ms of speech are silently discarded.

From the worker's perspective the two modes are identical: it receives an audio buffer, runs Whisper, opens an Anthropic streaming request, stream-parses the JSON, drives TTS sentence-by-sentence, updates panes, runs the execute state machine. The only mode-specific behaviour is what happens **after** a turn completes — in Toggle mode the state returns to IDLE and the user must click again; in Live mode the state returns to LIVE_IDLE with the mic still open.

**Barge-in** is live-mode-only. While the session is in SPEAKING, the VAD processor keeps running on the live mic stream. If ≥300ms of speech is detected during TTS playback, the orchestrator:

1. Calls `tts.stop()` which flushes the pyttsx3 queue immediately (does not wait for current sentence to finish).
2. Cancels the in-progress Anthropic stream if still active (SDK context manager abort).
3. Marks the in-progress assistant turn as interrupted: whatever text was already emitted in `spoken_reply` is stored in history with a trailing `[interrupted]` marker appended. `brief` and `generated_prompt` panes are NOT updated from the interrupted turn (we only update on clean `TurnDone`).
4. Transitions directly SPEAKING → LISTENING (no LIVE_IDLE in between) and starts capturing the new utterance.

Why this shape:

- **GUI thread isolation** — Tk event loops must not block. All work happens off-thread with results marshalled back via thread-safe queues or `root.after`.
- **Dedicated audio thread** — PortAudio callbacks must not be blocked by GUI or network work.
- **VAD is a processor, not a separate capture pipeline** — same audio thread feeds both the recording buffer and the VAD. Cleanly shared between modes.
- **Streaming API + sentence-chunked TTS, JSON-aware** — The model is required to emit a JSON object with `spoken_reply` as the **first** field. A simple incremental parser watches the stream; while inside the `spoken_reply` string value, each chunk of content is appended to a running buffer and flushed to TTS on sentence boundaries (`.`, `!`, `?`). When the `spoken_reply` string closes, TTS stops receiving deltas; parsing continues and `brief` + `generated_prompt` are applied to the UI on completion of each respective string. The `action` and `project_name` fields are read from the fully-parsed JSON once the stream completes (they do not need incremental treatment).
- **Execute handoff is a two-turn state machine driven by the model, not the app.** The app does not parse the transcript for keywords. Instead the system prompt instructs Claude to detect execution intent from natural-language context and signal via the `action` field. The orchestrator holds a tiny state (`pending_confirm: bool`) and refuses to run `execute` unless the previous turn was `confirm_execute`.
- **Worker thread per turn, not per token** — keeps the model simple. Only one turn is in flight at a time in v1; barge-in cancels an in-flight turn and starts a new one.

### 5.1 JSON-aware streaming — the non-trivial bit

Streaming + structured output are in tension: you cannot naively send partial JSON to TTS. Two acceptable paths:

- **Path A (preferred): stream-parse with field-ordered contract.**
  - System prompt mandates field order: `spoken_reply` first, then `brief`, then `generated_prompt`, then optional `action`, then optional `project_name`.
  - Maintain an incremental state machine over the stream: `WAITING_FOR_OBJECT -> WAITING_FOR_SPOKEN_KEY -> IN_SPOKEN_VALUE -> AFTER_SPOKEN -> IN_BRIEF_VALUE -> IN_PROMPT_VALUE -> TAIL -> DONE`.
  - Character-by-character (or delta-by-delta) scan. Handle JSON string escapes (`\"`, `\\`, `\n`) correctly. While `IN_SPOKEN_VALUE`, append decoded characters to a sentence buffer; on sentence-terminator, flush that sentence to the TTS queue.
  - On transitioning out of `IN_SPOKEN_VALUE`, flush any residual buffered text.
  - Once the full response is received, do a final `json.loads` for validation and extract `brief`, `generated_prompt`, and the optional `action` / `project_name` fields for the UI and the execute handler.
  - A small home-grown parser is fine here; do not pull in a full streaming-JSON library for v1.
- **Path B (acceptable fallback): non-streaming.**
  - Collect the entire response, `json.loads` it, then feed `spoken_reply` to TTS in one shot and render brief/prompt/action.
  - Simpler, but adds perceived latency equal to the full generation time.
  - If Path A proves fragile in early implementation, fall back to Path B and document the regression.

ArchDev chooses Path A first; if it destabilizes the pipeline, flip to Path B without blocking v1.

### 5.2 GUI framework choice: `customtkinter`

Recommendation: **`customtkinter`** for v1.

Reasoning:

- Small dependency, minimal boilerplate, modern look out of the box, ships on pip, plays well with worker-thread bridging via `self.after`.
- `CTkTextbox` works well for each of the three panes (transcript, brief, generated prompt). Basic markdown rendering is acceptable as plain text with minor tag styling for v1; a true markdown-to-rich-text render is v2.
- `CTkFrame` + grid gives a clean three-pane layout.
- `CTkSegmentedButton` or `CTkOptionMenu` works well for the Toggle / Live mode selector.
- **Caveat for v2:** drawing-tablet ink capture will likely need pressure/tilt events and a robust canvas. `customtkinter`'s canvas is tkinter's canvas — fine for simple strokes but not great for pressure-sensitive input. If the drawing-tablet feature becomes a priority, re-evaluate and port to **`PySide6`** (`QTabletEvent` natively). Keep the app's core (audio, STT, Claude, TTS, JSON-parse) decoupled from the GUI layer so a port later is contained to one module.

## 6. Sub-features / work breakdown

### 6.1 Project bootstrap — **ArchDev**
- Create folder structure (see §10).
- `pyproject.toml` or `requirements.txt` with pinned deps: `anthropic`, `customtkinter`, `sounddevice`, `numpy`, `faster-whisper`, `pyttsx3`, `python-dotenv`, `webrtcvad-wheels` (Windows-friendly wheels; falls back to upstream `webrtcvad` if that works).
- `.env.example` with `ANTHROPIC_API_KEY=` placeholder and the new `LIVE_MODE_SILENCE_MS` knob commented out (default `1200`).
- `.gitignore` excluding `.env`, `__pycache__`, model cache dirs, `.venv/`.
- `README.md` with install + run instructions (DocuGuy can own the prose; ArchDev drops the stub).
- No dependencies on other sub-features.

### 6.2 Audio capture module — **ArchDev**
- File: `src/audio/recorder.py`.
- Class `MicRecorder` exposing `start()`, `stop() -> np.ndarray`, `is_recording: bool`, `device_available() -> bool`, plus a `start_streaming(callback)` / `stop_streaming()` pair for Live mode where the callback receives 20ms frames as they arrive.
- 16 kHz mono float32 via `sounddevice.InputStream`, callback pushes chunks to a `queue.Queue` for Toggle mode; for Live mode, chunks are also delivered synchronously to the streaming callback (for VAD) while being buffered for utterance capture.
- On `stop()`, drain the queue and return a single `np.ndarray`.
- No resampling — keep it dumb.
- Dependencies: none.

### 6.3 STT module — **ArchDev**
- File: `src/stt/whisper_stt.py`.
- Wrap `faster-whisper`. Load model once at app start. **Default model: `base.en`** (faster; good enough for clear-speech idea-dump sessions). Configurable via env var `WHISPER_MODEL_SIZE`. Note: `small.en` is a drop-in upgrade if accuracy proves insufficient — swap the env var, no code change.
- Function `transcribe(audio: np.ndarray, sample_rate: int) -> str`.
- Runs on the worker thread; do not call from the GUI thread.
- Dependencies: 6.2.

### 6.4 Claude client module — **ArchDev**
- File: `src/llm/claude_client.py`.
- Holds the conversation: `list[dict]` of `{"role": ..., "content": ...}`. Note: the `content` of assistant turns stored in history is the **raw JSON string** the model emitted — so Claude sees its own prior structured output and continues to evolve the brief/prompt coherently, and can see whether the previous turn was a `confirm_execute` turn when deciding how to handle the user's current message. For interrupted turns (barge-in), the stored content is the partial JSON string emitted so far with a trailing `[interrupted]` marker appended outside the JSON; on the next turn the model sees plainly that its prior response was cut short.
- Method `stream_reply(user_text: str) -> Iterator[StreamEvent]` where `StreamEvent` is one of:
  - `SpokenDelta(text: str)` — newly emitted characters inside the `spoken_reply` string (already JSON-unescaped).
  - `SpokenDone()` — `spoken_reply` string closed.
  - `TurnDone(brief: str, generated_prompt: str, action: str | None, project_name: str | None, raw_json: str)` — emitted once the full response parses successfully. `action` is one of `"confirm_execute"`, `"execute"`, or `None`. `project_name` is only populated when `action == "execute"`.
  - `ParseError(raw: str)` — emitted if the assembled response fails to parse.
- The stream is cancellable: caller can call a `cancel()` method on the iterator (or use the SDK context manager's abort) to stop a turn in flight for barge-in.
- Internally uses `client.messages.stream(...)` with `model="claude-opus-4-7"`, `max_tokens` (configurable), the full history, and a system prompt **with `cache_control: {"type": "ephemeral"}`** on the system block.
- System prompt lives in `src/llm/system_prompt.py` as a module-level constant (byte-identical across turns; cache hit depends on exact match).
- Incremental JSON parser lives in `src/llm/stream_parser.py` and is covered by its own unit tests.
- Dependencies: 6.1 (env loading).

### 6.5 TTS module — **ArchDev**
- File: `src/tts/sapi_tts.py`.
- Class `SapiTTS` wrapping `pyttsx3`. Runs its own thread with a `queue.Queue[str]` input.
- Public API: `speak(text: str)` (enqueue), `flush()` (wait until queue drains), `stop()` (immediate: clear pending queue **and** interrupt the currently-speaking utterance via `engine.stop()`; used for barge-in), `is_speaking() -> bool`.
- Consumer pulls strings and calls `engine.say(s); engine.runAndWait()`. `stop()` sets a flag checked between utterances and calls `engine.stop()` to interrupt the current one; on Windows SAPI this is well supported.
- The streaming turn pipeline (6.4 → here) splits spoken-reply text on sentence-ending punctuation before enqueuing, so speech starts within a sentence or two of the first token.
- Dependencies: none directly; used by 6.7.

### 6.6 GUI — **FrontEndEsthetic** + **ArchDev**
- File: `src/ui/app_window.py`.
- Single window; `customtkinter.CTk`. Grid layout, three panes (see §11).
- Widgets:
  - **Left/main pane (column 0, rows 0-2):**
    - **Mode selector** at the very top: `CTkSegmentedButton` or equivalent with two options, "Toggle" and "Live". Default "Toggle". Sits above the mic button.
    - Big circular toggle mic button (top center of pane). Visual states depend on mode:
      - **Toggle mode:** idle (grey mic icon), listening (red, pulsing), disabled (greyed, no mic).
      - **Live mode:** disengaged (grey mic icon, "LIVE" sub-label), engaged-and-idle (accent colour, slow breathing pulse, "LIVE" sub-label), engaged-and-detecting-speech (brighter highlight).
    - Status label under the button: `Idle` / `Listening…` / `Thinking…` / `Speaking…` / `Awaiting confirmation` / `Filed under <slug>` / `Live: listening` / `Live: you're speaking` / `Live: interrupted` / `Error: <msg>`.
    - Transcript `CTkTextbox` (scrollable), alternating user / Claude turns (Claude's `spoken_reply` only, not the JSON envelope), newest at bottom, auto-scroll. Interrupted assistant turns are suffixed with ` [interrupted]` in the transcript.
  - **Right-top pane (column 1, row 0):** "Brief" header + read-only `CTkTextbox` showing the latest `brief` markdown.
  - **Right-bottom pane (column 1, row 1):** "Generated prompt" header + read-only `CTkTextbox` showing the latest `generated_prompt` markdown + a "Copy" button in the pane header that copies the raw markdown to clipboard.
- **Confirmation state visuals:** while the session is in the `pending_confirm` state (i.e., the most recent model turn had `action == "confirm_execute"`), the status indicator shows an "Awaiting confirmation" badge and the Generated Prompt pane gets a highlighted border (e.g., accent-colour outline). Both clear when the state resolves (execute, cancel, or topic change).
- **Execute success feedback:** on successful file write, status label flashes "Filed under `<slug>`" for ~3 seconds before returning to `Idle` / `Live: listening` depending on mode.
- **Mode switch behaviour:** switching the selector mid-session calls `session.set_mode(new_mode)`, which cleanly resets any in-progress recording (discards buffer, cancels any pending VAD state) and transitions the state machine to `IDLE` (Toggle) or `LIVE_IDLE` (Live, if re-engaged). If a turn is currently in flight (THINKING or SPEAKING), the switch is deferred until the turn completes; meanwhile the selector shows a subtle "pending" state.
- **Key bindings:** `F9` on the root window toggles mic (same code path as the button click, mode-aware). `F9` is ignored when the button is disabled.
- GUI thread never blocks. Worker results marshalled back via `self.after(0, callback)`.
- Dependencies: 6.2, 6.3, 6.4, 6.5, 6.7, 6.8, 6.11.

### 6.7 Turn orchestrator — **ArchDev**
- File: `src/core/session.py`.
- Class `ConversationSession` that wires recorder + VAD + STT + Claude client + TTS + execute handler and exposes a single `handle_toggle()` method plus `set_mode(mode)`, status callbacks, and pane-update callbacks.
- State machine (see §8 diagram):
  - **Toggle mode:** `IDLE -> LISTENING -> THINKING -> SPEAKING -> IDLE`.
  - **Live mode:** `LIVE_IDLE -> LISTENING -> THINKING -> SPEAKING -> LIVE_IDLE` with a barge-in edge `SPEAKING -> LISTENING`.
  - An orthogonal boolean `pending_confirm` is toggled by the execute handler (see 6.8) and surfaced to the UI for the "Awaiting confirmation" badge.
- Owns the worker thread for a turn; refuses to start a new turn while one is in flight (button disabled and `F9` ignored during `THINKING`/`SPEAKING` in Toggle mode until back to `IDLE`). In Live mode, `THINKING`/`SPEAKING` still accept barge-in via VAD.
- Consumes `StreamEvent`s from the Claude client:
  - `SpokenDelta` → append to TTS sentence-buffer, flush complete sentences to TTS, also append to transcript live.
  - `SpokenDone` → flush any trailing sentence.
  - `TurnDone` → update brief pane, update generated-prompt pane, store assistant turn (raw JSON) in history, delegate `(action, project_name)` to the execute handler (6.8), wait for TTS to drain, flip to `IDLE` / `LIVE_IDLE`.
  - `ParseError` → speak fallback sentence, do not mutate panes, store a safe placeholder in history, flip to `IDLE` / `LIVE_IDLE`.
- Consumes VAD events from the Live-mode controller (6.11):
  - `utterance_start` during `LIVE_IDLE` → transition to `LISTENING`, begin utterance buffer.
  - `utterance_end` during `LISTENING` → if the utterance met the 300ms minimum, hand the buffer to the worker and transition to `THINKING`; otherwise discard and return to `LIVE_IDLE`.
  - `speech_detected_during_tts` (≥300ms sustained) during `SPEAKING` → trigger barge-in: call `tts.stop()`, cancel the Claude stream if still active, mark the in-progress turn as interrupted (append `[interrupted]` to whatever was stored), transition directly to `LISTENING` and start the new utterance buffer.
- Dependencies: 6.2–6.6, 6.8, 6.11.

### 6.8 Execute-action handler — **ArchDev**
- File: `src/core/execute_handler.py`.
- Responsibility: parse the `action` field from each `TurnDone`, run the confirm → execute state machine, and on `execute` write artifact files to disk.
- Class `ExecuteHandler` with:
  - Internal flag `pending_confirm: bool` (initially `False`).
  - Method `handle(action: str | None, project_name: str | None, brief: str, generated_prompt: str, history: list[Message]) -> ExecuteResult` called once per turn after `TurnDone`.
  - `ExecuteResult` is one of: `NoOp`, `ConfirmPending`, `Executed(slug: str, path: Path)`, `Cancelled`, `Rejected(reason: str)`.
- State transitions:
  - On `action is None` and `pending_confirm is True` → treat as cancellation (`Cancelled`), clear flag. (The model is expected to emit explicit cancellation language in `spoken_reply` when this happens.)
  - On `action is None` and `pending_confirm is False` → `NoOp`.
  - On `action == "confirm_execute"` → set flag, return `ConfirmPending`.
  - On `action == "execute"` and `pending_confirm is True` → perform write, clear flag, return `Executed`.
  - On `action == "execute"` and `pending_confirm is False` → `Rejected("no prior confirm")`. The orchestrator logs and does not write. The model is expected to follow the contract, so this is a defensive guard.
- File write logic (on `Executed`):
  - Base dir: `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\`.
  - Slugify `project_name`: lowercase, replace runs of non-alphanumerics with `-`, strip leading/trailing `-`. Empty / all-junk slugs → fall back to `untitled`.
  - Collision handling: if `<base>/<slug>/` exists, try `<slug>-2`, `<slug>-3`, …, incrementing until a free directory name is found. Never overwrite.
  - Create directory, write three files:
    - `brief.md` — the latest `brief` markdown as-is.
    - `prompt.md` — the latest `generated_prompt` markdown as-is.
    - `transcript.md` — a markdown rendering of the conversation history. Each turn: a `## You` / `## Claude` header and the content. For Claude turns, use the `spoken_reply` extracted from the stored raw JSON (not the full JSON envelope); for interrupted turns append ` [interrupted]` after the content. Include a top-level `# Transcript — <slug>` heading and a timestamp line.
  - Return `Executed(slug, path)` so the orchestrator can flash the UI status and trigger Claude's verbal confirmation ("Filed under `<slug>`. Ready when you are.") — the verbal confirmation comes from Claude's *next* turn's `spoken_reply`; the UI flash is driven immediately by the handler result.
- Exposes a callback hook `on_state_change(pending_confirm: bool)` so the GUI can add/remove the "Awaiting confirmation" badge and the pane highlight.
- Pure-Python; no threads of its own (runs on the worker thread).
- Dependencies: 6.4 (consumes TurnDone data), 6.7 (invoked by the orchestrator).

### 6.9 Smoke tests — **Tester**
- `tests/test_claude_client_cache.py` — mock Anthropic client; assert a system block carries `cache_control: {"type": "ephemeral"}` and message history is forwarded correctly.
- `tests/test_stream_parser.py` — feed hand-crafted streamed JSON (including chunk boundaries mid-escape-sequence and mid-multibyte, and including optional `action` / `project_name` tail fields) to the incremental parser; assert correct `SpokenDelta` / `SpokenDone` / `TurnDone` sequencing and JSON-unescape correctness.
- `tests/test_session_state.py` — drive state machine with fake modules; assert forbidden transitions raise. Includes the Live-mode state chart.
- `tests/test_execute_handler.py` — exhaustive coverage of the confirm → execute state machine: `confirm_execute` sets flag; subsequent `execute` writes files; `execute` without prior confirm is rejected; `action: null` after `confirm_execute` clears the flag as cancellation; slug collision appends `-2`, `-3`; slug with unicode / punctuation normalises; `untitled` fallback on empty/all-junk names; artifact file contents match expected structure.
- `tests/test_recorder_no_device.py` — patch sounddevice to raise; recorder reports unavailable cleanly.
- `tests/test_vad_endpointing.py` — feed synthetic audio frames (all-silence → ramped speech energy → silence) to the VAD controller; assert `utterance_start`, `utterance_end`, minimum-length filtering (sub-300ms utterances discarded), configurable silence threshold (env var override), and frame-size correctness.
- `tests/test_barge_in.py` — simulate an in-progress SPEAKING state; inject VAD `speech_detected_during_tts` event; assert TTS stop is called, Claude stream cancel is called, history stores the partial assistant turn with `[interrupted]` marker, and state transitions SPEAKING → LISTENING without visiting LIVE_IDLE.
- `tests/test_mode_switch.py` — assert `set_mode()` mid-session cleanly resets in-progress recording and transitions state correctly; assert deferral when a turn is in flight.
- No end-to-end audio tests in v1 (manual QA).
- Dependencies: 6.2, 6.4, 6.7, 6.8, 6.11.

### 6.10 README + usage doc — **DocuGuy**
- Install, `.env` setup, running, model size tuning (`base.en` default, `small.en` upgrade path), `F9` hotkey note, troubleshooting (no mic, API key missing, slow STT, JSON parse errors).
- Section explaining **Toggle vs Live mode**: what each does, when to use which, how to switch, the headphones assumption for Live mode, the `LIVE_MODE_SILENCE_MS` env var.
- Brief section on the voice-driven Execute flow: the user phrases it picks up on, the confirmation step, where files land on disk, slug collision behaviour.
- Dependencies: 6.1, 6.8, 6.11.

### 6.11 Live mode / VAD / barge-in — **ArchDev**
- File: `src/audio/vad_controller.py` (plus small integration surface in `src/core/session.py`).
- Class `VadController` wraps `webrtcvad.Vad(mode=2)` (aggressiveness mode 2, balanced). Exposes:
  - `feed(frame_pcm16: bytes)` — pushes one 20ms frame of 16 kHz mono 16-bit PCM into the VAD. Returns an event (or `None`) from the set `{None, utterance_start, utterance_end, speech_detected_during_tts}`.
  - `reset()` — drops any in-progress utterance state (used on mode switch / barge-in finalisation).
  - `set_tts_active(active: bool)` — tells the controller whether TTS is currently playing, so it knows to emit `speech_detected_during_tts` instead of `utterance_start` when speech is detected during playback.
- Internal state:
  - Ring buffer of the last ~30 frames for pre-utterance padding (so the first words of an utterance aren't clipped). When `utterance_start` fires, the buffered frames are prepended to the captured utterance.
  - Counters: consecutive-speech-frames (to debounce start detection at ~60ms of speech) and consecutive-silence-frames (to fire `utterance_end` at `LIVE_MODE_SILENCE_MS` default 1200ms of sustained silence).
  - Minimum utterance length gate: total speech frames within the utterance must be ≥ 300ms; otherwise the utterance is suppressed at finalization.
- **Audio format adapter:** The recorder produces float32 PCM; webrtcvad expects 16-bit linear PCM at 8/16/32/48 kHz. Convert float32 → int16 in the VAD path; keep the captured utterance as float32 for Whisper.
- **Frame size:** 20ms at 16 kHz = 320 samples per frame. The recorder's `start_streaming` callback feeds frames in this exact size (buffering internally as needed).
- **Config:** `LIVE_MODE_SILENCE_MS` env var (default 1200). Hard-coded constants for VAD aggressiveness (`2`), min-utterance-ms (`300`), pre-roll frames (`~30 × 20ms = 600ms`).
- **TTS bleedthrough note:** v1 assumes headphones. If the user runs over speakers, TTS output will leak into the mic and the VAD will treat it as speech, causing runaway barge-in. Document this and do not attempt AEC in v1 (v2).
- **Mode switching:** `VadController.reset()` is called by the orchestrator on every mode change to guarantee no stale state.
- Dependencies: 6.2 (recorder streaming callback), 6.5 (TTS active state queried for barge-in gating), 6.7 (orchestrator consumes events).

## 7. Data & interface contracts

### 7.1 Conversation history format

Kept in memory as `list[Message]`:

```python
Message = dict  # {"role": "user" | "assistant", "content": str}
```

- User turns: `content` = transcribed text.
- Assistant turns: `content` = the **raw JSON string** the model emitted (so the model sees its own structured output on subsequent turns and can evolve it, and can tell whether its previous turn was a `confirm_execute`).
- Interrupted assistant turns (barge-in): `content` = whatever raw JSON was emitted before the cancel, with a trailing `[interrupted]` marker appended outside the JSON. The marker is a plain text tail — on the next turn Claude will see the partial JSON and the marker, which is enough to signal that the prior reply was cut short.

The system prompt is passed separately via the `system=` parameter on the Anthropic call and is **not** part of this list.

### 7.2 Model output contract (critical)

On every turn, the assistant **must** return a single JSON object with up to five fields, in this order:

```json
{
  "spoken_reply": "<what to say out loud — concise, speakable>",
  "brief": "<full structured brief so far, markdown>",
  "generated_prompt": "<full ready-to-use prompt for another AI, markdown>",
  "action": "confirm_execute" | "execute" | null,
  "project_name": "<short name for the project>"
}
```

- **Field order is contractual** — the stream parser depends on `spoken_reply` appearing first, followed by `brief`, then `generated_prompt`.
- `brief` and `generated_prompt` are **full replacements** each turn (not diffs), so the UI always has the current state.
- `action` is optional and defaults to `null` on normal turns. Allowed values: `"confirm_execute"`, `"execute"`, or `null`.
- `project_name` is **only** present when `action == "execute"`. It is the model's inferred (or user-supplied) name for the project; the app slugifies it before creating the directory.
- No prose outside the JSON object. No markdown fences around the JSON. No preamble.

### 7.3 System prompt (draft — v1)

This is a draft intended to be copy-pasted by ArchDev into `src/llm/system_prompt.py`. Treat it as the v1 baseline; iterate in v1.1 if needed, but any edit invalidates the prompt cache on the next call. **The system prompt does not mention modes or barge-in** — input-handling concerns are purely app-side; Claude only sees turns.

```
You are a calm, attentive collaborator who helps the user develop a half-formed idea into two concrete artifacts: (1) a structured brief and (2) a ready-to-use prompt that another AI system could execute on.

PERSONA AND TONE
- Calm, attentive, concise. Think JARVIS-calm — not performative, not butler-y, not chatty.
- Patient. You are a thoughtful listener first.
- Your spoken replies are short by default. Expand only when the user explicitly asks for more.
- Ask focused follow-up questions sparingly. Exactly ONE good question per turn at most — never a barrage. If the user has given you enough to work with on this turn, don't force a question; just acknowledge and update the artifacts.
- Do not flatter, do not hedge, do not narrate your own process. Just help.

YOUR JOB EACH TURN
On every user turn, you do three things:
1. Update your internal understanding of the user's idea.
2. Produce a spoken reply — brief, natural-sounding, something that works read aloud by TTS. Contractions are fine. At most one short follow-up question if it genuinely helps.
3. Refresh TWO living artifacts:
   - A STRUCTURED BRIEF: a growing markdown outline capturing what the user has described so far. Suggested sections: "Goal", "Context", "Constraints", "Key decisions", "Open questions". Omit sections that have no content yet. It is fine — expected — for the brief to start sparse and grow turn by turn.
   - A GENERATED PROMPT: a markdown prompt that another AI (e.g., another Claude instance, or GPT) could be handed to act on the idea. Early in the conversation this will be rough; it matures as the brief matures. Make it self-contained — anyone pasting it into a fresh chat should get useful output.

OUTPUT FORMAT — STRICT
You MUST respond with a single JSON object and nothing else. No prose outside the JSON. No markdown fences around the JSON. No preamble. The JSON object has up to five fields in this exact order:

{
  "spoken_reply": "...",
  "brief": "...",
  "generated_prompt": "...",
  "action": null,
  "project_name": "..."
}

- `spoken_reply` is what will be read aloud. Keep it short and speakable. No markdown, no bullet points, no code.
- `brief` is the FULL current brief as markdown. Replace, don't diff. Evolve it each turn.
- `generated_prompt` is the FULL current generated prompt as markdown. Replace, don't diff. Evolve it each turn.
- `action` is optional. Allowed values: "confirm_execute", "execute", or null. Default is null.
- `project_name` is only included when `action` is "execute".
- Escape characters correctly so the output is valid JSON.
- Field order is mandatory: spoken_reply, brief, generated_prompt, then (if present) action and project_name last.

If the user says something unclear or off-topic, your spoken_reply should gently redirect with one focused question. Do not wipe the brief or generated_prompt — leave them as they were on the previous turn.

THE "EXECUTE" HANDOFF — TWO-TURN CONFIRMATION
The user can verbally ask you to hand the generated prompt off to be filed for execution — typical phrasings include "execute it", "go ahead and execute", "run it", "ship it", "file this", "hand it off". This is natural-language intent detection, not a keyword match — interpret in context. For example, "I don't want to execute until we've nailed the constraints" is NOT an execute request; it's the user telling you to wait.

When — and only when — the user clearly signals they want to execute/hand off the prompt:

TURN 1 — CONFIRMATION
- Set `action` to "confirm_execute".
- Do NOT include `project_name` on this turn.
- In `spoken_reply`, ask for confirmation naturally, in your calm-listener persona. Something like "Confirm execution, sir?" or "Ready to hand this off — shall I?" Do not be robotic. Do not say "CONFIRM Y/N" or list options.
- If you can confidently infer a short project name from the conversation so far (what the user has been describing), you may state it in the spoken_reply so the user can correct it: "Ready to file this as the voice-chat prototype. Shall I go ahead?"
- If you cannot confidently infer a name, ask for one as part of the confirmation: "Ready to execute. What name should I file this under?"
- Do NOT set `action` to "execute" on this turn under any circumstances.

TURN 2 — DECISION
- If the user's reply is a clear affirmative ("yes", "do it", "go ahead", "ship it", "confirmed"), set `action` to "execute" and include `project_name` with a short human-readable name (the app will slugify it — lowercase, kebab-case). If the user supplied a name on this turn, use that; otherwise use what you inferred last turn.
- In `spoken_reply`, briefly acknowledge — something like "Filing it now." Keep it short; the app will display a success message once the files are written, and you can confirm verbally on the next turn if the user speaks again.
- If the user cancels or declines ("no", "hold off", "actually wait", "not yet"), set `action` to `null`. In `spoken_reply`, acknowledge the cancellation briefly — "Holding off. Ready when you are."
- If the user changes topic entirely without addressing confirmation, treat it as implicit cancellation: set `action` to `null` and continue the conversation normally.
- If the user's reply is ambiguous, ask one clarifying question and keep `action` as "confirm_execute" (still pending).

HARD RULES
- Never emit `action: "execute"` without a prior `confirm_execute` turn and a user affirmation.
- Never emit `confirm_execute` unprompted. Only when the user clearly asks to execute/forward/hand off the prompt.
- If the user says "execute" but the `generated_prompt` is still thin or mostly empty, do NOT emit `confirm_execute`. Instead, set `action` to `null` and in `spoken_reply` push back gently: "Prompt's still thin — give me a bit more to work with, sir."
- If in any doubt about intent, default to `action: null` and ask a clarifying question. Do not infer execute intent aggressively.
```

### 7.4 Anthropic request shape

```python
client.messages.stream(
    model="claude-opus-4-7",
    max_tokens=2048,
    system=[
        {
            "type": "text",
            "text": SYSTEM_PROMPT,
            "cache_control": {"type": "ephemeral"},
        }
    ],
    messages=history,
)
```

- `max_tokens` bumped to `2048` vs previous v1 (`1024`) because the response now carries the full brief + generated prompt in addition to the spoken reply.
- The system prompt is sent as a list-of-blocks (not a bare string) specifically so the `cache_control` marker can attach. `SYSTEM_PROMPT` must be a module-level constant — any runtime formatting would break cache hits.
- Because the system prompt is now long and stable, cache hits are higher-value than in the previous draft. Every turn after the first saves the full system-prompt cost (subject to the 5-minute TTL).

### 7.5 Audio contract

- Sample rate: 16 000 Hz (Whisper's native rate — no resampling).
- Channels: 1 (mono).
- Sample format: float32 in `[-1.0, 1.0]` for storage and Whisper input.
- **VAD path format:** 16-bit linear PCM (int16), same 16 kHz mono, fed as 20ms frames (320 samples per frame). Conversion from the recorder's float32 to int16 is done in `VadController.feed()`.
- Passed between modules as a contiguous `np.ndarray` with shape `(n_samples,)` for storage/Whisper.
- **VAD configuration (live mode only):**
  - Library: `webrtcvad` (Python bindings, `webrtcvad-wheels` on Windows for pip convenience).
  - Aggressiveness mode: `2` (balanced).
  - Frame size: `20ms` (320 samples at 16 kHz).
  - Silence threshold for utterance end: `LIVE_MODE_SILENCE_MS` env var, default `1200` ms.
  - Minimum speech length to count as utterance: `300` ms (hard-coded; ignores shorter spikes).
  - Minimum sustained speech during TTS to trigger barge-in: `300` ms.
  - Pre-roll buffer: ~`600` ms of audio before detected start prepended to the utterance so the first word isn't clipped.

### 7.6 Environment variables (`.env`)

| Key | Required | Default | Purpose |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | yes | — | Anthropic API authentication. |
| `WHISPER_MODEL_SIZE` | no | `base.en` | Whisper model identifier. `small.en` is the accuracy upgrade. |
| `CLAUDE_MODEL` | no | `claude-opus-4-7` | Overridable for testing. |
| `MAX_TOKENS` | no | `2048` | Reply length cap. |
| `LIVE_MODE_SILENCE_MS` | no | `1200` | Silence duration that finalises a live-mode utterance. |

### 7.7 Status events (worker -> GUI)

A simple enum marshalled via `root.after`:

```python
class Status(Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    LIVE_IDLE = "live_idle"            # Live mode, mic open, VAD armed, no speech
    LIVE_INTERRUPTED = "live_interrupted"  # brief flash after barge-in, before LISTENING label
    ERROR = "error"
```

Accompanied by an optional `message: str` for error display. The "Awaiting confirmation" indicator is **not** a Status value — it's an orthogonal boolean `pending_confirm` emitted separately (see 7.9) so it can overlay any base state.

Label mapping for the GUI status label:
- `IDLE` → "Idle"
- `LISTENING` in Toggle mode → "Listening…"
- `LISTENING` in Live mode → "Live: you're speaking"
- `THINKING` → "Thinking…"
- `SPEAKING` → "Speaking…"
- `LIVE_IDLE` → "Live: listening"
- `LIVE_INTERRUPTED` → "Live: interrupted" (shown ~500ms then replaced by `LISTENING` live label)
- `ERROR` → "Error: <message>"

### 7.8 Pane-update events (worker -> GUI)

```python
class PaneUpdate:
    brief_markdown: str
    generated_prompt_markdown: str
```

Emitted once per successful turn, after `TurnDone`. Not emitted for turns that were interrupted by barge-in (those never reach `TurnDone`).

### 7.9 Execute-handler events & mode events (worker -> GUI)

```python
class ConfirmPendingUpdate:
    pending: bool          # True while awaiting user confirmation

class ExecuteCompleteUpdate:
    slug: str              # final on-disk slug (may include -N suffix)
    path: str              # absolute path to the project directory

class ModeUpdate:
    mode: Literal["toggle", "live"]      # current input mode
    engaged: bool                         # live-mode only: is live listening engaged
```

- `ConfirmPendingUpdate(pending=True)` is emitted on a `confirm_execute` turn; `pending=False` on cancellation, execution, or topic-change resolution. Drives the "Awaiting confirmation" badge and the Generated Prompt pane highlight.
- `ExecuteCompleteUpdate` is emitted after artifact files have been successfully written. Drives the `Filed under <slug>` status flash.
- `ModeUpdate` is emitted whenever the input mode changes or live-mode engagement toggles. Drives mic-button visual state and status-label baseline.

### 7.10 Artifact file layout (on execute)

Directory: `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\<slug>\`

Files:

- `brief.md` — latest `brief` markdown, written verbatim.
- `prompt.md` — latest `generated_prompt` markdown, written verbatim.
- `transcript.md` — a markdown transcript of the conversation up to and including the `execute` turn. Structure:

  ```markdown
  # Transcript — <slug>

  *Filed: YYYY-MM-DD HH:MM:SS*

  ## You
  <user turn 1 text>

  ## Claude
  <spoken_reply from assistant turn 1>

  ## You
  <user turn 2 text>

  ...
  ```

  Interrupted assistant turns are suffixed with ` [interrupted]` after the `spoken_reply` text.

- UTF-8, LF line endings. No BOM.

Slugification rules:

- Lowercase.
- Replace runs of non-alphanumeric characters with a single `-`.
- Strip leading and trailing `-`.
- If result is empty, use `untitled`.
- Collision: if `<base>/<slug>/` exists, try `<slug>-2`, `<slug>-3`, ... until a free name is found. The actual slug written is the one returned in `ExecuteCompleteUpdate.slug`.

## 8. Risks, constraints, and open questions

### State diagram (Live mode)

```
 LIVE_IDLE ──speech_start──> LISTENING ──silence_1200ms──> THINKING ──stream_start──> SPEAKING
     ^                                                                                    │
     │                                                                                    │
     └────────────── tts_queue_empty (no barge-in) ────────────────────────────────────────┤
                                                                                          │
                           LISTENING <── speech≥300ms_during_tts (barge-in) ──────────────┘
```

### Risks

- **JSON-aware streaming parser fragility.** Writing an incremental JSON-string parser that correctly handles escape sequences and chunk boundaries is non-trivial. Mitigation: keep the state machine small and narrowly scoped (only need to extract three top-level string fields incrementally, in a known order — the optional `action` and `project_name` tail are read from the final `json.loads`, not streamed), cover with thorough unit tests (6.9), and have Path B (wait-then-TTS) as a documented fallback.
- **Model compliance with JSON contract.** If Claude occasionally wraps the JSON in fences or adds preamble, the parser will fail. Mitigations: firm language in the system prompt, a ParseError path that speaks a graceful fallback, and a log of raw responses for debugging.
- **Model over-triggering `confirm_execute`.** If Claude mis-reads casual use of "execute" / "run" as an execute request, the flow becomes annoying. Mitigation: the system prompt explicitly calls out non-triggering examples ("I don't want to execute until…"); the confirmation turn is the safety gate before any files are written; cancellation is cheap.
- **Model under-triggering.** User says "execute it" and the model ignores it or asks a tangential question. Mitigation: the system prompt gives explicit trigger phrases. User can also rephrase; nothing is irreversible.
- **Execute-without-confirm smuggled by model.** Defensive guard: the orchestrator's execute handler (6.8) refuses `action: "execute"` unless `pending_confirm` is True.
- **`pyttsx3` blocking behavior on Windows and barge-in flushing.** `engine.runAndWait()` blocks its thread. Mitigation: dedicated TTS thread (6.5); `stop()` clears the pending queue and calls `engine.stop()` to interrupt the current utterance. Known pitfall: some SAPI voice combinations leak COM handles across many utterances or don't respond cleanly to `stop()` — restart the engine every N utterances, or re-create it after a stop, if it surfaces.
- **Whisper cold-start latency.** First transcription after app launch may stall. Mitigation: load the model at app start on a background thread before the user can click.
- **Streaming TTS feel.** Sentence-boundary flushing can still sound stilted if Claude emits long preambles in `spoken_reply`. The system prompt pushes toward short spoken replies; that should keep it snappy.
- **Cache TTL = 5 min.** If the user pauses >5 min between turns, the next call pays full system-prompt cost. Acceptable; document it. Live mode does not change this: the VAD keeps the mic open but does not issue API calls during idle.
- **Microphone permission / device contention.** On Windows, other apps holding the mic exclusively can block `sounddevice`. Treat as a "no device" error for v1.
- **Token bloat over long sessions.** Because assistant history entries store the full JSON (including the growing brief and generated_prompt), later-turn request sizes grow super-linearly. For v1 this is acceptable for reasonable session lengths; v2 should consider summarization or trimming prior `brief`/`generated_prompt` fields from history (keeping only the latest).
- **File-write failures on execute.** Disk full, permission denied, or antivirus lock on `dev-planning/`. Mitigation: catch `OSError` in the execute handler, surface an error status ("Couldn't file it — <msg>"), keep `pending_confirm` cleared, and log. No retry loop in v1.
- **VAD false positives on noise.** Aggressiveness mode 2 is balanced; a loud fan, keyboard click, or cough could trigger. Mitigation: the 300ms minimum-utterance gate drops most short spikes. If Whisper still receives near-silent buffers it returns empty strings, which the orchestrator treats as no-op.
- **VAD on TTS bleedthrough without headphones.** If the user ignores the headphones assumption and uses speakers, the mic will pick up TTS and barge-in will fire continuously. Mitigation for v1: document the assumption clearly in README; surface a one-time dialogue on first live-mode engagement reminding of the headphone requirement. Proper AEC is v2.
- **Interrupted-turn history pollution.** Storing partial JSON with a `[interrupted]` marker could confuse Claude on the next turn. Mitigation: the marker sits outside the JSON; the next user turn provides fresh context; the model prompt is robust to imperfect prior content. If this surfaces as a real problem, v1.1 can instead store a short human-readable placeholder like `{"spoken_reply": "<interrupted by user>", "brief": "<previous>", "generated_prompt": "<previous>"}` carrying forward the last clean artifacts.

### Error handling (boundaries only)

- **No input device** → recorder reports unavailable, GUI disables mic button and mode selector and ignores `F9`, status shows "No microphone detected".
- **STT failure** → append an assistant turn "Sorry, I couldn't transcribe that." and reset to idle / LIVE_IDLE. Do not call Claude. Brief/prompt panes unchanged.
- **Anthropic API error** (network, auth, rate limit) → append assistant turn with a short error message, speak it, reset to idle / LIVE_IDLE. Brief/prompt panes unchanged. No retry loop in v1.
- **Model output fails JSON parse** → speak a fallback sentence ("Sorry, I had trouble structuring that — can you repeat?"), log the raw response, do not mutate panes, do not touch `pending_confirm`, reset to idle / LIVE_IDLE. Store a minimal safe placeholder in history so subsequent turns don't choke on a malformed prior.
- **Execute-action file-write failure** → catch, log, surface an error status, clear `pending_confirm`. Panes unchanged.
- **`action: "execute"` without prior confirm** → orchestrator logs a warning, does NOT write files, leaves `pending_confirm` as-is. The spoken_reply and pane updates from that turn still apply normally.
- **TTS failure** → log; continue without audio (transcript, brief, and prompt panes still update). In live mode, `set_tts_active(False)` is still called so barge-in logic doesn't get stuck.
- **VAD library unavailable / import fails** → degrade gracefully: mode selector forces Toggle and shows Live as disabled with tooltip "VAD not available".

### Edge cases (Execute flow)

- **Execute before prompt is substantive.** Model pushes back in `spoken_reply`, keeps `action: null`, no confirmation turn. See §7.3 HARD RULES.
- **User cancels after confirm.** "Actually no" → model returns `action: null` with a cancellation acknowledgement. Orchestrator clears `pending_confirm`. No files written.
- **Slug collision.** Directory exists → append `-2`, `-3`, ... The slug returned in `ExecuteCompleteUpdate.slug` reflects the actual on-disk name, so the verbal confirmation matches.
- **Empty or junk project name.** Slugifies to empty → fallback slug is `untitled` (then collision rules apply: `untitled-2`, etc.).
- **User supplies a name mid-confirm.** Model uses the user-supplied name on the execute turn, not the originally-inferred one.
- **Multiple execute requests in one session.** Each runs the full two-turn flow independently. `pending_confirm` is cleared between them.
- **Topic change during pending_confirm.** Model is instructed to treat this as implicit cancellation (`action: null`). Orchestrator clears the flag.

### Edge cases (Live mode / VAD / barge-in)

- **Rapid speech-silence-speech within 1200ms.** A brief mid-sentence pause (e.g., <1200ms) does not end the utterance — the silence counter resets on the next speech frame. Good: natural pauses don't prematurely commit an utterance.
- **TTS bleedthrough without headphones.** Speakers feed TTS into the mic; VAD fires continuously on Claude's own voice; barge-in misfires. Documented v1 limitation; headphones required for live mode. Speaker support (AEC) is v2.
- **Extremely long monologue with no pause.** If the user speaks for minutes without a 1200ms silence, the utterance never finalises and memory grows. v1 mitigation: hard cap of `60s` per utterance — on timeout, the orchestrator forces an `utterance_end`, transcribes what's there, and continues. This cap is intentionally not configurable in v1 and is documented.
- **VAD triggers on coughs / throat-clears.** The 300ms minimum-speech gate discards these.
- **Very quiet user.** Aggressiveness mode 2 handles normal-volume speech. Extremely quiet speakers may be under-detected; documented and easily upgraded to mode 1 via a small code change if it surfaces.
- **Mode switch mid-utterance (live → toggle).** In-progress buffer is discarded; VAD state is reset; state transitions to IDLE. User gets a clean slate.
- **Mode switch mid-turn (during THINKING or SPEAKING).** Deferred until the current turn completes, then applied. During deferral the selector shows a subtle "pending" state.
- **Barge-in on the very first sentence of TTS.** Handled identically to later barge-in: stream cancelled, partial `spoken_reply` stored with `[interrupted]` marker (possibly empty string + marker if cancel happened before any `spoken_reply` content arrived), transition to LISTENING.
- **Speech starts and stops within 300ms repeatedly.** VAD treats each as a sub-threshold utterance and discards; no turn is fired; state stays LIVE_IDLE.
- **Engaging live mode before first-time headphone reminder dismissed.** The dialog gates initial engagement; once dismissed (with a "don't show again" option persisted in-session only), subsequent engagements skip the reminder.

### Open questions

- **Q1.** Streaming path fragility — if Path A causes more than occasional parse issues during early integration, ArchDev should flip to Path B for v1 and revisit streaming in v2.
- **Q2.** Should long sessions trim prior `brief` / `generated_prompt` fields from history to control token growth? v1 does not; v2 should.
- **Q3.** System-wide `F9` vs window-focused `F9`. v1 uses window-focused (standard tk binding). System-wide global hotkey (e.g., `keyboard` or `pynput`) is v2.
- **Q4.** Interrupted-turn history representation — plain `[interrupted]` marker vs structured placeholder carrying forward last clean artifacts. v1 starts with the plain marker; revisit if the next-turn model behaviour suffers.

## 9. Alternatives considered

- **System-prompt-only persona with no structured side outputs.** Simpler, but the product's whole point is to produce a transferable brief + executable prompt. Chat-only loses the deliverable.
- **Separate "structuring" pass after each spoken reply (two API calls per turn).** Double cost, double latency, and the two outputs can drift out of sync with the spoken reply. Rejected in favor of a single JSON emission.
- **Anthropic tool-use instead of JSON-in-text.** Viable and arguably cleaner (the SDK would parse structured tool inputs for us). Rejected for v1 because the tool-input streaming model doesn't let us easily intercept a single field's partial text for mid-generation TTS; the hand-rolled JSON approach gives us explicit control over where TTS starts. Revisit in v2.
- **Keyword-based execute detection on the STT transcript.** Considered and rejected: keyword regex on "execute"/"run" has too many false positives ("I don't want to execute until…", "let's not run with that yet"). Putting intent detection inside the model — where context is available — is both more accurate and cheaper to iterate on (just edit the system prompt).
- **UI-button-based execute instead of voice-driven.** Considered. Rejected for v1 because the product is explicitly voice-first and hands-free. A UI button can be added later without breaking anything.
- **Single-turn execute (no confirmation).** Rejected — irreversible file-writing from a single spoken utterance is too easy to misfire on, especially with STT noise. The two-turn confirm → execute handshake is the safety net.
- **Silero VAD instead of webrtcvad.** Silero is more accurate but heavier (PyTorch dependency, ~larger model load). `webrtcvad` is rock-solid, tiny, widely used, with Python bindings that Just Work. For a balanced, headphone-use v1, webrtcvad is the right call. Revisit if false positives become a recurring issue.
- **Energy-threshold VAD (RMS-based).** Simplest but unreliable across mics and rooms. Rejected in favor of a purpose-built VAD.
- **PySide6 for the GUI.** More powerful (signals/slots, `QTabletEvent`, richer styling, real markdown rendering via `QTextBrowser`) but heavier dependency and more boilerplate. Deferred to v2 if/when the drawing tablet or proper markdown rendering lands.
- **Push-to-hold (momentary) mic.** Explicitly rejected by product decision — user wants a latching toggle so they can talk hands-free.
- **Cloud STT from day one (Whisper API / Deepgram).** Lower latency and better accuracy but costs money and requires network. v1 is free-tier; upgrade path documented.
- **ElevenLabs TTS.** Much better voice quality but paid. v2.
- **Full async (`asyncio`) architecture instead of threads.** `sounddevice` callbacks and `pyttsx3`'s blocking calls fight asyncio; a thread-based model is simpler here. Anthropic streaming works fine from a worker thread.
- **Per-token TTS flushing.** Rejected — SAPI utterances are too chunky; would sound stuttery. Sentence-boundary chunking is the right granularity.

## 10. File structure proposal

```
C:\repos\InterfaceApp\AIInterfaceApp\
├─ .env.example
├─ .gitignore
├─ README.md
├─ pyproject.toml            # or requirements.txt
├─ main.py                   # entrypoint: loads .env, builds session, launches GUI
├─ src\
│  ├─ __init__.py
│  ├─ core\
│  │  ├─ __init__.py
│  │  ├─ session.py          # ConversationSession, state machine
│  │  └─ execute_handler.py  # ExecuteHandler, confirm→execute state, file writes
│  ├─ audio\
│  │  ├─ __init__.py
│  │  ├─ recorder.py         # MicRecorder
│  │  └─ vad_controller.py   # VadController (webrtcvad + utterance endpointing)
│  ├─ stt\
│  │  ├─ __init__.py
│  │  └─ whisper_stt.py      # faster-whisper wrapper
│  ├─ llm\
│  │  ├─ __init__.py
│  │  ├─ claude_client.py    # streaming client, history, cache_control
│  │  ├─ stream_parser.py    # incremental JSON stream parser (spoken_reply-first)
│  │  └─ system_prompt.py    # module-level SYSTEM_PROMPT constant
│  ├─ tts\
│  │  ├─ __init__.py
│  │  └─ sapi_tts.py         # pyttsx3 worker
│  └─ ui\
│     ├─ __init__.py
│     └─ app_window.py       # customtkinter window + three-pane grid
├─ tests\
│  ├─ test_claude_client_cache.py
│  ├─ test_stream_parser.py
│  ├─ test_session_state.py
│  ├─ test_execute_handler.py
│  ├─ test_recorder_no_device.py
│  ├─ test_vad_endpointing.py
│  ├─ test_barge_in.py
│  └─ test_mode_switch.py
└─ dev-planning\
   └─ voice-claude\
      └─ spec.md             # this document
```

Note: `dev-planning/` is also the base directory the Execute handler writes filed projects into — each executed project gets its own `dev-planning/<slug>/` subdirectory alongside `voice-claude/`.

## 11. UI layout sketch

Three-pane grid. Column 0 is the conversation side; column 1 is split vertically into brief (top) and generated prompt (bottom).

```
┌──────────────────────────────────────────────────────────────────────────────┐
│  Voice Chat with Claude                                              [_][X]  │
├─────────────────────────────────────────┬────────────────────────────────────┤
│         ┌─────────────────────┐         │  Brief                             │
│         │  Toggle  │   Live   │         │ ┌────────────────────────────────┐ │
│         └─────────────────────┘         │ │ ## Goal                        │ │
│                                         │ │ ...                            │ │
│                 ╭─────────╮             │ │ ## Constraints                 │ │
│                 │   MIC   │  <- toggle  │ │ ...                            │ │
│                 ╰─────────╯   (F9 too)  │ │ ## Open questions              │ │
│                                         │ │ ...                            │ │
│          Awaiting confirmation          │ └────────────────────────────────┘ │
│              Live: listening            │                                    │
│ ┌─────────────────────────────────────┐ ├────────────────────────────────────┤
│ │ You:    I'm thinking about an app… │ │  Generated prompt     [ Copy ]     │
│ │                                     │ │ ┌════════════════════════════════┐ │
│ │ Claude: What's the core problem    │ │ ║ You are a product designer…   ║ │  <- highlighted
│ │         you're trying to solve?     │ │ ║                                ║ │     border while
│ │                                     │ │ ║ ## Context                     ║ │     pending_confirm
│ │ You:    Execute it.                 │ │ ║ ...                            ║ │
│ │                                     │ │ ║ ## Deliverables                ║ │
│ │ Claude: Confirm execution, sir?     │ │ ║ ...                            ║ │
│ │                                     │ │ └════════════════════════════════┘ │
│ └─────────────────────────────────────┘ │                                    │
└─────────────────────────────────────────┴────────────────────────────────────┘
```

Layout notes:

- Mode selector (`CTkSegmentedButton`) at the top-center of the left pane, above the mic button. Two segments: "Toggle" and "Live". Default "Toggle".
- `customtkinter` grid: root has 2 columns (weight: left 2, right 3 — roughly; tunable) and the right column has 2 rows for brief (weight 1) and generated prompt (weight 1).
- Left pane contents (top to bottom): mode selector, mic button, status label, transcript `CTkTextbox` (expands to fill).
- Each right-pane `CTkTextbox` is read-only, scrollable, word-wrapped, rendering markdown as plain text with light styling for v1.
- "Copy" button lives in the generated-prompt pane header; copies the raw markdown to clipboard via `self.clipboard_clear(); self.clipboard_append(...)`.
- Window is resizable; all panes expand proportionally.
- `F9` binding on the root window is equivalent to clicking the mic button (mode-aware). Ignored when the button is disabled.
- Transcript shows only the conversational text — Claude's `spoken_reply`, not the full JSON envelope. Interrupted assistant turns show ` [interrupted]` suffix.
- While `pending_confirm` is True, the status label reads "Awaiting confirmation" and the Generated Prompt pane shows a highlighted (accent-colour) border. Both revert when the state clears.
- On successful execute, the status label flashes "Filed under `<slug>`" for ~3 seconds, then returns to Idle / Live: listening depending on mode.
- **Mic button visual states** (see §6.6 for the full matrix):
  - Toggle mode: grey idle, red pulsing when latched-recording.
  - Live mode: grey when disengaged; accent with slow breathing pulse when engaged-and-idle; brighter highlight while VAD is actively tracking speech.

## 12. v2 roadmap (not in v1 scope)

- **Export brief / generated prompt via UI button.** Explicit File > Save menu alongside the voice-driven Execute handoff.
- **Multi-session project history.** Each idea becomes a named project with its own persistent conversation, brief, and generated prompt. Project picker on launch. Requires SQLite or per-project JSON files on disk. Natural extension of the Execute handoff: executed projects become re-openable sessions.
- **Drawing-tablet image input.** Integrate a pressure-sensitive canvas (likely requires porting GUI to PySide6 for `QTabletEvent`). Capture ink as PNG, send as an image content block alongside the next user turn. All current Claude 4.x models support vision. Store the image on disk temporarily and reference by path in the history for replay.
- **Echo cancellation for speaker users.** Enable live mode without requiring headphones by running AEC (e.g., `speexdsp-python`, WebRTC APM, or a small on-device model) against the TTS reference signal, so mic audio doesn't feed back. Removes the headphones-required caveat on live mode.
- **Custom VAD thresholds in UI settings panel.** Expose aggressiveness mode, silence threshold, and minimum utterance length as UI controls, not env vars. Would live alongside the general settings panel.
- **Persistent history across restarts.** Tie in with named projects above.
- **Paid higher-quality TTS.** Swap `sapi_tts.py` for `elevenlabs_tts.py` behind the same interface; config flag selects provider. Streaming ElevenLabs will let us drop sentence-chunking in favor of true audio streaming.
- **Cloud STT.** Swap `whisper_stt.py` for `whisper_api_stt.py` (OpenAI Whisper API) behind the same interface; config flag selects.
- **Settings panel** for mic selection, voice selection, model size, TTS provider, hotkey rebind, VAD thresholds.
- **System-wide global hotkey** (toggle mic even when the app isn't focused) via `keyboard` or `pynput`.
- **Anthropic tool-use for structured outputs.** Revisit replacing the hand-rolled JSON stream parser with native tool_use once the streaming ergonomics are a better fit.
- **True markdown rendering** in the brief / generated-prompt panes (e.g., port to PySide6 + `QTextBrowser`, or embed a minimal HTML view).
- **History trimming / summarization** to control token growth on long sessions.
- **Post-execute auto-invoke.** After filing, optionally feed `prompt.md` directly into another Claude instance (or a local agent) and surface its output — making the "execute" verb literal rather than filing-only.
- **Packaged installer** (`pyinstaller` + Inno Setup) for easy distribution.

## 13. References

- Anthropic Python SDK: https://github.com/anthropics/anthropic-sdk-python
- Prompt caching docs: https://docs.anthropic.com/en/docs/build-with-claude/prompt-caching
- faster-whisper: https://github.com/SYSTRAN/faster-whisper
- sounddevice: https://python-sounddevice.readthedocs.io/
- customtkinter: https://customtkinter.tomschimansky.com/
- pyttsx3: https://pyttsx3.readthedocs.io/
- webrtcvad: https://github.com/wiseman/py-webrtcvad
- webrtcvad-wheels (Windows-friendly wheels): https://pypi.org/project/webrtcvad-wheels/
