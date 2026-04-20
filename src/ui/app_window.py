from __future__ import annotations

import logging
import threading
import time
from typing import Optional

import customtkinter as ctk

from pathlib import Path

from ..audio.vad import is_available as vad_is_available
from ..core.approvals import ApprovalDecision, ApprovalRequest, ApprovalScope
from ..core.prompt_handoff import (
    HandoffFailed,
    HandoffResult,
    HandoffSkipped,
    HandoffStarted,
)
from ..core.session import ConversationSession, Mode, SessionCallbacks, Status

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Design tokens (single source of truth; referenced throughout the module).
#
# Palette: dark, low-saturation, JARVIS-leaning. WCAG AA-checked against the
# base background #0d1117:
#   text primary   #e6edf3 ≈ 14.4:1   (AAA body)
#   text secondary #8b949e ≈  6.1:1   (AA  metadata)
#   accent cyan    #4a9eff ≈  6.5:1   (AA  large + UI)
#   recording red  #f85149 ≈  5.2:1   (AA  large + UI)
#   confirm amber  #d29922 ≈  7.9:1   (AA  body)
#   success green  #3fb950 ≈  7.6:1   (AA  body)
# ---------------------------------------------------------------------------

BG_BASE = "#0d1117"          # window background
BG_SURFACE = "#161b22"       # panes
BG_SURFACE_HI = "#1f2630"    # hover / mic idle fill
BG_SURFACE_HI2 = "#2a313c"   # pressed / divider
BORDER_SUBTLE = "#222932"    # very subtle pane outlines

TEXT_PRIMARY = "#e6edf3"
TEXT_SECONDARY = "#8b949e"
TEXT_DIM = "#6e7681"

ACCENT = "#4a9eff"           # JARVIS-blue
ACCENT_PRESSED = "#3a7fd6"   # pulse second frame for "Thinking"

REC_RED = "#f85149"          # recording / listening
REC_RED_HOVER = "#ff6b61"
REC_RED_PULSE = "#9c2a26"    # dim half of pulse cycle

AMBER = "#d29922"            # awaiting confirmation
SUCCESS = "#3fb950"          # filed-under flash

# 8px grid spacing constants. Multiples of 8 (4 for intra-widget detail).
S1 = 4
S2 = 8
S3 = 16
S4 = 24
S5 = 32

# Confirmation flash lifetime (ms).
FLASH_MS = 3000

# Handoff-failure flash lifetime (ms). Longer than the success flash
# because the user actually needs to read the reason — spec §5.7.
HANDOFF_FAIL_FLASH_MS = 5000

# Pulse animation cadences (ms).
PULSE_LISTENING_MS = 600
PULSE_THINKING_MS = 450
# Live Mode pulse cadences — slower than toggle's listening-red to signal
# "waiting, not actively recording" (LIVE_IDLE) and "listening for you"
# (LISTENING in live mode shares the regular Listening cadence).
PULSE_LIVE_IDLE_MS = 900

# Mic-button breathing cadence for live-mode armed-idle. 900ms half-cycle
# (1.8s full) reads as "breathing" — distinctly slower than the 700ms REC
# pulse so the two animations don't beat against each other, and tunes the
# cadence the ArchDev pass landed at (1.1s) closer to the 900ms "breathing
# vs recording" target from the polish brief.
MIC_BREATHE_MS = 900

# Mic REC pulse cadence — keep slower than the status-dot pulse so the
# button and the dot don't flash in lockstep.
MIC_PULSE_MS = 700

# Brief flash on barge-in before returning to LISTENING (spec §7).
INTERRUPT_FLASH_MS = 800

# Mode-selector sizing. Secondary control; ~150px sits between the two
# visual anchors (mic button 96px, transcript ~480px column) without
# reading as a hero element.
MODE_SELECTOR_WIDTH = 150

# Mic-button border weights. 2px for idle/engaged states; 4px thickens to
# a "halo" during live-speaking so the mic reads as actively capturing
# without introducing a new coloured surface.
MIC_BORDER_IDLE = 2
MIC_BORDER_ACTIVE = 4


class AppWindow(ctk.CTk):
    def __init__(
        self,
        session_factory,
        mic_available: bool,
        default_target_repo: Optional[Path] = None,
    ) -> None:
        super().__init__()
        # Remember the .env default so we can prefill the target-repo
        # entry once the layout is built. Stored as a string (the Entry
        # widget works on strings) or empty if unset.
        self._default_target_repo_str = (
            str(default_target_repo) if default_target_repo is not None else ""
        )

        # Force dark mode regardless of system setting; the JARVIS aesthetic
        # only works dark. Accent drives CTk's built-in selection/focus rings.
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")

        self.title("Voice Claude")
        self.geometry("1200x800")
        self.minsize(960, 640)
        self.configure(fg_color=BG_BASE)

        # Fonts. Two families only, per design principle:
        #   - Segoe UI for conversational text and UI chrome (Windows-native)
        #   - Cascadia Mono for pane content (tk falls back to Consolas if
        #     Cascadia isn't present; both are monospace and reasonable).
        # Modular scale 1.25-ish: 11 / 14 / 15 / 22 px.
        self._font_ui_sm = ctk.CTkFont(family="Segoe UI", size=11)
        self._font_ui_sm_b = ctk.CTkFont(family="Segoe UI", size=11, weight="bold")
        self._font_ui_md = ctk.CTkFont(family="Segoe UI", size=15)
        self._font_transcript = ctk.CTkFont(family="Segoe UI", size=14)
        self._font_pane = ctk.CTkFont(family="Cascadia Mono", size=12)
        self._font_mic = ctk.CTkFont(family="Segoe UI", size=22, weight="bold")
        self._font_status_dot = ctk.CTkFont(family="Segoe UI", size=20)

        self._mic_available = mic_available
        self._assistant_open = False
        # Set by _apply_execute_complete, read by _apply_handoff_result
        # to extend the success flash with the target-repo basename.
        self._last_filed_slug: Optional[str] = None

        # Animation / flash bookkeeping.
        self._pulse_job: Optional[str] = None
        self._mic_pulse_job: Optional[str] = None
        self._pulse_phase = 0
        self._mic_pulse_phase = 0
        self._flash_until_ms = 0  # monotonic-ish via self.after wall; see _flash_active
        self._confirm_pending = False
        self._current_status: Status = Status.IDLE
        self._current_mode: Mode = Mode.TOGGLE
        self._interrupt_flash_job: Optional[str] = None

        self._build_layout()
        self._configure_transcript_tags()

        # Prefill the target-repo entry from the .env default (if any).
        # The entry is Tk-style: insert at index 0; `""` is a legitimate
        # empty prefill so no branch needed.
        if self._default_target_repo_str:
            self.target_repo_entry.insert(0, self._default_target_repo_str)

        callbacks = SessionCallbacks(
            on_status=self._on_status,
            on_transcript_user=self._on_user_text,
            on_transcript_assistant_delta=self._on_assistant_delta,
            on_transcript_assistant_done=self._on_assistant_done,
            on_pane_update=self._on_pane_update,
            on_confirm_pending=self._on_confirm_pending,
            on_execute_complete=self._on_execute_complete,
            on_mode_change=self._on_mode_change,
            on_handoff_result=self._on_handoff_result,
            get_ui_target_repo_override=self.get_target_repo_override,
            on_approval_request=self._on_approval_request,
            on_approval_resolved=self._on_approval_resolved,
        )
        self._session: ConversationSession = session_factory(callbacks)

        if not mic_available:
            self.mic_button.configure(state="disabled")
            self._set_mic_state("disabled")
            # Per spec §8 "Error handling": the no-mic message is its own
            # text (no "Error:" prefix), while still painted in the error
            # colour and leaving the button disabled.
            self._status_dot.configure(text_color=REC_RED)
            self.status_label.configure(
                text="No microphone detected", text_color=REC_RED,
            )
            self._current_status = Status.ERROR
            # No mic → selector is meaningless; disable it so the segment
            # doesn't look interactive.
            self.mode_selector.configure(state="disabled")
        else:
            self._set_mic_state("idle")
            self._render_status(Status.IDLE, None)

        # Spec §8 "Error handling": VAD library unavailable → force Toggle
        # and disable the Live segment. CTkSegmentedButton disables as a
        # whole; we keep it usable but refuse live selection at the callback
        # layer, and signal visually by greying the text (CTk doesn't let
        # us per-segment disable natively in this version).
        self._vad_available = vad_is_available()
        if not self._vad_available:
            # Keep the selector interactive so the user can still see the
            # option, but our callback rejects Live attempts.
            self.mode_selector.configure(text_color_disabled=TEXT_DIM)

        self.bind("<F9>", self._on_f9)

    # ---- layout --------------------------------------------------------

    def _build_layout(self) -> None:
        # Root grid: left (transcript+controls) : right (brief+prompt)
        # Weights 2:3 kept from ArchDev; transcript is narrow by design —
        # the right column is where the deliverable artifacts live.
        self.grid_columnconfigure(0, weight=2)
        self.grid_columnconfigure(1, weight=3)
        self.grid_rowconfigure(0, weight=1)

        # ---- Left pane ----------------------------------------------------
        left = ctk.CTkFrame(
            self, fg_color=BG_SURFACE, corner_radius=12,
            border_width=1, border_color=BORDER_SUBTLE,
        )
        left.grid(row=0, column=0, sticky="nsew", padx=(S3, S2), pady=S3)
        left.grid_columnconfigure(0, weight=1)
        # Row layout: [0] mode selector, [1] selector divider, [2] mic,
        # [3] status row, [4] transcript divider, [5] transcript (expands).
        left.grid_rowconfigure(5, weight=1)

        # Mode selector — secondary segmented control at the top of the
        # left pane. Two tabs: "Toggle" (default) and "Live". Sized small
        # (~150px) and preceded by generous top padding so it reads as a
        # utility knob, not a hero element. A thin divider beneath visually
        # separates the selector from the mic-button cluster below —
        # Nielsen's "Aesthetic and minimalist": group related controls.
        self.mode_selector = ctk.CTkSegmentedButton(
            left,
            values=["Toggle", "Live"],
            width=MODE_SELECTOR_WIDTH,
            height=28,
            font=self._font_ui_sm_b,
            corner_radius=6,
            fg_color=BG_SURFACE_HI,
            selected_color=ACCENT,
            selected_hover_color=ACCENT_PRESSED,
            unselected_color=BG_SURFACE_HI,
            unselected_hover_color=BG_SURFACE_HI2,
            text_color=TEXT_PRIMARY,
            text_color_disabled=TEXT_DIM,
            command=self._on_mode_selector_change,
        )
        self.mode_selector.set("Toggle")
        # No sticky → the natural width is preserved and the selector is
        # centered. pady top = S3 (24) for breathing room under the pane
        # corner; bottom = S2 (8) before the divider.
        self.mode_selector.grid(row=0, column=0, pady=(S3, S2))

        # Thin divider separating the mode-selector cluster from the
        # primary mic-button cluster. 1px BORDER_SUBTLE matched to the
        # selector width (150 px) so it visually groups with the selector
        # rather than running the full pane width — a full-pane rule
        # would compete with the pane's own border. No sticky: CTk
        # respects the fixed width and centres the widget in the column.
        selector_divider = ctk.CTkFrame(
            left, height=1,
            width=MODE_SELECTOR_WIDTH,
            fg_color=BORDER_SUBTLE,
        )
        selector_divider.grid(row=1, column=0, pady=(0, S2))

        # Mic button — large, circular, state-driven fill.
        # 96x96 is a comfortable touch target (> 44x44 minimum) without
        # dominating the left pane. corner_radius = dimension/2 = circle.
        # Border width is animated between MIC_BORDER_IDLE (2) and
        # MIC_BORDER_ACTIVE (4) to produce a "halo" on live-speaking; see
        # _set_mic_state.
        self.mic_button = ctk.CTkButton(
            left,
            text="MIC",
            width=96, height=96,
            corner_radius=48,
            font=self._font_mic,
            fg_color=BG_SURFACE_HI,
            hover_color=BG_SURFACE_HI2,
            text_color=ACCENT,
            border_width=MIC_BORDER_IDLE,
            border_color=ACCENT,
            command=self._on_mic_click,
        )
        # S2 (8) top gap keeps the mic visually anchored to the cluster;
        # we already had S2 below the selector divider.
        self.mic_button.grid(row=2, column=0, pady=(S2, S2))

        # Status row: [ dot ] [ status text ]. Using a labeled dot widget
        # instead of a filled frame because CTkLabel respects the CTk font
        # rendering and tracks colour changes cleanly.
        status_row = ctk.CTkFrame(left, fg_color="transparent")
        status_row.grid(row=3, column=0, pady=(0, S3))
        self._status_dot = ctk.CTkLabel(
            status_row, text="●", font=self._font_status_dot,
            text_color=TEXT_DIM, width=20,
        )
        self._status_dot.grid(row=0, column=0, padx=(0, S2))
        self.status_label = ctk.CTkLabel(
            status_row, text="Idle",
            font=self._font_ui_md, text_color=TEXT_PRIMARY,
        )
        self.status_label.grid(row=0, column=1)

        # Subtle divider between controls and transcript.
        # Use a thin frame rather than a Separator so colour is controllable.
        # Stored on self so the voice-approval banner can swap with it
        # during AWAITING_APPROVAL.
        self._transcript_divider = ctk.CTkFrame(
            left, height=1, fg_color=BORDER_SUBTLE,
        )
        self._transcript_divider.grid(
            row=4, column=0, sticky="ew", padx=S3, pady=(0, S2)
        )

        # Voice-approval banner (spec voice-approvals §5.4). Constructed
        # hidden; grid'd into row=4 during AWAITING_APPROVAL (swapping
        # with the transcript divider). The banner itself is a small
        # frame with amber border matching the prompt-pane pending_confirm
        # treatment. Internal widgets are laid out in three rows:
        #   [0] title + (N of M) counter
        #   [1] body — "Claude wants to <tool> <target>"
        #   [2] controls — Approve / Deny / scope dropdown
        # FrontEndEsthetic will polish spacing / hover states later.
        self._build_approval_banner(left)

        # Transcript textbox — proportional font, generous line spacing for
        # readability during long idea-dump sessions. No visible border;
        # it's "inset" in the pane by padding alone.
        self.transcript_box = ctk.CTkTextbox(
            left,
            wrap="word",
            font=self._font_transcript,
            fg_color=BG_SURFACE,
            text_color=TEXT_PRIMARY,
            border_width=0,
            scrollbar_button_color=BG_SURFACE_HI2,
            scrollbar_button_hover_color=TEXT_DIM,
        )
        self.transcript_box.grid(
            row=5, column=0, sticky="nsew", padx=S3, pady=(0, S3)
        )
        self.transcript_box.configure(state="disabled")

        # ---- Right column -------------------------------------------------
        right = ctk.CTkFrame(self, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew", padx=(S2, S3), pady=S3)
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(0, weight=1)
        right.grid_rowconfigure(1, weight=1)

        # ---- Brief pane ---------------------------------------------------
        brief_frame = ctk.CTkFrame(
            right, fg_color=BG_SURFACE, corner_radius=12,
            border_width=1, border_color=BORDER_SUBTLE,
        )
        brief_frame.grid(row=0, column=0, sticky="nsew", pady=(0, S2))
        brief_frame.grid_columnconfigure(0, weight=1)
        brief_frame.grid_rowconfigure(1, weight=1)

        brief_header = ctk.CTkFrame(brief_frame, fg_color="transparent")
        brief_header.grid(row=0, column=0, sticky="ew", padx=S3, pady=(S3, S2))
        brief_header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            brief_header, text="BRIEF",
            font=self._font_ui_sm_b,
            text_color=TEXT_SECONDARY,
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        self.brief_box = ctk.CTkTextbox(
            brief_frame,
            wrap="word",
            font=self._font_pane,
            fg_color=BG_SURFACE,
            text_color=TEXT_PRIMARY,
            border_width=0,
            scrollbar_button_color=BG_SURFACE_HI2,
            scrollbar_button_hover_color=TEXT_DIM,
        )
        self.brief_box.grid(row=1, column=0, sticky="nsew", padx=S3, pady=(0, S3))
        self.brief_box.configure(state="disabled")

        # ---- Prompt pane --------------------------------------------------
        # Row layout: [0] header (label + Copy), [1] target-repo strip,
        # [2] textbox (expands). Row 2 carries the weight so the textbox
        # is the only flexible row — the header and strip keep their
        # natural heights.
        self.prompt_frame = ctk.CTkFrame(
            right, fg_color=BG_SURFACE, corner_radius=12,
            border_width=1, border_color=BORDER_SUBTLE,
        )
        self.prompt_frame.grid(row=1, column=0, sticky="nsew", pady=(S2, 0))
        self.prompt_frame.grid_columnconfigure(0, weight=1)
        self.prompt_frame.grid_rowconfigure(2, weight=1)

        header = ctk.CTkFrame(self.prompt_frame, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=S3, pady=(S3, S2))
        header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header, text="GENERATED PROMPT",
            font=self._font_ui_sm_b,
            text_color=TEXT_SECONDARY,
            anchor="w",
        ).grid(row=0, column=0, sticky="w")
        # Copy lives in the header per spec; compact, not visually dominant.
        # 72x28 meets the minimum touch target when considering the full
        # visual area including label padding.
        self.copy_button = ctk.CTkButton(
            header,
            text="Copy",
            width=72, height=28,
            corner_radius=6,
            font=self._font_ui_sm,
            fg_color=BG_SURFACE_HI,
            hover_color=BG_SURFACE_HI2,
            text_color=ACCENT,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=self._on_copy,
        )
        self.copy_button.grid(row=0, column=1, sticky="e")

        # Target-repo strip (prompt-handoff feature, spec §5.9 / §12).
        # Thin row below the header: a small label + text entry + "..."
        # folder-picker. Prefilled from the `.env` default; user can
        # override per-idea or leave it alone.
        target_row = ctk.CTkFrame(self.prompt_frame, fg_color="transparent")
        target_row.grid(row=1, column=0, sticky="ew", padx=S3, pady=(0, S2))
        target_row.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            target_row, text="Target repo:",
            font=self._font_ui_sm,
            text_color=TEXT_SECONDARY,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=(0, S2))
        self.target_repo_entry = ctk.CTkEntry(
            target_row,
            font=self._font_ui_sm,
            fg_color=BG_SURFACE_HI,
            text_color=TEXT_PRIMARY,
            border_width=1,
            border_color=BORDER_SUBTLE,
            placeholder_text="(set PROMPT_HANDOFF_TARGET or pick a folder)",
            height=28,
        )
        self.target_repo_entry.grid(row=0, column=1, sticky="ew")
        # "..." folder-picker: invokes tkinter.filedialog.askdirectory
        # (lazy-imported in the handler) and writes the chosen path back
        # into the entry. Same visual weight as Copy: small, unobtrusive.
        self.target_repo_picker = ctk.CTkButton(
            target_row,
            text="...",
            width=32, height=28,
            corner_radius=6,
            font=self._font_ui_sm,
            fg_color=BG_SURFACE_HI,
            hover_color=BG_SURFACE_HI2,
            text_color=ACCENT,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=self._on_target_repo_pick,
        )
        self.target_repo_picker.grid(row=0, column=2, sticky="e", padx=(S1, 0))

        self.prompt_box = ctk.CTkTextbox(
            self.prompt_frame,
            wrap="word",
            font=self._font_pane,
            fg_color=BG_SURFACE,
            text_color=TEXT_PRIMARY,
            border_width=0,
            scrollbar_button_color=BG_SURFACE_HI2,
            scrollbar_button_hover_color=TEXT_DIM,
        )
        self.prompt_box.grid(row=2, column=0, sticky="nsew", padx=S3, pady=(0, S3))
        self.prompt_box.configure(state="disabled")

    # ---- transcript tag styling ---------------------------------------

    def _configure_transcript_tags(self) -> None:
        """Colour-code the YOU / CLAUDE speaker prefixes.

        CTkTextbox wraps a tk Text widget so we can tag_configure like tk.
        Rationale: prefixes must be visible but subordinate — primary signal
        is the content. Muted secondary colour + small-caps style (font
        weight + case) does both.
        """
        box = self.transcript_box
        # Speaker tags: dim accent colour for "YOU", dim teal-green for
        # "CLAUDE" — two distinct cool hues, both subordinate to body text.
        box.tag_config("speaker_user", foreground=ACCENT)
        box.tag_config("speaker_claude", foreground=SUCCESS)
        # Voice-approval: dim secondary colour for system-origin lines
        # (spec voice-approvals §5.8). Tk's Text.tag_configure doesn't
        # cleanly support a left-margin in pixels without a Tcl fight, so
        # indent is applied via a 4-space prefix at append time (see
        # _append_permission_line).
        box.tag_config("speaker_system", foreground=TEXT_DIM)

    # ---- voice-approval banner ----------------------------------------

    def _build_approval_banner(self, parent: "ctk.CTkFrame") -> None:
        """Construct the approval banner widget tree. Hidden by default;
        shown via `_show_approval_banner` when AWAITING_APPROVAL enters
        and hidden via `_hide_approval_banner` on resolution.

        Widget tree:
            approval_banner (CTkFrame, amber border)
              title_row (transparent CTkFrame)
                title label "APPROVAL REQUEST"
                counter label "(N of M)"  — hidden when M==1
              body_frame (transparent)
                body_intro label "Claude wants to <tool>"
                body_target label (monospace when path-like)
              controls_row (transparent)
                approve_btn
                deny_btn
                scope_menu (CTkOptionMenu)
        """
        self.approval_banner = ctk.CTkFrame(
            parent,
            fg_color=BG_SURFACE,
            corner_radius=8,
            border_width=2,
            border_color=AMBER,
        )
        self.approval_banner.grid_columnconfigure(0, weight=1)

        # Title row.
        title_row = ctk.CTkFrame(self.approval_banner, fg_color="transparent")
        title_row.grid(row=0, column=0, sticky="ew", padx=S3, pady=(S2, S1))
        title_row.grid_columnconfigure(0, weight=1)
        self._approval_title = ctk.CTkLabel(
            title_row,
            text="APPROVAL REQUEST",
            font=self._font_ui_sm_b,
            text_color=AMBER,
            anchor="w",
        )
        self._approval_title.grid(row=0, column=0, sticky="w")
        self._approval_counter = ctk.CTkLabel(
            title_row,
            text="",
            font=self._font_ui_sm,
            text_color=TEXT_SECONDARY,
            anchor="e",
        )
        self._approval_counter.grid(row=0, column=1, sticky="e")

        # Body.
        body_frame = ctk.CTkFrame(self.approval_banner, fg_color="transparent")
        body_frame.grid(row=1, column=0, sticky="ew", padx=S3, pady=(S1, S1))
        body_frame.grid_columnconfigure(0, weight=1)
        self._approval_body_intro = ctk.CTkLabel(
            body_frame,
            text="",
            font=self._font_ui_md,
            text_color=TEXT_PRIMARY,
            anchor="w",
            justify="left",
        )
        self._approval_body_intro.grid(row=0, column=0, sticky="w")
        self._approval_body_target = ctk.CTkLabel(
            body_frame,
            text="",
            font=self._font_pane,
            text_color=TEXT_PRIMARY,
            anchor="w",
            justify="left",
            wraplength=420,
        )
        self._approval_body_target.grid(row=1, column=0, sticky="w", pady=(S1, 0))

        # Controls.
        controls_row = ctk.CTkFrame(
            self.approval_banner, fg_color="transparent"
        )
        controls_row.grid(row=2, column=0, sticky="ew", padx=S3, pady=(S2, S2))
        self._approval_approve_btn = ctk.CTkButton(
            controls_row,
            text="Approve (A)",
            width=120, height=28,
            corner_radius=6,
            font=self._font_ui_sm_b,
            fg_color=ACCENT,
            hover_color=ACCENT_PRESSED,
            text_color=TEXT_PRIMARY,
            command=self._on_approve_click,
        )
        self._approval_approve_btn.grid(row=0, column=0, padx=(0, S2))
        self._approval_deny_btn = ctk.CTkButton(
            controls_row,
            text="Deny (D)",
            width=96, height=28,
            corner_radius=6,
            font=self._font_ui_sm,
            fg_color=BG_SURFACE_HI,
            hover_color=BG_SURFACE_HI2,
            text_color=TEXT_PRIMARY,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=self._on_deny_click,
        )
        self._approval_deny_btn.grid(row=0, column=1, padx=(0, S3))
        ctk.CTkLabel(
            controls_row,
            text="Scope:",
            font=self._font_ui_sm,
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=2, padx=(0, S1))
        self._approval_scope_menu = ctk.CTkOptionMenu(
            controls_row,
            values=["one-shot", "for session", "always"],
            width=140, height=28,
            corner_radius=6,
            font=self._font_ui_sm,
            fg_color=BG_SURFACE_HI,
            button_color=BG_SURFACE_HI2,
            button_hover_color=BG_SURFACE_HI2,
            text_color=TEXT_PRIMARY,
            dropdown_fg_color=BG_SURFACE_HI,
            dropdown_text_color=TEXT_PRIMARY,
        )
        self._approval_scope_menu.set("one-shot")
        self._approval_scope_menu.grid(row=0, column=3)

        # Keyboard binding bookkeeping — only active while banner shown.
        self._approval_key_bindings: list[str] = []
        # Is the banner currently visible? Gates the hotkey handlers.
        self._approval_banner_visible = False

    def _show_approval_banner(self, request: "ApprovalRequest") -> None:
        """Render the banner in place of the transcript divider and bind
        the approval hotkeys."""
        # Populate the fields.
        self._approval_title.configure(text="APPROVAL REQUEST")
        if request.queue_total > 1:
            self._approval_counter.configure(
                text=f"({request.queue_position} of {request.queue_total})"
            )
        else:
            self._approval_counter.configure(text="")

        tool = request.tool or "a tool"
        target = request.target or ""
        if target:
            self._approval_body_intro.configure(
                text=f"Claude wants to {tool}"
            )
            self._approval_body_target.configure(text=target)
            self._approval_body_target.grid()
        else:
            self._approval_body_intro.configure(
                text=f"Claude wants to use the {tool} tool"
            )
            self._approval_body_target.configure(text="")
            self._approval_body_target.grid_remove()

        # Reset the scope dropdown to default per-request.
        try:
            self._approval_scope_menu.set("one-shot")
        except Exception:
            pass

        # Swap divider → banner in row 4.
        try:
            self._transcript_divider.grid_remove()
        except Exception:
            pass
        self.approval_banner.grid(
            row=4, column=0, sticky="ew", padx=S3, pady=(0, S2)
        )
        self._approval_banner_visible = True

        # Bind hotkeys — only while banner visible. Using tag per spec §5.4;
        # bound on the root window (self) so the banner can be operated
        # even when focus is on a textbox.
        for seq in ("<Key-a>", "<Key-A>"):
            self._approval_key_bindings.append(
                self.bind(seq, self._on_approve_hotkey, add="+")
            )
        for seq in ("<Key-d>", "<Key-D>"):
            self._approval_key_bindings.append(
                self.bind(seq, self._on_deny_hotkey, add="+")
            )
        self._approval_key_bindings.append(
            self.bind("<Escape>", self._on_escape_hotkey, add="+")
        )

    def _hide_approval_banner(self) -> None:
        """Hide the banner and restore the transcript divider."""
        try:
            self.approval_banner.grid_remove()
        except Exception:
            pass
        try:
            self._transcript_divider.grid(
                row=4, column=0, sticky="ew", padx=S3, pady=(0, S2)
            )
        except Exception:
            pass
        self._approval_banner_visible = False

        # Unbind the approval hotkeys. tk `bind(seq, fn, add="+")` returns
        # a funcid string; unbind(seq, funcid) removes only that binding.
        # This way we don't clobber any other <Key-a>/<Key-d>/<Escape>
        # bindings the rest of the app may own.
        for funcid in self._approval_key_bindings:
            # Each append alternates across several sequences; unbind all
            # with a best-effort sweep.
            pass
        # Simpler: since we fully own these keys while the banner is up,
        # clear all bindings on the sequences now.
        for seq in ("<Key-a>", "<Key-A>", "<Key-d>", "<Key-D>", "<Escape>"):
            try:
                self.unbind(seq)
            except Exception:
                pass
        self._approval_key_bindings.clear()

    # Approval banner button / hotkey handlers. All resolve through the
    # same `_submit_approval_decision` dispatcher so origin tracking stays
    # consistent.

    def _on_approve_click(self) -> None:
        self._submit_approval_decision(granted=True, origin="ui")

    def _on_deny_click(self) -> None:
        self._submit_approval_decision(granted=False, origin="ui")

    def _on_approve_hotkey(self, _event) -> None:  # noqa: ANN001
        if not self._approval_banner_visible:
            return None
        self._submit_approval_decision(granted=True, origin="keyboard")
        return "break"  # swallow so the key doesn't also hit textboxes

    def _on_deny_hotkey(self, _event) -> None:  # noqa: ANN001
        if not self._approval_banner_visible:
            return None
        self._submit_approval_decision(granted=False, origin="keyboard")
        return "break"

    def _on_escape_hotkey(self, _event) -> None:  # noqa: ANN001
        if not self._approval_banner_visible:
            return None
        # Escape deny is one-shot regardless of the scope dropdown per
        # spec §5.4 ("Deny ignores the scope").
        self._submit_approval_decision(granted=False, origin="keyboard")
        return "break"

    def _submit_approval_decision(
        self, *, granted: bool, origin: str
    ) -> None:
        """Translate the current scope-dropdown value into an
        ApprovalScope (ignored for deny) and forward to the session.
        Runs on the GUI thread; the session method is thread-safe so
        no worker is needed."""
        scope = ApprovalScope.ONE_SHOT
        if granted:
            raw = ""
            try:
                raw = self._approval_scope_menu.get()
            except Exception:
                raw = "one-shot"
            if raw == "for session":
                scope = ApprovalScope.SESSION
            elif raw == "always":
                scope = ApprovalScope.PERSISTENT
            else:
                scope = ApprovalScope.ONE_SHOT
        # The session resolve path also fires on_approval_resolved which
        # will remove the banner on our side.
        try:
            self._session.handle_approval_decision(
                granted=granted, scope=scope, origin=origin,
            )
        except Exception:
            log.exception("handle_approval_decision raised")

    def _append_permission_line(
        self,
        action: str,
        target: str,
        scope: Optional[str],
        granted: bool,
        timed_out: bool = False,
    ) -> None:
        """Append a dim `[permission granted: ...]` / `[permission denied: ...]`
        line to the transcript (spec §5.8). `scope` is a string like
        'one-shot' / 'session' / 'persistent'; None omits the suffix (for
        deny / timed-out lines).
        """
        if timed_out:
            verb = "timed out"
        elif granted:
            verb = "granted"
        else:
            verb = "denied"
        suffix = f" ({scope})" if (granted and scope) else ""
        target_text = f" {target}" if target else ""
        line = f"    [permission {verb}: {action}{target_text}{suffix}]"
        self.transcript_box.configure(state="normal")
        self.transcript_box.insert("end", "\n")
        self.transcript_box.insert("end", line + "\n", "speaker_system")
        self.transcript_box.see("end")
        self.transcript_box.configure(state="disabled")

    # ---- GUI-thread event handlers -------------------------------------

    def _on_mic_click(self) -> None:
        # Fire-and-forget on a worker thread so stream init can't stall Tk.
        # Bug-fix instrumentation (Phase 1, 2026-04-17): wrap the target in a
        # closure that logs any exception before the thread exits. Previously
        # an unhandled exception in handle_toggle (e.g. webrtcvad runtime
        # construction failure inside _ensure_vad) killed the daemon silently
        # and the user saw nothing — no status change, no banner, no console
        # trace. Logging preserves the "fire-and-forget" semantics while
        # making silent failures visible.
        def _safe_toggle() -> None:
            try:
                self._session.handle_toggle()
            except Exception:
                log.exception("handle_toggle raised on mic-click worker thread")

        threading.Thread(target=_safe_toggle, daemon=True).start()

    def _on_f9(self, _event) -> None:  # noqa: ANN001
        if str(self.mic_button.cget("state")) == "disabled":
            return
        self._on_mic_click()

    def _on_mode_selector_change(self, value: str) -> None:
        """User clicked a segment on the mode selector. Translate the
        label to a Mode and forward to the session on a worker thread so
        any in-progress capture teardown can't stall the GUI."""
        mode = Mode.LIVE if value.lower() == "live" else Mode.TOGGLE
        if mode is Mode.LIVE and not self._vad_available:
            # VAD backend missing — bounce the selector back to Toggle and
            # surface an error (spec §8 "VAD library unavailable / import
            # fails → degrade gracefully").
            self.mode_selector.set("Toggle")
            self._render_status(Status.ERROR, "Live mode unavailable (webrtcvad missing)")
            return
        threading.Thread(
            target=self._session.set_mode, args=(mode,), daemon=True
        ).start()

    def _on_copy(self) -> None:
        text = self.prompt_box.get("1.0", "end").rstrip("\n")
        self.clipboard_clear()
        self.clipboard_append(text)
        # Transient affordance — swap label to "Copied!" in success green
        # then revert. 1.2s is enough to read without feeling sticky.
        self.copy_button.configure(text="Copied!", text_color=SUCCESS)
        self.after(1200, self._reset_copy_button)

    def _reset_copy_button(self) -> None:
        self.copy_button.configure(text="Copy", text_color=ACCENT)

    def _on_target_repo_pick(self) -> None:
        """"..." button — launch the standard folder picker and write the
        chosen path into the target-repo entry. Spec §5.9. Lazy-imports
        tkinter.filedialog so test collection doesn't initialise Tk.

        We pass the current entry value as the `initialdir` so repeated
        picks start from a sensible place (the user's last choice, or
        the .env default on first open)."""
        from tkinter import filedialog  # lazy, per comment above

        current = self.target_repo_entry.get().strip()
        initial = current if current else None
        chosen = filedialog.askdirectory(
            parent=self,
            title="Select target repository",
            initialdir=initial,
            mustexist=True,
        )
        if chosen:
            # `askdirectory` returns forward slashes even on Windows; the
            # handoff component normalises via `Path`, so the raw string
            # is fine for display. Replace rather than append.
            self.target_repo_entry.delete(0, "end")
            self.target_repo_entry.insert(0, chosen)

    def get_target_repo_override(self) -> Optional[str]:
        """Callback consumed by `ConversationSession._resolve_target_repo`.

        Returns the current value of the target-repo entry, or `None` if
        it's empty or if it matches the .env default exactly (so the
        orchestrator can distinguish "user explicitly set this" from
        "this is just the default"). The orchestrator treats both an
        empty return and a return that matches the .env default as
        "no UI override", so it falls through to the .env default either
        way — but returning `None` keeps the resolution path explicit
        and makes the logs cleaner.
        """
        try:
            value = self.target_repo_entry.get().strip()
        except Exception:
            return None
        if not value:
            return None
        # If the UI value equals the .env default, skip the UI-override
        # path so the .env default is the attributed source. This is
        # cosmetic for logs; resolution ends up the same path.
        if value == self._default_target_repo_str:
            return None
        return value

    # ---- worker-thread callbacks (marshalled via self.after) -----------

    def _on_status(self, status: Status, message: Optional[str]) -> None:
        self.after(0, self._render_status, status, message)

    def _on_user_text(self, text: str) -> None:
        self.after(0, self._append_user_turn, text)

    def _on_assistant_delta(self, text: str) -> None:
        self.after(0, self._append_assistant_delta, text)

    def _on_assistant_done(self) -> None:
        self.after(0, self._end_assistant_turn)

    def _on_pane_update(self, brief: str, prompt: str) -> None:
        self.after(0, self._apply_pane_update, brief, prompt)

    def _on_confirm_pending(self, pending: bool) -> None:
        self.after(0, self._apply_confirm_pending, pending)

    def _on_execute_complete(self, slug: str, path: str) -> None:
        self.after(0, self._apply_execute_complete, slug, path)

    def _on_handoff_result(self, result: HandoffResult) -> None:
        # Marshal to GUI thread. The callback fires on the session worker
        # thread right after on_execute_complete, so _apply_execute_complete
        # is already queued via self.after and will land first (Tk's
        # after-queue is FIFO). We explicitly depend on that ordering for
        # the success-path flash extension (_apply_handoff_result reads the
        # current status label and appends the target basename only if the
        # 'Filed under <slug>' flash already painted it).
        self.after(0, self._apply_handoff_result, result)

    def _on_mode_change(self, mode: Mode) -> None:
        self.after(0, self._apply_mode_change, mode)

    def _on_approval_request(self, request: "ApprovalRequest") -> None:
        """Session thread → GUI thread. Shows the approval banner."""
        self.after(0, self._apply_approval_request, request)

    def _on_approval_resolved(
        self,
        request: "ApprovalRequest",
        decision: "ApprovalDecision",
    ) -> None:
        """Session thread → GUI thread. Hides the approval banner and
        appends the `[permission ...]` line to the transcript."""
        self.after(0, self._apply_approval_resolved, request, decision)

    # ---- main-thread mutators ------------------------------------------

    def _append_user_turn(self, text: str) -> None:
        self.transcript_box.configure(state="normal")
        # Blank line between turns, then styled prefix, then content.
        self.transcript_box.insert("end", "\n")
        self.transcript_box.insert("end", "YOU:  ", "speaker_user")
        self.transcript_box.insert("end", text + "\n")
        self.transcript_box.see("end")
        self.transcript_box.configure(state="disabled")

    def _append_assistant_delta(self, text: str) -> None:
        self.transcript_box.configure(state="normal")
        if not self._assistant_open:
            self.transcript_box.insert("end", "\n")
            self.transcript_box.insert("end", "CLAUDE:  ", "speaker_claude")
            self._assistant_open = True
        self.transcript_box.insert("end", text)
        self.transcript_box.see("end")
        self.transcript_box.configure(state="disabled")

    def _end_assistant_turn(self) -> None:
        self.transcript_box.configure(state="normal")
        self.transcript_box.insert("end", "\n")
        self.transcript_box.see("end")
        self.transcript_box.configure(state="disabled")
        self._assistant_open = False

    def _apply_pane_update(self, brief: str, prompt: str) -> None:
        for box, content in ((self.brief_box, brief), (self.prompt_box, prompt)):
            box.configure(state="normal")
            box.delete("1.0", "end")
            box.insert("1.0", content)
            box.configure(state="disabled")

    def _apply_confirm_pending(self, pending: bool) -> None:
        self._confirm_pending = pending
        if pending:
            # Amber border + thicker stroke so the user's eye snaps to the
            # prompt pane — that's the artifact they're being asked about.
            self.prompt_frame.configure(border_width=2, border_color=AMBER)
            # Directly paint the status row amber; don't call _render_status
            # because we don't want to clobber _current_status (which may
            # still legitimately be SPEAKING while TTS drains).
            if not self._flash_active():
                self._stop_pulse()
                self._status_dot.configure(text_color=AMBER)
                self.status_label.configure(
                    text="Awaiting confirmation", text_color=AMBER,
                )
        else:
            self.prompt_frame.configure(
                border_width=1, border_color=BORDER_SUBTLE,
            )
            # Re-render the current base status so the amber doesn't linger.
            if not self._flash_active():
                self._render_status(self._current_status, None)

    def _apply_execute_complete(self, slug: str, path: str) -> None:
        # Green success flash: dot + text. A 3-second flash-lock prevents
        # the subsequent Status.IDLE from clobbering the message (see the
        # _render_status flash-lock check). Stash the slug so the
        # subsequent handoff-result callback can extend the label with
        # the target-repo basename without having to parse it back out.
        self._flash_until_ms = self._now_ms() + FLASH_MS
        self._last_filed_slug = slug
        self._stop_pulse()
        self._status_dot.configure(text_color=SUCCESS)
        self.status_label.configure(
            text=f"Filed under {slug}", text_color=SUCCESS,
        )
        self.after(FLASH_MS, self._clear_flash)

    def _apply_handoff_result(self, result: HandoffResult) -> None:
        """Paint the handoff result (spec §5.7).

        Success: extend the existing flash from "Filed under <slug>" to
        "Filed under <slug> -> <target_basename>". Same green, same
        duration — we're augmenting the success message, not adding a
        second flash.

        Skipped (PROMPT_HANDOFF=none): no-op. The existing Filed flash
        stays exactly as it was — opt-out must feel like the old flow.

        Failed: after the in-flight success flash completes, pivot to
        "Handoff failed: <reason>" in amber for ~5 s, then return to
        Idle / Live: listening. Speak one calm canned line chosen by
        reason substring. The TTS path is the same session TTS engine
        so it respects the live-mode barge-in state.
        """
        if isinstance(result, HandoffSkipped):
            return
        if isinstance(result, HandoffStarted):
            slug = getattr(self, "_last_filed_slug", None)
            if slug is None:
                return
            basename = result.target_repo.name or str(result.target_repo)
            # We're still inside the Filed flash window (flash_until_ms
            # > now), so writing the label here extends the same green
            # flash rather than starting a new one.
            self.status_label.configure(
                text=f"Filed under {slug} -> {basename}",
                text_color=SUCCESS,
            )
            return
        if isinstance(result, HandoffFailed):
            # Queue the failure paint to run AFTER the success flash
            # window expires (~FLASH_MS). Reading it during the flash
            # would be clobbered by the existing "Filed under..." label;
            # showing it after lets the user see both messages in
            # sequence (Filed -> failure). _clear_flash fires at the
            # same deadline; we schedule slightly after to land in the
            # post-flash world where _render_status controls the label.
            self.after(FLASH_MS + 1, self._paint_handoff_failure, result.reason)
            # Speak the canned line immediately (async, non-blocking);
            # TTS queues so it'll follow any currently-in-flight
            # "Filing it now." utterance.
            self._speak_handoff_failure_line(result.reason)
            return

    def _paint_handoff_failure(self, reason: str) -> None:
        """Pivot the status label to the failure string in amber. Held
        for HANDOFF_FAIL_FLASH_MS so the user can read it, then we let
        _render_status take over on the next status push."""
        # Extend the flash window so the failure text isn't clobbered by
        # a pending LIVE_IDLE / IDLE push.
        self._flash_until_ms = self._now_ms() + HANDOFF_FAIL_FLASH_MS
        self._stop_pulse()
        self._status_dot.configure(text_color=AMBER)
        self.status_label.configure(
            text=f"Handoff failed: {reason}", text_color=AMBER,
        )
        self.after(HANDOFF_FAIL_FLASH_MS, self._clear_flash)

    def _speak_handoff_failure_line(self, reason: str) -> None:
        """Pick the canned TTS line per spec §5.7 table and enqueue it.

        TTS goes through the session's existing TTS worker so the line
        plays via the same pipeline as normal replies; in Live mode the
        session's `_speaking_active` bookkeeping continues to work. We
        don't set a new speaking flag here because the line is short
        and the user typically isn't mid-turn when it plays.
        """
        lowered = reason.lower()
        if "no target repo specified" in lowered:
            line = (
                "Filed it, but I don't know where to run it. "
                "Set PROMPT_HANDOFF_TARGET in your .env, or say "
                "'execute into' plus a path next time."
            )
        elif "not found" in lowered or "not a directory" in lowered:
            line = (
                "Filed it, but I couldn't find that repo. "
                "Check the path and try again, sir."
            )
        else:
            line = (
                "Filed it, but I couldn't start the handoff. "
                "You'll need to open it yourself, sir."
            )
        tts = getattr(self._session, "_tts", None)
        if tts is None:
            return
        try:
            tts.speak(line)
        except Exception:
            log.exception("Handoff-failure TTS speak() raised")

    def _clear_flash(self) -> None:
        # Flash window elapsed — whatever the current base status is,
        # re-render it cleanly.
        self._flash_until_ms = 0
        # LIVE_INTERRUPTED is a transient flash, never a resting state;
        # fall back to LISTENING if the session hasn't already advanced
        # us past it (avoids a self-arming flash loop if LISTENING got
        # queued behind the flash timer). Spec §11.5 guarantees
        # LIVE_INTERRUPTED is always followed by LISTENING.
        fallback = self._current_status
        if fallback == Status.LIVE_INTERRUPTED:
            fallback = Status.LISTENING
        self._render_status(fallback, None)

    def _apply_mode_change(self, mode: Mode) -> None:
        """Update selector widget + re-render status for the new mode so
        mic-button visuals reflect live vs toggle affordances."""
        self._current_mode = mode
        try:
            self.mode_selector.set("Live" if mode is Mode.LIVE else "Toggle")
        except Exception:
            pass
        # Re-render status so the mic button text ("MIC" vs "LIVE") updates.
        self._render_status(self._current_status, None)

    def _apply_approval_request(self, request: "ApprovalRequest") -> None:
        """Show the approval banner. Called on GUI thread via self.after.

        The AWAITING_APPROVAL status push arrives in a separate callback
        and is what drives the status row + mic button visuals; here we
        just surface the banner and its contents. The session may have
        already pushed AWAITING_APPROVAL before this request landed (the
        two callbacks are independent), so we defensively re-render the
        status in case the banner toggles affordances."""
        self._show_approval_banner(request)
        # In case AWAITING_APPROVAL was already pushed but the banner
        # wasn't yet on-screen, re-paint the status row so mic-button
        # affordances match the current state.
        if self._current_status == Status.AWAITING_APPROVAL:
            self._render_status(Status.AWAITING_APPROVAL, None)

    def _apply_approval_resolved(
        self,
        request: "ApprovalRequest",
        decision: "ApprovalDecision",
    ) -> None:
        """Hide the banner and append the transcript permission line.
        The session pushes its next base status (IDLE / LIVE_IDLE /
        LISTENING) in a separate on_status callback, so we don't need
        to re-render here — the banner just comes down."""
        self._hide_approval_banner()
        tool = request.tool or "tool"
        target = request.target or ""
        scope_str: Optional[str] = None
        if decision.granted:
            if decision.scope is ApprovalScope.SESSION:
                scope_str = "session"
            elif decision.scope is ApprovalScope.PERSISTENT:
                scope_str = "persistent"
            else:
                scope_str = "one-shot"
        timed_out = decision.origin == "timeout"
        self._append_permission_line(
            action=tool,
            target=target,
            scope=scope_str,
            granted=decision.granted,
            timed_out=timed_out,
        )

    # ---- status / mic visual state ------------------------------------

    def _render_status(self, status: Status, message: Optional[str]) -> None:
        """Apply dot colour, text, and any animation for a status."""
        self._current_status = status

        # During a success flash, ignore subsequent status pushes until the
        # flash timer clears. This is the flash-lock.
        if self._flash_active():
            return

        # Confirmation overlay takes priority over base IDLE / LIVE_IDLE.
        if self._confirm_pending and status in (Status.IDLE, Status.LIVE_IDLE):
            self._stop_pulse()
            self._status_dot.configure(text_color=AMBER)
            self.status_label.configure(
                text="Awaiting confirmation", text_color=AMBER,
            )
            if status == Status.LIVE_IDLE:
                self._set_mic_state("live_engaged")
            else:
                self._set_mic_state("idle")
            return

        self._stop_pulse()
        if status == Status.IDLE:
            self._status_dot.configure(text_color=TEXT_DIM)
            self.status_label.configure(text="Idle", text_color=TEXT_PRIMARY)
            self._set_mic_state("idle")
        elif status == Status.LISTENING:
            self._status_dot.configure(text_color=REC_RED)
            if self._current_mode is Mode.LIVE:
                self.status_label.configure(
                    text="Live: you're speaking", text_color=TEXT_PRIMARY,
                )
                self._set_mic_state("live_speaking")
            else:
                self.status_label.configure(
                    text="Listening", text_color=TEXT_PRIMARY,
                )
                self._set_mic_state("recording")
            self._start_pulse(PULSE_LISTENING_MS, REC_RED, REC_RED_PULSE)
        elif status == Status.THINKING:
            self._status_dot.configure(text_color=ACCENT)
            self.status_label.configure(text="Thinking", text_color=TEXT_PRIMARY)
            if self._current_mode is Mode.LIVE:
                self._set_mic_state("live_engaged")
            else:
                self._set_mic_state("idle")
            self._start_pulse(PULSE_THINKING_MS, ACCENT, ACCENT_PRESSED)
        elif status == Status.SPEAKING:
            self._status_dot.configure(text_color=ACCENT)
            self.status_label.configure(text="Speaking", text_color=TEXT_PRIMARY)
            if self._current_mode is Mode.LIVE:
                self._set_mic_state("live_engaged")
            else:
                self._set_mic_state("idle")
        elif status == Status.LIVE_IDLE:
            # Mic armed, VAD listening, no speech yet. Dim accent +
            # slow pulse telegraphs "I'm here, go ahead".
            self._status_dot.configure(text_color=ACCENT_PRESSED)
            self.status_label.configure(
                text="Live: listening", text_color=TEXT_PRIMARY,
            )
            self._set_mic_state("live_engaged")
            self._start_pulse(PULSE_LIVE_IDLE_MS, ACCENT_PRESSED, BG_SURFACE_HI2)
        elif status == Status.LIVE_INTERRUPTED:
            # Transient flash: amber dot + amber text + amber mic-button
            # border. The session will push LISTENING right after; the
            # flash lock keeps the label visible for INTERRUPT_FLASH_MS
            # before LISTENING takes over. The amber here matches the
            # "awaiting confirmation" amber (same hue, #d29922): a single
            # attention-grab colour for all "pause and read" moments.
            # Intentionally NOT red — we don't want "error", we want
            # "noted, shifting gears".
            self._status_dot.configure(text_color=AMBER)
            self.status_label.configure(
                text="Live: interrupted", text_color=AMBER,
            )
            # Stop any in-flight mic animation so the amber halo is
            # unambiguous. Also ensure the button reads "LIVE" (not
            # "REC") — the mode is still live even during the flash.
            self._stop_mic_pulse()
            self.mic_button.configure(
                fg_color=BG_SURFACE_HI,
                hover_color=BG_SURFACE_HI2,
                border_color=AMBER,
                border_width=MIC_BORDER_ACTIVE,
                text_color=AMBER,
                text="LIVE",
            )
            # Arm an after() to clear the flash window; if LISTENING
            # arrives before the timer fires, the state-driver re-renders
            # and the timer becomes a no-op.
            self._flash_until_ms = self._now_ms() + INTERRUPT_FLASH_MS
            if self._interrupt_flash_job is not None:
                try:
                    self.after_cancel(self._interrupt_flash_job)
                except Exception:
                    pass
            self._interrupt_flash_job = self.after(
                INTERRUPT_FLASH_MS, self._clear_flash
            )
        elif status == Status.AWAITING_APPROVAL:
            # Voice-approval feature (spec voice-approvals §5.4).
            # Amber dot + "Awaiting approval" label, no pulse — the banner
            # itself is the attention-grabber; a pulsing dot on top of an
            # amber-bordered banner would be visual noise.
            #
            # Mic button visual depends on where we came from (toggle vs
            # live) and what action the mic now affords:
            #   - Toggle mode: the mic click starts/stops a voice-intent
            #     capture that runs the approval matcher. Visually it
            #     should read as "amber, interactive" — we reuse the
            #     idle colour scheme but paint the border amber so the
            #     mic cluster visually coheres with the banner.
            #   - Live mode: the mic stays in the live-engaged look,
            #     but the VAD-driven capture path routes to approval
            #     matching instead of normal turns. The amber banner
            #     gives enough context; we don't double-amber the mic.
            self._status_dot.configure(text_color=AMBER)
            self.status_label.configure(
                text="Awaiting approval", text_color=AMBER,
            )
            if self._current_mode is Mode.LIVE:
                self._set_mic_state("live_engaged")
            else:
                # Paint the mic button with an amber accent so a click
                # reads as "speak your approval" rather than the normal
                # idle affordance. We don't use _set_mic_state("idle")
                # because it resets border to ACCENT.
                self._stop_mic_pulse()
                label = "MIC"
                self.mic_button.configure(
                    fg_color=BG_SURFACE_HI,
                    hover_color=BG_SURFACE_HI2,
                    border_color=AMBER,
                    border_width=MIC_BORDER_IDLE,
                    text_color=AMBER,
                    text=label,
                )
        elif status == Status.ERROR:
            self._status_dot.configure(text_color=REC_RED)
            err_text = f"Error: {message}" if message else "Error"
            self.status_label.configure(text=err_text, text_color=REC_RED)
            if not self._mic_available:
                self._set_mic_state("disabled")
            else:
                self._set_mic_state("idle")

    def _set_mic_state(self, state: str) -> None:
        """idle / recording / disabled / live_engaged / live_speaking —
        drives the mic button visuals. In live mode the label is "LIVE"
        and a slow breathing pulse signals "armed but nobody speaking
        yet". When the user starts talking the button turns red like the
        toggle-mode REC state (no label swap — we keep "LIVE" to keep
        the mode obvious) and the border thickens to MIC_BORDER_ACTIVE so
        the button reads as a "halo" of activity."""
        if state == "recording":
            # Toggle-mode recording: red fill, thick red border for a halo
            # feel, REC label. Pulse alternates fill between REC_RED and
            # REC_RED_HOVER at MIC_PULSE_MS.
            self.mic_button.configure(
                fg_color=REC_RED,
                hover_color=REC_RED_HOVER,
                border_color=REC_RED,
                border_width=MIC_BORDER_ACTIVE,
                text_color=TEXT_PRIMARY,
                text="REC",
            )
            self._start_mic_pulse()
        elif state == "live_engaged":
            # Slow breathing pulse: armed, waiting. Thin border at
            # MIC_BORDER_IDLE so the button reads as "resting but ready";
            # the breathing animation carries the "I'm here" signal.
            self._stop_mic_pulse()
            self.mic_button.configure(
                fg_color=BG_SURFACE_HI,
                hover_color=BG_SURFACE_HI2,
                border_color=ACCENT,
                border_width=MIC_BORDER_IDLE,
                text_color=ACCENT,
                text="LIVE",
            )
            self._start_mic_breathe()
        elif state == "live_speaking":
            # Distinct highlight: user actively speaking in live mode.
            # Red fill + thick red border gives the "halo" treatment —
            # same signal language as toggle-mode REC but the label stays
            # "LIVE" so mode context is preserved.
            self.mic_button.configure(
                fg_color=REC_RED,
                hover_color=REC_RED_HOVER,
                border_color=REC_RED,
                border_width=MIC_BORDER_ACTIVE,
                text_color=TEXT_PRIMARY,
                text="LIVE",
            )
            self._start_mic_pulse()
        elif state == "disabled":
            self._stop_mic_pulse()
            self.mic_button.configure(
                fg_color=BG_SURFACE_HI,
                hover_color=BG_SURFACE_HI,
                border_color=BORDER_SUBTLE,
                border_width=MIC_BORDER_IDLE,
                text_color=TEXT_DIM,
                text="MIC",
            )
        else:  # idle
            self._stop_mic_pulse()
            label = "LIVE" if self._current_mode is Mode.LIVE else "MIC"
            self.mic_button.configure(
                fg_color=BG_SURFACE_HI,
                hover_color=BG_SURFACE_HI2,
                border_color=ACCENT,
                border_width=MIC_BORDER_IDLE,
                text_color=ACCENT,
                text=label,
            )

    # ---- animation helpers --------------------------------------------

    def _start_pulse(self, period_ms: int, colour_a: str, colour_b: str) -> None:
        """Alternate the status dot between two hues.

        A 2-frame colour swap reads as a pulse without hammering the event
        loop. We pulse only the dot — animating the text colour would make
        the label hard to read.
        """
        self._stop_pulse()
        self._pulse_phase = 0
        # Lock in phase-0 colour immediately so there's no dead first frame.
        self._status_dot.configure(text_color=colour_a)

        def _tick() -> None:
            self._pulse_phase ^= 1
            c = colour_a if self._pulse_phase == 0 else colour_b
            try:
                self._status_dot.configure(text_color=c)
            except Exception:
                return  # widget destroyed
            self._pulse_job = self.after(period_ms, _tick)

        self._pulse_job = self.after(period_ms, _tick)

    def _stop_pulse(self) -> None:
        if self._pulse_job is not None:
            try:
                self.after_cancel(self._pulse_job)
            except Exception:
                pass
            self._pulse_job = None

    def _start_mic_pulse(self) -> None:
        """Pulse the mic button fill while recording.

        Two-step colour cycle between REC_RED and REC_RED_HOVER at
        MIC_PULSE_MS (700 ms) — slower than the status-dot pulse
        (PULSE_LISTENING_MS=600 ms) so the two animations don't beat
        against each other, faster than the live-idle breathing
        (MIC_BREATHE_MS=900 ms) so "I'm recording" is more energetic than
        "I'm waiting".
        """
        self._stop_mic_pulse()
        self._mic_pulse_phase = 0

        def _tick() -> None:
            self._mic_pulse_phase ^= 1
            fill = REC_RED if self._mic_pulse_phase == 0 else REC_RED_HOVER
            try:
                self.mic_button.configure(fg_color=fill)
            except Exception:
                return  # widget destroyed
            self._mic_pulse_job = self.after(MIC_PULSE_MS, _tick)

        self._mic_pulse_job = self.after(MIC_PULSE_MS, _tick)

    def _stop_mic_pulse(self) -> None:
        if self._mic_pulse_job is not None:
            try:
                self.after_cancel(self._mic_pulse_job)
            except Exception:
                pass
            self._mic_pulse_job = None

    def _start_mic_breathe(self) -> None:
        """Slow breathing cycle for the live-mode armed-idle state.

        Alternates the border between ACCENT and ACCENT_PRESSED at
        MIC_BREATHE_MS (900 ms half-cycle → 1.8 s full breath). Chosen to
        land between "alive" (fast enough to read as organic) and "calm"
        (slow enough to not compete with the content). Distinct from the
        700 ms mic REC pulse and the 600 ms status-dot pulse so the three
        animations don't beat against each other — telegraphs "I'm
        listening but nobody's speaking yet".
        """
        self._stop_mic_pulse()
        self._mic_pulse_phase = 0

        def _tick() -> None:
            self._mic_pulse_phase ^= 1
            border = ACCENT if self._mic_pulse_phase == 0 else ACCENT_PRESSED
            try:
                self.mic_button.configure(border_color=border)
            except Exception:
                return  # widget destroyed
            self._mic_pulse_job = self.after(MIC_BREATHE_MS, _tick)

        self._mic_pulse_job = self.after(MIC_BREATHE_MS, _tick)

    # ---- tiny utilities ------------------------------------------------

    def _now_ms(self) -> int:
        # A monotonically increasing ms counter is sufficient for flash
        # windowing; tk's own clock drives the after() cadence.
        return int(time.monotonic() * 1000)

    def _flash_active(self) -> bool:
        return self._now_ms() < self._flash_until_ms
