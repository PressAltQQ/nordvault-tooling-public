#!/usr/bin/env python3
"""Per-compaction statistics from Claude Code transcripts (stdlib only, Python 3.9+).

Scans ~/.claude/projects/*/*.jsonl (override: --projects-dir) and records one row for every
main-chain `compact_boundary` entry (isSidechain false; the same boundary uuid seen in two files
counts once). Used to compare compactions before/after the handoff-compact change (--split).

Per compaction:
  session, project, timestamp (UTC, of the boundary), trigger (manual|auto), pre_tokens,
  post_tokens and dropped_tokens (compactMetadata.postTokens / cumulativeDroppedTokens, null when
  absent)
  mode            "handoff" when the compact message (the entry with isCompactSummary at the
                  boundary) contains the `[handoff-compact] Контекст заменён` marker anywhere, or
                  when one of the first 3 user entries within 30 s after the boundary holds it in
                  its first 600 chars (the engine may store a hook-built context either way);
                  else "summary".
  compact_chars   length of that message's text (for a summary it includes the engine's boilerplate)
  injected_chars  length of the SessionStart additionalContext of context-handoff.py
                  ("Сессия продолжена после автокомпакта", a real `attachment` entry after the
                  boundary), null when none; injected = bool
  first_post_tokens  input + cache_read + cache_creation of the first main-chain assistant entry
                  after the boundary that has usage
  duration_s      compactMetadata.durationMs / 1000 (measured by the engine around the summarizer or
                  hook; the /compact command entry precedes the boundary by about that much, so it
                  is a cross-check, not the source). When durationMs is missing the boundary minus
                  the nearest preceding /compact command entry (<= 10 min) is used
                  (duration_source "command"), else null.
  warning         "hard" / "soft" / null: a real hook attachment (hook_additional_context or
                  hook_success of PostToolUse/UserPromptSubmit/Stop) holding "жёсткий порог" /
                  "мягкий порог" between the previous boundary (or session start) and this one.
                  Text quoted inside tool calls or tool results is not an attachment and is ignored.
  handoff_written Write/Edit/MultiEdit tool_use of an .md path containing /handoffs/ in that segment
  continue_prompt "The handoff-compact plugin sent a message" user entry (text of the mod's continue
                  prompt, "мода handoff-compact") after the boundary, before the next boundary
  handoff_read    Read tool_use of a path containing /handoffs/ within the next 80 main-chain entries
  via_mod         continue_prompt, or the /compact command args carry the mod's instructions
  unprompted      via_mod and warning is null (the mod compacted without a threshold warning)

Entries are ordered by timestamp, not file order (the boundary is written before the /compact
command entries). Periods: --split puts boundaries before it into "before", the rest into "after".
It is a date (YYYY-MM-DD, local midnight) or a local timestamp (YYYY-MM-DDTHH:MM, the machine's time
zone); transcript timestamps are UTC and are compared as instants.
"""
import argparse, glob, json, os, statistics, sys

MARKER = "[handoff-compact] Контекст заменён"
INJECT_TEXT = "Сессия продолжена после автокомпакта"
CONTINUE_TEXT = "мода handoff-compact"
MOD_INSTRUCTIONS = "Основной источник контекста — handoff"
WRITE_TOOLS = ("Write", "Edit", "MultiEdit")
READ_WINDOW = 80


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(b.get("text") or "")
            elif isinstance(b, str):
                parts.append(b)
        return "".join(parts)
    return ""


def parse_ts(s):
    """ISO-8601 'YYYY-MM-DDTHH:MM:SS.mmmZ' -> epoch seconds (UTC)."""
    import calendar, time
    try:
        base, _, frac = s.rstrip("Z").partition(".")
        t = calendar.timegm(time.strptime(base, "%Y-%m-%dT%H:%M:%S"))
        return t + (float("0." + frac) if frac else 0.0)
    except Exception:
        return None


def load(path):
    rows = []
    with open(path, errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                continue
            if isinstance(r, dict) and r.get("timestamp") and not r.get("isSidechain"):
                r["_t"] = parse_ts(r["timestamp"])
                if r["_t"] is not None:
                    rows.append(r)
    rows.sort(key=lambda r: r["_t"])  # stable: file order breaks ties
    return rows


def attachment_texts(r):
    """Texts of a real hook attachment entry ('' parts when the entry is not one)."""
    a = r.get("attachment")
    if r.get("type") != "attachment" or not isinstance(a, dict):
        return []
    if a.get("type") == "hook_additional_context":
        c = a.get("content")
        return [x for x in (c if isinstance(c, list) else [c]) if isinstance(x, str)]
    if a.get("type") == "hook_success" and isinstance(a.get("stdout"), str):
        out = a["stdout"]
        try:  # the hook's JSON output: use the decoded text so quotes do not matter
            o = json.loads(out)
            hs = o.get("hookSpecificOutput") or {}
            return [hs.get("additionalContext") or o.get("reason") or out]
        except Exception:
            return [out]
    return []


def tool_uses(r):
    m = r.get("message")
    if r.get("type") != "assistant" or not isinstance(m, dict) or not isinstance(m.get("content"), list):
        return []
    return [b for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_use"]


def is_handoff_path(p):
    return isinstance(p, str) and "/handoffs/" in p


def context_tokens(r):
    m = r.get("message")
    u = m.get("usage") if isinstance(m, dict) else None
    if r.get("type") != "assistant" or not isinstance(u, dict):
        return None
    n = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return n or None


def analyse_file(path, seen):
    rows = load(path)
    bounds = [r for r in rows if r.get("type") == "system" and r.get("subtype") == "compact_boundary"]
    out = []
    for bi, b in enumerate(bounds):
        if b.get("uuid") in seen:
            continue
        seen.add(b.get("uuid"))
        t = b["_t"]
        prev_t = bounds[bi - 1]["_t"] if bi > 0 else float("-inf")
        next_t = bounds[bi + 1]["_t"] if bi + 1 < len(bounds) else float("inf")
        cm = b.get("compactMetadata") or {}

        before = [r for r in rows if prev_t < r["_t"] < t]
        after = [r for r in rows if t < r["_t"] < next_t]

        # the /compact command that started it (manual)
        cmd = None
        for r in reversed(before):
            m = r.get("message")
            c = text_of(m.get("content")) if isinstance(m, dict) else ""
            if r.get("type") == "user" and "<command-name>/compact</command-name>" in c and t - r["_t"] <= 600:
                cmd = (r, c)
                break

        # compact message
        summary = ""
        best = None
        for r in rows:
            if r.get("isCompactSummary") and abs(r["_t"] - t) <= 10:
                if best is None or abs(r["_t"] - t) < abs(best["_t"] - t):
                    best = r
        if best is not None:
            m = best.get("message")
            summary = text_of(m.get("content")) if isinstance(m, dict) else ""
        compact_chars = len(summary) if best is not None else None
        mode = "handoff" if MARKER in summary else "summary"
        if mode == "summary":
            # a hook-built context may be stored as a plain user entry right after the boundary
            early = [r for r in rows if -1 <= r["_t"] - t <= 30 and r.get("type") == "user"][:3]
            for r in early:
                m = r.get("message")
                c = text_of(m.get("content")) if isinstance(m, dict) else ""
                if MARKER in c[:600]:
                    mode, compact_chars = "handoff", len(c)
                    break

        injected_chars = None
        for r in after:
            if (r.get("attachment") or {}).get("hookEvent") != "SessionStart":
                continue
            for s in attachment_texts(r):
                if INJECT_TEXT in s:
                    injected_chars = len(s)
        warning = None
        for r in before:
            hook = (r.get("attachment") or {}).get("hookEvent")
            if hook not in ("PostToolUse", "UserPromptSubmit", "Stop"):
                continue
            for s in attachment_texts(r):
                if "жёсткий порог" in s:
                    warning = "hard"
                elif "мягкий порог" in s and warning is None:
                    warning = "soft"
        handoff_written = any(
            tu.get("name") in WRITE_TOOLS and is_handoff_path((tu.get("input") or {}).get("file_path"))
            and str((tu.get("input") or {}).get("file_path")).lower().endswith(".md")
            for r in before for tu in tool_uses(r))
        continue_prompt = False
        for r in after:
            m = r.get("message")
            if r.get("type") == "user" and isinstance(m, dict) and isinstance(m.get("content"), str) \
                    and CONTINUE_TEXT in m["content"] and "plugin sent a message" in m["content"]:
                continue_prompt = True
                break
        handoff_read = any(is_handoff_path((tu.get("input") or {}).get("file_path")) and tu.get("name") == "Read"
                           for r in after[:READ_WINDOW] for tu in tool_uses(r))
        first_post = next((c for c in (context_tokens(r) for r in after) if c), None)

        dur, dur_src = None, None
        if isinstance(cm.get("durationMs"), (int, float)):
            dur, dur_src = cm["durationMs"] / 1000.0, "compactMetadata"
        elif cmd is not None:
            dur, dur_src = t - cmd[0]["_t"], "command"
        via_mod = continue_prompt or (cmd is not None and MOD_INSTRUCTIONS in cmd[1])
        out.append({
            "session": os.path.splitext(os.path.basename(path))[0],
            "project": os.path.basename(os.path.dirname(path)),
            "timestamp": b["timestamp"],
            "trigger": cm.get("trigger"),
            "pre_tokens": cm.get("preTokens"),
            "post_tokens": cm.get("postTokens"),
            "dropped_tokens": cm.get("cumulativeDroppedTokens"),
            "mode": mode,
            "compact_chars": compact_chars,
            "injected": injected_chars is not None,
            "injected_chars": injected_chars,
            "first_post_tokens": first_post,
            "duration_s": dur,
            "duration_source": dur_src,
            "warning": warning,
            "handoff_written": handoff_written,
            "continue_prompt": continue_prompt,
            "handoff_read": handoff_read,
            "via_mod": via_mod,
            "unprompted": bool(via_mod and warning is None),
        })
    return out


def collect(projects_dir):
    seen, out = set(), []
    for p in sorted(glob.glob(os.path.join(projects_dir, "*", "*.jsonl"))):
        try:
            out.extend(analyse_file(p, seen))
        except Exception as e:  # one broken file must not hide the others
            print("skipped %s: %s" % (p, e), file=sys.stderr)
    out.sort(key=lambda r: r["timestamp"])
    return out


def stat(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return "-"
    return "%d / %d" % (round(statistics.median(vals)), round(statistics.mean(vals)))


def counts(rows, key):
    c = {}
    for r in rows:
        c[r[key]] = c.get(r[key], 0) + 1
    return ", ".join("%s %d" % (k, c[k]) for k in sorted(c, key=str)) or "-"


def period_table(rows):
    if not rows:
        return "_no compactions_\n"
    dur = [None if r["duration_s"] is None else r["duration_s"] for r in rows]
    lines = [
        "| metric | value |", "|---|---|",
        "| compactions | %d (%s to %s) |" % (len(rows), rows[0]["timestamp"][:10], rows[-1]["timestamp"][:10]),
        "| by trigger | %s |" % counts(rows, "trigger"),
        "| by mode | %s |" % counts(rows, "mode"),
        "| unprompted (via mod, no warning) | %d |" % sum(r["unprompted"] for r in rows),
        "| warning seen before | %s |" % counts(rows, "warning"),
        "| continue prompt sent | %d |" % sum(r["continue_prompt"] for r in rows),
        "| handoff Read after | %d |" % sum(r["handoff_read"] for r in rows),
        "| SessionStart injection | %d (chars median / avg: %s) |" % (
            sum(r["injected"] for r in rows), stat([r["injected_chars"] for r in rows])),
        "| preTokens median / avg | %s |" % stat([r["pre_tokens"] for r in rows]),
        "| compact message chars median / avg | %s |" % stat([r["compact_chars"] for r in rows]),
        "| first post-compact context tokens median / avg | %s |" % stat([r["first_post_tokens"] for r in rows]),
        "| duration s median / avg | %s |" % stat(dur),
    ]
    return "\n".join(lines) + "\n"


def split_epoch(split):
    """--split value -> epoch seconds. A bare date means local midnight."""
    import time
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(split, fmt))
        except ValueError:
            pass
    raise SystemExit("--split: expected YYYY-MM-DD or YYYY-MM-DDTHH:MM, got %r" % split)


def markdown(rows, split):
    out = ["# Handoff compaction stats", "", "Compactions found: %d" % len(rows), ""]
    if split:
        cut = split_epoch(split)
        before = [r for r in rows if parse_ts(r["timestamp"]) < cut]
        after = [r for r in rows if parse_ts(r["timestamp"]) >= cut]
        out += ["## Before %s" % split, "", period_table(before), "## From %s" % split, "", period_table(after)]
    else:
        out += [period_table(rows)]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--projects-dir", default=os.path.expanduser("~/.claude/projects"))
    ap.add_argument("--json", metavar="PATH", help="write one record per compaction here")
    ap.add_argument("--split", metavar="YYYY-MM-DD", help="report before / from this date or local timestamp (YYYY-MM-DD[THH:MM]) separately")
    a = ap.parse_args(argv)
    rows = collect(a.projects_dir)
    if a.json:
        with open(a.json, "w") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
    print(markdown(rows, a.split))


if __name__ == "__main__":
    main()
