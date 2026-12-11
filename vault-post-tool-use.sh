#!/bin/bash
set -u
exec /usr/bin/env python3 "$HOME/.claude/hooks/vault.py" hook post-tool-use
