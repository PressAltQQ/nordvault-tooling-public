# Context handoff + `handoff-compact` mod (Claude Code)

A standalone component of this repo. It does **not** need the vault, the vault hooks or any other part of the tooling: copy the two deployables below into `~/.claude/` and it works on its own. Run the commands in this file from the repo root (paths are written as `context-handoff/...`).

Layout:

```
context-handoff/
  context-handoff.py             classic hooks -> ~/.claude/hooks/context-handoff.py
  claude-mods/handoff-compact/   Claude Code mod -> ~/.claude/mods/handoff-compact/
  tools/handoff-stats.py         measures compactions from session transcripts
  tests/                         python tests for the hook and the stats tool
  docs/                          example measurement (baseline numbers)
```

Tests: `python3 -m pytest context-handoff/tests`; mod: `claude plugin test context-handoff/claude-mods/handoff-compact`.

Goal: a session's context never grows past ~300k tokens. Instead of a plain autocompact the agent writes a handoff file, and right after it the session is compacted and continues from that file.

- `context-handoff.py` (classic hooks: `PostToolUse`, `UserPromptSubmit`, `Stop`, `PreCompact`, `SessionStart`) asks the agent to write a handoff at 240k tokens (soft) / 255k (hard; env `CLAUDE_HANDOFF_TOKENS` / `CLAUDE_HANDOFF_HARD_TOKENS`; the hard threshold sits well below the engine's autocompact at ~267k with `autoCompactWindow` 300000), and tells it to end the turn after the handoff. A handoff write is `Write`/`Edit`/`MultiEdit` of an `.md` whose path contains `/handoffs/` and whose name contains today's date (the same rule as the mod). On `SessionStart(compact)` it injects the handoff (an agent-written one, or the auto-generated one) **unless the mod already placed it** in the compacted context: either the marker `[handoff-compact] Контекст заменён` follows the last `compact_boundary` in the transcript, or the mod left the flag file `<state dir>/<session id>.placed` (consumed here). On `auto` PreCompact with no handoff it generates one from the transcript (separate `claude -p` call). Injected text is capped at 9500 chars.
- `claude-mods/handoff-compact/` is a Claude Code **mod** (function-hook plugin). Plain hooks cannot start `/compact`; a mod can. Behaviour:
  - **Detection:** the *main* agent successfully runs `Write` (or `Edit`/`MultiEdit` of a handoff this session itself wrote earlier) on an `.md` file whose path contains `/handoffs/` and whose name contains today's local date (`YYYY-MM-DD`, from the mod's clock). Old handoffs and specs elsewhere (e.g. `docs/superpowers/specs/<today>-handoff-…md`) do not count; subagents never count. The path is kept as *pending* until the compaction really happened.
  - **When:** at the end of that agent's turn (not if interrupted), if the context holds at least `minTokens` (default **230000**, `$.session.usage()`); a handoff written early in a session compacts nothing.
  - **Compaction without core's summarizer:** the mod hooks `session.compact`. With a handoff pending (or being compacted) it answers `{ messages }` itself and never calls `next(e)`, so core does not re-read the whole context to write a summary that repeats the handoff. The new context is a user message (the line `[handoff-compact] Контекст заменён handoff'ом <path> вместо саммари.`, the **full** handoff, and under "Последнее сообщение пользователя до сжатия:" the last person message written before the handoff, clipped to 2000 chars) followed by every message from the assistant message that wrote the handoff onward, kept as the engine has them, so work after the write survives. If that tail is over 150k chars only the tail is summarized by core and the handoff message goes in front; if the write is not among the messages, core summarizes everything and the handoff message goes in front. If the file cannot be read or is empty, core's summarizer runs with instructions that point at the handoff. A `precompute` with a handoff pending is skipped. Subagent compactions pass through. Each answer is recorded (a compaction for the same handoff is never started twice, e.g. when the person's own `/compact` lands first) and a flag file is written for `context-handoff.py`. Because a plugin's own `$.session.compact` runs through every hook but its own, the mod starts the compaction with the `/compact` command (`$.command.run`; the engine raises it with `trigger` `manual`, so the auto PreCompact handoff does not fire) and falls back to `$.session.compact` if the command cannot be run. The context must really shrink (`tokens` undefined right after, or below the earlier reading); otherwise nothing more is sent. A separate in-flight record prevents two compactions of one handoff, also across a reload.
  - **Continuation** (`autoContinue`): a framed prompt from the mod, saying it is an automatic message and not the user's consent: the handoff text is already in the context (if it is not, read the file), continue from "next steps", do nothing needing confirmation, repeat a pending question and stop. Tried twice at most, independently of the compaction (it never compacts again); a prompt dropped by a hook is logged.
  - **Cancellation:** a prompt from the person (terminal, bridge, SDK host, channel; not task notifications, engine continuations or the mod's own prompts) before the compaction cancels the attempt and the handoff stays pending for the next turn end; during the compaction it only skips the continuation.
  - **Live test with a small threshold:** `minTokens` is a `userConfig` field, read from settings: `"pluginConfigs": { "handoff-compact": { "options": { "minTokens": 20000 } } }` in `~/.claude/settings.json` (key `handoff-compact@inline` for a `--plugin-dir` load).

## Measuring: `tools/handoff-stats.py`

Stdlib-only Python (works on the macOS system Python 3.9). It scans `~/.claude/projects/*/*.jsonl` (`--projects-dir` to override) and reports one record per compaction: trigger, preTokens, mode (`handoff` when the compact message holds the `[handoff-compact]` marker, else `summary`), compact message chars, hook-injected chars (`mode` also counts the marker in the first user entries after the boundary), first context size after the compaction, duration, whether a threshold warning came, whether a handoff was written, the continue prompt sent, the handoff re-read. Compare before and after a deployment date:

```bash
python3 context-handoff/tools/handoff-stats.py --split 2026-12-12 --json /tmp/handoff-stats.json
python3 context-handoff/tools/handoff-stats.py --split 2026-12-12T21:00   # a local timestamp (machine time zone) works too
```

The markdown summary groups by period (before / from the split, which is a local date or timestamp) with counts by trigger and mode, "unprompted" compactions (by the mod without a threshold warning), and median / average of the sizes and duration. How each field is measured is in the script's docstring. The baseline before this change is in [`docs/handoff-compact-baseline-2026-12-11.md`](docs/handoff-compact-baseline-2026-12-11.md).

Install / redeploy (user level). Deploy **both parts together**: the mod and `context-handoff.py` rely on each other (the hook skips its injection only when the mod placed the handoff). `rsync` keeps a redeploy from nesting a copy (`cp -r` into an existing folder does):

```bash
rsync -a --delete context-handoff/claude-mods/handoff-compact/ ~/.claude/mods/handoff-compact/
cp context-handoff/context-handoff.py ~/.claude/hooks/
```

Running sessions keep the old mod and hook code until they are restarted (or the mod is reloaded).

`~/.claude/settings.json`:

```json
{
  "env": { "CLAUDE_CODE_PLUGIN_DIRS": "~/.claude/mods/handoff-compact" },
  "autoCompactWindow": 300000
}
```

`CLAUDE_CODE_PLUGIN_DIRS` names plugin folders for sessions where no `--plugin-dir` flag can be given (desktop app, SDK hosts such as BB); it is read from the process environment or the `env` block of `~/.claude/settings.json` (never from a project's settings). `autoCompactWindow: 300000` keeps the engine's own autocompact as a safety net above the handoff thresholds. Also deploy `context-handoff.py` to `~/.claude/hooks/`. Check the mod with `claude plugin validate context-handoff/claude-mods/handoff-compact` and `claude plugin test context-handoff/claude-mods/handoff-compact`.
