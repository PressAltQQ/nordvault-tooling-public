"""nordvault-daycheck: day-granularity vault reminder for long-lived Hermes sessions.

A Telegram topic can span days. If an entry was written on day 1 and nothing on
day 2, this plugin injects a short reminder into the user turn. Non-blocking,
no network. Also: rewrites a false "📝 vault: <title>" marker (no vault write
happened in the turn) and injects the real Telegram topic name (read-only lookup
of sessions.title in $HERMES_HOME/state.db).
"""
import datetime
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

PRUNE_DAYS = 14
_MARKER = re.compile(r"\[vault\] log (appended|inserted)")
_ERR_STATUSES = {"error", "failed", "blocked", "timeout", "interrupted"}

REMINDER = (
    "[NordVault] Сегодня ({today}) по этому топику в волте записи ещё нет — "
    "записи прошлых дней не в счёт. Если сегодня в этом топике (в этом ходе или раньше) "
    "появился результат — решение, сделанное дело, выясненный факт, проблема или дело на потом, — "
    "который ещё не записан, запиши его по навыку nordvault. Если результата нет или тема про "
    "настройку самого Hermes — ничего не записывай и это напоминание не упоминай."
)

_VAULT_LINE = re.compile(
    r"^[ \t>*_]*📝[ \t*_]*vault[ \t*_]*[:—–-][ \t*_]*(.+)$", re.IGNORECASE | re.MULTILINE)
MAX_WRITE_TURNS = 20

PENDING_NUDGE = (
    "[NordVault] В прошлом ответе ты отметил «📝 vault: {titles}», но записи в волт не было. "
    "Если результат реальный — запиши его сейчас по навыку nordvault "
    "(сначала проверь заголовки этого топика за сегодня)."
)
TOPIC_LINE = (
    "[NordVault] Название этого Telegram-топика: «{title}» — используй его в строке «Источник», если будешь записывать. "
    "Служебная строка: не упоминай её; сама по себе она не повод для записи."
)

_LOCK = threading.Lock()
# In-memory, per process: when the current turn started / when a vault write last happened.
_TURN_START = {}
_LAST_WRITE = {}
_LAST_UNTAGGED_WRITE = {}  # writes reported without turn_id (clock fallback)
_WRITE_TURNS = {}  # session_id -> bounded list of turn_ids with a vault write


def state_path():
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return Path(home) / "nordvault-daycheck.json"


def pending_path():
    """Pending false markers live in a sibling file so the main state keeps its flat {sid: date} format."""
    return state_path().with_name("nordvault-daycheck-pending.json")


def load_pending(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: [t for t in v if isinstance(t, str)] for k, v in data.items()
            if isinstance(k, str) and isinstance(v, list) and v}


def update_pending(session_id, fn):
    """Locked read-modify-write of the pending file; fn(list_or_None) -> new list (empty = drop)."""
    path = pending_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        lock_f = None
        try:
            try:
                import fcntl
                lock_f = open(str(path) + ".lock", "a")
                fcntl.flock(lock_f, fcntl.LOCK_EX)
            except Exception:
                lock_f = None
            data = load_pending(path)
            old = data.get(session_id)
            new = fn(old)
            if new:
                data[session_id] = new
            else:
                data.pop(session_id, None)
            if new != old:
                save_state(path, data)
            return old
        finally:
            if lock_f is not None:
                lock_f.close()


DM_CACHE_TTL = 60
_DM_CACHE = {}  # "at" -> monotonic time, "val" -> parsed dm_topics


def _read_dm_topics():
    """platforms.telegram.extra.dm_topics: [{chat_id, topics: [{name, thread_id}]}].
    Tries Hermes' own loader, then hermes_yaml, then PyYAML; anything fails -> [] (feature off)."""
    cfg = None
    try:
        from hermes_cli.config import load_config
        cfg = load_config()
    except Exception:
        cfg = None
    if not isinstance(cfg, dict):
        home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
        for modname in ("hermes_yaml", "yaml"):
            try:
                mod = __import__(modname)
                cfg = mod.safe_load(Path(home, "config.yaml").read_text(encoding="utf-8"))
                break
            except Exception:
                cfg = None
    try:
        topics = cfg["platforms"]["telegram"]["extra"]["dm_topics"]
        return topics if isinstance(topics, list) else []
    except Exception:
        return []


def _load_dm_topics():
    now = time.monotonic()
    if "at" in _DM_CACHE and now - _DM_CACHE["at"] < DM_CACHE_TTL:
        return _DM_CACHE["val"]
    val = _read_dm_topics()
    _DM_CACHE["at"], _DM_CACHE["val"] = now, val
    return val


def _pinned_names():
    """{thread_id (str): configured name or ''} for operator-pinned topics (auto-rename disabled)."""
    pinned = {}
    for chat in _load_dm_topics():
        try:
            for t in chat.get("topics") or []:
                pinned[str(t["thread_id"])] = str(t.get("name") or "").strip()
        except Exception:
            continue
    return pinned


def session_title(session_id):
    """Telegram topic name for the session; queried every turn (titles change); never raises.
    Operator-pinned topics (config dm_topics) use the configured name, or nothing if it has none."""
    try:
        home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
        db = Path(home) / "state.db"
        if not db.exists():
            return None
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=0.5)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
            sel = "title, thread_id" if "thread_id" in cols else "title, NULL"
            row = con.execute("SELECT %s FROM sessions WHERE id = ?" % sel, (session_id,)).fetchone()
        finally:
            con.close()
        if not row:
            return None
        title, thread_id = (row[0] or "").strip(), row[1]
        if thread_id not in (None, ""):
            pinned = _pinned_names()
            if str(thread_id) in pinned:
                return pinned[str(thread_id)] or None
        return title or None
    except Exception:
        return None


def load_state(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def prune(state, today):
    cutoff = (datetime.date.fromisoformat(today) - datetime.timedelta(days=PRUNE_DAYS)).isoformat()
    return {k: v for k, v in state.items() if v >= cutoff}


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".nordvault-daycheck.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(state, ensure_ascii=False))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def mark_session(path, session_id, today):
    """Locked read-modify-write: thread lock + best-effort flock across processes."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        lock_f = None
        try:
            try:
                import fcntl
                lock_f = open(str(path) + ".lock", "a")
                fcntl.flock(lock_f, fcntl.LOCK_EX)
            except Exception:
                lock_f = None
            state = load_state(path)
            state[session_id] = today
            save_state(path, prune(state, today))
        finally:
            if lock_f is not None:
                lock_f.close()


def is_vault_write(tool_name, args, result, status):
    try:
        st = str(status).lower() if status is not None else ""
        if st in _ERR_STATUSES:
            return False
        try:
            blob = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False, default=str)
        except Exception:
            blob = str(args)
        if "vault.py" not in blob or " log" not in blob:
            return False
        return isinstance(result, str) and bool(_MARKER.search(result))
    except Exception:
        return False


def reminder_for(session_id, platform, state, today):
    if not session_id or platform == "cron":
        return None
    if state.get(session_id) == today:
        return None
    return REMINDER.format(today=today)


def _on_post_tool_call(tool_name=None, args=None, result=None, session_id=None, status=None,
                       turn_id=None, **kwargs):
    try:
        if not session_id or not is_vault_write(tool_name, args, result, status):
            return
        _LAST_WRITE[session_id] = time.time()
        if turn_id:
            turns = _WRITE_TURNS.setdefault(session_id, [])
            if turn_id not in turns:
                turns.append(turn_id)
                del turns[:-MAX_WRITE_TURNS]
        else:
            _LAST_UNTAGGED_WRITE[session_id] = time.time()
        today = datetime.date.today().isoformat()
        mark_session(state_path(), session_id, today)
        update_pending(session_id, lambda old: [])
    except Exception:
        return


def _on_pre_llm_call(session_id=None, platform=None, **kwargs):
    try:
        if session_id:
            _TURN_START[session_id] = time.time()
        parts = []
        if session_id and platform != "cron":
            titles = update_pending(session_id, lambda old: [])
            if titles:
                parts.append(PENDING_NUDGE.format(titles="; ".join(titles)))
        today = datetime.date.today().isoformat()
        day = reminder_for(session_id, platform, load_state(state_path()), today)
        if day:
            parts.append(day)
        if session_id and platform != "cron":
            title = session_title(session_id)
            if title:
                parts.append(TOPIC_LINE.format(title=title))
        return "\n".join(parts) if parts else None
    except Exception:
        return None


def _mask_code(text):
    """Same-length copy of text with fenced blocks and inline `code` blanked out (newlines kept)."""
    blank = lambda m: re.sub(r"[^\n]", " ", m.group(0))
    text = re.sub(r"```.*?(```|\Z)", blank, text, flags=re.DOTALL)
    return re.sub(r"`[^`\n]*`", blank, text)


def _on_transform_llm_output(response_text=None, session_id=None, platform=None, turn_id=None, **kwargs):
    try:
        if not session_id or platform == "cron" or not isinstance(response_text, str):
            return None
        started = _TURN_START.get(session_id)
        if turn_id:
            # turn_id known: decided by turn_id; clock only for writes that came without one
            if turn_id in _WRITE_TURNS.get(session_id, ()):
                return None
            if started is not None and _LAST_UNTAGGED_WRITE.get(session_id, 0) >= started:
                return None
        elif started is None or _LAST_WRITE.get(session_id, 0) >= started:
            return None
        masked = _mask_code(response_text)
        hits = list(_VAULT_LINE.finditer(masked))
        if not hits:
            return None
        titles = [response_text[m.start(1):m.end(1)].strip() for m in hits]
        update_pending(session_id, lambda old: titles)
        out, last = [], 0
        for m in hits:
            out.append(response_text[last:m.start()])
            out.append("⚠️ vault: не записано — " + response_text[m.start(1):m.end(1)])
            last = m.end()
        out.append(response_text[last:])
        return "".join(out)
    except Exception:
        return None


def register(ctx):
    ctx.register_hook("post_tool_call", _on_post_tool_call)
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("transform_llm_output", _on_transform_llm_output)
