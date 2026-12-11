#!/bin/bash
# Thin wrapper: SessionStart → vault.py hook session-start.
# stdin/stdout пробрасываем как есть; питон сам читает JSON и пишет ответ.
set -u
exec /usr/bin/env python3 "$HOME/.claude/hooks/vault.py" hook session-start
