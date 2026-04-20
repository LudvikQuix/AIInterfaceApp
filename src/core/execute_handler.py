from __future__ import annotations

import datetime as _dt
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional


# Result types.
@dataclass(frozen=True)
class NoOp:
    pass


@dataclass(frozen=True)
class ConfirmPending:
    pass


@dataclass(frozen=True)
class Executed:
    slug: str
    path: Path
    # Optional target-repo string as emitted by Claude when the user named
    # a repo by voice (spec D8 / §7.6 — the new JSON field). Raw string;
    # normalisation to a validated Path happens in the orchestrator's
    # `_resolve_target_repo` so this handler stays pure.
    target_repo: Optional[str] = None


@dataclass(frozen=True)
class Cancelled:
    pass


@dataclass(frozen=True)
class Rejected:
    reason: str


ExecuteResult = NoOp | ConfirmPending | Executed | Cancelled | Rejected


_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def slugify(name: Optional[str]) -> str:
    if not name:
        return "untitled"
    lowered = name.lower()
    # Normalise — replace runs of non-alphanumerics with a single dash, then
    # strip dashes at the ends. We deliberately do NOT do unicode-NFKD here:
    # the spec says "non-alphanumeric" which trivially excludes accented
    # characters from the [a-z0-9] class. Accented runs collapse to dashes.
    slug = _NON_ALNUM.sub("-", lowered).strip("-")
    return slug or "untitled"


def _resolve_collision(base_dir: Path, slug: str) -> str:
    candidate = slug
    n = 2
    while (base_dir / candidate).exists():
        candidate = f"{slug}-{n}"
        n += 1
    return candidate


def _render_transcript(slug: str, history: List[dict]) -> str:
    ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines: list[str] = [f"# Transcript — {slug}", "", f"*Filed: {ts}*", ""]
    for msg in history:
        role = msg.get("role")
        content = msg.get("content", "")
        if role == "user":
            lines.append("## You")
            lines.append("")
            lines.append(content)
            lines.append("")
        elif role == "assistant":
            spoken = _extract_spoken_reply(content)
            lines.append("## Claude")
            lines.append("")
            lines.append(spoken)
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _extract_spoken_reply(raw_json: str) -> str:
    try:
        obj = json.loads(raw_json)
    except json.JSONDecodeError:
        return raw_json
    if isinstance(obj, dict):
        val = obj.get("spoken_reply", "")
        if isinstance(val, str):
            return val
    return ""


class ExecuteHandler:
    def __init__(
        self,
        base_dir: Path,
        on_state_change: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self._base_dir = Path(base_dir)
        self._pending_confirm = False
        self._on_state_change = on_state_change

    @property
    def pending_confirm(self) -> bool:
        return self._pending_confirm

    def _set_pending(self, value: bool) -> None:
        if value == self._pending_confirm:
            return
        self._pending_confirm = value
        if self._on_state_change is not None:
            self._on_state_change(value)

    def handle(
        self,
        action: Optional[str],
        project_name: Optional[str],
        brief: str,
        generated_prompt: str,
        history: List[dict],
        target_repo: Optional[str] = None,
    ) -> ExecuteResult:
        if action is None:
            if self._pending_confirm:
                self._set_pending(False)
                return Cancelled()
            return NoOp()

        if action == "confirm_execute":
            self._set_pending(True)
            return ConfirmPending()

        if action == "execute":
            if not self._pending_confirm:
                return Rejected("no prior confirm")
            slug_base = slugify(project_name)
            self._base_dir.mkdir(parents=True, exist_ok=True)
            slug = _resolve_collision(self._base_dir, slug_base)
            target = self._base_dir / slug
            target.mkdir(parents=False, exist_ok=False)
            (target / "brief.md").write_text(brief, encoding="utf-8", newline="\n")
            (target / "prompt.md").write_text(
                generated_prompt, encoding="utf-8", newline="\n"
            )
            (target / "transcript.md").write_text(
                _render_transcript(slug, history), encoding="utf-8", newline="\n"
            )
            self._set_pending(False)
            return Executed(slug=slug, path=target, target_repo=target_repo)

        return Rejected(f"unknown action: {action}")
