#!/usr/bin/env python3
"""Stop hook helper: hold a turn once when its reply announces a compaction pause nobody armed.

Run by unarmed-pause-stop.sh with the Stop payload on stdin. Prints at most one line,
{"decision": "block", "reason": "..."}, and always exits 0.

Why it exists (measured in the harness this was ported from): agents on the card route ended
turns with "I'm pausing briefly to save my working notes; the work resumes by itself" or
"compacting now", and then nothing happened, because the announcement is only text. The pause
is real only when the turn ran `rest-stop prep` and `rest-stop arm` (which start the compactor
that fires /compact once the turn ends). Nothing checked that the words and the arm agreed, so
the thread sat idle and the Operator waited for a compaction that was never requested.

What it does, at a main T3 thread's Stop only:
  1. Passes at once unless this is a main thread on the card route: a Claude session in a T3
     thread ($CARD_THREAD, else $T3CODE_THREAD_ID, not a delegated-task or provider child
     thread), CC_THREAD_CARD not 0, an executable rest-stop beside this hook, no agent_id in
     the payload, and bin/lane-class not saying t3-lane or agent-lane. This is the same test
     hooks/context-watch.sh (rest_stop_thread plus compact_route's executable check),
     bin/session-end (card_route) and bin/rest-stop (lane_class) use, so a helper, a subagent, a
     delegated lane or a workflow lane is never judged: only the main thread compacts.
  2. Reads the turn's final assistant reply and looks for an ANNOUNCEMENT in the agent's own
     forward-looking voice that it is pausing for, or about to run, a compaction or rest stop.
     The rules are at ANNOUNCE below, one family per phrasing seen in transcripts.
     Discussion of compaction ("why compactions fail"), a wait ("I'm pausing here until you
     answer"), the past ("this thread compacted earlier", "back from the pause") and a plan
     ("then I'll compact") are not announcements.
  3. If it found one, asks whether the turn armed a rest stop (transcript_armed, arm_record_live and lock_live below). Armed means
     no block. Not armed means block ONCE, telling the agent to run rest-stop prep and rest-stop arm
     now and end the turn, or to take the claim out of the reply.
  4. A Stop that is already the retry (stop_hook_active), or a second Stop in the same turn, always
     passes: this can never loop.

"Armed in this turn" is decided three ways, any one of which is enough; the three exist because each
one alone has a hole.
  a. THE TRANSCRIPT: a Bash call in this turn that ran `rest-stop arm` (or compact-cycle.sh) and whose
     result carries the line `Armed: <resume path> (arm record <path>).` plus `END YOUR TURN NOW`
     (rest-stop's success output, bin/rest-stop cmd_arm), or compact-cycle.sh's own
     `OK compactor spawned ...` plus `END YOUR TURN NOW` (the hand-run legacy route). This is the
     direct evidence that THIS turn armed. Its hole: a turn that is only a wake-up from a
     notification, where the agent says "the compaction armed earlier fires once this turn ends",
     has no arm in the turn.
  b. THE ARM RECORD: $RUNDIR/arm-<key>.json (key from the thread id as rest-stop computes it) names
     this thread and its armed_at is less than 30 minutes old. rest-stop writes it just before it
     starts the worker and compact-cycle.sh removes it when the cycle dispatches or stands down, so
     its presence means an armed cycle that has neither fired nor stood down: covers the wake-up
     turn above, and a transcript that cannot show the arm. I do not require the record to be newer
     than the turn: that is exactly the wake-up case. Its hole: a record is gone by the time a
     finished cycle is read, which is right (nothing is armed any more).
  c. A LIVE COMPACTOR LOCK: $RUNDIR/<key>.lock/owner names a process that is still the same process
     (pid plus start time from /proc, the rule compact-cycle.sh lock_state uses; a lock with no
     owner file counts for 1500 s). Covers the legacy route, which writes no arm record. Both
     numbers and the rule live in compact-cycle.sh and context-watch.sh; change them together.
Every check errs toward "armed": a block interrupts a working agent, so a doubt means pass.

Fails open (a Stop hook that errors must not wedge a thread that cannot end its turn): any parse
error, unreadable transcript or unexpected shape means no decision, one line appended to
$OPS_STATE_DIR/unarmed-pause-stop.log (default ~/.local/state/ops/) and one on stderr, exit
0. Error logs hold fixed text and an exception class name. Block logs hold session and thread
identifiers and the matched rule family. Reply text can contain credentials in any format, so
neither the log nor the block reason copies it.

No network. One subprocess at most, bin/lane-class, and only after a block is already decided.
Reads the final assistant reply only: a message sent mid-turn (send_to_user) is not judged, and a
turn whose last words are a tool call has no final reply to judge.

Off switches: UNARMED_PAUSE_STOP=0 (the wrapper and here) and CC_THREAD_CARD=0 (the card route is
off, so rest-stop is off). UNARMED_PAUSE_STOP_NOW=<epoch seconds> pins the clock; the selftest
uses it, nothing else should.
"""
import calendar
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

TAIL_BYTES = 4 * 1024 * 1024
TAIL_MAX_BYTES = 64 * 1024 * 1024
MAX_TEXT_CHARS = 200_000
ARM_FRESH_S = 30 * 60          # context-watch.sh BATON_FRESH_S: an arming older than this is abandoned
LOCK_NO_OWNER_MAX_S = 1500     # compact-cycle.sh LOCK_NO_OWNER_MAX_S
STATE_TTL_S = 7 * 86400
LOG_MAX_BYTES = 256 * 1024
ID_OK = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
ISO = re.compile(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?$")

# ---------------------------------------------------------------- announcement rules
#
# Work on one sentence at a time, lower-cased, markdown and quotes stripped. A sentence is an
# announcement when an ANNOUNCE pattern matches it and neither guard below fires. Each family is
# one way agent transcripts in the source harness phrased it; the selftest corpus
# (unarmed-pause-stop-corpus.tsv) holds a synthetic sentence of every one, with the ways each is
# not an announcement. The rules were fitted to that one harness's agent wording: run the selftest
# after any change, and re-check the hit rate on your own transcripts before trusting it.
#
# Voice: the subject is the agent itself ("I", "we", "this thread", "this session") or the
# sentence opens with the verb ("Pausing here to compact", "Taking a short rest stop"). A third
# party ("an agent says it's pausing", "the other box compacts") never matches, which is what keeps a
# reply that explains compaction to the Operator from being read as one.

SUBJ = r"(?:i(?:'m| am| have|'ve)?|we(?:'re| are| have|'ve)?|(?:this|the) (?:thread|session|conversation|chat)(?: itself)?(?: is| has| now| also)*|my (?:working )?context)"
FILL = r"(?:\s+(?:also|now|just|briefly|quickly|shortly|then|first|about to|going to|currently|here|again|now,))*"
QTY = r"(?:a |the |my |its |an )?(?:(?:short|brief|quick|two-minute|first|context|memory|working) )*"
# What the pause is for: the words that say "compaction" without always using the word.
CONTEXTY = (r"(?:compact\w*|context|working (?:memory|notes|context)|(?:my|its|the|our) (?:working )?(?:memory|notes)|"
            r"memory|rest[ -]?stop|reset|clear\w*|free up|tidy|save (?:my|its|the|our) (?:working )?\w+)")
PAUSE_FILLER = (r"(?:\s+(?:here|now|briefly|quickly|shortly|first|again|also|just|for a (?:moment|minute|bit|short while)|"
                r"a (?:moment|minute)|this (?:thread|conversation|session)|the (?:thread|session)))*")

ANNOUNCE = [
    # F1 compacting: "I'm compacting this thread now", "This thread compacts itself after this reply",
    # "I am compacting my context now", "This session is compacting its context now", "I compact."
    ("compacting-now", re.compile(r"\b" + SUBJ + FILL + r"\s+compacting\b")),
    # Present simple only with a "now / after this reply" marker: "The thread compacts itself only where
    # the box can" (a reply describing how a setup behaves) is discussion.
    ("compacts-now", re.compile(r"\b" + SUBJ + FILL + r"\s+compacts(?:\s+itself)?(?:,)?\s+(?:now|here|next|meanwhile|right after|after this (?:reply|message|turn))\b")),
    # "I'm saving state and compacting this long thread now"
    ("and-compacting", re.compile(r"\b(?:i'm|i am|we're|we are)(?:\s+[\w',-]+){0,6}\s+and compacting\b")),
    # "This thread is about to compact its context", "I'm about to pause to clear my working memory"
    ("about-to-compact", re.compile(r"\b(?:(?:this|the) (?:thread|session|conversation) is|i'm|i am|we're) about to (?:compact|pause)\b")),
    # "The thread will compact once this turn ends (compactor worker pid ...)"
    ("will-compact-at-turn-end", re.compile(r"\b(?:this|the) (?:thread|session|conversation) (?:will )?compacts? (?:once|when|as soon as|right after|after) this (?:turn|reply|message) ends\b")),
    # "The compactor is set to compact this thread once I end the turn", "The compactor will compact this
    # thread once I'm idle", "I've saved the state and started the compactor"
    ("compactor-will-compact", re.compile(r"\bthe compactor (?:is set to|will) compact\b")),
    ("started-compactor", re.compile(r"\b(?:i've|i have|we've|we have|i|we)\s+(?:\w+\s+){0,4}?started (?:the |a )compactor\b")),
    # "I am pausing here so the compaction I armed can run"
    ("pausing-so-compaction-runs", re.compile(r"\bpausing(?: here)? so (?:the )?compaction\b")),
    ("compact-verb", re.compile(r"\bi compact\b(?!ed)")),
    # F1b started: "I've started a compaction", "I've saved everything and started the compact"
    ("started-compaction", re.compile(r"\b(?:i've|i have|we've|we have|i|we|has|have)\s+(?:\w+\s+){0,4}?started\s+(?:a |the |my )?(?:context )?compact(?:ion)?\b")),
    # F1c bare opening: "Compacting now.", "Compacting this thread now", "Compacting the context first"
    ("compacting-open", re.compile(r"^(?:and |also |next,? |now,? )?compacting\s+(?:now|here|this|the|my|its|context|memory)\b")),
    # F2 pausing for it: "I'm pausing briefly to compact this thread", "Pausing here to clear space in the
    # conversation", "I'm pausing briefly to save my working notes", "This thread pauses here to compact",
    # "I pause here for a moment to compact this thread", "I'm pausing briefly so the session can compact"
    ("pausing-to-compact", re.compile(
        r"(?:\b" + SUBJ + FILL + r"\s+|^(?:and |also |next,? |now,? )?)(?:pausing|pauses|pause)" + PAUSE_FILLER
        + r"\s+(?:(?:to|for)\s+(?:" + QTY + r")?(?:\w+\s+){0,2}?" + CONTEXTY + r"|so (?:the )?(?:session|thread|i|we) can\s+" + CONTEXTY + r")")),
    # F2b a pause for the reset as a noun phrase opening the reply: "Short pause for the context reset"
    # No leading "a": "A pause for compaction needs the arm" is a sentence about pauses, not the
    # agent's own (caught by the selftest's discussion case).
    ("pause-for-reset", re.compile(r"^(?:short|brief|quick) pause for (?:a |the )?(?:short |brief |quick )?(?:context |memory )?(?:reset|compaction|compact|rest stop)\b")),
    # F3 a rest stop or break: "Taking a short rest stop", "I am taking a short context rest stop now",
    # "I take a context rest stop now", "I'm taking a short pause to compact this conversation",
    # "I'm taking a short compaction break now", "this thread ... is now taking its first rest stop"
    ("taking-rest-stop", re.compile(
        r"(?:\b" + SUBJ + FILL + r"\s+|^(?:and |also |next,? |now,? )?)(?:taking|take|takes)\s+" + QTY + r"(?:rest[ -]?stop|compaction break|compact break)\b")),
    ("taking-pause-to-compact", re.compile(
        r"(?:\b" + SUBJ + FILL + r"\s+|^(?:and |also |next,? |now,? )?)(?:taking|take|takes)\s+" + QTY + r"(?:pause|break)\s+(?:to|for)\s+(?:" + QTY + r")?(?:\w+\s+){0,2}?" + CONTEXTY)),
    # F4 states that it is happening: "Compaction is armed", "compaction is underway", "The rest stop is
    # still armed", "the context compaction is requested", "The compaction runs next", "Context is being
    # compacted now", "the compaction can go ahead", "just before a context compaction"
    ("compaction-state", re.compile(r"\b(?:rest[ -]?stop|compaction|compactor|self-compact)\b[^.;]{0,25}?\b(?:is|are|has been|have been)\s+(?:still |now |already |been )?(?:armed|underway|requested|in progress)\b")),
    ("compaction-armed", re.compile(r"\bcompaction (?:cycle )?(?:armed|runs next|starts next|can go ahead)\b")),
    ("compactor-running", re.compile(r"\bthe compactor is (?:now |still )?running\b")),
    # "This thread will now clear its context and resume from saved state": 'will' is a plan word
    # everywhere else, but 'will now <verb>' about the thread itself is the announcement.
    ("will-now-clear", re.compile(r"\b(?:this|the) (?:thread|session|conversation) will now (?:clear|reset|compact) (?:its|my|the) (?:working )?(?:context|memory)\b")),
    ("finishes-compacting", re.compile(r"\b(?:this|the) (?:thread|session|conversation) finishes compacting\b")),
    ("being-compacted", re.compile(r"\b(?:context|this thread|the thread|this conversation|the conversation)\s+is\s+(?:now\s+)?being compacted\b")),
    ("ending-turn-for-compaction", re.compile(r"\bending the turn so (?:the )?(?:\w+ )?compaction\b")),
    ("just-before-compaction", re.compile(r"\bjust before (?:a |the )?(?:context )?compaction\b")),
    ("after-short-compaction", re.compile(r"\b(?:right )?after a (?:short|brief|quick) (?:context )?(?:compaction|compact)(?: break)?\b")),
]

# A word before the match that turns an announcement into something else: a condition ("if you'd
# rather I compact it now"), a later time ("once the review is in", "after the pause"), a report of what
# somebody said, a denial ("I didn't compact", "I'm not compacting") or a plan ("I'll", "I will").
BEFORE_GUARD = re.compile(
    r"\b(?:if|once|until|unless|when|whenever|before|says?|said|told|asked|ask|how|why|whether|would|could|should|might|may|can|will|won't|cannot|"
    r"in case|never|not|no longer|rather|instead of|want(?:s|ed)? (?:me )?to|plan(?:s|ning)? to|going to|need(?:s|ed)? to|have to|has to|then)\b|n't\b|\bi'll\b|\bwe'll\b")
# Pause-style announcements are ambiguous: "pausing here for your answer" is a wait. Explicit
# compaction wording is not ("I'm compacting while I wait for your answer" is still a compaction),
# so this guard applies only to the families that can be a plain wait.
WAIT_FAMILIES = frozenset({"pausing-to-compact", "pause-for-reset", "taking-pause-to-compact"})
WAIT_GUARD = re.compile(r"\bfor your (?:answer|reply|decision|approval|word|call|go|input|response|confirmation)\b")

FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
INLINE_CODE = re.compile(r"`[^`\n]*`")
QUOTED = re.compile(r"\"[^\"\n]{0,300}\"|“[^”\n]{0,300}”")
LINK = re.compile(r"\[([^\]\n]*)\]\([^)\n]*\)")
SENTENCE = re.compile(r"(?<=[.!?;])\s+")
LEAD = re.compile(r"^[\s>*#\-•]+|^\d+[.)]\s+")


def prepare(text):
    """The sentences of a reply that speak in the agent's own voice, lower-cased and stripped of
    markdown. Code, quoted wording, block quotes and table rows are somebody else's words or data,
    so they are removed: a reply that quotes 'the "pausing to clear working memory" line' is
    discussing the phrase, not saying it."""
    text = text[:MAX_TEXT_CHARS]
    text = FENCE.sub(" ", text)
    text = INLINE_CODE.sub(" ", text)
    text = QUOTED.sub(" ", text)
    text = LINK.sub(r"\1", text)
    text = text.replace("’", "'").replace("**", "").replace("__", "")
    out, conditional = [], False
    for raw in text.split("\n"):
        line = raw.strip()
        if not line or line.startswith(("|", ">")):
            continue
        # Strip the bullet or "3." before splitting into sentences, or the number's own full stop
        # would cut "3. I compact." into "3." and "I compact.".
        is_item = bool(LEAD.match(line)) and not line.startswith("#")
        line = LEAD.sub("", line).strip()
        # "Once the publish shows as complete:" then "3. I compact." The steps under a conditional
        # header are a plan that waits on the condition, so they carry its word into the guard.
        header = False
        if not (conditional and is_item):
            header = line.endswith(":") and bool(re.search(r"\b(?:if|once|when|after|until|before)\b", line.lower()))
        for part in SENTENCE.split(line):
            part = re.sub(r"^\*+|\*+$", "", part.strip()).strip().lower()
            if part:
                out.append(("once " + part) if (conditional and is_item) else part)
        conditional = header or (conditional and is_item)
    return out


def announcement(text):
    """Rule family for the first announcement in the reply, or None."""
    for sentence in prepare(text):
        for family, pattern in ANNOUNCE:
            m = pattern.search(sentence)
            if not m:
                continue
            if BEFORE_GUARD.search(sentence[:m.start()]):
                continue
            if family in WAIT_FAMILIES and WAIT_GUARD.search(sentence):
                continue
            return family
    return None


# ---------------------------------------------------------------- plumbing


def state_dir():
    return Path(os.environ.get("OPS_STATE_DIR") or Path.home() / ".local/state/ops")


def log_path():
    return state_dir() / "unarmed-pause-stop.log"


def now_epoch():
    try:
        return float(os.environ["UNARMED_PAUSE_STOP_NOW"])
    except (KeyError, ValueError):
        return time.time()


def log_line(kind, detail):
    """Append one line to the hook's log. Returns False when it could not (the caller still says
    it on stderr). The file is cut to its newest half past 256 KB."""
    path = log_path()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_epoch()))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > LOG_MAX_BYTES:
                keep = path.read_bytes()[-LOG_MAX_BYTES // 2:]
                path.write_bytes(keep[keep.find(b"\n") + 1:])
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s %s %s\n" % (stamp, kind, detail.replace("\n", " ")))
        return True
    except OSError:
        return False


def warn(what, detail=""):
    """A fail-open: one line in the log file and one on stderr. Fixed text and an exception class
    name only; nothing from a transcript may reach either."""
    where = "logged" if log_line("error", what + (" (" + detail + ")" if detail else "")) else "log unwritable"
    sys.stderr.write("unarmed-pause-stop: %s; failing open, no decision (%s)\n" % (what, where))


def parse_iso(value):
    if not isinstance(value, str):
        return None
    m = ISO.match(value.strip())
    if not m:
        return None
    y, mo, d, h, mi, s = (int(x) for x in m.groups()[:6])
    try:
        epoch = calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0))
    except (ValueError, OverflowError):
        return None
    zone = m.group(7)
    if zone and zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        digits = zone[1:].replace(":", "")
        epoch -= sign * (int(digits[:2]) * 3600 + int(digits[2:4]) * 60)
    return float(epoch)


def file_key(tid):
    """compact-cycle.sh's KEY: tr ':. ' '---' | tr -cd 'A-Za-z0-9-' (same as bin/rest-stop file_key)."""
    return re.sub(r"[^A-Za-z0-9-]", "", tid.translate(str.maketrans(":. ", "---")))


def rundir():
    return Path(os.environ.get("CC_CYCLE_RUNDIR") or Path.home() / ".claude-compact-cycle")


def thread_id():
    return (os.environ.get("CARD_THREAD") or os.environ.get("T3CODE_THREAD_ID") or "").strip()


def on_card_route(tid, hook_dir):
    """True when this session takes the card route: the same test as context-watch.sh
    rest_stop_thread() (a thread key, CC_THREAD_CARD not 0, not a child thread T3 made) plus
    compact_route()'s check that rest-stop is installed and executable. OPS has no Codex adapter,
    so there is no provider test; the hook only ever runs under Claude Code."""
    if not tid or not file_key(tid):
        return False
    if os.environ.get("CC_THREAD_CARD", "1") == "0":
        return False
    if re.match(r"thread:(?:delegated-task|provider):", tid):
        return False  # a thread T3 made for a lane: never a main thread, never compacts
    rest_stop = hook_dir.parent / "bin" / "rest-stop"
    return rest_stop.is_file() and os.access(rest_stop, os.X_OK)


def lane_says_lane(payload_text, hook_dir):
    """True when bin/lane-class calls this session a lane. Any failure of lane-class reads as
    foreman, as rest-stop's lane_class reads it: the earlier route and agent_id tests already
    kept the obvious lanes out, and a missing answer must not be what turns the hook off."""
    import subprocess
    lc = hook_dir.parent / "bin" / "lane-class"
    if not lc.is_file():
        return False
    try:
        p = subprocess.run(["bash", str(lc)], input=payload_text, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return (p.stdout or "").strip() in ("t3-lane", "agent-lane")


# ---------------------------------------------------------------- the transcript


def read_tail(path, size):
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        start = max(0, end - size)
        fh.seek(start)
        data = fh.read(end - start)
    return data, start == 0


def is_real_prompt(record):
    """A user record that opens a turn: words from a person or an injected notice, never a tool
    result."""
    if record.get("type") != "user" or record.get("isSidechain") or record.get("isMeta"):
        return False
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        text = content.strip()
        return bool(text) and not text.startswith("<system-reminder>")
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return False
        return any(isinstance(b, dict) and b.get("type") == "text" and (b.get("text") or "").strip() for b in content)
    return False


def read_turn(path):
    """(records oldest first, the record that opened the turn or None, count of unreadable lines)."""
    size = TAIL_BYTES
    while True:
        data, whole = read_tail(path, size)
        lines = data.split(b"\n")
        if not whole:
            lines = lines[1:]
        records, opener, bad = [], None, 0
        for raw in reversed(lines):
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                bad += 1
                continue
            if not isinstance(record, dict):
                bad += 1
                continue
            if is_real_prompt(record):
                opener = record
                break
            if not record.get("isSidechain"):
                records.append(record)
        if opener is not None or whole:
            records.reverse()
            return records, opener, bad
        if size >= TAIL_MAX_BYTES:
            raise ValueError("turn longer than the read limit")
        size *= 4


def blocks_of(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def result_text(block):
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


def final_reply(records):
    """The turn's last assistant text block, or ''."""
    last = ""
    for record in records:
        message = record.get("message")
        if record.get("type") == "assistant" and isinstance(message, dict):
            for block in blocks_of(message.get("content")):
                if block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                    last = block["text"]
    return last


ARMED_LINE = re.compile(r"(?m)^Armed: .+ \(arm record .+\)\.\s*$")
SPAWNED_LINE = re.compile(r"(?m)^OK compactor spawned ")
ARM_COMMAND = re.compile(r"\brest-stop\b.*\barm\b|\bcompact-cycle(?:\.sh)?\b")


def transcript_armed(records):
    """True when a Bash call in this turn armed a rest stop and says so (see ARMED in the docstring)."""
    commands = {}
    for record in records:
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        for block in blocks_of(message.get("content")):
            btype = block.get("type")
            if record.get("type") == "assistant" and btype == "tool_use" and block.get("name") == "Bash":
                args = block.get("input")
                if isinstance(args, dict) and isinstance(args.get("command"), str):
                    commands[block.get("id")] = args["command"]
            elif record.get("type") == "user" and btype == "tool_result" and not block.get("is_error"):
                command = commands.get(block.get("tool_use_id"))
                if command is None or not ARM_COMMAND.search(command):
                    continue
                text = result_text(block)
                if "END YOUR TURN NOW" in text and (ARMED_LINE.search(text) or SPAWNED_LINE.search(text)):
                    return True
    return False


# ---------------------------------------------------------------- the arm record and the lock


def arm_record_live(tid, now):
    key = file_key(tid)
    try:
        data = json.loads((rundir() / ("arm-%s.json" % key)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("thread") != tid:
        return False
    armed_at = parse_iso(data.get("armed_at"))
    return armed_at is not None and now - armed_at < ARM_FRESH_S


def proc_start(pid):
    """Field 22 of /proc/<pid>/stat (compact-cycle.sh proc_start), or None."""
    try:
        stat = Path("/proc/%d/stat" % pid).read_text()
    except (OSError, ValueError):
        return None
    if ")" not in stat:
        return None
    fields = stat.rsplit(")", 1)[1].split()
    if len(fields) < 20 or fields[0] in ("Z", "X", "x") or not fields[19].isdigit():
        return None
    return int(fields[19])


def lock_live(tid, now):
    """compact-cycle.sh lock_state: 'live' when the owner file's pid still has the recorded start
    time, or when there is no owner file and the lock is under 1,500 s old."""
    lock = rundir() / ("%s.lock" % file_key(tid))
    if not lock.is_dir():
        return False
    try:
        pid, start = (lock / "owner").read_text().split()[:2]
        if pid.isdigit() and start.isdigit() and int(pid) > 0:
            return proc_start(int(pid)) == int(start)
    except (OSError, ValueError):
        pass
    try:
        return now - lock.stat().st_mtime < LOCK_NO_OWNER_MAX_S
    except OSError:
        return False


# ---------------------------------------------------------------- once per turn


def state_file(scope):
    name = scope if ID_OK.fullmatch(scope) else "h-" + hashlib.sha256(scope.encode()).hexdigest()[:32]
    return state_dir() / "unarmed-pause-stop" / (name + ".json")


def blocked_before(scope, key):
    try:
        data = json.loads(state_file(scope).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and key in (data.get("blocked") or [])


def remember_block(scope, key):
    path = state_file(scope)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    blocked = [k for k in (data.get("blocked") or []) if isinstance(k, str)][-19:] if isinstance(data, dict) else []
    blocked.append(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    tmp.write_text(json.dumps({"blocked": blocked}), encoding="utf-8")
    os.replace(tmp, path)
    prune_state(path.parent)


def prune_state(root):
    now = time.time()
    marker = root / ".pruned"
    try:
        if now - marker.stat().st_mtime < 86400:
            return
    except OSError:
        pass
    try:
        for name in os.listdir(root):
            if name.endswith(".json") and now - (root / name).stat().st_mtime > STATE_TTL_S:
                os.unlink(root / name)
        marker.write_text("", encoding="utf-8")
    except OSError:
        pass


def turn_key(opener, records):
    base = opener if opener is not None else (records[0] if records else {})
    seed = "|".join(str(base.get(k, "")) for k in ("uuid", "timestamp")) + "|" + json.dumps(base.get("message"), sort_keys=True)[:200]
    return hashlib.sha256(seed.encode("utf-8", "replace")).hexdigest()[:32]


def scope_of(payload):
    sid = payload.get("session_id")
    if isinstance(sid, str) and sid:
        return sid[:64]
    return "t-" + hashlib.sha256(str(payload.get("transcript_path")).encode("utf-8", "replace")).hexdigest()[:32]


# ---------------------------------------------------------------- the block


def reason_for(hook_dir):
    rest = str((hook_dir.parent / "bin" / "rest-stop").resolve())
    return (
        "Compaction check: your reply says you are pausing for a compaction, but this turn did not arm a rest stop, "
        "so nothing will compact and the thread will just sit idle while the person waits for a pause that never comes. "
        f"Do one of two things now. Either run `{rest} prep` and then `{rest} arm --confirm-arming \"<what you checked>\"`, "
        "and end the turn when it prints END YOUR TURN NOW with nothing after it. Or take the pause out of your reply "
        "and say what you are actually doing."
    )


# ---------------------------------------------------------------- run


def main():
    if os.environ.get("UNARMED_PAUSE_STOP") == "0":
        return
    hook_dir = Path(__file__).resolve().parent
    # Read the payload first even when it is about to be ignored: a helper that exits without
    # draining stdin can SIGPIPE the wrapper's printf (a large last_assistant_message), and the
    # wrapper would then report a failed helper that did nothing wrong.
    raw = sys.stdin.buffer.read().decode("utf-8", "replace")
    # Cheap gates next: a Stop that is not a main thread on the card route costs one env read.
    tid = thread_id()
    if not on_card_route(tid, hook_dir) or not raw.strip():
        return
    try:
        payload = json.loads(raw)
    except ValueError:
        warn("the Stop payload is not JSON")
        return
    if not isinstance(payload, dict):
        warn("the Stop payload is not a JSON object")
        return
    # A subagent's Stop, the retry after a block, or another event is not this hook's business.
    if payload.get("stop_hook_active") or payload.get("agent_id") or payload.get("hook_event_name") not in (None, "Stop"):
        return
    path = payload.get("transcript_path")
    # The reply: the payload's own last_assistant_message when the host sends one (it is the newest
    # text and the transcript can lag it by a write), else the transcript's last assistant text.
    reply = payload.get("last_assistant_message")
    reply = reply if isinstance(reply, str) and reply.strip() else ""
    records, opener = None, None
    if not reply:
        if not isinstance(path, str) or not os.path.isfile(path):
            warn("no readable transcript and no last_assistant_message")
            return
        try:
            records, opener, bad = read_turn(path)
        except (OSError, ValueError) as exc:
            warn("cannot read the transcript", type(exc).__name__)
            return
        if bad:
            warn("the transcript has a line that is not JSON")
            return
        reply = final_reply(records)
    family = announcement(reply)
    if family is None:
        return
    # An announcement. Is there an arm? Read the turn if it has not been read yet.
    if records is None:
        if not isinstance(path, str) or not os.path.isfile(path):
            warn("no readable transcript to check for an arm")
            return
        try:
            records, opener, bad = read_turn(path)
        except (OSError, ValueError) as exc:
            warn("cannot read the transcript", type(exc).__name__)
            return
        if bad:
            warn("the transcript has a line that is not JSON")
            return
    now = now_epoch()
    if transcript_armed(records) or arm_record_live(tid, now) or lock_live(tid, now):
        return
    if lane_says_lane(raw, hook_dir):
        return
    scope, key = scope_of(payload), turn_key(opener, records)
    if blocked_before(scope, key):
        return  # once per turn: a second Stop in the same turn always passes
    try:
        remember_block(scope, key)
    except OSError:
        # Without the record a later Stop in this turn could block again, so do not block at all.
        warn("cannot write the once-per-turn record")
        return
    log_line("block", f"{scope[:12]} thread={file_key(tid)[:12]} family={family}")
    sys.stdout.write(json.dumps({"decision": "block", "reason": reason_for(hook_dir)}) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - a check on a stop must never break the stop
        warn("unexpected %s" % type(exc).__name__)
