#!/usr/bin/env bash
# timer-note.sh - PostToolUse on mcp__t3-code__schedule_task and delete_scheduled_task.
#
# It puts a short note in the main thread's context when that thread sets, moves or deletes a
# one-time timer. It never blocks, never touches the timer and never speaks to the Operator.
#   - set or moved, a day or more ahead: what can you do to make this possible sooner?
#   - set, any time ahead: which kind of booking the work needs, if any.
#   - moved or deleted: a customer's booking does not follow the timer, so move it too.
#
# Why: waiting is what the people this harness serves complain about most. Agents like to set
# dates, so tickets and threads sit around, work drags on and gets bloated. Written rules did not
# change it, because the moment of setting the date is far from the rule; this puts the question
# at that moment. "Why not now?" always finds a reason, so it asks what would make it possible
# sooner. A timer within a day is usually fine. It asks; it does not police, and nothing here
# reads what an agent writes.
# The booking lines: an organization that shows its agents' timers on a calendar can say how work
# others will notice gets booked. The words come from a file its own tooling installs
# (booking-note.json: new, moved, deleted). Without that file there is no booking line.
#
# Silent on purpose:
#   - a repeating schedule (interval, fixed_time) or a webhook: those are standing jobs, not
#     work put off;
#   - an update that sets no new time (a prompt edit, a pause), and a call that failed;
#   - the "sooner" question for a timer under a day (TIMER_NOTE_MIN_MIN, 1440);
#   - a lane (agent_id, or bin/lane-class says so; a missing lane-class means foreman).
# Fails open on every error: exit 0, no output. TIMER_NOTE=0 turns it off.
#
# Registered by Stage 1 settings: PostToolUse, matcher
# mcp__t3-code__(schedule_task|delete_scheduled_task), timeout 5. Claude sessions only. (CronCreate is left out: its
# jobs die with the session, within minutes in T3.)
# Test: bin/tests/timer-note-test.sh. Seams: TIMER_NOTE_NOW (ISO clock), TIMER_NOTE_MIN_MIN,
# TIMER_NOTE_BOOKING (the file with the booking words).
set -uo pipefail
exec 2>/dev/null

[ "${TIMER_NOTE:-1}" = "0" ] && exit 0
HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 0
H="$(cd "$HOOK_DIR/../.." && pwd)" || exit 0
# shellcheck source=/dev/null
. "$HOOK_DIR/hooklib.sh" || exit 0

RAW="$(cat | tr -d '\000')" || exit 0
[ -n "$RAW" ] || exit 0
PY="$(hook_python)" || exit 0

out="$(printf '%s' "$RAW" | "$PY" -c '
import datetime, json, os, sys
try:
    d = json.load(sys.stdin)
    if d.get("agent_id"):
        sys.exit(0)
    tool, i = d.get("tool_name") or "", d.get("tool_input") or {}
    r = d.get("tool_response")
    text = (r if isinstance(r, str) else json.dumps(r)).replace(" ", "")
    if "\"isError\":true" in text or "\"is_error\":true" in text or "OrchestratorMcpFailure" in text:
        sys.exit(0)
    def book(event):
        try:
            with open(os.path.expanduser(os.environ.get("TIMER_NOTE_BOOKING")
                      or "~/.local/lib/team-ask/team_ask/booking-note.json")) as f:
                return str(json.load(f).get(event) or "")
        except (OSError, ValueError, AttributeError):
            return ""
    notes = []
    if tool == "mcp__t3-code__delete_scheduled_task":
        notes.append(book("deleted"))
    elif tool == "mcp__t3-code__schedule_task":
        s = i.get("schedule")
        s = json.loads(s) if isinstance(s, str) else s
        if not isinstance(s, dict) or s.get("type") != "once" or i.get("enabled") is False:
            sys.exit(0)
        utc = datetime.timezone.utc
        iso = lambda v: datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
        at = iso(s["runAt"])
        at = at if at.tzinfo else at.replace(tzinfo=utc)
        now = os.environ.get("TIMER_NOTE_NOW")
        mins = (at - (iso(now) if now else datetime.datetime.now(utc))).total_seconds() / 60
        if mins < 0:
            sys.exit(0)
        when = "in %d minutes" % round(mins) if mins < 90 else "in %d hours" % round(mins / 60) if mins < 2880 else "in %d days" % round(mins / 1440)
        if mins >= float(os.environ.get("TIMER_NOTE_MIN_MIN") or 1440):
            notes.append(
                "This one runs %s. What can you do to make it possible sooner? Trigger the job or event, "
                "test on past data or a test record, let an existing alert watch it, do the prep now. Never wait on a "
                "soak, a warning week or a split into waves you invented. Move it up, or delete it. If more than a day "
                "is really needed, say in your reply, in one line, what you tried and what fixes the date." % when)
        if i.get("scheduledTaskId"):
            notes.append(book("moved"))
        else:
            notes.append(book("new"))
    else:
        sys.exit(0)
    notes = [n for n in notes if n]
    if not notes:
        sys.exit(0)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse",
        "additionalContext": "Timer note. " + " ".join(notes)}}))
except Exception:
    sys.exit(0)
')" || exit 0
[ -n "$out" ] || exit 0

lc="$("$H/.claude-config/bin/lane-class" <<<"$RAW" || true)"
case "$lc" in agent-lane | t3-lane) exit 0 ;; esac
printf '%s\n' "$out"
exit 0
