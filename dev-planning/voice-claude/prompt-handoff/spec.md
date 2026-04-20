# Voice Claude — Post-Execute Prompt Handoff (no manual copy-paste)

**Status:** Draft
**Project:** AIInterfaceApp
**Parent spec:** `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\voice-claude\spec.md`
**Created:** 2026-04-17
**Planned with:** Buddy
**Owner:** Ludvík (ludvik@quix.io)

## 1. Summary

Today, when the user says "execute it" and Voice Claude confirms, the app writes `brief.md`, `prompt.md`, `transcript.md` under `dev-planning/<slug>/`. To actually hand the prompt to another AI, the user still has to click the **Copy** button and paste manually into another Claude Code window, ChatGPT, etc.

This feature removes that manual step. On successful execute, the app automatically hands the generated prompt to a configured downstream target — the default being **a fresh Claude Code CLI session started in a user-specified target code repository, with the generated prompt preloaded as its first user message**. The same login that Voice Claude already uses is reused; no new credentials.

Crucially, the handoff does **not** spawn Claude Code in the filed `dev-planning/<slug>/` folder itself — that folder contains only three markdown files and gives Claude Code no real code context to work with, which defeats the point of auto-handoff. Instead, the user designates a **target repository** per idea (via voice, via the UI, or via an `.env` default), and Claude Code is spawned there with `--add-dir <slug_dir>` so the new session still has `brief.md` + `transcript.md` as ambient context while operating inside the real codebase.

This is delivered as the first v2 increment, directly evolving the "Post-execute auto-invoke" line item in parent spec §12. It does not rewrite the execute flow — it adds a post-write step to the existing `Executed` result path, plus a small extension to Claude's JSON contract to let the user name the target repo by voice.

## 2. Goals

- Eliminate the mandatory manual Copy + paste step after a successful execute.
- On `Executed`, automatically start a new Claude Code CLI session **inside the target code repository** with the generated prompt pre-loaded as the first user message.
- Let the user designate the target repo three ways (in order of priority): per-idea by voice, per-idea by UI, or by `.env` default.
- Grant the new Claude Code session read access to the audit-trail folder (`dev-planning/<slug>/`) via `--add-dir` so `brief.md` and `transcript.md` remain accessible as ambient context.
- Keep the on-disk audit trail exactly as it is today (`brief.md`, `prompt.md`, `transcript.md`) — the handoff happens **after** the files are written, and never replaces them.
- Fail gracefully **and loudly**: if the target path is missing, invalid, or not a directory, the user gets a clear TTS warning. No silent fallback to the audit-trail folder.
- Be toggleable: a single env var disables the whole feature (`PROMPT_HANDOFF=none`) so power users can keep the old "manual copy" workflow if they prefer.
- Stay voice-first: the user gets clean voice feedback on success/failure consistent with the existing calm-listener persona, and can name the target repo in the same utterance that triggers execute.

## 3. Non-goals

- **Not** removing the `Copy` button on the Generated Prompt pane. It stays, unchanged, for mid-session copying and as a fallback when the auto-handoff fails.
- **Not** suppressing any of the three artifact files. All three still get written on every execute; this feature only adds a *subsequent* step.
- **Not** a generic "run any command" automation framework. v1 of this feature ships one target (`claude-cli`) plus `none`. Other targets (`clipboard`, `open-in-editor`, `chatgpt-web`, arbitrary shell command) are deferred — see §10.
- **Not** a persistent bidirectional bridge. Once the Claude Code session is spawned, the apps are independent; Voice Claude does not capture or render the downstream session's output.
- **Not** inventing a new confirmation step. The existing voice confirm → execute handshake (parent spec §5, §7.3) is still the gate; if the user confirmed execute, they confirmed the handoff.
- **Not** a fuzzy / AI-driven target-repo resolver. Voice Claude will **not** try to map "the MyProject repo" to `C:\repos\MyProject\` via heuristics on first use. The user names the target either by a literal path or by a path already registered in `.env` (see §5.6). v1 is exact-match only.
- **Not** silently falling back to `dev-planning/<slug>/` when the target is invalid. The previous draft said it did; the user has explicitly rejected that behaviour.
- **Not** wake-word / voice-follow-up ("want me to run it now?"). The handoff is automatic on the existing execute turn; a separate voice follow-up is deferred (see §10).
- **Not** AEC, persistent history, drawing tablet, or any other parent-spec §12 roadmap item. Strictly scoped to the copy-paste elimination.

## 4. User stories / scenarios

1. **Happy path — voice-named target.** User iterates through an idea for a feature in `C:\repos\MyProject`. Says "Execute it into the MyProject repo" (or "execute into C colon backslash repos backslash MyProject"). Claude asks "Confirm execution into MyProject, sir?". User says "yes". Files are written to `dev-planning/my-new-thing/`. Status label flashes `Filed under my-new-thing → MyProject`. **Within ~1 second**, a new terminal window opens running `claude --add-dir <dev-planning\my-new-thing>` in `C:\repos\MyProject\`, with `prompt.md`'s content preloaded as the first user message. The user alt-tabs and keeps going.

2. **Happy path — UI-selected target.** User didn't name a target by voice. The Generated Prompt pane has a small "Target repo" text field next to the Copy button, showing the current `.env` default (e.g., `C:\repos\MyProject`) with a "..." button to pick a different folder. User edits that field mid-session before saying "execute it"; Claude confirms and files; handoff launches in whatever path was in the field.

3. **Happy path — `.env` default, no override.** User has `PROMPT_HANDOFF_TARGET=C:\repos\DefaultRepo` in `.env`. User never says a target out loud and never touches the UI field. On execute, handoff launches in `C:\repos\DefaultRepo`.

4. **No target designated.** Neither voice nor UI named a target, and `PROMPT_HANDOFF_TARGET` is unset. Files are written. Status flips to `Handoff failed: no target repo specified`. TTS speaks: "Filed it, but I don't know where to run it — set PROMPT_HANDOFF_TARGET in your .env, or say 'execute into' plus a path next time." Copy button remains the fallback.

5. **Target path doesn't exist.** User says "execute into C:\repos\NopeRepo" but that folder doesn't exist. Files are written. Status flips to `Handoff failed: target repo not found: C:\repos\NopeRepo`. TTS: "Filed it, but I couldn't find that repo — check the path and try again, sir." **No** fallback to any other location.

6. **Target path exists but isn't a directory.** User points at a file. Same treatment as §4.5: loud failure, no fallback.

7. **Handoff disabled (opt-out).** User has `PROMPT_HANDOFF=none` in `.env`. Execute flow is identical to today's: files written, Copy button still present, no subprocess spawned, no target-repo resolution attempted. The UI "Target repo" field still renders (for future re-enable) but isn't consulted.

8. **Claude Code CLI not found.** User's machine no longer has `claude` on PATH. Files are written successfully, status still flashes `Filed under <slug>`, **then** the status flips to a warning: `Handoff failed: claude CLI not found`. TTS speaks a short calm line: "Filed it, but I couldn't start the handoff — you'll need to open it yourself, sir." The Copy button remains the manual recovery path. No files are rolled back.

9. **Subprocess spawn crashes immediately.** `claude` is on PATH but exits non-zero within ~500 ms (e.g., login expired). Same treatment as §4.8: files written, warning surfaced, voice line spoken. The exit code is logged for debugging.

10. **Handoff starts but user didn't want it this time.** The handoff is already automatic on execute, so this is not a "cancellation" scenario — the user would have said "no" during confirm. Documented here to make it explicit: **there is no "execute but don't hand off" option** in v1. If the user wants that behaviour, they set `PROMPT_HANDOFF=none` globally, or they abandon the new CLI window.

11. **Multiple executes in one session, different targets.** User files idea A targeting `C:\repos\ProjectA`; one window opens there. Later, user files idea B targeting `C:\repos\ProjectB`; a second window opens there. Voice Claude doesn't track the first; they coexist.

12. **Slug collision with handoff.** Slug collides in `dev-planning/`, app picks `my-new-thing-2/`, writes files there, and spawns `claude --add-dir <dev-planning\my-new-thing-2>` in the target repo. The `--add-dir` path always matches the **actual** on-disk slug, not the originally-inferred one.

13. **Headless test / CI run.** `PROMPT_HANDOFF=none` (or the feature isn't exercised in tests at all). All existing execute tests continue to pass with no subprocess spawn. New handoff logic has its own tests with a fake spawner.

## 5. Proposed design

### 5.1 Where the handoff lives in the pipeline

The handoff is a **new step sequenced after** `ExecuteHandler.handle(...)` returns `Executed(slug, path)`. It does **not** live inside `ExecuteHandler` itself, because:

- `ExecuteHandler` is pure-Python, side-effect-limited to three file writes, has no threads, and is covered by deterministic unit tests. Adding subprocess spawning there would muddy those tests and mix concerns.
- The orchestrator (`src/core/session.py`) already has the right vantage point: it sees the `Executed` result, knows the file-write succeeded, and runs on the worker thread — a safe place to launch a subprocess without blocking the GUI thread.

So: a new `PromptHandoff` component is invoked by the orchestrator **only** when `ExecuteHandler.handle(...)` returned `Executed`. It receives the slug, the absolute path of the newly-created project directory, and the requested target repo (if any).

### 5.2 Target-repo resolution — priority order

When a handoff fires, the component resolves `target_repo` as follows, stopping at the first hit:

1. **Per-idea voice override.** The `Executed` result now carries an optional `target_repo` field (see §7.6 — new JSON field emitted by Claude). If present and non-empty, use it.
2. **Per-idea UI override.** If the orchestrator's UI-owned "Target repo" text field is non-empty and differs from the `.env` default, use that.
3. **`.env` default.** If `PROMPT_HANDOFF_TARGET` is set, use that.
4. **No fallback.** If none of the above resolves, return `HandoffFailed("no target repo specified — set PROMPT_HANDOFF_TARGET in .env, or say 'execute into <path>'")`. **Do not** fall back to the `dev-planning/<slug>/` folder.

The resolved path is then validated (see §5.4). A failing validation also returns `HandoffFailed(...)`; there is no "try the next priority" fallback after validation fails. The user's expressed intent wins: if they named a bad path, they see an error, not a silent redirect.

### 5.3 The handoff component

- Module: `src/core/prompt_handoff.py`.
- Protocol / interface `PromptHandoff` with one method:

  ```python
  class PromptHandoff(Protocol):
      def handoff(
          self,
          slug: str,
          project_dir: Path,
          target_repo: Path | None,
      ) -> HandoffResult:
          ...
  ```

  - `project_dir` = `dev-planning/<slug>/` (the audit-trail folder).
  - `target_repo` = the pre-resolved target path from §5.2, or `None` if nothing resolved. Passing `None` makes the component fail loudly; resolution is the orchestrator's job.

- `HandoffResult` is a small dataclass union:

  ```python
  @dataclass(frozen=True)
  class HandoffSkipped:
      reason: str   # e.g. "disabled by config"
  @dataclass(frozen=True)
  class HandoffStarted:
      pid: int
      target: str          # e.g. "claude-cli"
      target_repo: Path    # the absolute path where claude was spawned
  @dataclass(frozen=True)
  class HandoffFailed:
      reason: str   # human-readable, ready for voice/UI
  HandoffResult = HandoffSkipped | HandoffStarted | HandoffFailed
  ```

- Two concrete implementations ship in v1:
  - `NoOpHandoff` — returns `HandoffSkipped("disabled by config")`. Used when `PROMPT_HANDOFF=none`.
  - `ClaudeCliHandoff` — spawns the Claude Code CLI. Used when `PROMPT_HANDOFF=claude-cli` (default).

- A tiny factory `build_prompt_handoff(env: Mapping[str, str]) -> PromptHandoff` reads `PROMPT_HANDOFF` and returns the matching concrete impl. Unknown values degrade to `NoOpHandoff` with a warning log (don't break execute).

### 5.4 `ClaudeCliHandoff` — subprocess specifics

- **Validation of `target_repo`** (performed by `ClaudeCliHandoff.handoff`, not the factory, so `NoOpHandoff` can still skip cleanly):
  - `target_repo is None` → `HandoffFailed("no target repo specified — set PROMPT_HANDOFF_TARGET in .env, or say 'execute into <path>'")`.
  - `not target_repo.exists()` → `HandoffFailed(f"target repo not found: {target_repo}")`.
  - `not target_repo.is_dir()` → `HandoffFailed(f"target path is not a directory: {target_repo}")`.
- Locate the `claude` executable via `shutil.which("claude")`. If `None`, return `HandoffFailed("claude CLI not found on PATH")`.
- **Command shape (chosen and locked as of this revision):**

  ```
  claude --add-dir <project_dir> "<contents of project_dir/prompt.md>"
  ```

  spawned with `cwd=target_repo`. That is:
  - `argv[0]`: the resolved `claude` executable (from `shutil.which`).
  - `--add-dir <project_dir>`: grants the new Claude Code session read/edit access to the audit-trail folder, so it can pull in `brief.md` / `transcript.md` / `prompt.md` on demand while operating primarily inside the target repo. This is the documented CLI flag (see §8 for the doc reference).
  - Final positional arg: the entire contents of `prompt.md` read once from disk, passed as the initial user message. Interactive mode (no `-p`/`--print`), so the session stays open for the user to iterate.
  - `cwd=target_repo`: the new Claude Code session's working directory is the code repo, which is where it auto-discovers `.claude/`, `CLAUDE.md`, and where its file edits land.
  - Why argv (not stdin): (a) stdin piping of an initial prompt into *interactive* mode is not a documented CLI contract — the documented stdin shape requires `-p`, which is non-interactive; (b) argv survives the parent (Voice Claude) dying afterwards; (c) terminal wrapping is cleaner. Risk: long prompts hitting Windows argv length cap — see §9.

- **Prompt size guard:**
  - Before spawning, stat `project_dir/prompt.md`. If the file size exceeds 30 000 bytes, return `HandoffFailed("prompt too large for command-line handoff (>30 KB)")`. Documented in §7.5 and §9 Q2.

- **Spawn mechanics:**
  - `subprocess.Popen([...], cwd=target_repo, creationflags=subprocess.CREATE_NEW_CONSOLE)` on Windows, so the CLI gets its own terminal window and is not tethered to Voice Claude's console.
  - Non-blocking. We do **not** `wait()`. The orchestrator continues immediately.
  - We capture the child's `pid` for logging. We do **not** keep a handle or observe its exit.

- **Short-lived sanity check (liveness probe):**
  - After `Popen`, poll the child with `proc.poll()` after a 500 ms sleep.
  - If it has already exited with a non-zero code, treat as failure: return `HandoffFailed(f"claude exited immediately with code {rc}")`.
  - If it's still running after 500 ms, return `HandoffStarted(pid, target="claude-cli", target_repo=<resolved path>)`. The probe sleep runs on the worker thread; 500 ms is acceptable because the orchestrator is already in a "post-execute, pre-status-return" moment and isn't holding the GUI thread.

- **Error taxonomy (all mapped to `HandoffFailed`):**
  - Target repo unspecified / missing / not a directory (§5.4 top).
  - CLI not found on PATH.
  - Prompt file missing (defensive — shouldn't happen since we write it one step earlier).
  - Prompt too large (>30 000 bytes).
  - Subprocess immediate non-zero exit (liveness probe).
  - `OSError` on spawn (permission denied, binary corrupt, etc.).

### 5.5 Orchestrator integration (`src/core/session.py`)

Around the existing `if isinstance(result, Executed):` block:

```python
if isinstance(result, Executed):
    self._cb.on_execute_complete(result.slug, str(result.path))
    target_repo = self._resolve_target_repo(executed_target_repo=result.target_repo)
    handoff_result = self._prompt_handoff.handoff(
        slug=result.slug,
        project_dir=result.path,
        target_repo=target_repo,
    )
    self._cb.on_handoff_result(handoff_result)   # NEW callback
```

- `ExecuteHandler.Executed` grows a new optional `target_repo: Path | None` field (populated from Claude's JSON when present — see §7.6).
- `_resolve_target_repo` implements the priority ladder in §5.2: voice override > UI override (if wired) > `.env` default > `None`.
- New in `SessionCallbacks`:
  - `on_handoff_result: Callable[[HandoffResult], None]`
  - `get_ui_target_repo_override: Callable[[], str | None]` — lets the orchestrator ask the UI for the current value of the "Target repo" text field without coupling the two classes directly. Optional: default implementation returns `None` (no UI override, `.env` default wins).
- The orchestrator receives two new constructor arguments: `prompt_handoff: PromptHandoff` and `default_target_repo: Path | None` (the `.env`-derived default, already resolved to a `Path` or `None` at startup). `main.py` wires both up.
- The handoff call is **synchronous on the worker thread**, not the GUI thread.
- If the handoff fails, the orchestrator does **not** roll back files and does **not** clear `pending_confirm` differently than today. The failure is surfaced via the new UI callback and via a short TTS line (see §5.7).

### 5.6 Voice naming of the target repo — Claude system prompt delta

Claude's JSON contract (parent spec §7.2) grows one new optional field: `target_repo`.

- **Field semantics:** a literal path string — e.g., `"C:\\repos\\MyProject"` — that Claude extracts from the user's execute utterance if they named one. Only emitted when `action == "execute"` (i.e., on the decision turn, alongside `project_name`).
- **Extraction rules the system prompt teaches Claude:**
  - If the user explicitly spoke a full path ("execute into C colon backslash repos backslash MyProject"), normalise that to `C:\repos\MyProject` and emit it.
  - If the user spoke a repo *name* without a full path ("execute it into the MyProject repo"), Claude may not invent a path — it echoes back the bare name and leaves the validation to the app. v1 keeps it simple: **if Claude emits `target_repo` as a bare name (no drive letter, no path separators), the app treats it as a failed resolution** unless the orchestrator has a registered alias map (v2 feature; not in v1). In v1 the user must speak a path-looking string, or rely on the `.env` default / UI field.
  - If the user said "execute it" without naming a target at all, Claude omits `target_repo` entirely (or emits `null`). Resolution then falls to UI / `.env`.
  - On the **confirmation turn** (`action == "confirm_execute"`), Claude may echo the named target in `spoken_reply` for user verification — "Confirm execution into MyProject, sir?" — but does NOT emit `target_repo` on that turn. The field is only on the `"execute"` decision turn.
- **Path normalisation is app-side**, not model-side. Claude emits whatever the user said; the app normalises (`pathlib.Path`, resolve backslashes, strip quotes). See §7.6.

### 5.7 Voice / UI feedback

- **Success** (`HandoffStarted`): the existing `Filed under <slug>` status flash is extended to `Filed under <slug> → <target_repo_basename>` (e.g., `Filed under my-new-thing → MyProject`). No extra TTS beyond the existing post-execute flow; the new console window popping up is self-evident feedback. We **do not** double-announce.
- **Skipped** (`HandoffSkipped("disabled by config")`): no TTS, no status change. Fully silent — opt-out should feel like the old flow.
- **Failed** (`HandoffFailed`): after the normal `Filed under <slug>` flash, the status label pivots to `Handoff failed: <reason>` in a warning colour for ~5 seconds (longer than the success flash because the user needs to read it), and the TTS engine speaks **one** calm line, chosen based on the failure kind:

  | Failure reason substring | TTS line |
  |---|---|
  | `no target repo specified` | "Filed it, but I don't know where to run it — set PROMPT_HANDOFF_TARGET in your .env, or say 'execute into' plus a path next time." |
  | `target repo not found` / `not a directory` | "Filed it, but I couldn't find that repo — check the path and try again, sir." |
  | `claude CLI not found` / `claude exited immediately` / `prompt too large` / generic | "Filed it, but I couldn't start the handoff — you'll need to open it yourself, sir." |

  - These lines are hard-coded in the UI/orchestrator layer, not asked from the model (we don't want to burn a turn + latency for error text).
  - If TTS itself is currently speaking, queue the line behind it; do not interrupt.
  - In Live mode, the line is spoken with `set_tts_active(True)` so it doesn't self-trigger barge-in.

### 5.8 Config surface

Two new env vars:

| Key | Required | Default | Purpose |
|---|---|---|---|
| `PROMPT_HANDOFF` | no | `claude-cli` | Handoff target. Allowed values in v1: `claude-cli`, `none`. Unknown values degrade to `none` with a warning log. |
| `PROMPT_HANDOFF_TARGET` | no | *(unset)* | Absolute path to the default code repository where the handed-off Claude Code session should run. If unset, the user MUST supply a target per-idea (voice or UI) or the handoff fails loudly. |

Why default `PROMPT_HANDOFF_TARGET` to unset rather than picking `C:\repos\`:

- We don't know the user's canonical repo directory; picking one would be wrong for most users.
- Shipping it unset makes the "you have to specify a target" rule visible from day one rather than being a latent surprise.
- The user can set it once in `.env` and rarely think about it again, or leave it unset and always name by voice/UI.

The app logs at startup: `PROMPT_HANDOFF=<value>, PROMPT_HANDOFF_TARGET=<path or "unset">` so the chosen wiring is debuggable.

No other new env vars. The existing `dev-planning/` base dir is inherited from parent spec §7.10.

### 5.9 UI delta — the new "Target repo" affordance

A thin strip of UI above (or next to) the Copy button in the Generated Prompt pane:

```
[ Target repo: C:\repos\MyProject________________ ] [...]  [ Copy ]
```

- **Text input** (read-writable) showing the *effective* target. On app start, prefilled from `PROMPT_HANDOFF_TARGET`; empty if unset.
- **"..." button** launches a standard folder-picker (`tkinter.filedialog.askdirectory`) and writes the chosen path back into the text input.
- **Live update behaviour:** when Claude emits a `target_repo` on a `confirm_execute` turn (spoken in `spoken_reply`) or an `execute` turn (structured), the UI text input temporarily shows the voice-named value in an italic / accent colour to make it obvious the voice override is in effect. Once the handoff completes, the field reverts to whatever the user had typed (or to the `.env` default). This prevents voice-named values from "sticking" silently across ideas.
- **Validity hint:** if the current text doesn't resolve to an existing directory, the field border turns amber. Purely cosmetic; the actual failure only fires on execute.
- **No field when `PROMPT_HANDOFF=none`:** if the feature is disabled globally, the strip still renders (so the user can re-enable and immediately see where the handoff will go) but greys out as disabled.

### 5.10 What the Copy button does now

Unchanged. Still lives in the Generated Prompt pane header. Still copies the current `generated_prompt` markdown to clipboard. The only behavioural change is that **after a successful auto-handoff**, most users will reach for the new CLI window rather than the Copy button — but the button is still there as the well-worn fallback.

## 6. Sub-features / work breakdown

### 6.1 `PromptHandoff` protocol, result types, factory — **ArchDev**

- File: `src/core/prompt_handoff.py`.
- Define `HandoffSkipped`, `HandoffStarted` (now carrying `target_repo: Path`), `HandoffFailed` dataclasses.
- Define `PromptHandoff` protocol with `handoff(slug, project_dir, target_repo) -> HandoffResult`.
- Implement `NoOpHandoff` — ignores `target_repo`, returns `HandoffSkipped`.
- Implement `build_prompt_handoff(env: Mapping[str, str]) -> PromptHandoff`.
- Implement `resolve_default_target_repo(env: Mapping[str, str]) -> Path | None` — reads `PROMPT_HANDOFF_TARGET`, strips/expands (`os.path.expandvars`, `Path.expanduser`), returns `Path` or `None`. Does **not** validate existence at startup; validation happens at handoff time so the user sees the error contextually.
- No dependencies on other sub-features.

### 6.2 `ClaudeCliHandoff` implementation — **ArchDev**

- Same file: `src/core/prompt_handoff.py`.
- Implements the validation + spawn logic in §5.4:
  - Validate `target_repo` (None, not-exists, not-a-dir) → `HandoffFailed`.
  - Locate `claude` via `shutil.which`; absent → `HandoffFailed`.
  - Read `prompt.md` size; >30 000 bytes → `HandoffFailed`.
  - Read `prompt.md` contents once.
  - `subprocess.Popen([claude, "--add-dir", str(project_dir), prompt_text], cwd=target_repo, creationflags=CREATE_NEW_CONSOLE)`.
  - 500 ms liveness probe → `HandoffStarted` or `HandoffFailed`.
- Dependencies: 6.1.

### 6.3 `ExecuteHandler` — add `target_repo` to `Executed` — **ArchDev**

- File: `src/core/execute_handler.py`.
- Add optional `target_repo: str | None` field to `Executed` dataclass (raw string as emitted by the model; normalisation to `Path` happens in the orchestrator so the handler stays pure).
- `handle(...)` signature grows an optional `target_repo` kwarg; pass-through into the returned `Executed`.
- **No file-write change.** The target-repo field is just plumbed; it does not affect where the three markdown files land (still `dev-planning/<slug>/`).
- Dependencies: none (this is a pure additive refactor).

### 6.4 Orchestrator wire-up — **ArchDev**

- File: `src/core/session.py`.
- Add `prompt_handoff: PromptHandoff`, `default_target_repo: Path | None` to `ConversationSession.__init__`.
- Add `on_handoff_result: Callable[[HandoffResult], None]` to `SessionCallbacks`.
- Add `get_ui_target_repo_override: Callable[[], str | None] | None` to `SessionCallbacks` (optional; if absent, UI override is skipped and only voice + `.env` are consulted).
- New helper `_resolve_target_repo(executed_target_repo: str | None) -> Path | None` implementing §5.2.
- `_run_turn(...)`: when calling `ExecuteHandler.handle(...)`, forward the `target_repo` extracted from the parsed JSON.
- In the post-`Executed` branch, invoke `self._prompt_handoff.handoff(slug, project_dir, resolved_target_repo)` and dispatch `self._cb.on_handoff_result(...)`.
- Preserve ordering: `on_execute_complete` fires **before** the handoff call.
- Dependencies: 6.1, 6.2, 6.3.

### 6.5 Stream parser — expose `target_repo` — **ArchDev**

- File: `src/llm/stream_parser.py`.
- Extend the parser to surface the optional `target_repo` field in the `TurnDone` event (alongside `action`, `project_name`).
- Character-by-character parse tolerance: the field is always last in the JSON (after `project_name`), and the parser already tolerates optional trailing fields per parent spec §5; adding one more is a mechanical extension.
- Dependencies: none directly.

### 6.6 System prompt update — **ArchDev** (text) + **Tester** (fixture updates)

- File: `src/llm/system_prompt.py`.
- Add a new paragraph under "THE 'EXECUTE' HANDOFF" explaining:
  - The optional `target_repo` field, when emitted, where, and its format (literal path string).
  - The guidance that Claude should prefer echoing whatever path-like string the user actually said, not rewrite it.
  - The example JSON must be extended to show `target_repo` in position 6 (after `project_name`).
  - The field-order constraint is updated: `spoken_reply`, `brief`, `generated_prompt`, `action`, `project_name`, `target_repo`.
- Update the inline example JSON and the hard-rules list accordingly.
- Dependencies: 6.3 (so the parser + handler know about the field before the model starts emitting it).

### 6.7 GUI reaction to handoff result + Target-repo input — **FrontEndEsthetic** + **ArchDev**

- File: `src/ui/app_window.py`.
- Implement `_on_handoff_result(result)`.
  - `HandoffStarted` → update status to `Filed under <slug> → <target_repo.name>` for ~3 s; no TTS.
  - `HandoffSkipped` → no-op (existing `Filed under <slug>` flash is all the feedback there is).
  - `HandoffFailed` → after the in-flight "Filed under <slug>" flash, transition the status label to `Handoff failed: <reason>` in warning colour for ~5 s, then return to `Idle` / `Live: listening`. Enqueue the canned TTS line (picked per the table in §5.7) via the existing TTS worker.
- Implement the "Target repo" strip (§5.9):
  - Labelled text entry prefilled from the `.env` default.
  - "..." button wired to `tkinter.filedialog.askdirectory`.
  - Live-update accent when a voice override is active, reverting after the handoff.
  - Validity hint (amber border if path doesn't resolve).
  - Expose `get_target_repo_override()` method that the orchestrator's `get_ui_target_repo_override` callback wraps.
- Ensure the canned TTS line respects `set_tts_active(True)`/`set_tts_active(False)` so Live mode doesn't self-barge on it.
- Dependencies: 6.4.

### 6.8 `main.py` wiring — **ArchDev**

- File: `main.py`.
- Call `build_prompt_handoff(os.environ)` (after `.env` is loaded) and pass the result into `ConversationSession`.
- Call `resolve_default_target_repo(os.environ)` and pass as `default_target_repo`.
- Wire `get_ui_target_repo_override` callback to the new UI method.
- Log the effective `PROMPT_HANDOFF` and `PROMPT_HANDOFF_TARGET` at startup.
- Dependencies: 6.1, 6.4, 6.7.

### 6.9 `.env.example` and README update — **DocuGuy**

- File: `.env.example`:
  - `PROMPT_HANDOFF=claude-cli` commented line.
  - `PROMPT_HANDOFF_TARGET=C:\repos\YourRepoName` commented line with guidance ("the default repo Claude Code will open in after execute; can be overridden per-idea by voice or by the UI field").
- File: `README.md`:
  - Under "Filing the idea": replace the current manual-paste paragraph with: on successful execute, a new Claude Code window opens **in the target repo** with the generated prompt preloaded. Document the three ways to set the target (voice, UI, `.env`), and the priority order.
  - Under "Configuration": add `PROMPT_HANDOFF` and `PROMPT_HANDOFF_TARGET` rows.
  - Under "Voice phrases": add "execute it into `<path>`" as a canonical utterance.
  - Under "Troubleshooting": entries for "New Claude window didn't open" (check `claude` on PATH, check `.env`, check target-repo field), "Handoff failed: no target repo specified" (set `PROMPT_HANDOFF_TARGET`), "Handoff failed: target repo not found" (check the path spelling).
- Dependencies: 6.1–6.8.

### 6.10 Tests — **Tester**

- `tests/test_prompt_handoff_factory.py`
  - Default env → returns `ClaudeCliHandoff`.
  - `PROMPT_HANDOFF=none` → returns `NoOpHandoff`.
  - `PROMPT_HANDOFF=bogus` → returns `NoOpHandoff` and logs a warning.
- `tests/test_resolve_default_target_repo.py`
  - Unset → returns `None`.
  - Set to a real path → returns a `Path`.
  - Set with whitespace → stripped.
  - Set with `%USERPROFILE%` / `~` → expanded.
- `tests/test_prompt_handoff_noop.py`
  - `NoOpHandoff.handoff(...)` returns `HandoffSkipped` regardless of `target_repo`.
- `tests/test_prompt_handoff_claude_cli.py`
  - `target_repo=None` → `HandoffFailed("no target repo specified...")`, subprocess not called.
  - `target_repo` that doesn't exist → `HandoffFailed("target repo not found: ...")`.
  - `target_repo` points at a file → `HandoffFailed("target path is not a directory: ...")`.
  - `shutil.which("claude")` returns `None` → `HandoffFailed("claude CLI not found on PATH")`.
  - 40 KB `prompt.md` → `HandoffFailed("prompt too large...")` and subprocess **not** called.
  - Happy path: real `target_repo` (tmp), real `project_dir`, monkeypatched `Popen` fake that reports `poll() is None` → `HandoffStarted(pid=..., target="claude-cli", target_repo=...)`. Assert the argv contains `--add-dir <project_dir>` and `cwd` kwarg is the `target_repo`.
  - Monkeypatch `Popen` so `poll()` returns non-zero after 500 ms → `HandoffFailed` with the exit code in the reason.
  - Monkeypatch `Popen` to raise `OSError("permission denied")` → `HandoffFailed` surfaces the OS error.
  - All tests use a `tmp_path` project dir containing real `brief.md`, `prompt.md`, `transcript.md`.
- `tests/test_stream_parser_target_repo.py`
  - JSON with all six fields parses cleanly; `TurnDone` carries `target_repo`.
  - JSON with `target_repo: null` produces `target_repo=None` in the event.
  - JSON missing `target_repo` entirely still parses (backward-compat).
- `tests/test_execute_handler_target_repo.py`
  - `handle(..., target_repo="C:\\repos\\X")` on an `execute` turn → `Executed.target_repo == "C:\\repos\\X"`.
  - `handle(...)` without `target_repo` → `Executed.target_repo is None`.
- `tests/test_session_handoff_integration.py`
  - Drive `ConversationSession` with fake modules through an execute turn; assert:
    - `on_execute_complete` fires before `on_handoff_result`.
    - Resolution priority: voice > UI > `.env` > `None`. Four parametrised runs, one per priority level.
    - On `HandoffFailed`, `on_handoff_result` is still called exactly once with that result.
    - On `HandoffSkipped`, `on_handoff_result` is still called exactly once.
- Existing tests (`test_execute_handler.py`, etc.) continue to pass unchanged aside from the additive `target_repo` field (which defaults to `None` in existing fixtures).
- Dependencies: 6.1–6.5.

### 6.11 Presenter mention — **Presenter**

- When summarising the increment for the user, lead with "no more manual copy-paste, and the new Claude Code session opens in your *actual* repo, not the audit-trail folder". Call out the three ways to designate the target (voice, UI field, `.env` default). Reference this spec by path.
- Dependencies: 6.9.

## 7. Data & interface contracts

### 7.1 New callbacks on `SessionCallbacks`

```python
on_handoff_result: Callable[["HandoffResult"], None]
get_ui_target_repo_override: Callable[[], str | None] | None
```

- `on_handoff_result`: called exactly once per successful `Executed` turn, after `on_execute_complete`. Not called when the execute result is anything other than `Executed`.
- `get_ui_target_repo_override`: optional. If provided, the orchestrator calls it during `_resolve_target_repo` to get the UI field value. If the callback returns `None` or an empty string, the orchestrator falls through to the `.env` default.

### 7.2 `HandoffResult` types

```python
@dataclass(frozen=True)
class HandoffSkipped:
    reason: str

@dataclass(frozen=True)
class HandoffStarted:
    pid: int
    target: str           # "claude-cli"
    target_repo: Path     # absolute path where claude was spawned

@dataclass(frozen=True)
class HandoffFailed:
    reason: str           # short, user-readable; shown verbatim in the UI

HandoffResult = HandoffSkipped | HandoffStarted | HandoffFailed
```

### 7.3 `PromptHandoff` protocol

```python
class PromptHandoff(Protocol):
    def handoff(
        self,
        slug: str,
        project_dir: Path,
        target_repo: Path | None,
    ) -> HandoffResult: ...
```

- `project_dir` is the absolute path returned by `Executed.path` (the audit-trail folder).
- `target_repo` is the pre-resolved target path (may be `None`, which fails loudly for `ClaudeCliHandoff` but is ignored by `NoOpHandoff`).
- The call is synchronous; it may block for up to ~600 ms. Callers run it on the worker thread.
- The call must not raise. All failures are mapped to `HandoffFailed`.

### 7.4 `PROMPT_HANDOFF` env var

| Value | Behaviour |
|---|---|
| unset or `claude-cli` | Spawn Claude Code CLI in the resolved target repo, with `--add-dir <project_dir>` and `prompt.md` preloaded. |
| `none` | Skip handoff entirely. Old manual-copy-paste behaviour. |
| any other string | Log a warning, treat as `none`. |

### 7.5 `PROMPT_HANDOFF_TARGET` env var

- Optional. Unset by default.
- Value is an absolute path (Windows: `C:\repos\MyProject` or `C:/repos/MyProject`); `~` and `%VARS%` are expanded at startup.
- If unset and the user does not override per-idea, the handoff fails with `HandoffFailed("no target repo specified — set PROMPT_HANDOFF_TARGET in .env, or say 'execute into <path>'")`.
- No validation at startup (so a broken path doesn't prevent the app from launching); validation runs at handoff time so the user sees the error in context.

### 7.6 Claude JSON contract — new optional field `target_repo`

Extending parent spec §7.2:

```json
{
  "spoken_reply": "Filing it now into MyProject.",
  "brief": "...",
  "generated_prompt": "...",
  "action": "execute",
  "project_name": "my-new-thing",
  "target_repo": "C:\\repos\\MyProject"
}
```

- Only emitted when `action == "execute"`. Omitted (or `null`) on `confirm_execute` and normal turns.
- Value is a string; the app normalises via `pathlib.Path(value).expanduser()` and stores on `Executed.target_repo`.
- Field order (updated from parent spec §7.2): `spoken_reply`, `brief`, `generated_prompt`, `action`, `project_name`, `target_repo`. Existing parsers tolerant to the tail already handle the new field.

### 7.7 Claude Code CLI invocation (assumed contract)

- Executable: whatever `shutil.which("claude")` resolves to.
- Args: `[claude_path, "--add-dir", str(project_dir), prompt_text]`.
- `cwd`: the resolved `target_repo`.
- stdin / stdout / stderr: default inheritance, with `CREATE_NEW_CONSOLE` on Windows so the CLI gets its own terminal.
- Verified from the Claude Code CLI reference (see §13): `--add-dir` is the documented way to grant additional working directory access, and `claude "query"` is the documented way to start an interactive session with an initial user message.

## 8. Locked decisions (captured from the planning session)

These are committed for v1 of this feature.

- **D1. ~~Handoff target is the filed `dev-planning/<slug>/` folder.~~** **REJECTED.** The filed folder contains only 3 markdown files; spawning Claude Code there gives it no real code context. Replaced by D1'.
- **D1'. Handoff target is a user-designated code repository, resolved per-idea.** Priority: voice > UI field > `PROMPT_HANDOFF_TARGET` env default > fail loudly. The filed `dev-planning/<slug>/` folder is attached to the new Claude Code session via `--add-dir` so `brief.md` / `transcript.md` / `prompt.md` remain accessible as ambient context.
- **D2. Handoff happens automatically on successful execute, not via a separate voice command.** The same `"execute"` voice phrase triggers both the filing *and* the handoff. The user can optionally name a target repo in the same utterance ("execute it into `<path>`"). Unchanged from previous spec; re-confirmed by user this revision.
- **D3. Disk writes remain mandatory.** The three files (`brief.md`, `prompt.md`, `transcript.md`) are still written to `dev-planning/<slug>/` on every execute, regardless of handoff result. The handoff is an **additional** step, never a replacement. User re-confirmed this revision.
- **D4. The Copy button stays.** No UI is removed.
- **D5. Handoff failures are non-blocking but loud.** Files are not rolled back. `pending_confirm` is cleared exactly as it is today. The user gets one short, **reason-specific** TTS warning (per §5.7 table) and a ~5 s status label, then the app returns to idle. **No silent fallback** to any other location when the target is invalid.
- **D6. Opt-out via `PROMPT_HANDOFF=none`.** One env var, default `claude-cli`. Unknown values degrade to `none` with a warning log.
- **D7. `.env` default for target repo via `PROMPT_HANDOFF_TARGET`.** Unset by default. When set, it is the fallback target used whenever no voice / UI override is present.
- **D8. Voice naming of the target is supported via a new `target_repo` JSON field.** Only emitted on `action == "execute"`. The system prompt is updated to teach Claude to extract it. Bare names ("the MyProject repo") without path separators fail resolution in v1; literal paths work.
- **D9. UI gains a small "Target repo" text input + folder picker** in the Generated Prompt pane header, prefilled from `.env`, editable per-idea. Accent-colours temporarily when a voice override is active.
- **D10. Prompt delivery to Claude Code CLI is via argv** (`claude --add-dir <slug_dir> "<prompt>"`), not stdin or a temp-file flag. Justification: the CLI docs don't document stdin + interactive; `-p` is non-interactive; no `--prompt-file` flag exists. Argv has a 30 KB cap on Windows; prompts over that fail loudly with the usual "use Copy button" fallback path.
- **D11. Audit trail is exposed to the new Claude Code session via `--add-dir <project_dir>`.** The spawn stays in the *target repo*'s cwd so `.claude/`, `CLAUDE.md`, and file edits land in the right place; `--add-dir` lets the session still read `brief.md` / `transcript.md` / `prompt.md` on demand.
- **D12. This is packaged as an early v2 increment**, directly descending from parent spec §12 "Post-execute auto-invoke". Not a v1 rewrite; strictly additive to the existing `Executed` path.

## 9. Risks, constraints, and open questions

### Risks

- **Windows command-line length limit.** `CreateProcess` limits argv to ~32 KB. Realistic generated prompts are likely well under this, but large ones could hit it. Mitigation: hard cap at 30 000 bytes with a clear `HandoffFailed` message; fall back to manual paste (which still works via the Copy button).
- **Quoting / escaping of the prompt text.** Prompts contain backticks, double quotes, newlines, `$`, `!`. Using `subprocess.Popen` with an **argv list** (not `shell=True`) means Python does the quoting itself; `claude` receives the string unmodified. We explicitly forbid `shell=True`. No shell involvement means no injection surface from prompt content.
- **Login expired.** `claude` exits immediately with an auth-prompt-redirect message. The 500 ms liveness probe catches non-zero exits. If `claude` returns 0 after a silent "please log in" message, we'd show a success status and a blank-feeling window. Mitigation: document in README troubleshooting.
- **Target path with spaces / special characters.** `Path` handling + argv list means no shell interpretation, so paths like `C:\Users\My Name\repos\MyProject` survive. We test one such path in `test_prompt_handoff_claude_cli.py`.
- **User mis-speaks the path.** "Execute into C colon backslash repos backslash MyProject" should be reconstructable by Claude into `C:\repos\MyProject`, but ASR noise might produce `c colon repos my project`. The system prompt instructs Claude to emit the best-effort path string; if it's wrong, validation fails loudly and the user can retry. In v1 we do not fuzzy-match.
- **Antivirus / Windows SmartScreen prompts on first subprocess spawn.** Same class of thing the README already mentions for `sounddevice` and `claude`'s first run. Mitigation: covered by the existing "allow on first run" language; add a sentence for this specifically.
- **Hidden interaction with barge-in.** A `HandoffFailed` triggers a short TTS line. In Live mode, that TTS output could itself be interrupted by the user speaking. That's fine — the feedback is cosmetic; the filed files and the reason log remain.
- **Subprocess outlives Voice Claude.** By design: the whole point is that the new Claude Code session continues independently. No cleanup on Voice Claude exit.
- **`--add-dir` granting write access to `dev-planning/<slug>/`.** The downstream Claude Code session could in principle edit `brief.md` / `prompt.md` / `transcript.md`. v1 accepts this: those files are markdown, and the downstream session might legitimately want to update them as it iterates. If the user wants read-only, they can chmod the folder; that's out of scope.

### Open questions

- **Q1. Prompt size cap.** v1 sets 30 000 bytes as the hard cap. Is that the right cap, or should we fall back to writing the prompt to a temp file? The CLI has no documented `--prompt-file` flag, so a temp-file workaround would mean piping via stdin with `-p`, which is non-interactive — wrong shape for our use case. v1 answer: fail fast with `HandoffFailed`; users can still Copy manually. Revisit if it happens.
- **Q2. Alias map for voice-named repo shortcuts.** Should we let the user register `myproject` → `C:\repos\MyProject` in `.env` so "execute into myproject repo" resolves? Deferred to v2. In v1 the user must speak a path-looking string or rely on the `.env` default.
- **Q3. Concurrent handoff during live mode barge-in.** If a user triggers a second execute *while* the first handoff's liveness probe is mid-sleep, the worker thread is busy and the second turn can't start until the first returns. Acceptable for v1.
- **Q4. Should handoff result be remembered / re-shown?** e.g. if the user reopens the status panel, do we still show "Handoff failed: …"? v1 answer: no. The warning flash is ephemeral; the log file is the source of truth.
- **Q5. Alternative targets (`clipboard`, `open-in-editor`, `voice-followup`, custom shell command).** Deferred.
- **Q6. Should the UI "Target repo" field persist across app restarts?** v1 answer: no — it's always repopulated from the `.env` default at startup. A "remember last used" option is v2.
- **Q7. Do we want a voice follow-up to gate the handoff?** ("Filed. Want me to run it?"). Rejected for v1.

## 10. Alternatives considered

- **Spawn Claude Code in the filed `dev-planning/<slug>/` folder itself.** Previous draft's plan (D1). Rejected this revision: the filed folder contains only three markdown files, no code, no `.claude/` config — Claude Code has nothing to work *on* there. The point of auto-handoff is to drop the user into their real codebase with the prompt preloaded.
- **Auto-copy to clipboard on execute (no subprocess).** Simplest path — one clipboard write on `Executed`. Rejected as v1 default because it still requires the user to open a target app, paste, and submit. Kept as a strong candidate for a future `PROMPT_HANDOFF=clipboard` option.
- **Open `prompt.md` in the default markdown viewer.** Opens the artifact for eyeballing but doesn't get it into an AI tool at all. Rejected.
- **Voice follow-up ("Want me to run it now?").** Rejected — the confirm → execute handshake is already the decision point.
- **Generic shell-command target (`PROMPT_HANDOFF=cmd:<template>`).** Powerful but opens a secret injection footgun. Deferred.
- **In-process Anthropic API call instead of spawning a CLI.** Sidesteps the Claude Code UX — slash-commands, MCP, logging — which is the whole point of using the CLI. Rejected.
- **Embed a terminal widget inside Voice Claude.** Best UX in theory but dramatically larger surface area. Out of scope.
- **Write a tiny `run.bat` / `run.ps1` into `dev-planning/<slug>/`.** Not needed for v1; a simple double-click of the folder is fine, and with `--add-dir` the downstream session can still read the artifacts.
- **Piping prompt via stdin rather than argv.** Trades argv-length limit for stdin-handshake complexity. The CLI docs don't document stdin + interactive mode; `-p` is non-interactive. Rejected for v1.
- **Fall back to `dev-planning/<slug>/` when the target is invalid.** User has explicitly rejected this. A silent redirect to a useless location would mask the real problem (bad path / unset env var) and defeat the "real code context" goal of the whole feature.
- **Fuzzy voice-to-path resolution (e.g., scan `C:\repos\` for a matching folder name).** Powerful, but surprising — "execute into project" could mean many things. Deferred to a v2 alias-map feature (see §9 Q2).

## 11. Testable acceptance criteria

A reviewer can sign off v1 only when all of these hold:

1. **Voice-named target happy path.** With `claude` on PATH and `PROMPT_HANDOFF_TARGET=C:\repos\Default` in `.env`, completing a voice execute handshake that includes "into C colon backslash repos backslash MyProject" opens a new Claude Code terminal window with `cwd=C:\repos\MyProject` and argv including `--add-dir C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\<slug>` within ~1 s of the status flash.
2. **UI-named target happy path.** User types `C:\repos\MyProject` into the "Target repo" field, says "execute it" without naming a target. Handoff launches in `C:\repos\MyProject`.
3. **`.env`-only target happy path.** `PROMPT_HANDOFF_TARGET` set, no UI change, no voice target. Handoff launches at the `.env`-specified path.
4. **Opt-out.** Setting `PROMPT_HANDOFF=none` and restarting produces the old behaviour: files written, no new window, no TTS line, no status change beyond `Filed under <slug>`.
5. **Missing `claude` CLI.** Files written, `Filed under <slug>` flash, then `Handoff failed: claude CLI not found`, one TTS line, return to idle.
6. **Target repo unspecified.** `PROMPT_HANDOFF_TARGET` unset, no voice, no UI. Files written, `Handoff failed: no target repo specified ...`, specific TTS line.
7. **Target repo not found.** User names `C:\repos\Nope`. Files written, `Handoff failed: target repo not found: C:\repos\Nope`, specific TTS line. **No** fallback to any other location.
8. **Target is a file, not a directory.** Same treatment as acceptance criterion 7.
9. **Prompt too large.** 40 KB prompt → `Handoff failed: prompt too large for command-line handoff (>30 KB)` without subprocess spawn.
10. **Callback ordering.** `on_execute_complete` fires before `on_handoff_result` in all integration tests.
11. **Existing tests pass.** `test_execute_handler.py`, `test_stream_parser.py`, `test_session_state.py` all pass unchanged (except additive `target_repo=None` in fixtures where noted).
12. **New tests pass.** Factory dispatch, no-op impl, all ClaudeCliHandoff branches, stream-parser target_repo tolerance, execute-handler target_repo plumbing, session integration priority ladder.
13. **Copy button still works.** Mid-session and post-execute.
14. **Two executes → two windows** with different targets, each `cwd`-ed at its own target repo, each `--add-dir`-ed at its own slug's audit folder.
15. **README reflects the new model:** `.env` keys, voice phrase, UI field, priority order, troubleshooting entries.

## 12. UI delta

Compared to the parent spec §11 layout:

- **Generated Prompt pane header** gains a "Target repo" strip: labelled text entry (prefilled from `.env`), a "..." folder-picker button, and visual state (accent colour when a voice override is active, amber border when the current value doesn't resolve to a directory).
- **Status label** gains two new transient strings:
  - Success: `Filed under <slug> → <target_repo_basename>` (extends the existing `Filed under <slug>` flash).
  - Failure: `Handoff failed: <reason>` in warning colour for ~5 s.
- **TTS gains three canned lines** (spoken per the table in §5.7):
  - "Filed it, but I don't know where to run it — set PROMPT_HANDOFF_TARGET in your .env, or say 'execute into' plus a path next time."
  - "Filed it, but I couldn't find that repo — check the path and try again, sir."
  - "Filed it, but I couldn't start the handoff — you'll need to open it yourself, sir."
- **No new panes, no new menus.** Mode selector, mic button, Copy button, transcript view, brief pane, prompt pane body — all unchanged.

## 13. References

- Parent Voice Claude spec: `C:\repos\InterfaceApp\AIInterfaceApp\dev-planning\voice-claude\spec.md`
  - §6.8 Execute-action handler (today's file-write pipeline)
  - §7.10 Artifact file layout
  - §12 v2 roadmap — "Post-execute auto-invoke" is the bucket this feature graduates from
- README: `C:\repos\InterfaceApp\AIInterfaceApp\README.md` — "Filing the idea" and "Prerequisites" sections
- Existing execute handler: `C:\repos\InterfaceApp\AIInterfaceApp\src\core\execute_handler.py`
- Existing orchestrator integration point: `C:\repos\InterfaceApp\AIInterfaceApp\src\core\session.py` around line 596
- System prompt (to be updated): `C:\repos\InterfaceApp\AIInterfaceApp\src\llm\system_prompt.py`
- Stream parser (to be updated): `C:\repos\InterfaceApp\AIInterfaceApp\src\llm\stream_parser.py`
- Claude Code CLI reference: https://code.claude.com/docs/en/cli-reference — documents `claude "query"` for interactive initial prompt, `--add-dir` for additional working directories, absence of a `--prompt-file` flag.
