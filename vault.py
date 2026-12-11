#!/usr/bin/env python3
"""NordVault collector — single CLI entry-point.

Subcommands:
  hook session-start   — emit session_start event, inject context
  hook post-tool-use   — collect artifacts + commits as side-effect
  hook stop            — sweep-up missed commits + remind if timeline/log narrative missing
  project init <slug>  — register a project
  backfill             — one-time migration of existing artifacts
  status               — debug current slug + last events
  log --kind .. --title .. [--summary ..]* [--pages ..] [--sources ..] [--date ..]
                       — атомарно дописать запись в КОНЕЦ log.md (ноль чтения файла,
                         порядок гарантирован). --date в прошлом → сортированная вставка.
"""
from __future__ import annotations
import argparse, json, os, sys, time, hashlib, subprocess, fnmatch, re, calendar
from pathlib import Path

HOME = Path.home()
VAULT_ROOT = Path(os.environ.get("VAULT_ROOT", str(HOME / "Documents" / "NordVault")))
JOURNAL_PATH = str(VAULT_ROOT / ".events.jsonl")
HOOKS_LOG = Path.home() / ".claude" / "hooks" / "log" / "hooks.jsonl"
PIPE_BUF = 4096  # POSIX min — гарантия атомарности O_APPEND записи такого размера
# Порог длительности сессии для проверки №3 (commit-less ops-день, hook_stop).
# Обычный ночной переход через полночь (23:50→00:05) — короткая сессия с иной
# календарной датой старта, но НЕ многодневная работа; порог отсекает такие случаи,
# требуя реальную протяжённость сессии больше половины суток.
MULTIDAY_MIN_SESSION_SECONDS = 12 * 3600

# ---------- journal ----------

def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

def _now_epoch() -> int:
    return int(time.time())

def emit_event(rec: dict) -> None:
    """Atomic append-line write. Auto-injects ts. Truncates if line >= PIPE_BUF."""
    rec = {"ts": _now_iso(), **rec}
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    encoded = line.encode("utf-8")
    if len(encoded) >= PIPE_BUF:
        # First pass: truncate known value-heavy string fields.
        for k in ("msg", "dst", "src", "stdout", "stderr"):
            if k in rec and isinstance(rec[k], str):
                rec[k] = rec[k][:200] + "...[truncated]"
        rec["_truncated"] = True
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        encoded = line.encode("utf-8")
        # If still oversized (long kind/slug, nested dicts, etc.) — emit a valid sentinel
        # record instead of writing malformed JSON. Atomicity > completeness here:
        # a tail-consumer will still parse every line.
        if len(encoded) >= PIPE_BUF:
            sentinel = {
                "ts": rec.get("ts"),
                "kind": rec.get("kind", "_oversized"),
                "_truncated": True,
                "_reason": "oversized",
            }
            line = json.dumps(sentinel, ensure_ascii=False) + "\n"
            encoded = line.encode("utf-8")
    Path(JOURNAL_PATH).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(JOURNAL_PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, encoded)
    finally:
        os.close(fd)

# ---------- yaml mini-parser (только то что нужно для _meta.yml / _collect.yml / collector.yml) ----------

def _parse_yaml(text: str) -> dict:
    """Парсер строго ограниченного формата: top-level scalar/list, без вложенных map'ов.
    Поддерживает:
        key: value
        key:
          - item1
          - item2
    """
    out: dict = {}
    cur_list: list | None = None
    cur_key: str | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith("  - ") or line.startswith("    - "):
            if cur_list is None:
                continue
            cur_list.append(line.split("- ", 1)[1].strip().strip('"').strip("'"))
            continue
        # top-level
        if ":" in line and not line.startswith(" "):
            key, _, val = line.partition(":")
            key = key.strip(); val = val.strip()
            if val:
                out[key] = val.strip('"').strip("'")
                cur_list = None; cur_key = None
            else:
                cur_list = []
                out[key] = cur_list
                cur_key = key
    return out

# ---------- projects ----------

def load_projects() -> dict[str, dict]:
    """Returns {slug: {repo_paths: [...], ...meta...}}."""
    proj_dir = VAULT_ROOT / "projects"
    if not proj_dir.is_dir():
        return {}
    out = {}
    for child in proj_dir.iterdir():
        meta = child / "_meta.yml"
        if not meta.is_file():
            continue
        data = _parse_yaml(meta.read_text(encoding="utf-8"))
        slug = data.get("slug") or child.name
        data["repo_paths"] = data.get("repo_paths") or []
        out[slug] = data
    return out

def resolve_worktree_root(path: str) -> str:
    """Если path внутри git worktree — резолвит до основного репо через --git-common-dir.
    Иначе возвращает path как есть."""
    try:
        common = subprocess.check_output(
            ["git", "-C", path, "rev-parse", "--git-common-dir"],
            stderr=subprocess.DEVNULL, text=True, timeout=5,
        ).strip()
        # common-dir = .../REPO/.git ; top = его родитель
        common_abs = os.path.realpath(os.path.join(path, common)) if not os.path.isabs(common) else common
        if common_abs.endswith("/.git"):
            return common_abs[:-5]
        return os.path.dirname(common_abs)
    except Exception:
        return path

def resolve_slug(cwd: str, projects: dict[str, dict]) -> str | None:
    """Longest-prefix match cwd против всех repo_paths во всех проектах."""
    if not cwd:
        return None
    cwd = os.path.realpath(resolve_worktree_root(cwd))
    best_slug = None
    best_len = -1
    for slug, meta in projects.items():
        for p in meta.get("repo_paths", []):
            base = os.path.realpath(p)
            if cwd == base or cwd.startswith(base + os.sep):
                if len(base) > best_len:
                    best_len = len(base); best_slug = slug
    return best_slug

DEFAULT_GLOBS = [
    "docs/superpowers/specs/**/*.md",
    "docs/superpowers/plans/**/*.md",
    "docs/superpowers/handoffs/**/*.md",
]

def cmd_project_init(slug: str, path: str | None = None) -> int:
    pdir = VAULT_ROOT / "projects" / slug
    pdir.mkdir(parents=True, exist_ok=True)
    for sub in ("specs", "plans", "handoffs"):
        (pdir / sub).mkdir(exist_ok=True)
    meta_file = pdir / "_meta.yml"
    if not meta_file.exists():
        repo_line = f"  - {path}\n" if path else "  - # add repo path here\n"
        meta_file.write_text(f"slug: {slug}\nrepo_paths:\n{repo_line}")
    collect_file = pdir / "_collect.yml"
    if not collect_file.exists():
        body = "artifact_globs:\n" + "".join(f'  - "{g}"\n' for g in DEFAULT_GLOBS)
        collect_file.write_text(body)
    emit_event({"kind": "project_init", "slug": slug, "path": path or ""})
    print(f"[vault] project '{slug}' initialised at {pdir}")
    return 0

CONTRACT_FILE = lambda: VAULT_ROOT / "_design" / "agent-contract.md"
ROUTER_CONTRACT_FILE = lambda: VAULT_ROOT / "_design" / "router-contract.md"

def load_router_paths() -> list[str]:
    """router_paths из $VAULT_ROOT/projects/_router.yml; нет файла -> []."""
    f = VAULT_ROOT / "projects" / "_router.yml"
    if not f.is_file():
        return []
    try:
        data = _parse_yaml(f.read_text(encoding="utf-8"))
    except Exception:
        return []
    raw = data.get("router_paths")
    if not isinstance(raw, list):
        return []
    out = []
    for p in raw:
        if not isinstance(p, str) or not p:
            continue
        p = os.path.expanduser(p)
        if os.path.isabs(p):
            out.append(p)
    return out

def in_router_root(cwd: str) -> bool:
    """cwd (после resolve_worktree_root) равен router_path или лежит под ним."""
    if not cwd:
        return False
    paths = load_router_paths()
    if not paths:
        return False
    cwd = os.path.realpath(resolve_worktree_root(cwd))
    for p in paths:
        base = os.path.realpath(p)
        if cwd == base or cwd.startswith(base + os.sep):
            return True
    return False

ROUTER_FALLBACK = """Правила (полный контракт `_design/router-contract.md` не найден):
- После любого содержательного ответа (не «ок», приветствие, уточнение) пиши в `timeline/<YYYY-MM-DD>.md` секцию `## заголовок` с `project: <slug>`.
- slug: тема проекта из `projects/_index.yml` -> его slug, иначе `_personal` (не угадывай проект по смежности темы). Один slug на тему сессии.
- Лог только командой: `python3 ~/.claude/hooks/vault.py log --kind conversation --slug <slug> --title ... --pages timeline/<date> --sources ...`. `--slug` всегда явный.
- Не писать пароли, токены, номера документов и карт, коды. Не писать в `data/`, `library/`, `people/`.
- В конце ответа `📝 vault: <заголовок>` только после `[vault] log appended`."""

def hook_session_start() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = {}
    cwd = payload.get("cwd") or os.getcwd()
    session_id = payload.get("session_id") or ""
    projects = load_projects()
    slug = resolve_slug(cwd, projects)
    start_epoch = int(time.time())
    route = (not slug) and in_router_root(cwd)
    if slug or route:
        emit_event({
            "kind": "session_start", "slug": slug or "", "session_id": session_id,
            "cwd": cwd, "start_epoch": start_epoch,
            **({"mode": "route"} if route else {}),
        })
        vault_root_abs = os.path.realpath(VAULT_ROOT)
        vault_line = (
            f"Vault: `{vault_root_abs}` (абсолютный путь; timeline — "
            f"`{vault_root_abs}/timeline/<YYYY-MM-DD>.md`, log — "
            f"`python3 ~/.claude/hooks/vault.py log ...`)."
        )
        # Каveat "это не ~/Documents/NordVault" вводит в заблуждение на машине, где
        # VAULT_ROOT реально И ЕСТЬ ~/Documents/NordVault (типичный Mac-дефолт) —
        # показываем её только когда это действительно другой путь (Linux-случай).
        mac_default = os.path.realpath(HOME / "Documents" / "NordVault")
        if vault_root_abs != mac_default:
            vault_line += " Не угадывай путь — на Linux это не ~/Documents/NordVault."
        if route:
            ctx_lines = ["# Vault: режим маршрутизации по теме", "", vault_line, "", "---", ""]
            rf = ROUTER_CONTRACT_FILE()
            ctx_lines.append(rf.read_text(encoding="utf-8") if rf.is_file() else ROUTER_FALLBACK)
            out = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "\n".join(ctx_lines)}}
            _write_session_env({"VAULT_MODE": "route", "VAULT_SESSION_ID": session_id, "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": cwd})
            sys.stdout.write(json.dumps(out, ensure_ascii=False))
            return 0
        ctx_lines = [f"# Активный проект: {slug}",
                     "",
                     f"Vault collector активен. События пишутся в `NordVault/.events.jsonl`.",
                     f"Артефакты (specs/plans/handoffs) копируются в `NordVault/projects/{slug}/`.",
                     vault_line]
        cf = CONTRACT_FILE()
        if cf.is_file():
            ctx_lines += ["", "---", "", cf.read_text(encoding="utf-8")]
        ctx = "\n".join(ctx_lines)
        out = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}}
        _write_session_env({"VAULT_SLUG": slug, "VAULT_SESSION_ID": session_id, "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": cwd})
        sys.stdout.write(json.dumps(out, ensure_ascii=False))
        return 0
    # no match — silent
    return 0

def _session_state_path(session_id: str) -> Path:
    d = Path.home() / ".claude" / "hooks" / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{session_id or 'unknown'}.env"

def _write_session_env(env: dict) -> None:
    sid = env.get("VAULT_SESSION_ID", "unknown")
    p = _session_state_path(sid)
    p.write_text("\n".join(f"{k}={v}" for k, v in env.items()) + "\n")

def _read_session_env(session_id: str) -> dict:
    p = _session_state_path(session_id)
    if not p.is_file():
        return {}
    out = {}
    for line in p.read_text().splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip()
    return out

# ---------- main dispatch ----------

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="vault")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_hook = sub.add_parser("hook")
    p_hook.add_argument("event", choices=["session-start", "post-tool-use", "stop"])
    p_proj = sub.add_parser("project")
    p_proj_sub = p_proj.add_subparsers(dest="proj_cmd", required=True)
    p_init = p_proj_sub.add_parser("init")
    p_init.add_argument("slug")
    p_init.add_argument("--path", default=None)
    sub.add_parser("backfill")
    sub.add_parser("status")
    p_log = sub.add_parser("log")
    p_log.add_argument("--kind", default="ops", choices=LOG_KINDS)
    p_log.add_argument("--title", required=True)
    p_log.add_argument("--summary", action="append", default=[], help="строка-буллет; можно повторять")
    p_log.add_argument("--pages", nargs="*", default=[], help="vault-пути без [[ ]] — обернутся автоматически")
    p_log.add_argument("--sources", nargs="*", default=[])
    p_log.add_argument("--date", default=None, help="YYYY-MM-DD; по умолчанию сегодня (быстрый append). Прошлая дата → сортированная вставка (бэкфилл)")
    p_log.add_argument("--slug", default=None, help="по умолчанию резолвится из cwd")
    args = parser.parse_args(argv)
    if args.cmd == "project" and args.proj_cmd == "init":
        return cmd_project_init(args.slug, args.path)
    if args.cmd == "hook":
        return {"session-start": hook_session_start, "post-tool-use": hook_post_tool_use, "stop": hook_stop}[args.event]()
    if args.cmd == "backfill":
        return cmd_backfill()
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "log":
        return cmd_log(args.kind, args.title, args.summary, args.pages, args.sources, args.date, args.slug)
    return 1

ARTIFACT_KIND_FROM_GLOB = re.compile(r"docs/superpowers/(specs|plans|handoffs)/")

def match_globs(repo_root: str, abs_path: str, globs: list[str]) -> str | None:
    repo_root = os.path.realpath(repo_root)
    abs_path = os.path.realpath(abs_path)
    if not abs_path.startswith(repo_root + os.sep):
        return None
    rel = abs_path[len(repo_root) + 1:]
    for g in globs:
        # fnmatch не понимает ** — конвертируем в regex
        # /\*\*/ → (/.*)?/  so that ** matches zero-or-more path components
        pat = re.escape(g).replace(r"/\*\*/", "/(.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", ".")
        if re.fullmatch(pat, rel):
            return rel
    return None

def _artifact_kind(rel_path: str) -> str:
    m = ARTIFACT_KIND_FROM_GLOB.search(rel_path)
    if m:
        return {"specs": "spec", "plans": "plan", "handoffs": "handoff"}[m.group(1)]
    return "other"

def _vault_dst_for(slug: str, kind: str, src_basename: str) -> Path:
    sub = {"spec": "specs", "plan": "plans", "handoff": "handoffs"}.get(kind)
    d = VAULT_ROOT / "projects" / slug / sub if sub else VAULT_ROOT / "projects" / slug
    d.mkdir(parents=True, exist_ok=True)
    return d / src_basename

def copy_artifact(src: str, dst: Path) -> str:
    data = Path(src).read_bytes()
    dst.write_bytes(data)
    return hashlib.sha256(data).hexdigest()

def _looks_like_vault_narrative_path(fp: str) -> bool:
    """True, если fp — буквально (без резолва symlink'ов; ~ раскрывается литерально
    через expanduser) вида $HOME/NordVault/... или $HOME/Documents/NordVault/..., а
    где-то дальше среди компонентов есть "timeline", "log.md" или "projects".
    Restricted намеренно: "NordVault" обязан сидеть ПРЯМО под $HOME или $HOME/Documents
    — иначе любой путь с component'ом "NordVault" где угодно (например тестовая
    фикстура tests/fixtures/NordVault/projects/...) ложно триггерил guard."""
    fp_parts = Path(os.path.expanduser(fp)).parts
    home_parts = HOME.parts
    for anchor in (home_parts + ("NordVault",), home_parts + ("Documents", "NordVault")):
        n = len(anchor)
        if fp_parts[:n] == anchor and any(q in ("timeline", "log.md", "projects") for q in fp_parts[n:]):
            return True
    return False

def _vault_path_guard_reason(fp: str) -> str | None:
    """None если всё ок. Иначе — текст для decision:block: fp ВЫГЛЯДИТ как путь
    нарратива в vault, но его realpath не резолвится внутрь реального VAULT_ROOT
    (symlink-хопы допустимы — сравнение через os.path.realpath с обеих сторон)."""
    if not _looks_like_vault_narrative_path(fp):
        return None
    real_fp = os.path.realpath(fp)
    real_root = os.path.realpath(VAULT_ROOT)
    if real_fp == real_root or real_fp.startswith(real_root + os.sep):
        return None
    return (
        f"[vault] Файл записан ВНЕ реального vault: `{fp}`"
        f"{'' if real_fp == fp else f' (resolved: `{real_fp}`)'}.\n"
        f"Реальный VAULT_ROOT на этой машине: `{real_root}`.\n"
        f"Не угадывай путь (например ~/Documents/NordVault на Linux — не тот путь) — "
        f"перенеси файл под абсолютный VAULT_ROOT выше."
    )

def _narrative_target_day(fp: str) -> str | None:
    """Если realpath(fp) — это VAULT_ROOT/timeline/<day>.md, возвращает day, иначе None."""
    real_fp = os.path.realpath(fp)
    timeline_dir = os.path.realpath(VAULT_ROOT / "timeline")
    if os.path.dirname(real_fp) != timeline_dir:
        return None
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.md", os.path.basename(real_fp))
    return m.group(1) if m else None

def _maybe_emit_narrative_event(fp: str, session_id: str) -> None:
    """Write/Edit/MultiEdit в VAULT_ROOT/timeline/<day>.md → kind=narrative событие
    (session_id, day, path). Это и есть источник истины для per-session narrative-check
    в hook_stop (см. _narrative_written_for) — log.md сюда намеренно не попадает.

    ВАЖНО (ограничение): это ловит только Write/Edit/MultiEdit. Агент по контракту
    вправе дописать таймлайн через Bash (`printf >>`, heredoc, `sed -i`, tee, python
    `open(...,'a'/'w')`) или через инструменты Codex-style харнессов (apply_patch,
    NotebookEdit) — это отдельно покрывают _bash_narrative_target_day /
    _generic_tool_narrative_day ниже.

    После round-2 review обе эвристики сузили: Bash-детектор теперь требует, чтобы
    write-оператор стоял НЕПОСРЕДСТВЕННО перед распознаваемым timeline-путём (не просто
    "оператор где-то в команде рядом с путём где-то ещё") — см. _write_tied_days; путь-
    префикс анаморен (NordVault обязан быть прямым компонентом под $HOME/$HOME/Documents/
    $VAULT_ROOT/$VAULT, не "где угодно в пути"); а generic-tool-детектор больше не ищет
    substring по всему tool_input, а работает по explicit allowlist (только apply_patch и
    NotebookEdit). Это устраняет ложные срабатывания (stderr-редиректы, чужие redirect-
    цели, текст в сообщении коммита, Agent/TodoWrite, упоминающие путь текстом), но
    остаётся best-effort текстовой эвристикой, не полноценным shell-парсером — экзотичное
    квотирование/эскейпинг, составные конструкции (`eval`, косвенные переменные,
    multi-hop pipes) могут остаться нераспознанными (false negative → падает на mtime-
    fallback ниже), и это осознанный компромисс: см. докстринг _narrative_written_for."""
    day = _narrative_target_day(fp)
    if day:
        emit_event({"kind": "narrative", "session_id": session_id, "day": day, "path": fp})

# Хотя бы один из этих префиксов обязан стоять НЕПОСРЕДСТВЕННО перед "/timeline/" (без
# произвольного wildcard-хвоста между ними) — иначе совпадение слишком неспецифично:
# любой путь под $HOME, содержащий "NordVault" или "timeline" ГДЕ УГОДНО, ложно триггерил
# (round-2 review item 4; напр. ~/projects/infra/docs/timeline/... раньше матчился, т.к.
# "~(?:/Documents)?" + lazy-wildcard матчил ЛЮБОЙ хвост пути до "/timeline/").
_TIMELINE_PREFIX_ALT = "|".join([
    r"~/(?:Documents/)?NordVault",         # ~/NordVault или ~/Documents/NordVault
    r"\$HOME/(?:Documents/)?NordVault",    # $HOME/NordVault или $HOME/Documents/NordVault
    r"\$VAULT_ROOT",                       # $VAULT_ROOT
    r"\$VAULT(?![A-Za-z0-9_])",            # $VAULT (не префикс более длинного имени вроде $VAULT_ROOT)
])
# День-слот — то, что стоит между "/timeline/" и ".md". Может быть литеральной датой ИЛИ
# shell-переменной/command-substitution (см. _classify_day_slot). Command-substitution
# ($(date +%F) и т.п.) может содержать пробелы внутри скобок — обычный "без пробелов"
# charclass обрезал бы захват на первом пробеле, так что $(...) матчится отдельной,
# более широкой альтернативой (всё, кроме закрывающей скобки).
_DAY_SLOT_CHARS = r'(?:\$\([^)]*\)|[^/\s"\'`]+)'

def _timeline_path_src() -> str:
    """Regex-источник (строка) для ОДНОГО распознаваемого timeline-пути; day — единственная
    capture-группа. Вычисляется на каждый вызов — VAULT_ROOT в тестах подменяется monkeypatch."""
    abs_root = re.escape(os.path.realpath(VAULT_ROOT))
    return rf"(?:{_TIMELINE_PREFIX_ALT}|{abs_root})/timeline/({_DAY_SLOT_CHARS})\.md"

_DAY_LITERAL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# "day-переменная": голая/фигурная shell-переменная или $(...) command-substitution, НЕ
# похожая на vault-root переменную (VAULT/VAULT_ROOT) — такая в day-слоте подозрительна
# (возможно, реально это НЕ день, а что-то другое) и намеренно НЕ считается day-переменной.
# ВАЖНО: lookahead "(?!VAULT)" — БЕЗ \b — иначе "VAULT_ROOT_something" не исключался бы
# (между "VAULT" и "_" нет word-boundary, \b там не сработал бы).
_DAY_VAR_RE = re.compile(r"^\$(?:\([^)]*\)|\{?(?!VAULT)[A-Za-z_]\w*\}?)$")

def _classify_day_slot(raw: str) -> str | None:
    """raw — сырой захват day-слота (между '/timeline/' и '.md').
    - литеральная YYYY-MM-DD → она и есть день;
    - похоже на shell-переменную/$(...) и НЕ похоже на vault-root переменную → день
      нерезолвируем без выполнения команды, консервативно считаем ТЕКУЩИЙ локальный день
      (агент почти наверняка правит сегодняшний таймлайн через переменную/date-подстановку);
    - иначе (что-то ещё — не дата, не распознанная day-переменная) → None, не засчитываем
      (ambiguous, лучше false-negative, чем ложный credit)."""
    if _DAY_LITERAL_RE.match(raw):
        return raw
    if _DAY_VAR_RE.match(raw):
        return _today_local()
    return None

def _write_tied_days(cmd: str, path_src: str) -> list[str]:
    """Ищет write-shaped конструкции, где TIMELINE-ПУТЬ ИМЕННО является целью записи (а не
    read-аргументом где-то ещё в той же команде) — редирект/tee/sed -i/python open() обязаны
    стоять НЕПОСРЕДСТВЕННО перед путём (round-2 review item 1). Возвращает дни всех найденных
    write-целей (возможно несколько — вызывающий код берёт последнюю)."""
    patterns = [
        # >> (append) или одиночный > (перезапись) — НЕ часть fd-редиректа (2>, &>) и не >>>
        rf'(?<![0-9&])>>?(?!>)\s*["\']?{path_src}',
        # tee / tee -a PATH
        rf'\btee(?:\s+-a)?\s+["\']?{path_src}',
        # sed -i[...] ... PATH (lazy — до первого совпадения пути после sed-выражения)
        rf'\bsed\s+-i\S*\s+.*?{path_src}',
        # python open(PATH, 'a'/'w')
        rf'\bopen\(\s*["\']{path_src}["\']\s*,\s*["\'][aw]["\']',
    ]
    out: list[str] = []
    for pat in patterns:
        for m in re.finditer(pat, cmd, flags=re.S):
            day = _classify_day_slot(m.group(1))
            if day:
                out.append(day)
    return out

_CD_VAULT_ROOT_RE = "|".join([
    r"~/(?:Documents/)?NordVault",
    r"\$VAULT_ROOT",
])

def _bash_relative_timeline_day(cmd: str, cwd: str) -> str | None:
    """Item 3b (round-2 review): относительная форма "timeline/<day>.md" (БЕЗ NordVault-
    префикса в самом пути) засчитывается ТОЛЬКО если (i) payload cwd реально резолвится
    внутрь реального VAULT_ROOT, ИЛИ (ii) команда содержит "cd <vault-path>" РАНЬШЕ по
    тексту, где vault-path — один из распознаваемых видов (~/NordVault, $VAULT_ROOT или
    абсолютный realpath(VAULT_ROOT)). Консервативно: без одного из этих двух сигналов
    голое "timeline/<day>.md" ничего не доказывает (могло быть где угодно на диске)."""
    if not cmd:
        return None
    try:
        path_src = rf"timeline/({_DAY_SLOT_CHARS})\.md"
        days = _write_tied_days(cmd, r"\b" + path_src)
        if not days:
            return None
        day = days[-1]
        cwd_ok = False
        if cwd:
            try:
                real_cwd = os.path.realpath(cwd)
                real_root = os.path.realpath(VAULT_ROOT)
                cwd_ok = real_cwd == real_root or real_cwd.startswith(real_root + os.sep)
            except Exception:
                cwd_ok = False
        if cwd_ok:
            return day
        abs_root = re.escape(os.path.realpath(VAULT_ROOT))
        cd_pat = rf"\bcd\s+(?:{_CD_VAULT_ROOT_RE}|{abs_root})(?:/\S*)?(?=\s|&&|;|$)"
        if re.search(cd_pat, cmd):
            return day
        return None
    except Exception:
        return None

def _bash_narrative_target_day(cmd: str, cwd: str = "") -> str | None:
    """Best-effort эвристика: Bash-команда пишет в VAULT_ROOT/timeline/<day>.md.
    1) Сначала ищем write-tied совпадение по РАСПОЗНАВАЕМОМУ (anchored) префиксу пути
       (см. _TIMELINE_PREFIX_ALT / _write_tied_days) — оператор записи обязан стоять
       НЕПОСРЕДСТВЕННО перед путём, иначе это не запись, а простое упоминание/чтение.
    2) Если ничего не найдено — фолбэк на относительную форму "timeline/<day>.md" при
       наличии cwd-внутри-vault или явного "cd <vault-path>" (см. _bash_relative_timeline_day)."""
    if not cmd:
        return None
    try:
        days = _write_tied_days(cmd, _timeline_path_src())
        if days:
            return days[-1]
    except Exception:
        return None
    return _bash_relative_timeline_day(cmd, cwd)

def _apply_patch_narrative_day(tool_input: dict) -> str | None:
    """apply_patch (Codex-style харнессы): парсим patch-заголовки "*** Update File: PATH"
    / "*** Add File: PATH" — засчитываем ТОЛЬКО если PATH матчит распознаваемый timeline-
    путь (round-2 review item 2: раньше любой substring-мэтч по всему tool_input считался
    записью — слишком широко)."""
    try:
        patch_text = tool_input.get("patch")
        if not isinstance(patch_text, str):
            return None
        timeline_re = re.compile(_timeline_path_src())
        for m in re.finditer(r"(?m)^\*\*\* (?:Update|Add) File:\s*(.+?)\s*$", patch_text):
            tm = timeline_re.search(m.group(1))
            if tm:
                day = _classify_day_slot(tm.group(1))
                if day:
                    return day
        return None
    except Exception:
        return None

def _notebook_edit_narrative_day(tool_input: dict) -> str | None:
    """NotebookEdit: единственное релевантное поле пути — notebook_path (см. официальную
    схему инструмента). Переиспользуем точный realpath-based _narrative_target_day, как и
    Write/Edit/MultiEdit — здесь путь абсолютный по контракту инструмента, эвристика
    day-слота (переменные/command-substitution) не нужна."""
    try:
        fp = tool_input.get("notebook_path")
        if not fp or not isinstance(fp, str):
            return None
        return _narrative_target_day(fp)
    except Exception:
        return None

def _generic_tool_narrative_day(tool: str, tool_input: dict) -> str | None:
    """EXPLICIT ALLOWLIST (round-2 review item 2) вместо generic substring-поиска по всему
    сериализованному tool_input — тот подход ложно засчитывал инструменты вроде Agent
    (промпт текстом УПОМИНАЕТ путь) или TodoWrite (todo текстом упоминает путь), хотя они
    ничего никуда не пишут. Только реальные write-инструменты вне Write/Edit/MultiEdit/Bash:
      - apply_patch — парсинг patch-заголовков (см. _apply_patch_narrative_day);
      - NotebookEdit — поле notebook_path (см. _notebook_edit_narrative_day).
    Любой другой инструмент (включая Agent/TodoWrite) → None, без исключений."""
    if tool == "apply_patch":
        return _apply_patch_narrative_day(tool_input)
    if tool == "NotebookEdit":
        return _notebook_edit_narrative_day(tool_input)
    return None

def hook_post_tool_use() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    tool = payload.get("tool_name") or ""
    cwd = payload.get("cwd") or os.getcwd()
    session_id = payload.get("session_id") or ""
    if tool in ("Write", "Edit", "MultiEdit"):
        try:
            fp = (payload.get("tool_input") or {}).get("file_path")
            if fp:
                if not os.path.isabs(fp):
                    fp = os.path.join(cwd, fp)
                    payload.setdefault("tool_input", {})["file_path"] = fp
                _maybe_emit_narrative_event(fp, session_id)
                reason = _vault_path_guard_reason(fp)
                if reason:
                    print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
        except Exception:
            pass
    elif tool == "Bash":
        try:
            cmd = (payload.get("tool_input") or {}).get("command") or ""
            day = _bash_narrative_target_day(cmd, cwd)
            if day:
                emit_event({"kind": "narrative", "session_id": session_id, "day": day,
                            "path": "<bash>", "source": "bash"})
        except Exception:
            pass
    else:
        try:
            day = _generic_tool_narrative_day(tool, payload.get("tool_input") or {})
            if day:
                emit_event({"kind": "narrative", "session_id": session_id, "day": day,
                            "path": f"<{tool}>", "source": tool.lower()})
        except Exception:
            pass
    projects = load_projects()
    slug = resolve_slug(cwd, projects)
    if not slug:
        return 0
    if tool in ("Write", "Edit", "MultiEdit"):
        _collect_artifact(payload, slug, projects[slug], session_id, cwd)
    elif tool == "Bash":
        _collect_commit(payload, slug, projects[slug], session_id, cwd)
    return 0

def _git_toplevel(path: str) -> str | None:
    """Фактический git-toplevel path (в отличие от resolve_worktree_root — НЕ резолвит
    worktree до основного репо, возвращает сам worktree). Возвращает None, если git
    недоступен / path не git-репо / вызов не уложился в timeout — вызывающий код сам
    решает, к чему фолбэчиться (см. _collect_artifact)."""
    try:
        out = subprocess.check_output(
            ["git", "-C", path, "rev-parse", "--show-toplevel"],
            stderr=subprocess.DEVNULL, text=True, timeout=5,
        ).strip()
        return out or None
    except Exception:
        return None

def _collect_artifact(payload: dict, slug: str, meta: dict, session_id: str, cwd: str) -> None:
    fp = (payload.get("tool_input") or {}).get("file_path")
    if not fp:
        return
    # Глоб-матчинг — относительно ФАКТИЧЕСКОГО git-toplevel cwd. slug уже резолвлен
    # (resolve_slug мапит worktree → main-репо через resolve_worktree_root — это
    # верно для атрибуции проекта), но использовать тот же main-repo путь как базу
    # для match_globs — баг: fp лежит внутри WORKTREE, а не внутри main-repo пути,
    # так что match_globs(main_repo, fp, ...) всегда отбраковывал артефакты, написанные
    # внутри worktree. База для glob'ов обязана быть реальным toplevel cwd.
    glob_base = _git_toplevel(cwd) or _matched_repo_path(meta, cwd) or cwd
    collect_yml = VAULT_ROOT / "projects" / slug / "_collect.yml"
    globs = DEFAULT_GLOBS
    if collect_yml.is_file():
        data = _parse_yaml(collect_yml.read_text())
        globs = data.get("artifact_globs") or DEFAULT_GLOBS
    rel = match_globs(glob_base, fp, globs)
    if not rel:
        return
    kind = _artifact_kind(rel)
    dst = _vault_dst_for(slug, kind, os.path.basename(fp))
    sha = copy_artifact(fp, dst)
    emit_event({
        "kind": "artifact", "artifact_kind": kind, "slug": slug,
        "session_id": session_id, "src": fp, "dst": str(dst), "sha256": sha,
    })

def _matched_repo_path(meta: dict, cwd: str) -> str | None:
    cwd_real = os.path.realpath(resolve_worktree_root(cwd))
    best = None; best_len = -1
    for p in meta.get("repo_paths", []):
        base = os.path.realpath(p)
        if cwd_real == base or cwd_real.startswith(base + os.sep):
            if len(base) > best_len:
                best_len = len(base); best = base
    return best

GIT_COMMIT_RE = re.compile(r"\bgit\s+commit\b")
COMMIT_SHA_RE = re.compile(r"^\[\S+\s+([0-9a-f]{7,40})\]", re.M)

def _collect_commit(payload: dict, slug: str, meta: dict, session_id: str, cwd: str) -> None:
    cmd = (payload.get("tool_input") or {}).get("command") or ""
    if not GIT_COMMIT_RE.search(cmd):
        return
    repo_root = _matched_repo_path(meta, cwd)
    if not repo_root:
        return
    # git log -1 обязан идти по РЕАЛЬНОМУ worktree cwd, а не repo_root (main-repo путь):
    # repo_root — это только атрибуция проекта (slug), сам коммит мог случиться внутри
    # git worktree, чей HEAD отличается от HEAD основного репо. Атрибуция (slug, emitted
    # "cwd") не меняется — меняется только рабочая директория git-вызова.
    git_cwd = _git_toplevel(cwd) or repo_root
    # Получить точный SHA: сначала пробуем git log -1; fallback на парсинг stdout
    sha = ""; msg = ""
    try:
        out = subprocess.check_output(
            ["git", "-C", git_cwd, "log", "-1", "--format=%H%n%s"],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).strip().split("\n", 1)
        sha = out[0] if out else ""
        msg = out[1] if len(out) > 1 else ""
    except Exception:
        pass
    if not sha:
        stdout = (payload.get("tool_response") or {}).get("stdout") or ""
        m = COMMIT_SHA_RE.search(stdout)
        if m:
            sha = m.group(1)
    if not sha or _sha_already_logged(sha, slug):
        return
    emit_event({
        "kind": "commit", "slug": slug, "session_id": session_id,
        "sha": sha, "msg": msg, "cwd": repo_root, "source": "post_tool_use",
    })

def _sha_already_logged(sha: str, slug: str) -> bool:
    """Linear scan последних N строк journal (cheap, журнал короткий)."""
    p = Path(JOURNAL_PATH)
    if not p.is_file():
        return False
    try:
        for line in p.read_text(encoding="utf-8").splitlines()[-2000:]:
            if "commit" in line and sha in line and slug in line:
                return True
    except Exception:
        pass
    return False

def _session_loggable(sid: str, slug: str) -> list[dict]:
    """Commit/artifact события этой сессии — то, что по контракту требует нарратива."""
    p = Path(JOURNAL_PATH)
    if not p.is_file() or not sid:
        return []
    out: list[dict] = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines()[-2000:]:
            if sid not in line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("session_id") == sid and rec.get("kind") in ("commit", "artifact"):
                out.append(rec)
    except Exception:
        pass
    return out

def _local_day_from_ts(ts) -> str:
    """UTC ISO-8601 ('YYYY-MM-DDTHH:MM:SSZ') → локальная календарная дата.
    Устойчив к мусору/отсутствию ts — фолбэк на _today_local() (срез строки ts[:10]
    мажет ±1 день около полуночи, поэтому нужна явная UTC→local конверсия)."""
    if isinstance(ts, str):
        try:
            t = time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")
            epoch = calendar.timegm(t)
            return time.strftime("%Y-%m-%d", time.localtime(epoch))
        except Exception:
            pass
    return _today_local()

def _narrative_events_for_day(day: str) -> list[dict]:
    """Все kind=narrative события журнала (любой сессии) за конкретный day."""
    p = Path(JOURNAL_PATH)
    if not p.is_file():
        return []
    out: list[dict] = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines()[-2000:]:
            if day not in line or "narrative" not in line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("kind") == "narrative" and rec.get("day") == day:
                out.append(rec)
    except Exception:
        pass
    return out

def _narrative_written_for(day: str, since_epoch: int, session_id: str | None = None) -> bool:
    """True, если нарратив за day считается записанным ДЛЯ ЭТОЙ СЕССИИ.
    Источник истины — kind=narrative события в журнале, эмитятся PostToolUse тремя путями:
      - Write/Edit/MultiEdit в timeline/<day>.md (см. _maybe_emit_narrative_event) — точное
        обнаружение через file_path;
      - Bash-команда, где write-оператор ПРИВЯЗАН НЕПОСРЕДСТВЕННО к распознаваемому
        timeline-пути (см. _bash_narrative_target_day / _write_tied_days) — `>>`/одиночный
        `>` (не fd-редирект вроде `2>`/`&>`), `tee`/`tee -a`, `sed -i`, python
        `open(...,'a'/'w')', требующие, чтобы оператор стоял ПРЯМО ПЕРЕД путём (не просто
        где-то в той же команде — это и было round-2 review багом: `cat X 2>/dev/null`,
        `grep X > /tmp/y`, упоминание пути в тексте commit-сообщения и т.п. раньше ложно
        засчитывались). Путь-префикс анкорен (NordVault обязан быть прямым компонентом
        под $HOME/$HOME/Documents/$VAULT_ROOT/$VAULT/реальным VAULT_ROOT, не "где угодно в
        пути"). День-слот может быть литеральной YYYY-MM-DD ИЛИ shell-переменной/command-
        substitution (`$D`, `${D}`, `$(date +%F)`) — нерезолвируемый день консервативно
        засчитывается как ТЕКУЩИЙ локальный день (_classify_day_slot); относительная форма
        `timeline/<day>.md` без NordVault-префикса засчитывается только при cwd внутри
        vault или явном `cd <vault-path>` раньше в команде (_bash_relative_timeline_day).
        Остаётся best-effort текстовой эвристикой, не shell-парсером: экзотичное
        квотирование/эскейпинг, `eval`, косвенные переменные и подобные конструкции могут
        остаться нераспознанными (ложноотрицательно — падает на mtime-fallback ниже);
      - explicit allowlist из НЕ Write/Edit/MultiEdit/Bash-инструментов (см.
        _generic_tool_narrative_day) — ТОЛЬКО apply_patch (парсинг `*** Update File:`/
        `*** Add File:` заголовков патча) и NotebookEdit (поле `notebook_path`). Любой
        другой инструмент (включая Agent, TodoWrite — раньше ложно засчитывались, если их
        tool_input текстом УПОМИНАЛ путь) даёт None, без исключений.
    С учётом этого:
      - есть событие (любым из трёх путей) с этим session_id за day → True;
      - события за day есть, но ни одно не от этой session_id → False. Это и был
        баг: чужая сессия трогала файл (обновляя mtime), а эта считала нарратив
        записанным без единой своей строчки — mtime-only fallback тут НЕ применяется;
      - событий за day вообще нет (эвристики выше не распознали способ записи —
        например правка через ещё не покрытый инструмент, или non-Claude агент,
        чей харнесс вовсе не шлёт PostToolUse) → fallback на старую mtime-проверку
        (backward compat) — ЛЮБАЯ сессия, чей старт раньше mtime файла, считается
        отписавшейся; это тот самый компромисс, ради которого существовал баг до
        введения per-session событий, и он остаётся терпимым только как fallback
        последней инстанции, когда событийных данных нет вообще.
    log.md сюда намеренно не входит — контракт требует записи именно в timeline
    (log.md-only не засчитывается за нарратив ни в одной из веток)."""
    events = _narrative_events_for_day(day)
    if events:
        return bool(session_id) and any(e.get("session_id") == session_id for e in events)
    f = VAULT_ROOT / "timeline" / f"{day}.md"
    try:
        return f.is_file() and int(f.stat().st_mtime) >= since_epoch
    except Exception:
        return False

def _file_touched_since(f: Path, start_epoch: int) -> bool:
    try:
        return f.is_file() and int(f.stat().st_mtime) >= start_epoch
    except Exception:
        return False

def _log_out_of_order(log_md: Path) -> bool:
    """True, если даты заголовков `## [YYYY-MM-DD]` в log.md не по возрастанию.
    Равные даты допустимы (несколько записей за день)."""
    try:
        dates = re.findall(r"(?m)^## \[(\d{4}-\d{2}-\d{2})\]", log_md.read_text(encoding="utf-8"))
    except Exception:
        return False
    return dates != sorted(dates)

def hook_stop() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = {}
    if payload.get("stop_hook_active"):
        return 0
    sid = payload.get("session_id") or ""
    env = _read_session_env(sid)
    if not env:
        return 0
    slug = env.get("VAULT_SLUG"); start_epoch = env.get("VAULT_START_EPOCH"); cwd = env.get("VAULT_CWD")
    if not slug or not start_epoch:
        return 0
    projects = load_projects()
    meta = projects.get(slug) or {}
    # все cwd-варианты этого slug — sweep по каждому
    repo_paths = list(meta.get("repo_paths", []))
    if cwd and cwd not in repo_paths:
        repo_paths.append(cwd)
    for repo_root in repo_paths:
        if not (Path(repo_root) / ".git").exists():
            continue
        try:
            out = subprocess.check_output(
                ["git", "-C", repo_root, "log", f"--since=@{start_epoch}", "--format=%H%n%ct%n%s%n--"],
                text=True, stderr=subprocess.DEVNULL, timeout=5,
            )
        except Exception:
            continue
        for chunk in out.split("--\n"):
            chunk = chunk.strip()
            if not chunk:
                continue
            parts = chunk.split("\n", 2)
            sha = parts[0] if parts else ""
            ct_str = parts[1] if len(parts) > 1 else ""
            msg = parts[2] if len(parts) > 2 else ""
            if _sha_already_logged(sha, slug):
                continue
            rec = {
                "kind": "commit", "slug": slug, "session_id": sid,
                "sha": sha, "msg": msg, "cwd": repo_root, "source": "stop_sweep",
            }
            try:
                rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ct_str)))
            except (TypeError, ValueError):
                pass  # битое/отсутствующее %ct — emit_event проставит _now_iso() как есть
            emit_event(rec)
    try:
        se = int(start_epoch)
    except (TypeError, ValueError):
        return 0
    reminders: list[str] = []
    vault_root_abs = os.path.realpath(VAULT_ROOT)
    no_dup_hint = ("Если ты уже дописал запись через Bash/другой инструмент — "
                   "просто заверши ещё раз, не дублируй секцию.")
    # 1. были содержательные изменения, но нарратив не записан за день последнего события
    loggable = _session_loggable(sid, slug)
    latest_day = None
    if loggable:
        latest = max(loggable, key=lambda r: r.get("ts") if isinstance(r.get("ts"), str) else "")
        latest_day = _local_day_from_ts(latest.get("ts"))
    if loggable and not _narrative_written_for(latest_day, se, sid):
        commits = [r for r in loggable if r.get("kind") == "commit"]
        arts = [r for r in loggable if r.get("kind") == "artifact"]
        bits = [f"  - commit {r.get('sha', '')[:12]} {r.get('msg', '')}".rstrip() for r in commits[:6]]
        bits += [f"  - {r.get('artifact_kind', 'artifact')}: {os.path.basename(r.get('src', ''))}" for r in arts[:6]]
        reminders.append(
            f"[vault] В этой сессии (проект `{slug}`) были содержательные изменения, "
            f"но записи в timeline/log так и нет (контракт `_design/agent-contract.md`).\n"
            f"Зафиксировано в журнале:\n" + "\n".join(bits) + "\n"
            f"Прежде чем закончить — добавь запись в `{vault_root_abs}/timeline/{latest_day}.md` "
            f"и короткую строку в `{vault_root_abs}/log.md` по факту изменений "
            f"(голос пользователя дословно, без выдуманных причин). "
            f"Если логировать тут нечего — просто заверши ещё раз, напоминание не повторится. "
            f"{no_dup_hint}"
        )
    # 1b. многодневная сессия: за сегодня был commit-less ops-день (правки на удалённых
    # хостах и т.п.), который проверка №1 не видит — session_id-фильтр _session_loggable
    # ловит коммиты только того же дня, что и последнее событие. Дедуп с проверкой №1:
    # если latest_day уже указывает на сегодня, второе напоминание про тот же день не нужно.
    today = _today_local()
    start_day = time.strftime("%Y-%m-%d", time.localtime(se))
    if (loggable and start_day != today and latest_day != today
            and (_now_epoch() - se) > MULTIDAY_MIN_SESSION_SECONDS
            and not _narrative_written_for(today, se, sid)):
        reminders.append(
            f"[vault] Эта сессия идёт не первый день (проект `{slug}`), а за СЕГОДНЯ "
            f"({today}) записи в `{vault_root_abs}/timeline/{today}.md` нет.\n"
            f"Если сегодня по этому проекту велась работа (в т.ч. без коммитов — правки "
            f"на удалённых хостах и т.п.) — добавь запись в timeline за сегодня и строку "
            f"в `{vault_root_abs}/log.md`. "
            f"Если сегодня работы не было — просто заверши ещё раз, это напоминание "
            f"не блокирует повторное завершение. "
            f"{no_dup_hint}"
        )
    # 2. log.md тронут в этой сессии, но порядок дат съехал (новое не в конце)
    log_md = VAULT_ROOT / "log.md"
    if _file_touched_since(log_md, se) and _log_out_of_order(log_md):
        reminders.append(
            "[vault] Порядок в `log.md` съехал: записи обязаны идти строго по возрастанию даты, "
            "новое — всегда в КОНЕЦ файла, никогда не в начало (это не changelog). "
            "Перенеси свежую запись в конец файла. Заверши ещё раз — напоминание не повторится."
        )
    if reminders:
        print(json.dumps({"decision": "block", "reason": "\n\n".join(reminders)}, ensure_ascii=False))
    return 0

LOG_KINDS = ["ops", "code", "decision", "incident", "system", "data", "artifact", "conversation"]

def _today_local() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())

def _build_log_block(date: str, kind: str, title: str, summaries: list[str],
                     pages: list[str], sources: list[str]) -> str:
    lines = [f"## [{date}] {kind} | {title}"]
    for s in summaries:
        lines.append(f"- {s}")
    if pages:
        lines.append("- pages touched: " + ", ".join(f"[[{p}]]" for p in pages))
    if sources:
        lines.append("- sources: " + ", ".join(sources))
    return "\n".join(lines) + "\n"

def _append_log_atomic(log_md: Path, block: str) -> None:
    """Атомарный O_APPEND в конец. Ноль чтения контента — только peek 2 байт на отбивку."""
    prefix = ""
    if log_md.exists() and log_md.stat().st_size > 0:
        size = log_md.stat().st_size
        with open(log_md, "rb") as f:
            f.seek(-min(2, size), os.SEEK_END)
            tail = f.read()
        prefix = "" if tail.endswith(b"\n\n") else ("\n" if tail.endswith(b"\n") else "\n\n")
    data = (prefix + block).encode("utf-8")
    fd = os.open(str(log_md), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        while data:
            data = data[os.write(fd, data):]
    finally:
        os.close(fd)

def _insert_log_sorted(log_md: Path, block: str) -> None:
    """Бэкфилл задним числом: читает файл, вставляет с пересортировкой по дате.
    Crash-safe: пишет в temp и os.replace (НИКОГДА не open('w') по живому файлу)."""
    text = log_md.read_text(encoding="utf-8") if log_md.exists() else "# Log\n\n"
    m = re.search(r"(?m)^## \[\d{4}-\d{2}-\d{2}\]", text)
    preamble = text[:m.start()] if m else (text if text.strip() else "# Log\n\n")
    body = text[m.start():] if m else ""
    parts = [p.strip() for p in re.split(r"(?m)(?=^## \[\d{4}-\d{2}-\d{2}\])", body) if p.strip()]
    parts.append(block.strip())
    keyf = lambda p: re.match(r"## \[(\d{4}-\d{2}-\d{2})\]", p).group(1)
    parts.sort(key=keyf)  # stable: равные даты сохраняют порядок появления
    new = preamble.rstrip("\n") + "\n\n" + "\n\n".join(parts) + "\n"
    tmp = log_md.with_name(log_md.name + ".tmp")
    tmp.write_text(new, encoding="utf-8")
    os.replace(str(tmp), str(log_md))

def cmd_log(kind: str, title: str, summaries: list[str], pages: list[str],
            sources: list[str], date: str | None, slug: str | None) -> int:
    use_date = date or _today_local()
    ok = re.fullmatch(r"\d{4}-\d{2}-\d{2}", use_date) is not None
    if ok:
        try:
            time.strptime(use_date, "%Y-%m-%d")   # реальная календарная валидность (месяц/день)
        except ValueError:
            ok = False
    if not ok:
        print(f"[vault] bad --date '{use_date}' (нужен валидный YYYY-MM-DD)", file=sys.stderr)
        return 2
    if slug is None:
        slug = resolve_slug(os.getcwd(), load_projects())
        if not slug and in_router_root(os.getcwd()):
            print("[vault] режим route: укажи --slug (проект из _index.yml или _personal)", file=sys.stderr)
            return 2
    block = _build_log_block(use_date, kind, title, summaries, pages, sources)
    log_md = VAULT_ROOT / "log.md"
    if date is None:
        _append_log_atomic(log_md, block)        # fast path: сегодня, ноль чтения
        mode = "appended"
    else:
        _insert_log_sorted(log_md, block)         # backfill: сортированная вставка
        mode = "inserted(sorted)"
    emit_event({"kind": "log_entry", "slug": slug or "", "log_date": use_date,
                "log_kind": kind, "title": title})
    print(f"[vault] log {mode}: [{use_date}] {kind} | {title}")
    return 0

def cmd_status() -> int:
    print(f"VAULT_ROOT = {VAULT_ROOT}")
    print(f"JOURNAL = {JOURNAL_PATH}")
    print("Projects:")
    for slug, meta in load_projects().items():
        print(f"  - {slug}: {meta.get('repo_paths')}")
    p = Path(JOURNAL_PATH)
    if p.is_file():
        print("\nLast 10 events:")
        for line in p.read_text().splitlines()[-10:]:
            print("  " + line)
    return 0


def cmd_backfill() -> int:
    for slug, meta in load_projects().items():
        collect_yml = VAULT_ROOT / "projects" / slug / "_collect.yml"
        globs = DEFAULT_GLOBS
        if collect_yml.is_file():
            data = _parse_yaml(collect_yml.read_text())
            globs = data.get("artifact_globs") or DEFAULT_GLOBS
        for repo_root in meta.get("repo_paths", []):
            if not Path(repo_root).is_dir():
                continue
            for root, _dirs, files in os.walk(repo_root):
                for f in files:
                    abs_path = os.path.join(root, f)
                    rel = match_globs(repo_root, abs_path, globs)
                    if not rel:
                        continue
                    kind = _artifact_kind(rel)
                    dst = _vault_dst_for(slug, kind, os.path.basename(abs_path))
                    if dst.exists():
                        continue  # idempotent
                    sha = copy_artifact(abs_path, dst)
                    mt = int(os.path.getmtime(abs_path))
                    emit_event({
                        "kind": "artifact", "artifact_kind": kind, "slug": slug,
                        "src": abs_path, "dst": str(dst), "sha256": sha,
                        "mtime": mt, "source": "backfill",
                    })
    print("[vault] backfill done")
    return 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
