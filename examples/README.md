# Hook examples

`claude-settings-hooks.json` is the `"hooks"` block for `~/.claude/settings.json` (Claude Code).
Paths assume this repository is cloned to `~/.claude/hooks`.

## Which entries you need

| Entry | Script | Purpose | Required? |
|-------|--------|---------|-----------|
| `SessionStart` (no matcher) | `vault-session-start.sh` | Resolves the project, injects the agent contract. | Vault: required |
| `PostToolUse` `Write\|Edit\|MultiEdit\|Bash` | `vault-post-tool-use.sh` | Collects artifacts and commits. | Vault: required |
| `Stop` → `vault-stop.sh` | `vault-stop.sh` | Commit sweep, narrative reminder. | Vault: required |
| `SessionStart` `compact`, `PostToolUse` `*`, `UserPromptSubmit`, `Stop` → `context-handoff.py`, `PreCompact` `auto` | `context-handoff.py` | Context handoff (a separate component, see [`context-handoff/README.md`](../context-handoff/README.md)). | Optional; independent of the vault hooks |

If you only want the vault, keep the three vault entries and drop the rest. For context handoff
alone, keep the `context-handoff.py` entries (the `handoff-compact` mod is installed separately);
install steps are in [`context-handoff/README.md`](../context-handoff/README.md).

## Merging into `~/.claude/settings.json`

The hook lists are arrays per event, so an existing `settings.json` must be merged, not
overwritten: for every event name in the example, append its groups to the array that already
exists under `"hooks"` (or add the key if it is absent). Keep any hooks you already have.
Validate the result with `python3 -m json.tool ~/.claude/settings.json`.
