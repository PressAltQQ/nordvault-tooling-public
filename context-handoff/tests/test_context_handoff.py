import json, os, subprocess, sys
import time
from pathlib import Path

import pytest

TODAY = time.strftime("%Y-%m-%d")
SCRIPT = Path(__file__).resolve().parents[1] / "context-handoff.py"


def usage_entry(inp, cr=0, cc=0, sidechain=False):
    return {"type": "assistant", "isSidechain": sidechain,
            "message": {"usage": {"input_tokens": inp, "cache_read_input_tokens": cr,
                                  "cache_creation_input_tokens": cc, "output_tokens": 5}}}


@pytest.fixture
def env(tmp_path):
    state = tmp_path / "state"
    tr = tmp_path / "t.jsonl"

    def write(entries):
        tr.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

    write([usage_entry(2, 400000, 38)])  # 400,040: above hard

    def run(event="UserPromptSubmit", sid="s1", threshold=None, hard=None, transcript=None, **extra):
        payload = {"session_id": sid, "transcript_path": str(transcript or tr),
                   "hook_event_name": event, **extra}
        e = dict(os.environ, CLAUDE_HANDOFF_STATE_DIR=str(state))
        e.pop("CLAUDE_HANDOFF_TOKENS", None)
        e.pop("CLAUDE_HANDOFF_HARD_TOKENS", None)
        if hard is not None:
            e["CLAUDE_HANDOFF_HARD_TOKENS"] = str(hard)
        if threshold is not None:
            e["CLAUDE_HANDOFF_TOKENS"] = str(threshold)
        r = subprocess.run([sys.executable, str(SCRIPT)], input=json.dumps(payload),
                           capture_output=True, text=True, timeout=20, env=e)
        assert r.returncode == 0
        return r.stdout.strip()

    run.write = write
    run.state = state
    return run


def test_below_threshold_silent(env):
    env.write([usage_entry(1, 1000, 0)])
    for ev in ("PostToolUse", "UserPromptSubmit", "Stop"):
        assert env(ev) == ""


def test_posttooluse_once(env):
    out = json.loads(env("PostToolUse"))
    h = out["hookSpecificOutput"]
    assert h["hookEventName"] == "PostToolUse"
    assert "400,040" in h["additionalContext"]
    assert env("PostToolUse") == ""


def test_userpromptsubmit_emits(env):
    out = json.loads(env("UserPromptSubmit"))
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"


def test_agent_id_silent(env):
    assert env("PostToolUse", agent_id="abc") == ""
    assert not env.state.exists()


def test_handoff_write_suppresses_stop(env):
    assert env("PostToolUse") != ""  # warn first
    assert env("PostToolUse", tool_name="Write",
               tool_input={"file_path": f"/r/docs/superpowers/handoffs/{TODAY}-x.md"}) == ""
    st = json.loads((env.state / "s1.json").read_text())
    assert st["written"] is True
    assert env("Stop") == ""


def test_handoff_outside_handoffs_dir_not_detected(env):
    # same rule as the mod: the path must hold /handoffs/ (a name with "handoff" is not enough)
    env("PostToolUse")
    env("PostToolUse", tool_name="Write",
        tool_input={"file_path": f"/r/{TODAY}-HANDOFF-notes.md"})
    assert json.loads((env.state / "s1.json").read_text())["written"] is False


def test_non_handoff_write_ignored(env):
    env("PostToolUse")
    env("PostToolUse", tool_name="Write", tool_input={"file_path": "/r/a.md"})
    assert not json.loads((env.state / "s1.json").read_text())["written"]


def test_stop_blocks_once(env):
    out = json.loads(env("Stop"))
    assert out["decision"] == "block" and "handoff" in out["reason"]
    assert env("Stop") == ""


def test_stop_hook_active_silent(env):
    assert env("Stop", stop_hook_active=True) == ""


def test_sidechain_ignored(env):
    env.write([usage_entry(1, 400000, 0), usage_entry(1, 5, 0, sidechain=True)])
    assert "400,001" in json.loads(env("UserPromptSubmit"))["hookSpecificOutput"]["additionalContext"]


def test_last_main_usage_used(env):
    env.write([usage_entry(1, 400000, 0), usage_entry(1, 100, 0)])
    assert env("UserPromptSubmit") == ""


def test_missing_transcript(env, tmp_path):
    assert env("Stop", transcript=tmp_path / "nope.jsonl") == ""


def test_threshold_override(env):
    assert env("UserPromptSubmit", sid="a", threshold=500000) == ""
    assert env("UserPromptSubmit", sid="b", threshold=1000) != ""


def ctx(out):
    return json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_soft_emit_once(env):
    env.write([usage_entry(1, 250000, 0)])
    assert "мягкий порог" in ctx(env("PostToolUse"))
    assert env("PostToolUse") == ""
    assert env("UserPromptSubmit") == ""


def test_jump_past_hard_emits_hard_only(env):
    m = ctx(env("UserPromptSubmit"))
    assert "жёсткий порог" in m and "мягкий" not in m
    assert env("UserPromptSubmit") == ""


def test_soft_then_hard_each_once(env):
    env.write([usage_entry(1, 250000, 0)])
    assert "мягкий порог" in ctx(env("PostToolUse"))
    env.write([usage_entry(1, 270000, 0)])
    assert "жёсткий порог" in ctx(env("PostToolUse"))
    assert env("PostToolUse") == ""


def test_stop_between_soft_and_hard_no_block(env):
    env.write([usage_entry(1, 250000, 0)])
    assert env("Stop") == ""


def test_stop_at_hard_blocks_once(env):
    out = json.loads(env("Stop"))
    assert out["decision"] == "block" and "жёсткий порог" in out["reason"]
    assert env("Stop") == ""


def test_written_suppresses_all(env):
    env("PostToolUse")
    env("PostToolUse", tool_name="Write", tool_input={"file_path": f"/r/handoffs/{TODAY}-x.md"})
    for ev in ("PostToolUse", "UserPromptSubmit", "Stop"):
        assert env(ev) == ""


def test_hard_env_override(env):
    assert "мягкий порог" in ctx(env("UserPromptSubmit", sid="a", hard=500000))
    assert "жёсткий порог" in ctx(env("UserPromptSubmit", sid="b", threshold=1000, hard=2000))


def test_compact_boundary_discards_stale_usage(env):
    env.write([usage_entry(1, 515000, 0),
               {"type": "system", "subtype": "compact_boundary"},
               {"type": "user", "isCompactSummary": True}])
    assert env("UserPromptSubmit") == ""
    assert env("Stop") == ""


def test_usage_after_boundary_used(env):
    env.write([usage_entry(1, 515000, 0), {"type": "system", "subtype": "compact_boundary"},
               usage_entry(1, 250000, 0)])
    assert "250,001" in ctx(env("UserPromptSubmit"))


def test_early_handoff_edit_does_not_disable(env):
    env.write([usage_entry(1, 1000, 0)])
    env("PostToolUse", tool_name="Edit", tool_input={"file_path": "/r/docs/superpowers/handoffs/a.md"})
    env.write([usage_entry(1, 250000, 0)])
    assert "мягкий порог" in ctx(env("UserPromptSubmit"))


def test_rearm_after_drop_below_soft(env):
    assert env("UserPromptSubmit") != ""
    assert env("UserPromptSubmit") == ""
    env.write([usage_entry(1, 1000, 0)])
    assert env("UserPromptSubmit") == ""
    env.write([usage_entry(1, 400000, 0)])
    assert env("UserPromptSubmit") != ""


def test_unreadable_transcript_does_not_rearm(env, tmp_path):
    env("UserPromptSubmit")
    env("UserPromptSubmit", transcript=tmp_path / "nope.jsonl")
    assert json.loads((env.state / "s1.json").read_text())["warned_hard"] is True


def test_concurrent_hooks_emit_once(env):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        outs = list(ex.map(lambda _: env("PostToolUse"), range(8)))
    assert len([o for o in outs if o]) == 1


def counted_write(env, path):
    env("PostToolUse")  # warn first
    env("PostToolUse", tool_name="Write", tool_input={"file_path": str(path)})


def st(env):
    return json.loads((env.state / "s1.json").read_text())


def test_handoff_path_stored(env, tmp_path):
    h = tmp_path / "handoffs" / f"{TODAY}-x.md"
    counted_write(env, h)
    assert st(env)["handoff_path"] == str(h)


def test_handoff_path_not_stored_without_warning(env, tmp_path):
    env.write([usage_entry(1, 1000, 0)])
    env("PostToolUse", tool_name="Write", tool_input={"file_path": str(tmp_path / f"{TODAY}-handoff.md")})
    assert "handoff_path" not in st(env) if (env.state / "s1.json").exists() else True


def auto_handoff(env, path):
    """State as after an auto-generated handoff (PreCompact)."""
    env.state.mkdir(exist_ok=True)
    (env.state / "s1.json").write_text(json.dumps({"handoff_path": str(path), "handoff_auto": True}))


MARK = "[handoff-compact] Контекст заменён handoff'ом /x вместо саммари."


def boundary_tr(env, tmp_path, with_marker):
    rows = [usage_entry(1, 1000, 0),
            {"type": "system", "subtype": "compact_boundary", "isSidechain": False},
            {"type": "user", "isCompactSummary": True,
             "message": {"role": "user", "content": (MARK if with_marker else "This session ...") + "\ntext"}}]
    tr = tmp_path / "tb.jsonl"
    tr.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
    return tr


def agent_handoff(env, tmp_path):
    h = tmp_path / "handoffs" / f"{TODAY}-x.md"
    h.parent.mkdir()
    h.write_text("СЕКРЕТ-СОДЕРЖИМОЕ")
    counted_write(env, h)
    return h


def test_agent_handoff_injected_when_mod_did_not_place_it(env, tmp_path):
    h = agent_handoff(env, tmp_path)
    tr = boundary_tr(env, tmp_path, with_marker=False)
    c = ctx(env("SessionStart", source="compact", transcript=tr))
    assert str(h) in c and "СЕКРЕТ-СОДЕРЖИМОЕ" in c and "саммари компакта вторично" in c
    assert "handoff_path" not in st(env)


def test_agent_handoff_not_injected_when_marker_after_boundary(env, tmp_path):
    agent_handoff(env, tmp_path)
    tr = boundary_tr(env, tmp_path, with_marker=True)
    assert env("SessionStart", source="compact", transcript=tr) == ""
    assert "handoff_path" not in st(env)


def test_agent_handoff_not_injected_when_placed_flag_exists_and_flag_consumed(env, tmp_path):
    agent_handoff(env, tmp_path)
    flag = env.state / "s1.placed"
    flag.write_text("1")
    tr = boundary_tr(env, tmp_path, with_marker=False)
    assert env("SessionStart", source="compact", transcript=tr) == ""
    assert not flag.exists() and "handoff_path" not in st(env)


def test_stale_flag_is_consumed_even_when_the_lock_is_held(env, tmp_path):
    import fcntl
    env.state.mkdir(exist_ok=True)
    flag = env.state / "s1.placed"
    flag.write_text("1")
    fd = os.open(str(env.state / "s1.lock"), os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert env("SessionStart", source="compact") == ""  # the lock is not obtained: nothing happens
    finally:
        os.close(fd)
    assert not flag.exists()


def test_marker_before_the_last_boundary_is_not_a_signal(env, tmp_path):
    agent_handoff(env, tmp_path)
    rows = [{"type": "user", "message": {"role": "user", "content": MARK}},
            {"type": "system", "subtype": "compact_boundary"},
            {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "plain"}}]
    tr = tmp_path / "t2.jsonl"
    tr.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert "СЕКРЕТ-СОДЕРЖИМОЕ" in ctx(env("SessionStart", source="compact", transcript=tr))


def test_sessionstart_compact_injects_once(env, tmp_path):
    h = tmp_path / f"{TODAY}-handoff.md"
    h.write_text("СЕКРЕТ-СОДЕРЖИМОЕ")
    auto_handoff(env, h)
    out = json.loads(env("SessionStart", source="compact"))["hookSpecificOutput"]
    assert out["hookEventName"] == "SessionStart"
    assert str(h) in out["additionalContext"] and "СЕКРЕТ-СОДЕРЖИМОЕ" in out["additionalContext"]
    assert "handoff_path" not in st(env)
    assert env("SessionStart", source="compact") == ""


@pytest.mark.parametrize("src", ["startup", "clear", "resume"])
def test_sessionstart_other_sources_silent(env, tmp_path, src):
    h = tmp_path / "handoffs" / f"{TODAY}-handoff.md"
    h.parent.mkdir(exist_ok=True)
    h.write_text("x")
    counted_write(env, h)
    assert env("SessionStart", source=src) == ""
    assert st(env)["handoff_path"] == str(h)


def test_inject_big_file_fits_limit_and_asks_read(env, tmp_path):
    h = tmp_path / f"{TODAY}-handoff.md"
    h.write_text("a" * 50000)
    auto_handoff(env, h)
    c = ctx(env("SessionStart", source="compact"))
    assert len(c) <= 9500 and str(h) in c and "(Read)" in c and "a" * 1000 in c


def test_inject_small_file_whole_no_read_note(env, tmp_path):
    h = tmp_path / f"{TODAY}-handoff.md"
    h.write_text("b" * 5000)
    auto_handoff(env, h)
    c = ctx(env("SessionStart", source="compact"))
    assert "b" * 5000 in c and "(Read)" not in c


def test_rearm_keeps_handoff_path(env, tmp_path):
    h = tmp_path / "handoffs" / f"{TODAY}-handoff.md"
    h.parent.mkdir(exist_ok=True)
    h.write_text("x")
    counted_write(env, h)
    env.write([usage_entry(1, 1000, 0)])
    env("UserPromptSubmit")  # re-arm
    assert st(env)["written"] is False and st(env)["handoff_path"] == str(h)


def test_missing_handoff_file_silent(env, tmp_path):
    auto_handoff(env, tmp_path / f"{TODAY}-gone-handoff.md")
    assert env("SessionStart", source="compact") == ""


def test_sessionstart_without_handoff_silent(env):
    assert env("SessionStart", source="compact") == ""


def test_instructions_end_turn_and_mention_mod(env):
    msg = ctx(env("UserPromptSubmit"))
    assert "закончи ход" in msg
    assert "handoff-compact" in msg
    assert "автокомпакт" not in msg
    assert "продолжай работу" not in msg


def test_default_thresholds_240k_255k(env):
    env.write([usage_entry(1, 239000, 0)])  # 239,001: below soft
    assert env("UserPromptSubmit", sid="a") == ""
    env.write([usage_entry(1, 241000, 0)])  # soft zone
    assert "мягкий порог 240,000" in ctx(env("UserPromptSubmit", sid="b"))
    assert env("Stop", sid="b") == ""  # below hard: no block
    env.write([usage_entry(1, 256000, 0)])  # past hard
    assert "жёсткий порог 255,000" in ctx(env("UserPromptSubmit", sid="c"))


@pytest.mark.parametrize("tool", ["Edit", "MultiEdit"])
def test_edit_of_todays_handoff_counted(env, tool):
    env("PostToolUse")
    p = f"/r/handoffs/{TODAY}-x.md"
    env("PostToolUse", tool_name=tool, tool_input={"file_path": p})
    s = st(env)
    assert s["written"] is True and s["handoff_path"] == p


def test_edit_of_non_handoff_not_counted(env):
    env("PostToolUse")
    env("PostToolUse", tool_name="Edit", tool_input={"file_path": f"/r/docs/{TODAY}-x.md"})
    assert st(env)["written"] is False


def test_write_of_old_dated_handoff_not_counted(env):
    env("PostToolUse")
    env("PostToolUse", tool_name="Write", tool_input={"file_path": "/r/handoffs/2020-01-01-x.md"})
    assert st(env)["written"] is False


def test_write_of_todays_handoff_counted(env):
    p = f"/r/docs/superpowers/handoffs/{TODAY}-x.md"
    counted_write(env, p)
    s = st(env)
    assert s["written"] is True and s["handoff_path"] == p


# ---------- PreCompact auto-handoff ----------
import importlib.util
import stat

_spec = importlib.util.spec_from_file_location("context_handoff", SCRIPT)
ch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ch)

CANNED = "# Handoff\n" + "содержимое " * 40


@pytest.fixture
def pc(env, tmp_path):
    """Run PreCompact with a fake CLI. mode: ok|fail|sleep|short."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    calls = tmp_path / "calls.log"
    cli = tmp_path / "fakecli.sh"
    cli.write_text('#!/bin/bash\necho called >> "%s"\ncat > "%s.stdin"\n'
                   'case "$FAKE_MODE" in\n ok) printf "%%s" "$FAKE_BODY";;\n'
                   ' fail) exit 1;;\n short) echo tiny;;\n sleep) sleep 5;;\n'
                   ' orphan) sleep 30 & sleep 30;;\nesac\n' % (calls, calls))
    cli.chmod(cli.stat().st_mode | stat.S_IEXEC)

    def run(mode="ok", trigger="auto", sid="s1", entries=None, **extra):
        env.write(entries if entries is not None else
                  [{"type": "user", "message": {"content": "сделай X"}}, usage_entry(1, 1000, 0)])
        os.environ["FAKE_MODE"] = mode
        os.environ["FAKE_BODY"] = CANNED
        os.environ["CLAUDE_HANDOFF_CLI"] = str(cli)
        os.environ["CLAUDE_HANDOFF_CLI_TIMEOUT"] = "1"
        try:
            return env("PreCompact", sid=sid, trigger=trigger, cwd=str(repo), **extra)
        finally:
            for k in ("FAKE_MODE", "FAKE_BODY", "CLAUDE_HANDOFF_CLI", "CLAUDE_HANDOFF_CLI_TIMEOUT"):
                os.environ.pop(k, None)

    run.repo, run.calls, run.stdin = repo, calls, Path(str(calls) + ".stdin")
    return run


def made(repo):
    d = repo / "docs" / "superpowers" / "handoffs"
    return list(d.glob("*.md")) if d.exists() else []


def test_precompact_success_writes_file_and_state(env, pc):
    assert pc("ok") == ""
    files = made(pc.repo)
    assert len(files) == 1 and files[0].name.startswith(TODAY + "-auto-handoff-")
    txt = files[0].read_text()
    assert txt.startswith("> Авто-handoff:") and "содержимое" in txt
    s = st(env)
    assert s["handoff_path"] == str(files[0]) and s["handoff_auto"] is True


def test_precompact_manual_nothing(env, pc):
    assert pc("ok", trigger="manual") == ""
    assert not made(pc.repo) and not pc.calls.exists()


def test_precompact_agent_id_nothing(env, pc):
    pc("ok", agent_id="x")
    assert not pc.calls.exists()


def test_precompact_existing_handoff_skips_cli(env, pc, tmp_path):
    h = tmp_path / "handoffs" / f"{TODAY}-handoff.md"
    h.parent.mkdir(exist_ok=True)
    h.write_text("x")
    counted_write(env, h)
    pc("ok")
    assert not pc.calls.exists() and not made(pc.repo)


@pytest.mark.parametrize("mode", ["fail", "short", "sleep"])
def test_precompact_failures_silent_no_file(env, pc, mode):
    assert pc(mode) == ""
    assert not made(pc.repo)
    assert not (env.state / "s1.json").exists() or "handoff_path" not in st(env)


def test_handoff_dir_non_repo_is_home_handoffs(tmp_path, monkeypatch):
    nogit = tmp_path / "nogit"
    nogit.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    assert ch.handoff_dir(str(nogit)) == tmp_path / "home" / "handoffs"


def test_inject_auto_lead_sentence(env, pc):
    pc("ok")
    c = ctx(env("SessionStart", source="compact"))
    assert "хук автоматически сгенерировал handoff" in c and "содержимое" in c
    assert "handoff_auto" not in st(env) and "handoff_path" not in st(env)


def test_render_cuts_at_last_boundary_and_filters(tmp_path):
    t = tmp_path / "t.jsonl"
    rows = [
        {"type": "user", "message": {"content": "OLD-before-boundary"}},
        {"type": "system", "subtype": "compact_boundary"},
        {"type": "user", "isCompactSummary": True, "message": {"content": "SUMMARY-TEXT"}},
        {"type": "user", "message": {"content": "НОВАЯ-ЗАДАЧА"}},
        {"type": "assistant", "isSidechain": True, "message": {"content": [{"type": "text", "text": "SIDE"}]}},
        {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "SECRET-THOUGHT"},
            {"type": "text", "text": "ответ"},
            {"type": "tool_use", "name": "Bash", "input": {"command": "x" * 1000}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "r" * 5000}]}},
    ]
    t.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    out = ch.render_transcript(str(t))
    assert "OLD-before" not in out and "SIDE" not in out and "SECRET-THOUGHT" not in out
    assert "[саммари предыдущего компакта]\nSUMMARY-TEXT" in out and "НОВАЯ-ЗАДАЧА" in out
    assert "[tool Bash]" in out and "x" * 301 not in out and "r" * 1501 not in out and "r" * 1500 in out


def test_render_head_tail_cap(tmp_path):
    t = tmp_path / "t.jsonl"
    rows = [{"type": "user", "message": {"content": "H" * 50000}}]
    rows += [{"type": "user", "message": {"content": "m" * 9000 + str(i)}} for i in range(100)]
    rows += [{"type": "user", "message": {"content": "TAIL-END"}}]
    t.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    out = ch.render_transcript(str(t))
    assert "…[середина опущена]…" in out and out.startswith("[user]\nHHH") and out.endswith("TAIL-END")
    assert len(out) <= 450000 + 100


def test_prompt_fed_to_cli(env, pc):
    pc("ok", entries=[{"type": "user", "message": {"content": "ПРИВЕТ-ТРАНСКРИПТ"}}])
    p = pc.stdin.read_text()
    assert "<transcript>" in p and "ПРИВЕТ-ТРАНСКРИПТ" in p and str(pc.repo) in p


def test_timeout_kills_process_group_with_orphan_child(env, pc):
    start = time.monotonic()
    assert pc("orphan") == ""
    assert time.monotonic() - start < 10
    assert not made(pc.repo)
