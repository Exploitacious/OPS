#!/usr/bin/env bash
# standard-search.sh: SessionStart hook. Every Bash call of the session, a helper's too, gets
# the machine's own grep and find. It prints nothing.
#
# WHY: Claude Code puts two shell functions named grep and find in front of the real programs
# and runs its built-in ugrep and bfs instead (2.1.358). That grep refuses a window on both
# sides of a word, .{0,200}word.{0,200} ("exceeds complexity limits"), and behind a pipe the
# call still looks like a success; it also leaves out git-ignored files and says nothing. So
# agents reported "not found" about text that was there. EMBEDDED_SEARCH_TOOLS=0 and
# CLAUDE_CODE_EMBEDDED_SEARCH_TOOLS=0 do not switch it off.
#
# Claude Code runs the lines in $CLAUDE_ENV_FILE before each Bash call. Ours goes in once: a
# resume and a compaction run this hook again. No variable (Codex, OpenCode, a run by hand)
# means nothing to do. To turn it off, take its two entries out of the Stage-1 settings.
#
# Test: bin/tests/standard-search-test.sh.
LINE='unset -f grep find 2>/dev/null || true'
[ -n "${CLAUDE_ENV_FILE:-}" ] || exit 0
grep -qxF -- "$LINE" "$CLAUDE_ENV_FILE" 2>/dev/null || printf '%s\n' "$LINE" >> "$CLAUDE_ENV_FILE"
exit 0
