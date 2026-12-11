# Handoff compaction baseline (before the own-summary change), 2026-12-11

Generated with `python3 tools/handoff-stats.py` over `~/.claude/projects/*/*.jsonl` on 2026-12-11; all compactions here ran with core's summarizer (mode `summary`). Cells with two numbers are median / average. The per-compaction JSON is kept outside the repo.

**This file is the frozen reference.** Claude Code deletes old transcripts (`cleanupPeriodDays`), so rerunning the tool later shows fewer "before" rows; compare new runs (`--split`) against the numbers here, not against a rerun.

Reading "first post-compact context tokens": the ~78k median is mostly fixed overhead (system prompt, tools, CLAUDE.md, skills), so dropping the duplicated handoff saves only about 2-4k of it. The real gains are the duration (no summarizer pass over ~250k tokens), no double handoff text, and fewer unprompted/auto compactions.

Compactions found: 20

| metric | baseline | expected after |
|---|---|---|
| compactions | 20 (2026-11-16 to 2026-12-10) | - |
| by trigger | auto 2, manual 18 | auto rarer: hard threshold 255k is now well below the engine's autocompact (~267k) |
| by mode | summary 20 | handoff ≈ the number of via-mod compactions (summary only for the person's own /compact and auto) |
| unprompted (via mod, no warning) | 4 | -> 0: `minTokens` 230000 stops the mod from compacting at 116k-200k |
| warning seen before | None 4, hard 1, soft 15 | mostly soft, hard rarer |
| continue prompt sent | 18 | same as via-mod count |
| handoff Read after | 0 | stays ~0 |
| SessionStart injection | 14 (chars median / avg: 5110 / 5340) | -> ~0 (only auto-generated or when the mod did not place the handoff) |
| preTokens median / avg | 247198 / 234379 | slightly lower / tighter: compaction starts around the 240-255k thresholds |
| compact message chars median / avg | 4938 / 5719 | RISES: the full handoff (~5-10k+ chars) replaces the ~5k summary |
| first post-compact context tokens median / avg | 77819 / 81077 | about the same, may rise slightly (the whole handoff is kept in the context) |
| duration s median / avg | 16 / 24 | -> ~0 s: core's summarizer no longer runs |

