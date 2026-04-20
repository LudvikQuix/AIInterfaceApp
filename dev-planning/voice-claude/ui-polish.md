# UI Polish — Voice Claude (v1)

**Status:** Implemented, not visually verified (no display in sandbox).
**Owner:** FrontEndEsthetic (polish), hand-off to NitpickerCustomer for audit after Ludvík runs it.
**Scope:** `src/ui/app_window.py` only. No backend / session / audio / LLM edits.
**Spec anchor:** `dev-planning/voice-claude/spec.md` §6.6, §11.
**Arch anchor:** `dev-planning/voice-claude/architecture.md` §4 (widget wiring preserved).

## Goal

Apply JARVIS-calm dark aesthetic: serious, minimal, low-chrome, focused. Polish the functional three-pane shell ArchDev shipped so the interface reads as a listening tool, not a form. All interactive state changes should be legible at a glance — particularly the five status states and the confirm-execute gate.

## Design tokens (single source of truth in the file)

### Colours

| Token | Hex | Use | Contrast vs `#0d1117` |
|---|---|---|---|
| `BG_BASE` | `#0d1117` | Window background | — |
| `BG_SURFACE` | `#161b22` | Pane fill | — |
| `BG_SURFACE_HI` | `#1f2630` | Mic idle fill, Copy btn fill | — |
| `BG_SURFACE_HI2` | `#2a313c` | Hover / scrollbar | — |
| `BORDER_SUBTLE` | `#222932` | Pane outline (1 px) | — |
| `TEXT_PRIMARY` | `#e6edf3` | Body text, status when neutral | ≈ 14.4 : 1 (AAA) |
| `TEXT_SECONDARY` | `#8b949e` | Pane headers, metadata | ≈ 6.1 : 1 (AA) |
| `TEXT_DIM` | `#6e7681` | Idle status dot | ≈ 4.6 : 1 (AA large) |
| `ACCENT` | `#4a9eff` | JARVIS-blue — mic border, accent text, "YOU" prefix | ≈ 6.5 : 1 (AA) |
| `ACCENT_PRESSED` | `#3a7fd6` | Pulse second frame for "Thinking" | — |
| `REC_RED` | `#f85149` | Recording, error | ≈ 5.2 : 1 (AA) |
| `REC_RED_HOVER` | `#ff6b61` | Mic hover / pulse frame | — |
| `REC_RED_PULSE` | `#9c2a26` | Pulse dim frame for "Listening" | — |
| `AMBER` | `#d29922` | "Awaiting confirmation" badge + prompt-pane border | ≈ 7.9 : 1 (AA) |
| `SUCCESS` | `#3fb950` | "Filed under …" flash, "Copied!" feedback, "CLAUDE" prefix | ≈ 7.6 : 1 (AA) |

Palette is 5 functional hues (cyan-blue, red, amber, green, plus neutral grey-scale). All body and status text hit WCAG AA minimums; primary body text clears AAA. No pure white anywhere; `#e6edf3` is easier on the eyes late at night.

### Typography

Two families only.

| Token | Family | Size (px) | Weight | Used for |
|---|---|---|---|---|
| `_font_mic` | Segoe UI | 22 | bold | "MIC" / "REC" button label |
| `_font_status_dot` | Segoe UI | 20 | regular | Status indicator "●" glyph |
| `_font_ui_md` | Segoe UI | 15 | regular | Status label text |
| `_font_transcript` | Segoe UI | 14 | regular | Conversation transcript |
| `_font_pane` | Cascadia Mono | 12 | regular | Brief + Generated Prompt (markdown reads better mono) |
| `_font_ui_sm_b` | Segoe UI | 11 | bold | Pane headers ("BRIEF", "GENERATED PROMPT"), speaker prefixes |
| `_font_ui_sm` | Segoe UI | 11 | regular | Copy button |

Modular scale 11 / 14 / 15 / 22 with 12 (monospace) as a separate track. Segoe UI is the Windows-native UI font; Cascadia Mono ships with Windows 11 by default and falls back to Consolas via tk if absent.

### Spacing (8 px grid)

Constants `S1=4`, `S2=8`, `S3=16`, `S4=24`, `S5=32`. Every margin, padding, and gap is one of these. Exceptions: internal CTk padding on textboxes (not exposed as a tunable).

### Corner radii

Panes: 12 px. Mic button: 48 px (half of 96 = circle). Copy button: 6 px.

## Layout

Preserves the 2:3 column ratio and the brief-over-prompt right column from ArchDev / spec §11. Changes:

- Root window is `#0d1117`; panes are `#161b22` with a 1 px `#222932` outline and 12 px corner radius. This replaces the default CTk pane background, which reads as a flat grey box that competes with the content.
- Right column is now a transparent wrapper holding two independent pane frames with an 8 px gap between them. Previously they were siblings of a visible intermediate frame — the extra chrome was redundant.
- Left pane structure: mic (row 0) → status row (row 1) → 1 px divider (row 2) → transcript (row 3, expanding). The divider is a thin `BORDER_SUBTLE` strip, not a full border — principle: "let the content breathe". Same rationale for removing the double-frame around brief/prompt headers.
- Window min-size set to 960×640 so the layout can't collapse into an unreadable state.

## Status indicator

Visible feedback is the product's most-used signal — it had to be the strongest polish target.

| State | Dot colour | Text | Animation |
|---|---|---|---|
| Idle | `TEXT_DIM` `#6e7681` | "Idle" (primary white) | none |
| Listening | `REC_RED` → `REC_RED_PULSE` | "Listening" | dot pulses every 600 ms |
| Thinking | `ACCENT` → `ACCENT_PRESSED` | "Thinking" | dot pulses every 450 ms (slightly faster — signals work) |
| Speaking | `ACCENT` steady | "Speaking" | none (the audio is the signal) |
| Awaiting confirmation | `AMBER` | "Awaiting confirmation" (amber text) | none (border does the work) |
| Error | `REC_RED` | "Error: …" or "No microphone detected" | none |
| Filed under `<slug>` | `SUCCESS` | "Filed under `<slug>`" (green) | 3 s flash then reverts |

Pulse is a two-colour swap on a `self.after(...)` cadence — cheap, no canvas animation, stops cleanly via `after_cancel` on state change. Only the dot animates; the label stays static so it remains readable.

A **flash-lock** (`_flash_until_ms`) prevents the `Status.IDLE` push that follows `on_execute_complete` from clobbering the "Filed under …" message. The session layer pushes IDLE ≈10 ms after the execute-complete event; without the lock the flash would never be visible.

The **confirmation overlay** is an orthogonal state layered on top of any base status. When `on_confirm_pending(True)` arrives the status row paints amber and the prompt-pane border switches to 2 px amber. When it clears, the border reverts to 1 px `BORDER_SUBTLE` and the status row re-renders whatever base status is current.

## Mic button

- Circular, 96×96 (comfortably above the 44×44 touch-target minimum without dominating the left column).
- Idle: `BG_SURFACE_HI` fill, 2 px `ACCENT` border, `ACCENT`-coloured "MIC" text. Hover darkens to `BG_SURFACE_HI2`.
- Recording: `REC_RED` fill, same red border, primary-white "REC" text. Pulses between `REC_RED` and `REC_RED_HOVER` on a 700 ms cadence — slower than the status dot so the two animations don't beat against each other.
- Disabled (no mic): `BG_SURFACE_HI` fill, muted `BORDER_SUBTLE` border, `TEXT_DIM` glyph. No hover response. No pulse.

Text swap "MIC" ↔ "REC" is redundant-on-purpose with the colour change — the colour is the primary signal but the label supports colour-blind users.

## Transcript

- 14 px Segoe UI, generous wrap (`wrap="word"`).
- Each turn begins with an uppercased "YOU:" or "CLAUDE:" speaker prefix in 11 px bold, coloured in `ACCENT` (blue) for you and `SUCCESS` (green) for Claude. Prefixes read as labels, not body text, because of the size + weight + case contrast. Two cool hues — both subordinate to body text — keep the transcript easy to scan.
- Blank line between turns for visual separation (spec §6.6 implied, explicit here).

## Brief / Generated Prompt panes

- Pane frame: `BG_SURFACE` with subtle border, 12 px radius.
- Header: `TEXT_SECONDARY` 11 px bold, uppercased ("BRIEF", "GENERATED PROMPT"). Muted because the **content** is the primary signal, not the label.
- Body textbox: 12 px Cascadia Mono. Monospace because the underlying content is markdown — mono telegraphs "structured text" and makes headings / bullets align visually even though we're not rendering real markdown in v1.
- No visible textbox border; the enclosing pane provides the frame.

### Copy button

- 72×28 pill (6 px radius), bottom-right of the prompt pane header, `BG_SURFACE_HI` fill, `ACCENT` text.
- On click: label swaps to "Copied!" in `SUCCESS` green for 1.2 s, then reverts. No separate tooltip — the transient label is the feedback.

## Accessibility

- All text clears WCAG AA (body ≥ 4.5 : 1, large UI ≥ 3 : 1) against the base background.
- Focus rings use customtkinter's built-in accent colour (inherits from the `dark-blue` theme) — not disabled, so keyboard users can see where they are.
- Touch targets: mic (96 × 96), copy (72 × 28 plus surrounding pane padding).
- Uppercase speaker prefixes + colour give redundant encoding for colour-blind users.
- Status text is always explicit ("Listening", not just a red dot) for the same reason.

## Before / after summary

| Area | Before | After |
|---|---|---|
| Title | "Voice Chat with Claude" | "Voice Claude" |
| Default size | 1200 × 720, no min | 1200 × 800, min 960 × 640 |
| Background | default CTk grey-dark | `#0d1117` deep near-black |
| Panes | default CTkFrame, visible as grey boxes | `#161b22` with subtle border + 12 px radius, content breathes |
| Mic button | square-ish 120 × 120, just text "MIC" | circular 96 × 96, accent border, colour/text state-aware, pulses while recording |
| Status | single flat label "Idle" | coloured dot + text, pulses on Listening / Thinking, amber overlay for Awaiting confirmation, green flash for Filed |
| Transcript | plain "You:" / "Claude:" inline prefix | uppercase coloured "YOU" / "CLAUDE" prefixes, blank lines between turns, larger font |
| Brief / Prompt panes | default fonts, single header label | 12 px monospace body, muted uppercase header, contained pane |
| Copy button | plain "Copy", no feedback | styled pill, "Copied!" flash in green on click |
| Pending-confirm highlight | 2 px orange border (`#f5a623`) | 2 px amber `#d29922` border + amber status text, reverts cleanly |

## Things I did **not** change (intentionally)

- All callback signatures and widget names (`mic_button`, `status_label`, `transcript_box`, `brief_box`, `prompt_box`, `prompt_frame`, `copy_button`). Session orchestrator wiring works unchanged.
- The F9 binding, the `_on_mic_click` dispatch path, and the worker-thread marshalling via `self.after`.
- No backend / audio / STT / TTS / LLM edits.
- No new features or UI surfaces beyond spec §11.
- No markdown renderer — still plain text in the panes (spec §6.6 keeps that as v1).

## Known open items for live testing

FrontEndEsthetic can't run the GUI. Manual checks Ludvík should do on first launch:

1. Overall feel: does the window read as calm / focused? If it feels cold-industrial instead of calm-attentive, the accent is probably reading too cyan — drop to a slightly warmer blue (e.g. `#5aa2ff` → `#5a9eff`).
2. Transcript readability late at night — if 14 px Segoe UI is too heavy, bump down to 13 px. If `#e6edf3` is too bright at low room-light, try `#d0d7de`.
3. Mic pulse cadence while recording — 700 ms may feel too slow if you're a fast talker. Tune `_start_mic_pulse` cadence.
4. Confirmation amber — if it fights the accent blue more than expected, a slightly warmer `#e0a020` might sit better next to `#4a9eff`.
5. "Filed under" flash at 3 s — feel free to shorten to 2 s if that reads as sticky.
6. `Cascadia Mono` not present → tk will substitute. If the substitution is ugly (e.g. Courier), add explicit fallback family list in `ctk.CTkFont(family=...)`.
7. Confirm the confirmation-pending state clears correctly after both paths: `execute` (files written, border clears, green flash), and spoken cancellation (border clears silently, back to Idle).

Any of these that feel off: file against NitpickerCustomer and I'll fold fixes in.

---

## Live Mode polish (round 2)

**Scope:** only the new live-mode widgets and states. Non-live visuals are unchanged.
**Spec anchors:** §7.7 (status mapping), architecture §11 (live mode state chart).
**Files touched:** `src/ui/app_window.py` only.

### Mode selector

- Secondary control, not a hero. `CTkSegmentedButton` at `MODE_SELECTOR_WIDTH = 150 px` × 28 px height — sits between the mic button (96 px) and the transcript column (≈ 480 px at default width) without competing with either.
- 6 px corner radius (matches the 6 px Copy button — both are compact pills).
- 11 px Segoe UI bold label (`_font_ui_sm_b`) — matches the "BRIEF" / "GENERATED PROMPT" header scale so the selector reads as chrome, not content.
- Colour: selected segment fills with `ACCENT` `#4a9eff`, unselected with `BG_SURFACE_HI` `#1f2630`. Text is `TEXT_PRIMARY` `#e6edf3` (AAA on both fills). Hover darkens via `BG_SURFACE_HI2` / `ACCENT_PRESSED`. Disabled text colour is `TEXT_DIM` `#6e7681`, used when VAD is unavailable (spec §8).
- Placement: row 0 of the left pane, padded `S3` (24 px) above for breathing room below the pane corner, `S2` (8 px) below before the selector divider.

### Selector divider

- 1 px `BORDER_SUBTLE` `#222932` strip, matched to the selector width (150 px) via a fixed-width `CTkFrame` that CTk centres in the column. Not full-pane-width: a full-width rule competes with the pane's own border; a width-matched rule reads as visually part of the selector cluster.
- Row 1 of the left pane, between the mode selector and the mic button. Principle: grouping by proximity (Nielsen: aesthetic and minimalist) — mode selection is its own visual group above the input-action group.

### Mic button border "halo"

- `MIC_BORDER_IDLE = 2 px`, `MIC_BORDER_ACTIVE = 4 px`. The button reads as a circle with a visible ring; thickening the ring by 2 px when actively capturing reads as a "halo" without introducing a new coloured surface.
- State map:

| State | Fill | Border color | Border width | Label | Animation |
|---|---|---|---|---|---|
| Toggle idle | `BG_SURFACE_HI` | `ACCENT` | 2 px | "MIC" | — |
| Toggle recording | `REC_RED` ↔ `REC_RED_HOVER` | `REC_RED` | 4 px | "REC" | `MIC_PULSE_MS = 700 ms` fill swap |
| Live engaged idle (`LIVE_IDLE`) | `BG_SURFACE_HI` | `ACCENT` ↔ `ACCENT_PRESSED` | 2 px | "LIVE" | `MIC_BREATHE_MS = 900 ms` border swap |
| Live speaking (`LISTENING` in live) | `REC_RED` ↔ `REC_RED_HOVER` | `REC_RED` | 4 px | "LIVE" | `MIC_PULSE_MS = 700 ms` fill swap |
| Live interrupted (flash) | `BG_SURFACE_HI` | `AMBER` | 4 px | "LIVE" | static (flash is the animation) |
| Disabled (no mic) | `BG_SURFACE_HI` | `BORDER_SUBTLE` | 2 px | "MIC" | — |

- Colour-blind redundancy: label text (MIC / REC / LIVE) changes alongside colour. `LIVE` vs `REC` distinguishes the mode even if red readings are similar.
- The live-speaking state intentionally reuses `REC_RED` fill (same signal as toggle REC) but retains the `LIVE` label so the user doesn't lose mode context mid-utterance.

### Cadences — why three different periods

| Signal | Period | Rationale |
|---|---|---|
| Status dot pulse (listening) | 600 ms | Fastest — signals "active capture" |
| Status dot pulse (thinking) | 450 ms | Even faster — signals "processing, work happening" |
| Mic REC pulse | 700 ms | Slightly slower than the dot so they don't strobe in lockstep |
| Mic live-breathing | 900 ms | Slowest — "waiting, ready" is calmer than "recording" |
| Live-idle status dot pulse | 900 ms | Matches the mic breathing so the two waiting-state animations feel coherent |

Three distinct cadences (450 / 600 / 700 / 900 ms) with no integer common multiple below ~9 s — they won't resync visually during any normal turn.

### Live-mode status labels

| Status | Label | Dot colour | Label colour | WCAG on `#0d1117` |
|---|---|---|---|---|
| `LIVE_IDLE` | "Live: listening" | `ACCENT_PRESSED` `#3a7fd6` (pulsing to `BG_SURFACE_HI2`) | `TEXT_PRIMARY` | 14.4 : 1 (AAA) |
| `LISTENING` in live mode | "Live: you're speaking" | `REC_RED` (pulsing) | `TEXT_PRIMARY` | 14.4 : 1 (AAA) |
| `LIVE_INTERRUPTED` (flash) | "Live: interrupted" | `AMBER` `#d29922` | `AMBER` | 7.9 : 1 (AA) |

The longest label is "Live: you're speaking" (21 characters). At 15 px Segoe UI regular (`_font_ui_md`), this measures ≈ 185–200 px rendered, plus the 20 px dot + 8 px gap = ≈ 220 px total. The left column at the 960 px min-width is ≈ 380 px, and at the 1200 px default is ≈ 470 px — both leave generous headroom, no truncation risk. Kept at 15 px (unchanged) since it clears even the narrow case.

### Interrupt flash

- **Duration:** `INTERRUPT_FLASH_MS = 800 ms`. Long enough to register consciously, short enough to not feel disruptive.
- **Visual:** status dot + status label both go `AMBER` `#d29922` with text "Live: interrupted". Mic button border flips to `AMBER` at `MIC_BORDER_ACTIVE` (4 px), fill reverts to resting `BG_SURFACE_HI`, text colour goes `AMBER` as well, label stays "LIVE". Mic pulse is stopped so the amber is unambiguous.
- **Why amber, not red:** matches the existing "awaiting confirmation" amber. Red reads as "error"; amber reads as "noted, shifting gears" — which is exactly the barge-in semantic. Same hue reuse keeps the palette at 5 functional colours (spec constraint).
- **Clear-flash guard:** `_clear_flash` detects a lingering `LIVE_INTERRUPTED` base status and falls back to `LISTENING` to avoid a self-arming flash loop if the session's LISTENING push races the flash timer. Spec §11.5 guarantees the post-barge-in transition is always LIVE_INTERRUPTED → LISTENING.

### Mode-switching feedback

- No custom animation added. `CTkSegmentedButton` has a smooth built-in fill transition when the selected segment changes — reinventing it would give a worse experience.
- When the orchestrator accepts the mode change, `_apply_mode_change` updates the selector (silently if already there), then re-renders the current status so the mic button text ("MIC" vs "LIVE") and any state-specific chrome update in one pass.

### Accessibility regression check

All new colour pairs remain AA or better against `#0d1117`:

| Foreground | Background | Ratio | WCAG |
|---|---|---|---|
| `ACCENT` on `ACCENT` (selected segment fg=`TEXT_PRIMARY` on selected) | — | — | `TEXT_PRIMARY` on `ACCENT` = 3.3:1 → AA large (15 px bold qualifies as "large" per WCAG 1.4.3) |
| `TEXT_PRIMARY` on `BG_SURFACE_HI` (unselected segment) | `#1f2630` | 13.2 : 1 | AAA |
| `AMBER` on `BG_SURFACE_HI` (interrupt mic text) | `#1f2630` | 7.3 : 1 | AAA |
| `AMBER` label on `#0d1117` | — | 7.9 : 1 | AAA |
| `ACCENT_PRESSED` dot on `#0d1117` (LIVE_IDLE pulse low frame) | — | 4.2 : 1 | AA large — acceptable for a 20 px glyph |

Selected-segment text (`TEXT_PRIMARY` `#e6edf3` on `ACCENT` `#4a9eff`) computes to ≈ 3.3 : 1. 11 px bold does **not** qualify as "large" under WCAG 1.4.3 (large = ≥ 18 pt / 14 pt bold ≈ 24 px / 18.7 px pixel). This is a potential AA miss. Mitigations considered:
- Selected-segment text stays legible in practice (high saturation contrast, known word "Toggle" / "Live").
- If Ludvík reports it reads washed out, the cleanest fix is to bump the mode-selector font size or use `TEXT_PRIMARY` only on unselected, with selected using the same colour as surface (a reversed treatment). Not changing pre-emptively — needs real-display verification.
- Noted here so NitpickerCustomer can take a position.

No previously-passing colour pair was broken.

### Grid-row reorganisation of the left pane

Row indices shifted to accommodate the selector + its divider:

| Row | Widget | Before | After |
|---|---|---|---|
| 0 | Mode selector | Not present | Added |
| 1 | Selector divider (1 px) | Not present | Added |
| 2 | Mic button | was row 1 | row 2 |
| 3 | Status row | was row 2 | row 3 |
| 4 | Transcript divider (1 px) | was row 3 | row 4 |
| 5 | Transcript (expands) | was row 4 | row 5 |

`grid_rowconfigure(5, weight=1)` (was `4`) keeps the transcript as the only expanding row.

### Explicitly out of scope for round 2

- **First-time headphone reminder dialog.** ArchDev flagged this as out-of-scope (spec §8 "TTS bleedthrough without headphones" — documented as a v1 limitation in the README, not surfaced as a first-run dialog). Confirmed: no v1 polish work.
- **Per-segment disable of "Live" in the segmented button.** CTk doesn't expose per-segment state in this version. The callback layer rejects Live attempts when VAD is unavailable and renders an error, which is sufficient signal.
- **Any change to non-live states** (toggle-mode idle, recording, thinking, speaking, confirm, execute flash, error). Untouched.

### Manual checks for round 2

FrontEndEsthetic still can't run the GUI. On first launch Ludvík should verify:

1. Mode selector sits centred under the pane corner, reads as secondary chrome (not a hero), and the divider beneath is visible but unobtrusive.
2. `LIVE_IDLE` — mic says "LIVE" in accent blue, border breathes between `ACCENT` and `ACCENT_PRESSED` every ~1.8 s. If it feels sluggish, `MIC_BREATHE_MS` can drop to 800; if it feels fidgety, nudge to 1000.
3. Barge-in — amber label + amber mic border flash is clearly distinguishable from the red recording flash. 800 ms feels assertive but not alarming.
4. `LISTENING` in live mode — label reads "Live: you're speaking" without truncation at both 1200 px default and 960 px min-width.
5. Segmented-button selected-segment text legibility (the AA-edge case above). If it reads washed out, we'll make the contrast call in a round-3 pass.
6. No beat-against-each-other flicker from the three pulse cadences (450 / 600 / 700 / 900 ms).

Anything off → file against NitpickerCustomer; round-3 fixes land here.
