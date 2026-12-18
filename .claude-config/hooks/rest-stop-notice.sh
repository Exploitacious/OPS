#!/usr/bin/env bash
# rest-stop-notice.sh: UserPromptSubmit hook. Tells this thread's agent, once, that its armed rest
# stop stood down without compacting, so it re-arms and tells the Operator.
#
# WHY: an armed compaction that stood down (the owner typed after the arming, the thread never
# settled, a damaged arm record, a thread that stayed busy, a failed read) put the baton back as a
# draft and told nobody: the Operator saw an agent say it was pausing and nothing happen. T3
# cannot show a line in a thread without starting a turn, so compact-cycle.sh leaves
# $RUNDIR/standdown-<key>.json (its STAND-DOWN NOTICE section) and this hook puts it in front of
# the agent at the thread's next turn, as the documented hookSpecificOutput additionalContext.
# bin/lib/standdown_notice.py renders and consumes it (rest-stop prep shares it), so each
# stand-down is said once.
#
# Identity is rest-stop's: $CARD_THREAD, else $T3CODE_THREAD_ID; no thread, no output. A
# T3-delegated lane runs under its own thread id, which never has a record (rest-stop refuses
# lanes). The usual case, no record, costs one file test and no Python. Always exits 0: a broken
# notice must never break a turn. The stdin payload is not needed and not read.
#
# Registered on UserPromptSubmit in the Stage-1 settings, behind `test -x`, with a timeout of 5,
# so this file must stay executable (DEPLOYMENT.md, "T3 Code hosts"). Off switch:
# CC_THREAD_CARD=0. Tests: bin/tests/rest-stop-test.py (RestStopNoticeHookTest).
set -u

[ "${CC_THREAD_CARD:-1}" = 0 ] && exit 0
TID="${CARD_THREAD:-${T3CODE_THREAD_ID:-}}"
[ -n "$TID" ] || exit 0
KEY="$(printf '%s' "$TID" | tr ':. ' '---' | tr -cd 'A-Za-z0-9-')"
RUNDIR="${CC_CYCLE_RUNDIR:-${HOME:-}/.claude-compact-cycle}"
[ -f "$RUNDIR/standdown-$KEY.json" ] || exit 0
command -v python3 >/dev/null 2>&1 || exit 0
HOOK_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)" || exit 0
python3 -I "$HOOK_DIR/../bin/lib/standdown_notice.py" hook "$RUNDIR" "$KEY" || true
exit 0
