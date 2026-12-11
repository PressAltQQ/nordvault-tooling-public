#!/usr/bin/env python3
"""Context-handoff hook: ask the model to write a handoff doc when context >= threshold.

Events: PostToolUse, UserPromptSubmit (additionalContext, once), Stop (block, once).
Never breaks the session: any error -> silent exit 0.
"""
from __future__ import annotations
import fcntl, json, os, signal, subprocess, sys, time
from pathlib import Path

DEFAULT_THRESHOLD = 240000
DEFAULT_HARD_THRESHOLD = 255000
TAIL_BYTES = 2 * 1024 * 1024
STATE_DIR = Path(os.environ.get(
    "CLAUDE_HANDOFF_STATE_DIR",
    str(Path.home() / ".claude" / "hooks" / "state" / "handoff")))

HANDOFF_INSTRUCTIONS = (
    "Handoff-документ — в `docs/superpowers/handoffs/<YYYY-MM-DD>-<slug>.md` текущего репо "
    "(если репо нет — в `~/handoffs/`). Содержание: цель задачи; что сделано (коммиты/PR/файлы); "
    "текущее состояние и что проверено; следующие шаги по порядку; открытые вопросы и решения "
    "пользователя дословно; ключевые команды/пути. После — коротко сообщи пользователю путь к handoff "
    "одной строкой и закончи ход, новых шагов не начинай: мод handoff-compact сразу после этого сожмёт "
    "контекст и отправит запрос продолжить по этому handoff'у."
)
SOFT_MSG = (
    "⚠️ Контекст сессии ≈{tokens:,} токенов (мягкий порог {soft:,}). Пора планировать handoff. "
    "Выбор за тобой: сделать его сейчас или сначала довести текущую задачу/шаг до удобной точки "
    "и сделать чуть позже — но обязательно до {hard:,} токенов. "
    "Не начинай новых крупных подзадач до handoff'а. "
) + HANDOFF_INSTRUCTIONS
INJECT_MSG = (
    "Сессия продолжена после автокомпакта. Перед сжатием был написан handoff `{path}` — это основной "
    "источник контекста, саммари компакта вторично. Перечитай его при необходимости и продолжай работу "
    "с раздела «следующие шаги», учитывая, что после handoff'а работа могла продвинуться (см. саммари). "
    "Содержимое handoff'а:\n\n"
)
INJECT_AUTO_MSG = (
    "Сессия продолжена после автокомпакта. Перед сжатием хук автоматически сгенерировал handoff `{path}` "
    "из транскрипта (писала отдельная модель — сверяй с саммари компакта). Это основной источник контекста. "
    "Продолжай работу с раздела «следующие шаги», учитывая, что после handoff'а работа могла продвинуться "
    "(см. саммари). Содержимое handoff'а:\n\n"
)
PLACED_MARKER = "[handoff-compact] Контекст заменён"  # first line of the context the mod builds
INJECT_MAX_CHARS = 9500  # Claude Code caps additionalContext at 10,000 chars
INJECT_READ_NOTE = (
    "⚠️ Handoff длиннее лимита вставки — ПЕРВЫМ ДЕЛОМ прочитай `{path}` целиком (Read), "
    "прежде чем продолжать.\n\n"
)
HARD_MSG = (
    "🛑 Контекст сессии ≈{tokens:,} токенов — достигнут жёсткий порог {hard:,}. "
    "Откладывать больше нельзя: доведи текущий атомарный шаг до консистентного состояния "
    "(не бросай полуправленный файл) и сразу напиши handoff. "
) + HANDOFF_INSTRUCTIONS


def context_tokens(transcript_path):
    """Tokens of the last main-chain assistant entry, or None."""
    p = Path(transcript_path)
    size = p.stat().st_size
    with open(p, "rb") as f:
        start = max(0, size - TAIL_BYTES)
        f.seek(start)
        data = f.read()
    lines = data.split(b"\n")
    if start > 0:
        lines = lines[1:]  # possibly partial first line
    result = None
    for line in lines:
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        if isinstance(e, dict) and e.get("type") == "system" and e.get("subtype") == "compact_boundary":
            result = None  # usage before a compaction is stale
            continue
        if not isinstance(e, dict) or e.get("type") != "assistant" or e.get("isSidechain"):
            continue
        msg = e.get("message")
        usage = msg.get("usage") if isinstance(msg, dict) else None
        if not isinstance(usage, dict):
            continue
        result = sum(int(usage.get(k) or 0) for k in
                     ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return result


def is_handoff_write(data):
    # Same rule as isHandoffPath() in claude-mods/handoff-compact/hooks/register.ts.
    if data.get("tool_name") not in ("Write", "Edit", "MultiEdit"):
        return False
    ti = data.get("tool_input")
    fp = ti.get("file_path") if isinstance(ti, dict) else None
    if not isinstance(fp, str) or not fp.lower().endswith(".md"):
        return False
    base = os.path.basename(fp)
    if time.strftime("%Y-%m-%d") not in base:
        return False
    return "/handoffs/" in fp


def load_state(path):
    try:
        s = json.loads(path.read_text())
        if isinstance(s, dict):
            return s
    except Exception:
        pass
    return {}


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp.%d" % os.getpid())
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)


# ---------- auto-handoff on PreCompact ----------
RENDER_MAX = 450000
RENDER_HEAD = 50000
TOOL_INPUT_MAX = 300
TOOL_RESULT_MAX = 1500
CLI_TIMEOUT = 240
GEN_PROMPT = (
    "Ниже — транскрипт рабочей сессии Claude Code (проект: {cwd}). Сессию сейчас сожмут автокомпактом. "
    "Напиши handoff-документ, по которому эта же сессия продолжит работу после сжатия. "
    "Только markdown, без преамбулы. Разделы: Цель задачи; Что сделано (коммиты/PR/файлы); "
    "Текущее состояние и что проверено; Следующие шаги по порядку; Открытые вопросы и решения "
    "пользователя (цитаты дословно); Ключевые команды и пути. "
    "Не выдумывай — только то, что есть в транскрипте.\n\n<transcript>\n{text}\n</transcript>"
)


def _clip(t, n):
    return t if len(t) <= n else t[:n] + "…"


def _result_text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    return ""


def render_transcript(path):
    entries = []
    with open(path, "rb") as f:
        for line in f:
            try:
                e = json.loads(line)
            except Exception:
                continue
            if not isinstance(e, dict):
                continue
            if e.get("type") == "system" and e.get("subtype") == "compact_boundary":
                entries = []  # only what follows the last boundary
                continue
            entries.append(e)
    out = []
    for e in entries:
        if e.get("isSidechain") or e.get("type") not in ("user", "assistant"):
            continue
        msg = e.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            continue
        role = e["type"]
        for b in content:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "text" and b.get("text"):
                if e.get("isCompactSummary"):
                    out.append("[саммари предыдущего компакта]\n" + b["text"])
                else:
                    out.append(("[user]\n" if role == "user" else "[assistant]\n") + b["text"])
            elif bt == "tool_use":
                inp = _clip(json.dumps(b.get("input"), ensure_ascii=False), TOOL_INPUT_MAX)
                out.append("[tool %s] %s" % (b.get("name"), inp))
            elif bt == "tool_result":
                out.append("[tool_result] " + _clip(_result_text(b.get("content")), TOOL_RESULT_MAX))
    text = "\n\n".join(out)
    if len(text) > RENDER_MAX:
        text = (text[:RENDER_HEAD] + "\n…[середина опущена]…\n"
                + text[-(RENDER_MAX - RENDER_HEAD):])
    return text


def handoff_dir(cwd):
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return Path(r.stdout.strip()) / "docs" / "superpowers" / "handoffs"
    except Exception:
        pass
    return Path.home() / "handoffs"


def generate_handoff(data, sid, spath):
    """PreCompact(auto): have a separate model write a handoff. Never raises to caller."""
    if data.get("trigger") != "auto":
        return
    if (load_state(spath).get("handoff_path")
            and Path(load_state(spath)["handoff_path"]).exists()):
        return
    tp = data.get("transcript_path")
    if not tp:
        return
    cwd = data.get("cwd") or os.getcwd()
    text = render_transcript(tp)
    if not text.strip():
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    cli = os.environ.get("CLAUDE_HANDOFF_CLI") or "claude"
    timeout = float(os.environ.get("CLAUDE_HANDOFF_CLI_TIMEOUT") or CLI_TIMEOUT)
    proc = subprocess.Popen(
        [cli, "-p", "--model", "claude-sonnet-5-5", "--settings", '{"disableAllHooks": true}',
         "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
         "--no-session-persistence", "--tools", ""],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        cwd=str(STATE_DIR), start_new_session=True)
    try:
        out, _ = proc.communicate(GEN_PROMPT.format(cwd=cwd, text=text), timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        return

    class r:  # result view
        returncode, stdout = proc.returncode, out
    body = (r.stdout or "").strip()
    if r.returncode != 0 or len(body) < 200:
        return
    now = time.localtime()
    d = handoff_dir(cwd)
    d.mkdir(parents=True, exist_ok=True)
    f = d / ("%s-auto-handoff-%s.md" % (time.strftime("%Y-%m-%d", now), time.strftime("%H%M", now)))
    header = ("> Авто-handoff: сгенерирован хуком PreCompact (%s, %s) из транскрипта отдельной моделью, "
              "не самой сессией.\n\n" % (data.get("trigger"), time.strftime("%Y-%m-%d %H:%M", now)))
    f.write_text(header + body + "\n")
    fd = acquire_lock(STATE_DIR / (sid + ".lock"))
    if fd is None:
        return
    try:
        st = {"warned_soft": False, "warned_hard": False, "written": False, "stop_blocked": False}
        st.update(load_state(spath))
        st["handoff_path"] = str(f)
        st["handoff_auto"] = True
        save_state(spath, st)
    finally:
        os.close(fd)


def acquire_lock(path, timeout=2.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.02)


def main():
    data = json.load(sys.stdin)
    if data.get("agent_id"):
        return
    sid = str(data.get("session_id") or "")
    if not sid or "/" in sid:
        return
    if data.get("hook_event_name") == "PreCompact":
        generate_handoff(data, sid, STATE_DIR / (sid + ".json"))  # no lock while calling the CLI
        return
    flag_placed = (data.get("hook_event_name") == "SessionStart" and data.get("source") == "compact"
                   and consume_placed_flag(sid))
    fd = acquire_lock(STATE_DIR / (sid + ".lock"))
    if fd is None:
        return
    try:
        handle(data, STATE_DIR / (sid + ".json"), flag_placed)
    finally:
        os.close(fd)  # releases flock


def marker_after_last_boundary(tp):
    """True when the transcript tail after its last compact_boundary holds the mod's marker."""
    try:
        p = Path(tp)
        size = p.stat().st_size
        with open(p, "rb") as f:
            f.seek(max(0, size - TAIL_BYTES))
            lines = f.read().split(b"\n")
    except Exception:
        return False
    last = None
    for i, line in enumerate(lines):
        if b'"compact_boundary"' in line:
            try:
                e = json.loads(line)
            except Exception:
                continue
            if isinstance(e, dict) and e.get("type") == "system" and e.get("subtype") == "compact_boundary":
                last = i
    if last is None:
        return False
    return any(PLACED_MARKER.encode() in l for l in lines[last + 1:last + 40])


def consume_placed_flag(sid):
    """Read and delete the flag the mod leaves (STATE_DIR/<sid>.placed). Called before the lock,
    so a stale flag cannot survive a failed lock and skip a later injection."""
    flag = STATE_DIR / (sid + ".placed")
    try:
        if flag.exists():
            flag.unlink()
            return True
    except Exception:
        pass
    return False


def inject_handoff(state, spath, data, flag_placed=False):
    tp = data.get("transcript_path")
    placed = flag_placed or (bool(tp) and marker_after_last_boundary(tp))
    path = state.get("handoff_path")
    if not path:
        return
    if placed:
        state.pop("handoff_path", None)
        state.pop("handoff_auto", None)
        save_state(spath, state)
        return
    try:
        text = Path(path).read_text(errors="replace")
    except Exception:
        return
    head = (INJECT_AUTO_MSG if state.get("handoff_auto") else INJECT_MSG).format(path=path)
    if len(head) + len(text) > INJECT_MAX_CHARS:
        head += INJECT_READ_NOTE.format(path=path)
        text = text[:max(0, INJECT_MAX_CHARS - len(head))]
    state.pop("handoff_path", None)
    state.pop("handoff_auto", None)
    save_state(spath, state)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                             "additionalContext": head + text}},
                     ensure_ascii=False))


def handle(data, spath, flag_placed=False):
    event = data.get("hook_event_name")
    state = {"warned_soft": False, "warned_hard": False, "written": False, "stop_blocked": False}
    state.update(load_state(spath))
    if event == "SessionStart":
        if data.get("source") == "compact":
            inject_handoff(state, spath, data, flag_placed)
        return
    soft = int(os.environ.get("CLAUDE_HANDOFF_TOKENS") or DEFAULT_THRESHOLD)
    hard = int(os.environ.get("CLAUDE_HANDOFF_HARD_TOKENS") or DEFAULT_HARD_THRESHOLD)

    tp = data.get("transcript_path")
    tokens = context_tokens(tp) if tp else None
    before = dict(state)

    if tokens is not None and tokens < soft:
        # re-arm (e.g. after compaction)
        state.update(warned_soft=False, warned_hard=False, stop_blocked=False, written=False)
    elif (event == "PostToolUse" and is_handoff_write(data)
          and (state["warned_soft"] or state["warned_hard"])):
        state["written"] = True
        state["handoff_path"] = data["tool_input"]["file_path"]
        state.pop("handoff_auto", None)
    if state != before:
        save_state(spath, state)

    if tokens is None or tokens < soft or state["written"]:
        return
    fmt = dict(tokens=tokens, soft=soft, hard=hard)

    if event in ("PostToolUse", "UserPromptSubmit"):
        if tokens >= hard:
            if state["warned_hard"]:
                return
            state["warned_hard"] = state["warned_soft"] = True
            msg = HARD_MSG.format(**fmt)
        else:
            if state["warned_soft"]:
                return
            state["warned_soft"] = True
            msg = SOFT_MSG.format(**fmt)
        save_state(spath, state)
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event,
                                                 "additionalContext": msg}}, ensure_ascii=False))
    elif event == "Stop":
        if tokens < hard or data.get("stop_hook_active") or state["stop_blocked"]:
            return
        state["stop_blocked"] = state["warned_hard"] = state["warned_soft"] = True
        save_state(spath, state)
        print(json.dumps({"decision": "block", "reason": HARD_MSG.format(**fmt)}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        pass
    sys.exit(0)
