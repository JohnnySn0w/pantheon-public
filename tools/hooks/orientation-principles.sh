#!/bin/bash
# SessionStart hook (T-6398): rulebook/principles.md, RAW and in full.
#
# Split out of handoff-auto-read.sh because Claude Code caps a hook's injected output at
# 10,000 chars and keeps only a 2,000-char preview of anything larger. Kept raw (no
# BEGIN/END markers) to maximise headroom under the 9,000 tripwire in
# tools/test_session_lifecycle_hooks.py. Fail-silent: never blocks session start.
cat >/dev/null 2>&1 || true
f="$HOME/pantheon-config/rulebook/principles.md"
[[ -f "$f" ]] && cat "$f" 2>/dev/null
exit 0
