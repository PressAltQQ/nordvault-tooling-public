# Working with NordVault — handoff for non-Claude agents

You (Codex, Gemini CLI, or any harness that isn't Claude Code) have been pointed at this
repo to start collaborating on a NordVault-registered project. This single file is the
whole handoff: install the hooks, learn the contract, verify. README is the Claude Code (hooks) and
Hermes (skill) reference; **this** is the agent-agnostic one.

> Source of truth for the *behavioral* contract is `NordVault/_design/agent-contract.md`
> inside the vault. The condensed copy in §3 here is operational; if it ever disagrees with
> the vault file, the vault file wins.

---

## 0. What you're plugging into

NordVault tooling has two halves, and they are **not** the same job:

- **Passive collector** (the hooks + `vault.py`). Once wired into your harness it runs by
  itself: records `session_start`, sweeps git commits, and copies spec/plan/handoff
  artifacts into `NordVault/projects/<slug>/`, logging each as an event in
  `NordVault/.events.jsonl`. You do nothing for this beyond installing it.
- **Active contract** (you). The collector never writes human narrative. After a
  substantive change *you* append to the vault timeline/log and update the project page.
  See §3.

The collector is harness-agnostic: each wrapper reads a JSON event from **stdin** and only
looks at `cwd`, `session_id`, `tool_name`, `tool_input`. Nothing is Claude-specific in the
scripts themselves — only the *registration* and the *contract injection* differ per harness.

---

## 1. Get the tooling onto the machine

```bash
git clone https://github.com/PressAltQQ/nordvault-tooling-public.git ~/.claude/hooks
chmod +x ~/.claude/hooks/vault-*.sh
```

(The path `~/.claude/hooks` is just a convention — put it anywhere, but then use that
absolute path everywhere below. The wrappers reference `$HOME/.claude/hooks/vault.py`
internally, so if you relocate, also adjust the wrappers or keep them beside `vault.py`.)

Requirements on the host:
- `python3` on `PATH` (stdlib only — no pip deps).
- The vault present at `~/Documents/NordVault`, or set `VAULT_ROOT=/path/to/NordVault`.
- The project registered: `NordVault/projects/<slug>/_meta.yml` must exist and resolve from
  the repo's `cwd` / git remote. If it doesn't, the session-start hook stays silent and
  nothing collects. (Register with `python3 ~/.claude/hooks/vault.py project init <slug> --path <repo>`.)

---

## 2. Wire the three hooks into your harness

Map your harness's lifecycle events to the three wrappers (absolute paths):

| Lifecycle moment | Wrapper | Effect |
|---|---|---|
| session / conversation start | `vault-session-start.sh` | resolves slug, writes `session_start` event, emits the contract |
| after a tool call (file write / shell) | `vault-post-tool-use.sh` | collects new artifacts + commits |
| session / conversation end | `vault-stop.sh` | `git log --since` sweep for missed commits, reminds if narrative missing |

### Codex CLI

Codex reads project guidance from `AGENTS.md` and supports lifecycle hooks via its config.
Two things to do:

1. **Register the hooks** in your Codex config (point its session-start / post-tool /
   session-end hooks at the three absolute wrapper paths above). Exact key names depend on
   your Codex version — consult `codex --help` / its hooks docs; the contract is just
   "run this command, pipe the event JSON to its stdin".
2. **Inject the contract**: Codex will *not* parse Claude's `hookSpecificOutput` JSON, so
   the contract emitted by the session-start hook won't reach your context automatically.
   Paste §3 (or the full `NordVault/_design/agent-contract.md`) into the project's
   `AGENTS.md` so you actually follow it.

### Gemini CLI

1. **Register the hooks** in `~/.gemini/settings.json` (or project `.gemini/`), mapping its
   session/tool lifecycle to the three wrappers as command hooks.
2. **Inject the contract**: same caveat — Gemini won't read `hookSpecificOutput`. Put §3
   into `GEMINI.md` for the project.

### Any other harness

If it can run a **command hook that receives the event on stdin**, it works. Register the
three wrappers at the corresponding lifecycle points. Then, because only Claude Code parses
`hookSpecificOutput.additionalContext`, **manually surface the contract** (§3) through
whatever "always-loaded project instructions" mechanism the harness has.

> Why the manual step: the session-start hook prints
> `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "<contract>"}}`.
> Claude Code injects `additionalContext` into the model's context for free. Other harnesses
> just see that JSON on stdout and ignore it — so the *collector* still works, but the
> *contract* won't be in your head unless you paste it.

---

## 3. The contract — when / where / how you write to the vault

This is the part the collector can't do for you. Condensed from
`NordVault/_design/agent-contract.md`.

**When to write** — after a *substantive* change:
- a git commit (or series) touching runtime / config / infra / public interface
- a deploy / migration / restart of a production service
- an architectural or product decision ("we do X, not Y, because …") — even with no commit
- a newly discovered risk / known issue / followup

**Don't** write for: read-only exploration, reverted experiments, trivial typos, local drafts.

**Where artifacts go** (auto-collected — you just save them in the repo):
- `<repo>/docs/superpowers/specs/<YYYY-MM-DD>-<short>.md`
- `<repo>/docs/superpowers/plans/<YYYY-MM-DD>-<short>.md`
- `<repo>/docs/superpowers/handoffs/<YYYY-MM-DD>-<short>.md`

The post-tool-use hook copies these into `NordVault/projects/<slug>/` with a sha256 event.
Globs are configurable per project in `NordVault/projects/<slug>/_collect.yml`.

**What you write by hand** (the collector never does this):

1. **`NordVault/timeline/<YYYY-MM-DD>.md`** — the main entry. Create with frontmatter
   `domain: work, type: log, created: <date>` if absent. Add a section:
   ```markdown
   ## <short headline of what was done>

   project: <slug>

   <2–6 lines: what & why, links to commits/PRs/tasks. Plain language; technical refs as links at the end.>
   ```
   The `project: <slug>` line is mandatory.

2. **`NordVault/log.md`** — one append-only entry. **Prefer the command over a manual edit:**
   ```bash
   python3 ~/.claude/hooks/vault.py log --kind code \
     --title "infra: HA-standby converged" \
     --summary "promoted replica, repointed mesh DNS" \
     --pages "timeline/2026-06-15" "projects/infra/infra" \
     --sources "commit e7342a2" "plan 2026-06-12-ha-standby.md"
   ```
   It stamps today's date, appends atomically at the end, and writes a `log_entry` event —
   without reading `log.md` (cheap, order guaranteed). Backdate with `--date YYYY-MM-DD`
   (then it does a sorted insert). `--summary` repeatable; `--pages` get wrapped in `[[ ]]`
   automatically; `--kind` ∈ `ops|code|decision|incident|system|data|artifact|conversation`.

   If you edit `log.md` by hand instead: **append at the very end, in ascending date order**.
   Never prepend, never re-sort recent entries to the top — the file reads top→bottom = old→new,
   and the bottom entry must be the latest. Don't re-read the whole file to append.

3. **`NordVault/projects/<slug>/<slug>.md`** — update if applicable: "Решения и причины"
   (architectural decision; block format in `NordVault/CLAUDE.md`), "Беклог → Проблемы /
   Риски" (new followup), "Сейчас не трогать" (something frozen).

**Principles:**
- It's a **contract, not a permission** — don't ask "should I log this?", just log when a
  trigger fires.
- **User's voice** — if a decision was made in conversation, quote the user verbatim, don't
  paraphrase in third person.
- **No invented reasons** — if the why wasn't stated, write "причина не зафиксирована".
- **Every decision links** a PR/commit/task with its status (open / merged / done).
- **No bulk backfill** — don't reopen old commits to "tidy the timeline" without an explicit ask.

---

## 4. Verify it's live

```bash
# slug resolves from the repo + recent events show up
python3 ~/.claude/hooks/vault.py status

# dry-fire the session-start hook against a registered repo:
echo '{"cwd":"/abs/path/to/registered/repo","session_id":"test"}' | ~/.claude/hooks/vault-session-start.sh
#   → prints JSON with "additionalContext" containing the contract  (registered project)
#   → prints nothing                                                (unregistered cwd — expected)

# run the suite against a throwaway vault:
VAULT_ROOT=/tmp/vaulttest python3 -m pytest ~/.claude/hooks/tests/ -q
```

If `status` shows your slug and the dry-fire emits the contract, the collector is wired. The
rest — the narrative in timeline/log — is on you, per §3.
