#!/usr/bin/env bash
# timer-note-test.sh: behavior tests for hooks/timer-note.sh, the PostToolUse hook that asks
# the agent what would make a one-time timer possible sooner. Offline: a temp tree, a fixed clock,
# a stub lane-class; no timer is read or set.
#
#   1. A one-time timer prints one additionalContext object: the booking line when it is new,
#      the "sooner" question a day or more ahead, the customer booking when it moves or goes.
#   2. Every other case is silent: a repeating schedule, a webhook, an update with no new time,
#      a pause, a failed call, another tool, a lane, the off switch, bad input.
#   3. It never blocks: exit 0 and an empty stderr in every case.
#   4. A missing lane-class means foreman (the hook speaks).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
TMP="$(mktemp -d)" || exit 1
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/tree/.claude-config/hooks" "$TMP/tree/.claude-config/bin" "$TMP/home"
cp "$ROOT/.claude-config/hooks/timer-note.sh" "$ROOT/.claude-config/hooks/hooklib.sh" "$TMP/tree/.claude-config/hooks/"
LC="$TMP/tree/.claude-config/bin/lane-class"
lane() { printf '#!/bin/sh\necho %s\n' "$1" > "$LC"; chmod +x "$LC"; }
lane foreman
mkdir -p "$TMP/home/.local/lib/team-ask/team_ask"
NOTE="$TMP/home/.local/lib/team-ask/team_ask/booking-note.json"
printf '{"new":"NEW book it now","moved":"MOVED move that booking too","deleted":"GONE cancel it too"}' > "$NOTE"
fails=0; n=0
T=mcp__t3-code__schedule_task
OK='"{\"scheduledTaskId\":\"x\"}"'
run() { printf '%s' "$1" | env -u T3CODE_THREAD_ID HOME="$TMP/home" OPS_STATE_DIR="$TMP/state" TIMER_NOTE_NOW=2026-12-29T12:00:00Z ${2:-A=1} bash "$TMP/tree/.claude-config/hooks/timer-note.sh" 2>"$TMP/err"; }
pay() { printf '{"session_id":"s","tool_name":"%s","tool_input":%s,"tool_response":%s%s}' "$1" "$2" "${3:-$OK}" "${4:-}"; }
check() { # label want(speaks|silent) payload [env] [text, or !text for "must not say"]
  n=$((n + 1)); local out rc; out="$(run "$3" "${4:-}")"; rc=$?
  local got=silent; [ -z "$out" ] || got=speaks
  if [ "$rc" = 0 ] && [ ! -s "$TMP/err" ] && [ "$got" = "$2" ] \
     && { [ "$2" = silent ] || printf '%s' "$out" | python3 -c 'import json,sys; h=json.load(sys.stdin)["hookSpecificOutput"]; t=sys.argv[1]; c=h["additionalContext"]; assert h["hookEventName"]=="PostToolUse" and (t[1:] not in c if t[0]=="!" else t in c)' "${5:-possible sooner}" 2>/dev/null; }
  then echo "PASS: $1"; else echo "FAIL: $1 (rc=$rc, got $got, want $2)"; fails=$((fails + 1)); fi
}
once() { printf '{"title":"t","prompt":"p","schedule":{"type":"once","runAt":"%s"}}' "$1"; }
check "a timer 38 hours ahead" speaks "$(pay $T "$(once 2026-12-31T02:00:00.000Z)")" "" "in 38 hours"
check "an offset time is read in its zone" speaks "$(pay $T "$(once 2026-12-30T08:00:00-05:00)")" "" "in 25 hours"
check "days ahead" speaks "$(pay $T "$(once 2027-01-05T12:00:00Z)")" "" "in 7 days"
check "exactly a day" speaks "$(pay $T "$(once 2026-12-30T12:00:00Z)")"
check "a schedule sent as a JSON string" speaks "$(pay $T '{"schedule":"{\"type\":\"once\",\"runAt\":\"2027-01-02T02:00:00Z\"}"}')"
MOVE='{"scheduledTaskId":"x","schedule":{"type":"once","runAt":"2027-01-02T02:00:00Z"}}'
check "an update that moves the time" speaks "$(pay $T "$MOVE")"
check "a move names the customer booking" speaks "$(pay $T "$MOVE")" "" "move that booking too"
check "a move does not ask for a new booking" speaks "$(pay $T "$MOVE")" "" "!book it now"
check "a new timer asks which booking" speaks "$(pay $T "$(once 2027-01-02T02:00:00Z)")" "" "book it now"
check "a minute under a day: no sooner question" speaks "$(pay $T "$(once 2026-12-30T11:59:00Z)")" "" "!possible sooner"
check "a minute under a day: still the booking line" speaks "$(pay $T "$(once 2026-12-30T11:59:00Z)")" "" "book it now"
D=mcp__t3-code__delete_scheduled_task
check "a deleted timer" speaks "$(pay $D '{"scheduledTaskId":"x"}')" "" "cancel it too"
check "a delete that failed" silent "$(pay $D '{"scheduledTaskId":"x"}' '{"isError":true,"content":"no"}')"
check "a delete by a subagent" silent "$(pay $D '{"scheduledTaskId":"x"}' "$OK" ',"agent_id":"a1"')"
check "a time in the past" silent "$(pay $T "$(once 2026-12-29T11:00:00Z)")"
check "a daily schedule" silent "$(pay $T '{"schedule":{"type":"fixed_time","timeOfDay":"07:00"}}')"
check "an interval" silent "$(pay $T '{"schedule":{"type":"interval","everyMs":3600000}}')"
check "a webhook" silent "$(pay $T '{"schedule":{"type":"webhook"}}')"
check "a prompt edit with no new time" silent "$(pay $T '{"scheduledTaskId":"x","prompt":"p"}')"
check "a pause" silent "$(pay $T '{"scheduledTaskId":"x","enabled":false,"schedule":{"type":"once","runAt":"2027-01-02T02:00:00Z"}}')"
check "a session cron" silent "$(pay CronCreate '{"cron":"7 * * * *","prompt":"p"}')"
check "a failed call" silent "$(pay $T "$(once 2027-01-02T02:00:00Z)" '{"isError":true,"content":"no"}')"
check "another tool" silent "$(pay Bash '{"command":"ls"}')"
check "a subagent" silent "$(pay $T "$(once 2027-01-02T02:00:00Z)" "$OK" ',"agent_id":"a1"')"
check "an unreadable time" silent "$(pay $T "$(once soon)")"
check "bad JSON" silent '{"tool_name":'
check "empty input" silent ''
check "the off switch" silent "$(pay $T "$(once 2027-01-02T02:00:00Z)")" TIMER_NOTE=0
mv "$NOTE" "$NOTE.away"
check "no calendar on this box: a short timer" silent "$(pay $T "$(once 2026-12-30T11:59:00Z)")"
check "no calendar on this box: a delete" silent "$(pay $D '{"scheduledTaskId":"x"}')"
check "no calendar on this box: the sooner question stays" speaks "$(pay $T "$(once 2027-01-02T02:00:00Z)")"
printf 'not json' > "$NOTE"; check "a broken words file" silent "$(pay $D '{"scheduledTaskId":"x"}')"
printf '[1]' > "$NOTE"; check "a words file of the wrong shape leaves the question alone" speaks "$(pay $T "$(once 2027-01-02T02:00:00Z)")"
mv "$NOTE.away" "$NOTE"
lane t3-lane; check "a T3 lane" silent "$(pay $T "$(once 2027-01-02T02:00:00Z)")"
rm -f "$LC"; check "no lane-class means foreman" speaks "$(pay $T "$(once 2027-01-02T02:00:00Z)")"
echo "timer-note: $((n - fails)) passed, $fails failed"
[ "$fails" = 0 ]
