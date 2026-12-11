import datetime
import importlib.util
import json
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "hermes/plugins/nordvault-daycheck/__init__.py"
spec = importlib.util.spec_from_file_location("nordvault_daycheck", PLUGIN)
dc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dc)

TODAY = datetime.date.today().isoformat()
YESTERDAY = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
LOG_ARGS = {"command": "python3 ~/.claude/hooks/vault.py log --kind conversation --slug x --title t"}


def test_write_detected_by_marker():
    assert dc.is_vault_write("terminal", LOG_ARGS, "[vault] log appended: [2026-10-23] conversation | t", None)


def test_ok_status_without_marker_is_not_a_write():
    assert not dc.is_vault_write("terminal", LOG_ARGS, "", "ok")
    assert not dc.is_vault_write("terminal", LOG_ARGS, None, "ok")


def test_failed_shell_command_with_ok_status_is_not_a_write():
    tb = "Traceback (most recent call last):\n  ...\nPermissionError: [Errno 1] Operation not permitted"
    assert not dc.is_vault_write("terminal", LOG_ARGS, tb, "ok")


def test_help_and_grep_are_not_writes():
    assert not dc.is_vault_write("terminal", {"command": "python3 vault.py log --help"},
                                 "usage: vault.py log [-h] --kind KIND", "ok")
    assert not dc.is_vault_write("terminal", {"command": 'grep "vault.py log" SKILL.md'},
                                 "python3 ~/.claude/hooks/vault.py log --kind conversation", "ok")


def test_marker_inserted_counts():
    assert dc.is_vault_write("terminal", LOG_ARGS, "[vault] log inserted: x", "ok")


def test_concurrent_marks_all_survive(tmp_path, monkeypatch):
    import threading
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    threads = [threading.Thread(target=dc._on_post_tool_call, kwargs=dict(
        tool_name="terminal", args=LOG_ARGS, result="[vault] log appended: x",
        session_id="s%d" % i, status="ok")) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert set(dc.load_state(dc.state_path())) == {"s%d" % i for i in range(20)}


def test_reminder_text():
    r = dc.reminder_for("s1", "telegram", {}, TODAY)
    assert "записи прошлых дней не в счёт" in r
    assert "(в этом ходе или раньше)" in r
    assert "\n" not in r


def test_unrelated_terminal_command_ignored():
    assert not dc.is_vault_write("terminal", {"command": "ls -la"}, "[vault] log appended: x", "ok")


def test_errored_call_ignored():
    assert not dc.is_vault_write("terminal", LOG_ARGS, "[vault] log appended: x", "error")


def test_vault_status_command_is_not_a_write():
    assert not dc.is_vault_write("terminal", {"command": "python3 vault.py status"}, "", "ok")


def test_reminder_when_no_entry():
    r = dc.reminder_for("s1", "telegram", {}, TODAY)
    assert r.startswith("[NordVault] Сегодня (%s)" % TODAY)


def test_reminder_when_only_yesterday():
    assert dc.reminder_for("s1", "telegram", {"s1": YESTERDAY}, TODAY)


def test_reminder_hidden_after_today():
    assert dc.reminder_for("s1", "telegram", {"s1": TODAY}, TODAY) is None


def test_reminder_skipped_for_cron_and_empty_session():
    assert dc.reminder_for("s1", "cron", {}, TODAY) is None
    assert dc.reminder_for("", "telegram", {}, TODAY) is None
    assert dc.reminder_for(None, "telegram", {}, TODAY) is None


def test_prune_old_entries():
    old = (datetime.date.today() - datetime.timedelta(days=15)).isoformat()
    st = dc.prune({"a": old, "b": YESTERDAY}, TODAY)
    assert st == {"b": YESTERDAY}


def test_load_state_tolerates_missing_and_corrupt(tmp_path):
    assert dc.load_state(tmp_path / "nope.json") == {}
    p = tmp_path / "bad.json"
    p.write_text("{not json")
    assert dc.load_state(p) == {}
    p.write_text("[1,2]")
    assert dc.load_state(p) == {}


def test_save_state_atomic_roundtrip(tmp_path):
    p = tmp_path / "sub" / "s.json"
    dc.save_state(p, {"s": TODAY})
    assert json.loads(p.read_text()) == {"s": TODAY}
    assert [f.name for f in p.parent.iterdir()] == ["s.json"]


def test_hooks_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    hooks = {}

    class Ctx:
        def register_hook(self, name, cb):
            hooks[name] = cb

    dc.register(Ctx())
    assert "[NordVault]" in hooks["pre_llm_call"](session_id="s", platform="telegram", user_message="hi")
    hooks["post_tool_call"](tool_name="terminal", args=LOG_ARGS, result="[vault] log appended: x",
                            session_id="s", status="ok")
    assert hooks["pre_llm_call"](session_id="s", platform="telegram") is None


# ---- false "📝 vault:" marker, pending nudge, topic title ----
import itertools
import sqlite3
import time

_ids = itertools.count()


def _sid():
    return "t%d" % next(_ids)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


def _write(sid, **kw):
    dc._on_post_tool_call(tool_name="terminal", args=LOG_ARGS, result="[vault] log appended: x",
                          session_id=sid, status="ok", **kw)


def _pre(sid, platform="telegram"):
    return dc._on_pre_llm_call(session_id=sid, platform=platform)


def _out(sid, text, platform="telegram", **kw):
    return dc._on_transform_llm_output(response_text=text, session_id=sid, model="m", platform=platform, **kw)


def _make_db(home, sid, title, thread_id=None, with_thread=False):
    con = sqlite3.connect(str(home / "state.db"))
    if with_thread:
        con.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, title TEXT, thread_id TEXT)")
        con.execute("INSERT OR REPLACE INTO sessions VALUES (?, ?, ?)", (sid, title, thread_id))
    else:
        con.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, title TEXT)")
        con.execute("INSERT OR REPLACE INTO sessions VALUES (?, ?)", (sid, title))
    con.commit()
    con.close()


def test_marker_rewritten_when_no_write_this_turn(home):
    sid = _sid()
    _pre(sid)
    out = _out(sid, "Готово.\n📝 vault: Решили X")
    assert out == "Готово.\n⚠️ vault: не записано — Решили X"


def test_marker_kept_when_write_in_this_turn(home):
    sid = _sid()
    _pre(sid)
    time.sleep(0.01)
    _write(sid)
    assert _out(sid, "ok\n📝 vault: A") is None


def test_marker_not_rewritten_when_turn_start_unknown(home):
    assert _out(_sid(), "📝 vault: A") is None


def test_marker_rewritten_when_write_was_in_earlier_turn(home):
    sid = _sid()
    _pre(sid)
    _write(sid)
    time.sleep(0.01)
    _pre(sid)
    assert _out(sid, "📝 vault: B") == "⚠️ vault: не записано — B"


def test_no_marker_no_rewrite_and_cron_skipped(home):
    sid = _sid()
    _pre(sid)
    assert _out(sid, "просто ответ") is None
    assert _out(sid, "📝 vault: A", platform="cron") is None
    assert dc.load_pending(dc.pending_path()) == {}


def test_multiple_marker_lines_all_rewritten(home):
    sid = _sid()
    _pre(sid)
    out = _out(sid, "📝 vault: A\nтекст\n📝vault: B")
    assert out == "⚠️ vault: не записано — A\nтекст\n⚠️ vault: не записано — B"


def test_pending_nudge_once_then_cleared(home):
    sid = _sid()
    _pre(sid)
    _out(sid, "📝 vault: A\n📝 vault: B")
    first = _pre(sid)
    assert "«📝 vault: A; B»" in first and "записи в волт не было" in first
    assert "записи в волт не было" not in (_pre(sid) or "")


def test_pending_cleared_by_write(home):
    sid = _sid()
    _pre(sid)
    _out(sid, "📝 vault: A")
    _write(sid)
    assert "записи в волт не было" not in (_pre(sid) or "")


def test_pending_nudge_comes_first(home):
    sid = _sid()
    _pre(sid)
    _out(sid, "📝 vault: A")
    parts = _pre(sid).split("\n")
    assert "В прошлом ответе" in parts[0]
    assert parts[1].startswith("[NordVault] Сегодня")


def test_old_flat_state_still_works(home):
    sid = _sid()
    (home / "nordvault-daycheck.json").write_text(json.dumps({sid: TODAY}))
    assert _pre(sid) is None
    _write(_sid())
    assert dc.load_state(dc.state_path())[sid] == TODAY


def test_topic_title_line_when_known(home):
    sid = _sid()
    _make_db(home, sid, "Переезд в Испанию")
    _write(sid)
    r = _pre(sid)
    assert r == dc.TOPIC_LINE.format(title="Переезд в Испанию")
    assert r.startswith("[NordVault] Название этого Telegram-топика: «Переезд в Испанию»")
    assert "Служебная строка: не упоминай её" in r
    assert _pre(sid) == r


def test_topic_title_change_reflected_next_turn(home):
    sid = _sid()
    _make_db(home, sid, "Friendly greeting")
    _write(sid)
    assert "«Friendly greeting»" in _pre(sid)
    _make_db(home, sid, "Переезд")
    r = _pre(sid)
    assert "«Переезд»" in r and "Friendly" not in r


def test_turn_id_write_in_same_turn_no_rewrite(home):
    sid = _sid()
    _write(sid, turn_id="T1")
    assert _out(sid, "📝 vault: A", turn_id="T1") is None


def test_turn_id_write_in_other_turn_rewrites_even_if_clock_says_written(home):
    sid = _sid()
    _pre(sid)
    _write(sid, turn_id="T1")  # last_write >= turn_start by clock
    assert _out(sid, "📝 vault: A", turn_id="T2") == "⚠️ vault: не записано — A"


def test_turn_id_rewrite_without_pre_llm_call(home):
    sid = _sid()
    assert _out(sid, "📝 vault: A", turn_id="T9") == "⚠️ vault: не записано — A"


def test_turn_id_missing_in_hook_falls_back_to_clock(home):
    sid = _sid()
    _pre(sid)
    time.sleep(0.01)
    _write(sid, turn_id="T1")
    assert _out(sid, "📝 vault: A") is None


def test_write_turns_bounded(home):
    sid = _sid()
    for i in range(100):
        _write(sid, turn_id="T%d" % i)
    assert len(dc._WRITE_TURNS[sid]) <= dc.MAX_WRITE_TURNS


@pytest.mark.parametrize("text,expected", [
    ("📝 Vault: X", "⚠️ vault: не записано — X"),
    ("**📝 vault:** X", "⚠️ vault: не записано — X"),
    ("📝 vault — X", "⚠️ vault: не записано — X"),
    ("> 📝 vault: X", "⚠️ vault: не записано — X"),
])
def test_tolerant_marker_forms(home, text, expected):
    sid = _sid()
    _pre(sid)
    assert _out(sid, "ответ\n" + text) == "ответ\n" + expected


@pytest.mark.parametrize("text", [
    "Пиши `📝 vault: <заголовок>` в конце",
    "```\n📝 vault: X\n```",
    "текст 📝 vault: X в середине строки",
])
def test_quoted_marker_not_rewritten(home, text):
    sid = _sid()
    _pre(sid)
    assert _out(sid, text) is None


def _pin_config(monkeypatch, thread_id=55, name="iMessage"):
    # yaml is not installed in every python; the YAML parsing itself is guarded, so stub the loader.
    monkeypatch.setattr(dc, "_load_dm_topics", lambda: [{"chat_id": "1", "topics": [{"name": name, "thread_id": thread_id}]}])


def test_pinned_topic_without_yaml_is_silent(home, monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "yaml", None)
    (home / "config.yaml").write_text("platforms: {}\n")
    monkeypatch.setitem(__import__("sys").modules, "hermes_yaml", None)
    monkeypatch.setitem(__import__("sys").modules, "hermes_cli.config", None)
    assert dc._read_dm_topics() == []


def _fake_modules(monkeypatch, cfg):
    import sys
    import types
    pkg = types.ModuleType("hermes_cli")
    mod = types.ModuleType("hermes_cli.config")
    mod.load_config = lambda: cfg
    pkg.config = mod
    monkeypatch.setitem(sys.modules, "hermes_cli", pkg)
    monkeypatch.setitem(sys.modules, "hermes_cli.config", mod)


TOPICS = [{"chat_id": "1", "topics": [{"name": "N", "thread_id": 5}]}]


def test_hermes_load_config_preferred(home, monkeypatch):
    _fake_modules(monkeypatch, {"platforms": {"telegram": {"extra": {"dm_topics": TOPICS}}}})
    monkeypatch.setitem(__import__("sys").modules, "yaml", None)
    (home / "config.yaml").write_text("platforms: {}\n")
    assert dc._read_dm_topics() == TOPICS


def test_dm_topics_cached_for_a_while(home, monkeypatch):
    dc._DM_CACHE.clear()
    _fake_modules(monkeypatch, {"platforms": {"telegram": {"extra": {"dm_topics": TOPICS}}}})
    assert dc._load_dm_topics() == TOPICS
    _fake_modules(monkeypatch, {})
    assert dc._load_dm_topics() == TOPICS
    dc._DM_CACHE.clear()
    assert dc._load_dm_topics() == []


def test_pinned_topic_uses_configured_name(home, monkeypatch):
    sid = _sid()
    _pin_config(monkeypatch)
    _make_db(home, sid, "Auto title", thread_id="55", with_thread=True)
    _write(sid)
    r = _pre(sid)
    assert "«iMessage»" in r and "Auto title" not in r


def test_pinned_topic_without_name_skips_injection(home, monkeypatch):
    sid = _sid()
    _pin_config(monkeypatch, name="")
    _make_db(home, sid, "Auto title", thread_id="55", with_thread=True)
    _write(sid)
    assert _pre(sid) is None


def test_no_thread_column_falls_back_to_title(home, monkeypatch):
    sid = _sid()
    _pin_config(monkeypatch)
    _make_db(home, sid, "Plain")
    _write(sid)
    assert "«Plain»" in _pre(sid)


def test_unpinned_thread_uses_db_title(home, monkeypatch):
    sid = _sid()
    _pin_config(monkeypatch)
    _make_db(home, sid, "Auto title", thread_id="77", with_thread=True)
    _write(sid)
    assert "«Auto title»" in _pre(sid)


def test_topic_title_empty_then_filled(home):
    sid = _sid()
    _make_db(home, sid, "")
    _write(sid)
    assert _pre(sid) is None
    _make_db(home, sid, "Новый")
    assert "«Новый»" in _pre(sid)


def test_missing_db_no_crash(home):
    sid = _sid()
    assert dc.session_title(sid) is None
    assert "[NordVault] Сегодня" in _pre(sid)
