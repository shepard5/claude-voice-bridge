# Playground

Scratch project for testing the claude-voice-bridge. Safe to let Claude Code do anything here.

## Claude Code session defaults

This project's `.claude/settings.json` should pin the Claude Code session used here to:

- **Model**: `claude-fable-5` (API model id)
- **Effort**: `high` — available levels are `low`, `medium`, `high`, `xhigh`, `max`

```json
{
  "model": "claude-fable-5",
  "effort": "high",
  "permissions": {
    "defaultMode": "default"
  }
}
```

### Permission bypass (opt-in only)

`permissions.defaultMode` also accepts `bypassPermissions`, which skips runtime
approval prompts entirely. It is **not** enabled by default here — the setting
above pins it to `default` (normal approval prompts) on purpose.

To opt in yourself, do one of the following — never flip this on globally for
someone else:

- Add a local, untracked override in `.claude/settings.local.json`:
  ```json
  { "permissions": { "defaultMode": "bypassPermissions" } }
  ```
- Or pass it per-session on the CLI: `claude --permission-mode bypassPermissions`
- Or make bypass available as a choice (without activating it) via
  `claude --allow-dangerously-skip-permissions`

Recommended only in sandboxes with no internet access.
