import json, subprocess, sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "handoff-stats.py"
MARKER = "[handoff-compact] Контекст заменён handoff'ом /r/handoffs/2026-12-12-x.md вместо саммари."


def ts(sec):
    return "2026-12-12T10:%02d:%02d.000Z" % (sec // 60, sec % 60)


def entry(sec, **kw):
    return {"timestamp": ts(sec), "isSidechain": False, **kw}


def hook_att(sec, event, text):
    return entry(sec, type="attachment", attachment={
        "type": "hook_additional_context", "hookEvent": event, "content": [text]})


def assistant(sec, content, usage=None, sidechain=False):
    e = entry(sec, type="assistant", message={"role": "assistant", "content": content,
                                              **({"usage": usage} if usage else {})})
    e["isSidechain"] = sidechain
    return e


def write_session(tmp_path, rows, name="sess1"):
    d = tmp_path / "proj"
    d.mkdir(exist_ok=True)
    (d / (name + ".jsonl")).write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return tmp_path


def run(projects, split=None):
    out_json = projects / "out.json"
    cmd = [sys.executable, str(SCRIPT), "--projects-dir", str(projects), "--json", str(out_json)]
    if split:
        cmd += ["--split", split]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(out_json.read_text()), r.stdout


def compaction(base, summary_text, with_warning=True, injected=True, duration_ms=20000):
    """One manual mod-driven compaction whose boundary is at second base+100."""
    rows = [
        assistant(base, [{"type": "tool_use", "name": "Write",
                          "input": {"file_path": "/r/docs/handoffs/2026-12-12-x.md"}}]),
        # quoted text inside a tool call must not count as a warning
        assistant(base + 1, [{"type": "tool_use", "name": "Bash",
                              "input": {"command": "echo 'мягкий порог жёсткий порог'"}}]),
        entry(base + 80, type="user", message={"role": "user", "content":
              "<command-name>/compact</command-name>\n<command-args>Основной источник контекста — handoff «/r/x.md»</command-args>"}),
        entry(base + 100, type="system", subtype="compact_boundary", uuid="u%d" % base,
              compactMetadata={"trigger": "manual", "preTokens": 250000, "postTokens": 7000, "durationMs": duration_ms}),
        entry(base + 100, type="user", isCompactSummary=True,
              message={"role": "user", "content": summary_text}),
        entry(base + 103, type="user", message={"role": "user", "content":
              "The handoff-compact plugin sent a message:\nЭто автоматическое сообщение мода handoff-compact"}),
        assistant(base + 105, [{"type": "tool_use", "name": "Read",
                                "input": {"file_path": "/r/docs/handoffs/2026-12-12-x.md"}}],
                  usage={"input_tokens": 5, "cache_read_input_tokens": 40000, "cache_creation_input_tokens": 100}),
    ]
    if with_warning:
        rows.append(hook_att(base + 10, "PostToolUse", "⚠️ Контекст ≈242,960 токенов (мягкий порог 240,000)."))
    if injected:
        rows.append(hook_att(base + 101, "SessionStart", "Сессия продолжена после автокомпакта. " + "z" * 100))
    return rows


def test_handoff_mode_with_injection_and_everything_else(tmp_path):
    rows = compaction(0, "This session...\n" + MARKER + "\n\nтекст handoff'а")
    recs, md = run(write_session(tmp_path, rows))
    assert len(recs) == 1
    r = recs[0]
    assert r["mode"] == "handoff" and r["trigger"] == "manual"
    assert r["pre_tokens"] == 250000 and r["post_tokens"] == 7000
    assert r["compact_chars"] == len("This session...\n" + MARKER + "\n\nтекст handoff'а")
    assert r["injected"] is True and r["injected_chars"] == len("Сессия продолжена после автокомпакта. ") + 100
    assert r["first_post_tokens"] == 40105
    assert r["duration_s"] == 20.0 and r["duration_source"] == "compactMetadata"
    assert r["warning"] == "soft"
    assert r["handoff_written"] and r["continue_prompt"] and r["handoff_read"]
    assert r["via_mod"] is True and r["unprompted"] is False
    assert "compactions | 1" in md


def test_summary_mode_unprompted_without_warning_or_injection(tmp_path):
    rows = compaction(0, "This session is being continued... Summary: коротко",
                      with_warning=False, injected=False)
    r = run(write_session(tmp_path, rows))[0][0]
    assert r["mode"] == "summary" and r["warning"] is None
    assert r["injected"] is False and r["injected_chars"] is None
    assert r["unprompted"] is True  # compacted by the mod although no threshold warning came


def test_quoted_threshold_text_in_tool_call_is_not_a_warning(tmp_path):
    rows = compaction(0, "s", with_warning=False)
    assert run(write_session(tmp_path, rows))[0][0]["warning"] is None


def test_duration_falls_back_to_command_entry(tmp_path):
    rows = compaction(0, "s")
    for r in rows:
        if r.get("subtype") == "compact_boundary":
            del r["compactMetadata"]["durationMs"]
    r = run(write_session(tmp_path, rows))[0][0]
    assert r["duration_s"] == 20.0 and r["duration_source"] == "command"


def test_two_compactions_and_split(tmp_path):
    a = compaction(0, "summary one")
    b = compaction(300, "x" + MARKER)
    for r in b:
        r["timestamp"] = r["timestamp"].replace("2026-12-12", "2026-12-20")
    recs, md = run(write_session(tmp_path, a + b), split="2026-12-15")
    assert [x["mode"] for x in recs] == ["summary", "handoff"]
    assert "## Before 2026-12-15" in md and "## From 2026-12-15" in md
    assert "by mode | summary 1 |" in md and "by mode | handoff 1 |" in md


def test_sidechain_boundary_ignored_and_empty_dir_ok(tmp_path):
    rows = compaction(0, "s")
    for r in rows:
        if r.get("subtype") == "compact_boundary":
            r["isSidechain"] = True
    assert run(write_session(tmp_path, rows))[0] == []


def test_marker_in_plain_user_entry_after_boundary_counts_as_handoff(tmp_path):
    rows = compaction(0, "This session is being continued... Summary: коротко")
    for r in rows:
        if r.get("isCompactSummary"):
            r.pop("isCompactSummary")  # stored as an ordinary user entry
            r["message"]["content"] = [{"type": "text", "text": MARKER + "\n\nhandoff"}]
            r["timestamp"] = ts(101)
    r = run(write_session(tmp_path, rows))[0][0]
    assert r["mode"] == "handoff" and r["compact_chars"] == len(MARKER + "\n\nhandoff")


def test_split_accepts_a_local_timestamp(tmp_path):
    import calendar, time
    a = compaction(0, "one")
    b = compaction(300, "two")
    # cut between them: local timestamp of the first boundary + 2 minutes (boundaries are at :01:40 and :06:40 UTC)
    first = calendar.timegm((2026, 12, 12, 10, 1, 40))
    cut = time.strftime("%Y-%m-%dT%H:%M", time.localtime(first + 120))
    recs, md = run(write_session(tmp_path, a + b), split=cut)
    assert "## Before %s" % cut in md
    before = md.split("## From")[0]
    assert "compactions | 1 " in before and "compactions | 1 " in md.split("## From")[1]
