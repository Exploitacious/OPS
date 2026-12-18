#!/usr/bin/env bash
# unarmed-pause-stop.sh: Stop hook. When a main T3 thread's final reply announces that it is pausing
# for a compaction or rest stop ("I'm pausing briefly to save my working notes", "compacting now",
# "taking a rest stop") and the turn did not arm one (no successful `rest-stop arm`, no live arm
# record or compactor for the thread), block the stop once: tell the agent to run `rest-stop prep`
# and `rest-stop arm` now, or to take the claim out of the reply.
#
# WHY: in the harness this was ported from, agents announced pauses that never started, because
# nothing checked the words against the arm (the pause was only text), and the thread sat idle
# while the Operator waited. The rules, the three ways "armed" is decided, and the reasons for
# each are in unarmed-pause-stop.py's docstring.
#
# This wrapper keeps the promises the helper cannot keep if it never starts: exit 0 always, print
# nothing on stdout unless the helper prints its one block line, finish inside 8 seconds
# (hook_timeout), and fail open. Fail open is right for a Stop hook: a hook that errors and blocked
# anyway would leave a thread that cannot end its turn, and the cost of a missed catch is the idle
# thread the Operator has without this hook, while the cost of a wrong block is a loop. So an error
# allows the stop and is written to ${OPS_STATE_DIR:-~/.local/state/ops}/unarmed-pause-stop.log.
# Unlike most hooks here the Stage-1 registration has no 2>/dev/null, and this script does not
# silence its own stderr either: the one stderr line is the signal that the check did not run.
#
# Never blocks: a stop that is already the retry (stop_hook_active), a second Stop in the same turn
# after one block, a subagent (agent_id), a lane or helper thread, a session that is off the card
# route (CC_THREAD_CARD=0, no T3 thread id, no executable rest-stop), a reply with no announcement,
# a turn that armed, anything it cannot read, a missing python3, a timeout. No network.
#
# Knobs: UNARMED_PAUSE_STOP=0 turns it off; CC_THREAD_CARD=0 turns it off too (no rest-stop route).
# Claude Code only: it reads Claude Code's transcript shape, like report-lint and askuser-cancel.
# Tests: unarmed-pause-stop-selftest.sh (with unarmed-pause-stop-corpus.tsv).
set -uo pipefail

[ "${UNARMED_PAUSE_STOP:-1}" = "0" ] && exit 0
[ "${CC_THREAD_CARD:-1}" = "0" ] && exit 0
HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGF="${OPS_STATE_DIR:-$HOME/.local/state/ops}/unarmed-pause-stop.log"
# say_open: the one fail-open line, on stderr and in the log (the helper does the same for its own).
say_open() {
  printf 'unarmed-pause-stop: %s; failing open, no decision\n' "$1" >&2
  { mkdir -p "$(dirname "$LOGF")" && printf '%s error %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" >> "$LOGF"; } 2>/dev/null || true
}
# shellcheck source=/dev/null
. "$HOOK_DIR/hooklib.sh" 2>/dev/null || { say_open "hooklib.sh unreadable"; exit 0; }
PY="$(hook_python)" || { say_open "no python3"; exit 0; }
PAYLOAD=""
[ -t 0 ] || PAYLOAD="$(cat 2>/dev/null || true)"
[ -n "$PAYLOAD" ] || exit 0

# Match context-watch.sh's SELF_COMPACT check. On the manual route it tells the
# Operator to run /compact, and asking the agent to arm would contradict it.
BIN="$HOOK_DIR/../bin"
TOKEN_FILE="${OPS_T3_TOKEN_FILE:-$HOME/.config/ops/t3-harness.token}"
[ "$(ops_backend)" = t3code ] && [ "$(uname -s 2>/dev/null)" = Linux ] \
  && command -v setsid >/dev/null 2>&1 && [ -x "$BIN/compact-cycle.sh" ] \
  && [ -x "${T3_API:-$BIN/t3-api.sh}" ] && [ -f "$TOKEN_FILE" ] \
  && [ -r "$TOKEN_FILE" ] && [ -s "$TOKEN_FILE" ] || exit 0

TO="$(hook_timeout)" || TO=""
if [ -n "$TO" ]; then
  out="$(printf '%s' "$PAYLOAD" | "$TO" -k 1 8 "$PY" -I "$HOOK_DIR/unarmed-pause-stop.py")" \
    || { say_open "helper timed out or failed"; exit 0; }
else
  out="$(printf '%s' "$PAYLOAD" | "$PY" -I "$HOOK_DIR/unarmed-pause-stop.py")" \
    || { say_open "helper failed"; exit 0; }
fi
# Only the helper's one block line leaves this script; anything else is dropped.
case "$out" in
  '{"decision": "block", "reason": "'*'"}') printf '%s\n' "$out" ;;
esac
exit 0
