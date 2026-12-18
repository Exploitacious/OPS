"""standdown_notice: tell a thread's agent, once, that its armed rest stop stood down.

compact-cycle.sh writes $RUNDIR/standdown-<key>.json when an armed cycle ends without a
compaction it can vouch for (its STAND-DOWN NOTICE section): thread, at, armed_at, result,
reason, baton, log, earlier, compact_sent (the /compact request may already have gone out) and
request. WHY a record and not a line in the thread: T3 has no client command that shows text in a
thread without starting a provider turn (checked against T3's OrchestrationV2Command
union: message.dispatch always becomes a run, and system notices are written only by the server
itself), and dispatching a message just to show the notice would start the very turn the
compaction was waiting out. So the agent is told at its next turn instead, and tells the Operator.

Two readers, each consuming the record so it is said once:
  - hooks/rest-stop-notice.sh (UserPromptSubmit): `python3 -I standdown_notice.py hook <rundir>
    <key>` prints the hook's additionalContext JSON, or nothing;
  - bin/rest-stop prep, through take() and render().
take() renames the record to standdown-<key>.json.read first, so two readers racing get it once
(the loser's rename finds no file). A record older than STALE_S is consumed and not shown: the
thread has gone on without it for a day. Standard library only; the hook path never raises.
"""

import datetime
import json
import os
import re
import sys

STALE_S = 24 * 3600
REASON_CAP = 320
# The words compact-cycle.sh's say() puts in front of a reason, and the tail every stand-down line
# carries; the notice keeps the reason itself.
LEAD = re.compile(r"^(ERR_[A-Z_]+|SUPERSEDED|STOOD DOWN|REARMED): ")
TAIL = re.compile(r"; no /compact was sent.*$|; not dispatching /compact.*$")


def file_key(tid):
    """compact-cycle.sh's KEY: tr ':. ' '---' | tr -cd 'A-Za-z0-9-'."""
    return re.sub(r"[^A-Za-z0-9-]", "", tid.translate(str.maketrans(":. ", "---")))


def path(rundir, key):
    return os.path.join(rundir, "standdown-%s.json" % key)


def _parse(value):
    try:
        d = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo is not None else None


def take(rundir, key, now=None):
    """The unread record for KEY, consumed; None when there is none, it is stale, or another
    reader took it first. A record that cannot be parsed comes back as {"unreadable": why}."""
    src = path(rundir, key)
    dst = src + ".read"
    try:
        os.replace(src, dst)
    except FileNotFoundError:
        return None
    except OSError as exc:
        # Said every time until fixed, rather than crashing prep or hiding the stand-down.
        return {"unreadable": "%s could not be taken (%s)" % (src, " ".join(str(exc).split())[:120])}
    try:
        with open(dst, encoding="utf-8") as fh:
            rec = json.load(fh)
        if not isinstance(rec, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as exc:
        return {"unreadable": "%s (%s)" % (dst, " ".join(str(exc).split())[:120])}
    now = now or datetime.datetime.now(datetime.timezone.utc)
    at = _parse(rec.get("at"))
    if at is not None and (now - at).total_seconds() > STALE_S:
        return None
    return rec


def clock(value):
    d = _parse(value)
    return d.astimezone(datetime.timezone.utc).strftime("%H:%M UTC") if d else "an unknown time"


def reason_of(rec):
    text = " ".join(str(rec.get("reason") or "").split())
    text = TAIL.sub("", LEAD.sub("", text))
    return (text[:REASON_CAP] + "...") if len(text) > REASON_CAP else (text or "no reason was recorded")


def render(rec):
    """One line for the agent: what stood down, why, where the baton is, what to do."""
    if rec.get("unreadable"):
        return ("Harness notice (rest-stop): a rest stop on this thread stood down without compacting, and its "
                "record could not be read: %s. Re-arm at the next quiet point (rest-stop prep, then rest-stop arm) "
                "and tell the Operator in one line that the pause did not happen." % rec["unreadable"])
    earlier = rec.get("earlier") or 0
    more = (" (%d earlier stand-down%s on this thread went unread)" % (earlier, "" if earlier == 1 else "s")
            if isinstance(earlier, int) and earlier > 0 else "")
    if rec.get("compact_sent") is True:
        # The request went out, so the thread may well be compacted with only the resume missing:
        # re-arming then would compact it twice.
        return ("Harness notice (rest-stop): your rest stop armed at %s sent /compact%s but the cycle could not "
                "confirm it or send the resume (result %s): %s. The thread may already be compacted. Read its baton "
                "at %s and carry on from it%s; do not re-arm unless this thread still holds the conversation from "
                "before the arming. Tell the Operator in one line what happened. Detail: %s" % (
                    clock(rec.get("armed_at")),
                    (" (request %s)" % rec["request"]) if rec.get("request") else "",
                    rec.get("result") or "unknown", reason_of(rec), rec.get("baton") or "an unknown path", more,
                    rec.get("log") or "the compact-cycle logs"))
    return ("Harness notice (rest-stop): your rest stop armed at %s stood down without compacting (result %s): "
            "%s. Its baton is at %s%s. Re-arm at the next quiet point (rest-stop prep, then rest-stop arm) and "
            "tell the Operator in one line that the pause did not happen. Detail: %s" % (
                clock(rec.get("armed_at")), rec.get("result") or "unknown", reason_of(rec),
                rec.get("baton") or "an unknown path", more, rec.get("log") or "the compact-cycle logs"))


def hook_main(argv):
    """`hook <rundir> <key>`: the UserPromptSubmit output, or nothing. Never raises."""
    try:
        rec = take(argv[0], argv[1])
        if rec is None:
            return 0
        sys.stdout.write(json.dumps({"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "additionalContext": render(rec)}}) + "\n")
    except Exception as exc:
        # A broken notice must never break a turn, so the hook still exits 0; the error goes to
        # stderr (shown when the hook is run by hand) and the record stays in the run dir as .read.
        sys.stderr.write("rest-stop-notice: %s: %s\n" % (type(exc).__name__, exc))
        return 0
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "hook":
        sys.exit(hook_main(sys.argv[2:]))
    sys.stderr.write("usage: standdown_notice.py hook <rundir> <key>\n")
    sys.exit(2)
