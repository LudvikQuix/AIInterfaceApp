# voice-approvals

Voice-approvable permission prompts for Voice Claude, with a banner + keyboard fallback inside the app window so hands-free sessions never stall waiting for a Claude Code permission dialog. The user says "approve" / "deny" / "approve for session" / "always approve" (fixed phrase grammar, no ambiguous assent), or uses the `A` / `D` / `Escape` hotkeys on the amber status-row banner; timeouts default-deny after 60s + 60s. Full spec: [`spec.md`](./spec.md) — parent: [`../spec.md`](../spec.md), sibling: [`../prompt-handoff/spec.md`](../prompt-handoff/spec.md).
