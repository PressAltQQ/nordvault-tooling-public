# nordvault-tooling

Agent tooling for **NordVault** — a personal Obsidian vault (`$VAULT_ROOT`, default `~/Documents/NordVault` on Mac; on Linux it's set explicitly via the `VAULT_ROOT` env var, e.g. `~/NordVault` — see below). Lets LLM agents (Claude Code, Hermes) auto-collect work artifacts/commits into the vault, register projects, and append to the vault log — driven by harness lifecycle hooks (Claude Code) or live agent writes (Hermes).

> Vault rules and page templates: the published copy is [`docs/vault-rules.md`](docs/vault-rules.md) (the live one is the vault's own `CLAUDE.md`). This repo is the *tooling*, not the vault.

## Docs

- [`docs/guide.md`](docs/guide.md) - guide: how the vault keeps working memory across sessions (Russian)
- [`docs/agent-contract.md`](docs/agent-contract.md) - the agent contract injected at session start
- [`docs/vault-rules.md`](docs/vault-rules.md) - vault rules (the vault's `CLAUDE.md`, personal sections removed)
- [`templates/router-contract.md`](templates/router-contract.md) - contract template for route mode
- [`examples/`](examples/) - `settings.json` hook wiring (vault + context handoff)


## Components

| Path | What it is |
|------|------------|
| `vault.py` | Single-entry CLI: hook handlers + `project init` / `log` / `backfill` / `status` commands. |
| `vault-session-start.sh` | Thin wrapper → `vault.py hook session-start`. Records session slug/cwd/start-epoch to `state/`. |
| `vault-post-tool-use.sh` | Thin wrapper → `vault.py hook post-tool-use`. Collects spec/plan/handoff artifacts + commits into `projects/<slug>/`. |
| `vault-stop.sh` | Thin wrapper → `vault.py hook stop`. Sweeps missed commits via `git log --since`, reminds if timeline/log narrative is missing. |
| `hermes/skills/nordvault/SKILL.md` | Hermes skill: when/how Hermes writes timeline + log entries itself. Copy of the live file on the Hermes machine (source of truth there). |
| `hermes/SOUL-snippet.md` | One-paragraph rule appended to `~/.hermes/SOUL.md`, pointing Hermes at the skill. |
| `hermes/plugins/nordvault-daycheck/plugin.yaml`, `__init__.py` | Hermes plugin: once per local day per session, injects a non-blocking reminder to write a vault entry (`pre_llm_call`), tracking writes via `post_tool_call`. |
| `tests/test_hermes_daycheck.py` | pytest suite for the day-check plugin. |
| `tests/test_vault.py` | pytest suite for the resolver, collectors, and log writer. |
| `skills/registering-nordvault-project/SKILL.md` | Claude skill: how to register a new project in NordVault. Published copy; live copy is synced separately under `~/.claude-sync/skills/`. |

The wrappers are **harness-agnostic** — they pipe stdin straight to `vault.py`, which only reads `cwd` / `session_id` / `tool_name` / `tool_input` from the event payload. Claude Code and the non-Claude harnesses below use them as hooks; Hermes does not — it writes live via a skill and `vault.py log` (see Install — Hermes).

### Narrative detection (Stop-hook nudge) is a heuristic

The Stop hook reminds the agent to write a `timeline/<day>.md` entry when there were
loggable changes (commits/artifacts) and no narrative was recorded for that session/day.
"Recorded" is detected three ways, in order of confidence:

1. **Write/Edit/MultiEdit** into `VAULT_ROOT/timeline/<day>.md` — exact, via `file_path`.
2. **Bash** commands where a write-shaped operator sits **immediately before** a
   recognized timeline path — `>>` / a lone `>` (not `2>`/`&>` fd-redirects), `tee` /
   `tee -a`, `sed -i`, or Python `open(..., 'a'/'w')`. The path must be one of the
   anchored recognized forms: `~/NordVault`, `~/Documents/NordVault`,
   `$HOME/NordVault`, `$HOME/Documents/NordVault`, `$VAULT_ROOT`, `$VAULT`, or the real
   absolute `VAULT_ROOT`, immediately followed by `/timeline/<day>.md` — a path that
   merely *contains* "NordVault" or "timeline" elsewhere no longer matches (round-2
   review item 4). The day itself may be a literal `YYYY-MM-DD`, or an unresolvable
   shell variable/command-substitution (`$D`, `${D}`, `$(date +%F)`), which is
   conservatively credited to the **current local day**; a relative `timeline/<day>.md`
   (no vault prefix in the path text) is credited only when the payload `cwd` resolves
   inside the vault or the command contains an earlier `cd <vault-path>`. It deliberately
   ignores pure reads (`cat`/`grep`/`head` with no redirection) and operator/path pairs
   where the operator targets a *different* file (round-2 review item 1 — e.g.
   `cat TIMELINE 2>/dev/null`, `grep foo TIMELINE > /tmp/x`, or the path merely mentioned
   in a commit message no longer count).
3. **An explicit allowlist** of non-Write/Edit/MultiEdit/Bash tools: `apply_patch`
   (parses `*** Update File:` / `*** Add File:` patch headers) and `NotebookEdit`
   (its `notebook_path` field). Every other tool — including `Agent` or `TodoWrite`
   whose input merely *mentions* the path in free text — gets no credit (round-2 review
   item 2; this used to be a generic substring search over the whole serialized
   `tool_input`, which is what let those false credits through).

If none of the three produced an event for that day at all, the check falls back to
comparing `timeline/<day>.md`'s mtime against the session start time (pre-per-session-event
behavior) — this fallback can't attribute the write to a *specific* session, so it's a
last resort, not the primary mechanism. Bottom line: the Bash/tool-allowlist detectors are
regexes over command text / patch headers, not a real parser — an unusual write shape
(exotic quoting/escaping, `eval`, indirect variables, multi-hop pipes) can still go
undetected (falls through to the mtime fallback). The tightened rules above eliminate the
concrete false-positive shapes found in round-2 review, but this remains a best-effort,
conservative heuristic, not a guarantee. See `_narrative_written_for`'s docstring in
`vault.py` for the exact fallback semantics.

## Route mode (sessions at the notes root)

Sessions started in a directory that belongs to no project (e.g. the `~/Documents/projects` notes root) can still write to the vault, Hermes-style. Configure `$VAULT_ROOT/projects/_router.yml`:

```yaml
router_paths:
  - ~/Documents/projects
  - /home/you/projects   # absolute or ~/...; matching is case-sensitive
```

At SessionStart, if no project `repo_paths` match and the resolved cwd (worktrees resolve to their main repo) equals or lies under a router path, the hook emits `session_start` with `mode: route`, writes `VAULT_MODE=route` (no `VAULT_SLUG`) to the session state, and injects `$VAULT_ROOT/_design/router-contract.md` (template: `templates/router-contract.md`; a short built-in fallback is used if it is absent). A project match always wins. PostToolUse and Stop do not block on missing narrative/artifacts (the vault path-guard still applies) and never emit artifact/commit events in route mode, and `vault.py log` without `--slug` fails with exit code 2 there. No `_router.yml` means the old behaviour.

## CLI

```bash
python3 vault.py project init <slug> --path <repo>   # scaffold projects/<slug>/ + _meta.yml + _collect.yml
python3 vault.py log --kind system --title "..." --summary "..." --pages a b --sources c
python3 vault.py status        # current resolved slug + last events
python3 vault.py backfill      # one-time import of existing artifacts
```

`VAULT_ROOT` (env) overrides the vault path (default `~/Documents/NordVault`). For tests, point it at a throwaway dir: `VAULT_ROOT=/tmp/vaulttest python3 -m pytest tests/`.

## Install — Claude Code

`~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionStart": [{ "hooks": [{ "type": "command", "command": "~/.claude/hooks/vault-session-start.sh" }] }],
    "PostToolUse":  [{ "matcher": "Write|Edit|MultiEdit|Bash",
                       "hooks": [{ "type": "command", "command": "~/.claude/hooks/vault-post-tool-use.sh" }] }],
    "Stop":         [{ "hooks": [{ "type": "command", "command": "~/.claude/hooks/vault-stop.sh" }] }]
  }
}
```

## Context handoff + `handoff-compact` mod (Claude Code)

Goal: a session's context never grows past ~300k tokens. Instead of a plain autocompact the agent writes a handoff file, and right after it the session is compacted and continues from that file.

- `context-handoff.py` (classic hooks: `PostToolUse`, `UserPromptSubmit`, `Stop`, `PreCompact`, `SessionStart`) asks the agent to write a handoff at 240k tokens (soft) / 265k (hard; env `CLAUDE_HANDOFF_TOKENS` / `CLAUDE_HANDOFF_HARD_TOKENS`), tells it to end the turn after the handoff, and re-injects the handoff after a compaction. Fallback: on an `auto` PreCompact with no handoff it generates one from the transcript.
- `claude-mods/handoff-compact/` is a Claude Code **mod** (function-hook plugin). Plain hooks cannot start `/compact`; a mod can. Behaviour:
  - **Detection:** the *main* agent successfully runs `Write`/`Edit`/`MultiEdit` on an `.md` file whose path contains `/handoffs/` and whose name contains today's local date (`YYYY-MM-DD`, from the mod's clock). Old handoffs and specs elsewhere (e.g. `docs/superpowers/specs/<today>-handoff-…md`) do not count; subagents never count. The path is kept as *pending* until the compaction really happened.
  - **When:** at the end of that agent's turn (not if interrupted), if the context holds at least `minTokens` (`$.session.usage()`); a handoff written early in a session compacts nothing.
  - **Compaction:** `$.session.compact({ instructions })`, retried for ~10 s while the turn is still closing; in `claude -p` / SDK sessions such as BB that API is refused, so it runs the `/compact` command via `$.command.run` instead (reported as trigger `manual`, so the `auto` PreCompact auto-handoff does not fire). The context must really shrink (`tokens` undefined right after, or below the earlier reading); otherwise nothing more is sent. A separate in-flight record prevents two compactions of one handoff, also across a reload.
  - **Continuation** (`autoContinue`): a framed prompt from the mod, saying it is an automatic message and not the user's consent: use the handoff, continue from "next steps", do nothing needing confirmation, repeat a pending question and stop. Tried twice at most, independently of the compaction (it never compacts again); a prompt dropped by a hook is logged.
  - **Cancellation:** a prompt from the person (terminal, bridge, SDK host, channel; not task notifications, engine continuations or the mod's own prompts) before the compaction cancels the attempt and the handoff stays pending for the next turn end; during the compaction it only skips the continuation.

Install (user level):

```bash
cp -r claude-mods/handoff-compact ~/.claude/mods/handoff-compact
```

`~/.claude/settings.json`:

```json
{
  "env": { "CLAUDE_CODE_PLUGIN_DIRS": "~/.claude/mods/handoff-compact" },
  "autoCompactWindow": 300000
}
```

`CLAUDE_CODE_PLUGIN_DIRS` names plugin folders for sessions where no `--plugin-dir` flag can be given (desktop app, SDK hosts such as BB); it is read from the process environment or the `env` block of `~/.claude/settings.json` (never from a project's settings). `autoCompactWindow: 300000` keeps the engine's own autocompact as a safety net above the handoff thresholds. Also deploy `context-handoff.py` to `~/.claude/hooks/`. Check the mod with `claude plugin validate claude-mods/handoff-compact` and `claude plugin test claude-mods/handoff-compact`.

## Install — Hermes

Hermes does **not** use the hook wrappers. It writes to the vault itself, live, through a skill (same idea as the Claude contract), plus a small in-process plugin that reminds it once per day per topic. Run all steps from the repo root (`cd` to the checkout). Define the Hermes binary once (non-login ssh shells don't have `hermes` on PATH):

```bash
H=~/.hermes/hermes-agent/.hermes/bin/hermes
```

0. Remove any legacy `hooks:` block (`on_session_start` / `post_tool_call` / `on_session_end` calling `vault-*.sh`) from `~/.hermes/config.yaml` — earlier versions of this README told people to add it. Then `$H gateway restart` and check that `$H hooks list` shows none of them.
1. Install `vault.py` (Hermes needs no wrappers; `vault.py log` is required, so use the current version). Works on macOS system Python 3.9:
   ```bash
   mkdir -p ~/.claude/hooks && cp vault.py ~/.claude/hooks/
   ```
2. Install the skill:
   ```bash
   mkdir -p ~/.hermes/skills/note-taking/nordvault
   cp hermes/skills/nordvault/SKILL.md ~/.hermes/skills/note-taking/nordvault/SKILL.md
   ```
   It tells Hermes when to write (decision made / thing done / fact established / problem or follow-up; never chit-chat, never anything about configuring Hermes itself), to append a section to `timeline/<date>.md` with `project: <slug>` (slug from `projects/_index.yml`, else `_personal`), and to add a line to `log.md` via `python3 ~/.claude/hooks/vault.py log --kind conversation --slug <slug> ...`. User text goes into shell commands only through quoted heredocs read into variables (`IFS= read -r VAR <<'EOF'`), so `$`, backticks and quotes are not expanded, and it works on macOS `/bin/bash` 3.2. Replies end with `📝 vault: <title>`.
3. Append the rule to `~/.hermes/SOUL.md` (always loaded, slot #1 of the system prompt); idempotent:
   ```bash
   grep -q '^NordVault:' ~/.hermes/SOUL.md || { printf '\n'; tail -n +2 hermes/SOUL-snippet.md; } >> ~/.hermes/SOUL.md
   ```
4. Optional: `$H curator pin nordvault`. Harmless, but not needed: by default the curator manages only agent-created skills (plus bundled ones when `curator.prune_builtins: true`); a hand-copied skill has no provenance and is left alone.
5. Install and enable the day-check plugin:
   ```bash
   mkdir -p ~/.hermes/plugins && cp -R hermes/plugins/nordvault-daycheck ~/.hermes/plugins/
   $H plugins enable nordvault-daycheck
   $H gateway restart   # plugins load at gateway start
   ```
   The plugin does three things, all in-process (no subprocess timeouts like the old shell hooks):
   1. **Day reminder** (`pre_llm_call`). Telegram topics are long-lived and span days; the failure mode is an entry written on day 1 and nothing on day 2. It remembers (in `$HERMES_HOME/nordvault-daycheck.json`, flat `{session_id: date}`) the last local date a `vault.py log` succeeded per session and, if there is none for today, adds a short non-blocking reminder to the user turn.
   2. **False-marker rewrite** (`transform_llm_output`). If the final answer has a `📝 vault: <title>` line but no `vault.py log` succeeded since the turn started, the line is rewritten to `⚠️ vault: не записано — <title>` and the titles are stored in `$HERMES_HOME/nordvault-daycheck-pending.json`. On the next turn the plugin injects a one-time nudge to write the entry for real (cleared by that nudge or by a detected write). Turn start / last-write times are in memory only; if a turn start is unknown (gateway restarted mid-turn) nothing is rewritten. `cron` sessions are skipped.
   3. **Topic name** (`pre_llm_call`). Hermes doesn't know the Telegram topic name, so the plugin reads `sessions.title` for the session from `$HERMES_HOME/state.db` (read-only, never raises) and injects `Название этого Telegram-топика: «…»` every turn once the title is non-empty (it is auto-set after the first turn). The skill uses it in the `Источник` line.
   Topics pinned by the operator in `platforms.telegram.extra.dm_topics` (auto-rename off) use the configured name instead (needs PyYAML in Hermes' python; silently skipped otherwise). The title is queried every turn because Hermes changes it over a session's life.

   Residual risks: if Hermes neither writes nor prints a marker, only the daily reminder catches it; in a long multi-message reply only the last message is edited; during streaming the original marker may flash for a second.
6. Existing topics: `/new` is needed **only** for the SOUL.md rule (the system prompt is built once per conversation) and it **wipes that topic's conversation history** — do it only if you accept that. The day-check plugin works in all topics immediately (hot-loaded after `plugins enable`; a gateway restart is also fine). The skill appears in existing topics after the next context compaction (Hermes also announces newly installed skills on the next message).
7. Verify with a dry run:
   ```bash
   $H -z "Config check, WRITE NOTHING: name the vault rule and skill, which slug and format you would use, and would you log a Hermes-config topic?"
   ```
   Hermes should name the rule + skill, pick the right slug/format, and decline to log Hermes-config topics.
8. macOS TCC: the gateway is launched via `/usr/bin/osascript`, which needs Documents-folder access (System Settings → Privacy & Security → Files and Folders), otherwise writes to `~/Documents/NordVault` fail.

**Why not hooks.** Tried on 2026-10-14 and abandoned: (a) in Hermes `on_session_end` fires after *every* turn, not at session end, and the hooks hit Hermes' shell-hook timeouts (session-start and post-tool-use "timed out after 30s/60s"); (b) the gateway process cwd is always `~/.hermes`, so cwd/git-remote project resolution never finds a project; (c) the user talks to Hermes through Telegram DM topics (one long-lived session per topic, `session_reset: none`), not per-project.

## Install — other agents (Codex / Gemini / any harness)

See [`docs/non-claude-agents.md`](docs/non-claude-agents.md). The scripts are harness-agnostic
(stdin JSON in, event handled), so registration is the same idea everywhere — only the config
syntax and the **contract injection** differ. Non-Claude harnesses don't parse Claude's
`hookSpecificOutput.additionalContext`, so the behavioral contract must be pasted into their
always-loaded instructions (`AGENTS.md` / `GEMINI.md`). The handoff doc bundles install +
contract + verify so the whole transfer is "clone this repo into `~/.claude/hooks`, read that file".
