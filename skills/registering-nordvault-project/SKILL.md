---
name: registering-nordvault-project
description: Use when adding a new project to a personal Obsidian "NordVault" ($VAULT_ROOT — on Mac ~/Documents/NordVault, on Linux ~/NordVault) — creating a projects/<slug>/ entry, its passport page, registering it in _index.yml so the vault hook can resolve it from cwd/git remote. Triggers — "register/add a project in the vault/NordVault", "new project page", "set up project in NordVault".
---

# Registering a NordVault project

## Overview

NordVault (`$VAULT_ROOT` — on Mac `~/Documents/NordVault`, on Linux `~/NordVault`; **не угадывай путь**, резолвится из env `VAULT_ROOT` или из абсолютного пути, который SessionStart-хук выводит в контекст) is a Personal Hub Obsidian vault. Registering a project means three things must end up consistent: (1) the on-disk `projects/<slug>/` scaffold the **vault hook** uses to resolve the active project, (2) the human registry `_index.yml` + `index.md`, and (3) the project "passport" page.

**Core insight: a first-party scaffolder already does the mechanical files. Your job is the judgment the scaffolder can't do.** Don't hand-build `_meta.yml`/`_collect.yml`/dirs — run the tool, then fix what it can't know.

`VAULT_ROOT` overrides the vault path (env). For any test/dry-run, set `VAULT_ROOT=/tmp/vaulttest` so you never touch the live vault.

## How resolution actually works (so you register the right thing)

- The hook `~/.claude/hooks/vault.py` reads **per-project `_meta.yml`** (`repo_paths`), NOT `_index.yml`, at runtime. It picks the active project by **longest-prefix match of cwd against every `repo_paths`** across all projects. So `_meta.yml repo_paths` MUST contain the real local repo path(s), or the project never resolves.
- `_index.yml` is the human/registry source of truth (`code`, `page`, `git_remotes`, `local_paths`). Keep `local_paths` == `_meta.yml repo_paths`.
- `_collect.yml artifact_globs` decide which repo files get copied into `projects/<slug>/{specs,plans,handoffs}/`. Globs **vary per repo** (see below).

## Procedure

Run each as a TodoWrite item.

1. **Confirm the repo path exists and read its real remotes.** `ls <repo>` and `git -C <repo> remote -v`. Use the actual `org/name` from git — never trust a remote handed to you in chat without verifying. A project can have multiple repos (e.g. my-project + my-project-bot) — register all of them.

2. **Pick a unique CODE.** 2–4 uppercase letters. **Grep existing codes first** and avoid collisions: `grep "code:" $VAULT_ROOT/projects/_index.yml`. Existing: e.g. PRJ, INF, TEL. Mnemonic of the slug; if the obvious one collides (e.g. STG taken by work-strategy), pick another.

3. **Scaffold with the tool** — creates `projects/<slug>/{specs,plans,handoffs}`, a starter `_meta.yml`, and a default `_collect.yml`:
   ```bash
   python3 ~/.claude/hooks/vault.py project init <slug> --path <repo-abs-path>
   ```

4. **Fix `_collect.yml` to match the REAL repo docs layout.** The tool defaults to `docs/superpowers/specs|plans|handoffs/**/*.md`. But repos differ — my-project-bot uses `docs/superflow/...`; work-strategy adds custom file globs (`strategy.md`, `strategy_slides.md`). Look at the repo (`find <repo>/docs -maxdepth 2 -type d`) and set globs to what's actually there. Wrong globs = artifacts never collected (silent).

5. **Fix `_meta.yml` `repo_paths`** if the project has more than one repo — the tool only adds the `--path` one. Add the rest.

6. **Add the `_index.yml` entry** (the tool does NOT touch it). Match existing shape:
   ```yaml
     <slug>:
       code: <CODE>
       page: projects/<slug>/<slug>.md
       git_remotes:            # omit the key entirely if the repo has no remote
         - github.com:Org/Repo
       local_paths:
         - <repo-abs-path>     # mirror every _meta.yml repo_path
   ```

7. **Add a line to `index.md`** under `## Projects`:
   `- [[projects/<slug>/<slug>]] — <one-line description; current status>`

8. **Write the passport page** `projects/<slug>/<slug>.md`. This is the one file requiring real thought — see below.

9. **Log it (tool, log.md only):**
   ```bash
   python3 ~/.claude/hooks/vault.py log --kind system \
     --title "<slug>: проект зарегистрирован в vault" \
     --summary "создан паспорт и запись в _index.yml (code <CODE>)" \
     --pages "projects/<slug>/<slug>" "projects/_index" "index.md" \
     --sources "запрос Михаила (<YYYY-MM-DD>)"
   ```

10. **Write the timeline entry** `timeline/<YYYY-MM-DD>.md` (the log tool does NOT do this). Each section after `## <heading>` MUST contain a `project: <slug>` line — the hook reminds you on Stop if log+timeline are missing after vault edits.

## The passport page

`projects/<slug>/<slug>.md` is the project's "паспорт". The **authoritative template and hard rules live in `NordVault/CLAUDE.md` → "Шаблон страницы проекта"** — read it; don't reinvent the headings. Skeleton:

```markdown
---
domain: work | personal | health     # REQUIRED
type: project
created: <YYYY-MM-DD>                  # no `updated:` field — git provides that
tags: [...]
---

# <slug>

<2–4 lines: what it is and why>

## Возможности
## Как использовать
## Структура
### Инфраструктура
### Репозитории
### Структура проекта
## Текущее состояние
## Последняя активность
## Беклог
### Проблемы / Риски
### Планы
## Открытые вопросы
## Связи
## Решения и причины
```

Hard rules from CLAUDE.md: never invent reasons (no "вероятно, чтобы…" — if a reason wasn't stated, omit it or write "причина не зафиксирована"); every decision links a PR/задача + its status; "Последняя активность"/"Беклог" in non-technical language; no `updated:` field; status in "Беклог → Планы" only for in-progress items. **If you haven't studied the repo yet, write a stub** and mark unknown sections `_(надо уточнить)_` — don't fabricate capabilities.

## Common mistakes

| Mistake | Fix |
|---|---|
| Hand-writing `_meta.yml`/`_collect.yml`/dirs | Run `vault.py project init` — it scaffolds them |
| Copying default `superpowers` globs blindly | Inspect repo `docs/`; some use `superflow` or custom globs |
| Trusting a chat-supplied git remote | `git -C <repo> remote -v` — verify, register all repos |
| Reusing an existing CODE | Grep `_index.yml` codes first; keep unique |
| `_meta.yml repo_paths` ≠ `_index.yml local_paths` | Keep them mirrored — hook reads `_meta.yml`, humans read `_index.yml` |
| Skipping the timeline entry | `vault.py log` writes only log.md; write `timeline/<date>.md` too (with `project:` line) |
| "NordVault isn't a git repo" / adding git steps | It is, but sync is handled separately — registration needs no git commit |
| Inventing project capabilities | Stub unknown sections as `_(надо уточнить)_` |
