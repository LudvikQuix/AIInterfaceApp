# SDK Research: `claude-agent-sdk` permission-prompt surface

**Produced by:** claude-code-guide research agent, 2026-04-20
**SDK version inspected:** `claude-agent-sdk` 0.1.61+ (installed in `.venv/Lib/site-packages/claude_agent_sdk/`)
**Outcome:** Optimistic path confirmed. Live, callback-based permission interception is supported.

## Executive summary

The Agent SDK exposes a first-class `can_use_tool` async callback on `ClaudeAgentOptions`. It fires at tool-invocation time, receives the tool name + input + context, and **returns** an allow/deny decision. Persistence of "approve for session" / "always approve" is handled by returning `updated_permissions` alongside the allow response — the SDK itself writes to `settings.json` at the scope the caller selects. No file-system hand-writing needed from Voice Claude.

The spec's `§5.1` optimistic branch is the path.

## 1. Permission-prompt exposure

`ClaudeAgentOptions.can_use_tool` — an async callback:

```python
CanUseTool = Callable[
    [str, dict[str, Any], ToolPermissionContext],
    Awaitable[PermissionResult],
]
```

- `tool_name: str` — e.g. `"Bash"`, `"Read"`, `"Write"`.
- `input: dict` — the tool's arguments.
- `context: ToolPermissionContext` — carries `suggestions`, `tool_use_id`, `agent_id`.

Routed internally by the SDK's control protocol (`SDKControlPermissionRequest`, subtype `"can_use_tool"`). The CLI sends the request; the SDK invokes the Python callback; the return value becomes the response.

**Important side effect:** setting `can_use_tool` automatically enables `--permission-prompt-tool "stdio"` on the underlying CLI process (see `client.py:132`). The caller doesn't need to pass this flag.

Secondary mechanism (not used in v1): `PermissionRequest` hook events via `ClaudeAgentOptions.hooks`, configured like `PreToolUse` / `PostToolUse`. More indirect; not required.

## 2. Decision response

Return one of two dataclasses:

```python
PermissionResultAllow(
    behavior="allow",
    updated_input: dict | None,             # can mutate the tool call args
    updated_permissions: list[PermissionUpdate] | None,  # scope persistence
)

PermissionResultDeny(
    behavior="deny",
    message: str,                           # reason surfaced to Claude
    interrupt: bool,                        # hard-stop the rest of the turn
)
```

Serialized over the control protocol as JSON:
- Allow: `{"behavior": "allow", "updatedInput": {...}, "updatedPermissions": [...]}`
- Deny: `{"behavior": "deny", "message": "...", "interrupt": false}`

**Timing constraint:** the callback must return within a single event-loop iteration. Awaiting on an `asyncio.Event` / `asyncio.Future` that the UI thread resolves is fine (that's the intended pattern). Blocking indefinitely on a sync primitive is not.

## 3. Scope options (persistence)

Per-call is the default. To persist the decision, include `updated_permissions` in the allow response:

```python
PermissionUpdate(
    type="addRules",            # or "replaceRules", "removeRules", "setMode",
                                 # "addDirectories", "removeDirectories"
    destination="session"       # or "userSettings", "projectSettings", "localSettings"
    rules=[...],                # the rule shapes mirror settings.json.permissions
)
```

Mapping to the spec's scope grammar:

| Voice phrase       | `destination`     | Lifetime                                     |
|--------------------|-------------------|----------------------------------------------|
| `approve`          | (omit update)     | one-shot                                     |
| `approve for session` | `"session"`    | remainder of this SDK process                |
| `always approve`   | `"userSettings"`  | persisted to `~/.claude/settings.json`       |

Rationale for `userSettings` on persistent: Voice Claude's `.claude/settings.json` is the wrong project scope — conversations aren't project-bound. `localSettings` is per-directory and uncommitted, which also doesn't match "always" semantics. User-global is the only scope that matches what the user said.

## 4. `PreToolUse` hook surface

PreToolUse hooks exist in parallel to `can_use_tool`. They fire *after* the permission check; they can `continue_=False, decision="block"` to veto. For intercepting permissions, `can_use_tool` is more direct — it is the purpose-built hook.

**Recommendation:** use `can_use_tool` for approval flow; ignore `PreToolUse` in v1.

## 5. `settings.json` permissions shape

```json
{
  "permissions": {
    "allow":  ["Bash(python *)", "Read(/path/**)"],
    "deny":   ["Bash(git commit*)"],
    "ask":    [],
    "additionalDirectories": ["/custom/path"]
  }
}
```

Voice Claude does **not** need to write this file directly — the SDK does it when we return `PermissionUpdate(destination="userSettings", …)`. Worth documenting in the user-facing README so power users can hand-edit allowlists.

## 6. CLI / SDK flags

`ClaudeAgentOptions.permission_mode` accepts:

- `"default"` — prompt for dangerous tools (the mode where our callback fires)
- `"acceptEdits"` — auto-accept file edits
- `"plan"` — plan-only, no execution
- `"bypassPermissions"` / `"dontAsk"` — allow all, callback will NOT fire
- `"auto"` — automatic determination

Can be changed mid-session via `await client.set_permission_mode(mode)` — useful if we ever want a "trust this session" UI affordance.

**For Voice Claude v1 we pass `permission_mode="default"` (implicitly — it's the default) so the callback fires.**

## Load-bearing constraints for ArchDev

1. Callback is async. Use `asyncio.Event` / `asyncio.Future` to bridge to the sync session thread. Pattern already in `src/llm/claude_client.py` (uses `asyncio.run_coroutine_threadsafe` et al) — reuse it.
2. Currently `src/llm/claude_client.py` passes `allowed_tools=[]`, so the callback will never fire. To activate the feature, `allowed_tools` must be opened (see spec §5.10 / §8 Q1 — v1 keeps tools disabled; the feature ships as activated scaffolding).
3. `updated_permissions` is the scope-persistence lever; Voice Claude does not hand-write `settings.json`.
4. `PermissionResultDeny(interrupt=True)` stops the remainder of the turn; `interrupt=False` lets Claude adapt. Default to `interrupt=False` — Claude should be able to say "I'll work without that" gracefully.
