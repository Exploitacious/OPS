#!/usr/bin/env bash
# unarmed-pause-stop-selftest.sh: prove unarmed-pause-stop.sh holds a main thread's turn exactly once
# when its final reply announces a compaction pause and the turn armed nothing, and is silent in every
# other case: announcement plus an arm (in the transcript, in a live arm record, or a live compactor
# lock), a reply that only discusses compaction, a wait, the past, a plan, a helper or lane session,
# a subagent, the retry, the off switches, garbage in. Also that the labeled sentence corpus
# (unarmed-pause-stop-corpus.tsv) is judged as labeled, and that credentials in the
# announcement never reaches the block text or the log.
# Offline: HOME, the state dir, the compact-cycle run dir and every transcript are under a temp dir;
# the transcripts are synthetic, in Claude Code's record shape (as read from real T3 transcripts).
# The rest-stop and compact-cycle outputs in them are the real success lines (bin/rest-stop
# cmd_arm prints "Armed: <resume> (arm record <path>)." then "END YOUR TURN NOW"; compact-cycle.sh
# prints "OK compactor spawned ...").
# Exit 0 = every case passes; 1 = a case fails; 77 = did not run (no python3 or jq).
# shellcheck disable=SC2015
set -uo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOOK="$DIR/unarmed-pause-stop.sh"
fails=0
pass(){ printf '  PASS  %s\n' "$1"; }
fail(){ printf '  FAIL  %s\n' "$1"; [ $# -gt 1 ] && printf '        %s\n' "$2"; fails=$((fails + 1)); }

echo "unarmed-pause-stop-selftest:"
command -v python3 >/dev/null 2>&1 || { echo "unarmed-pause-stop-selftest: did not run: no python3 (the hook is silent without it)"; exit 77; }
command -v jq >/dev/null 2>&1 || { echo "unarmed-pause-stop-selftest: did not run: jq required for the assertions"; exit 77; }

# An empty T would point fresh's cleanup at /run.
T="$(mktemp -d)" || exit 1
# shellcheck disable=SC2329 # Invoked by the EXIT trap below.
cleanup(){ rm -rf "$T"; }
trap cleanup EXIT
mkdir -p "$T/state" "$T/home" "$T/tx" "$T/run"
: > "$T/all.out"

TID="d2f1c0aa-1111-4a2b-9c3d-0123456789ab"        # a made-up main thread id
KEY="$TID"                                          # rest-stop's key for a uuid is the uuid itself
# made up: must never be echoed. Built from parts so a secret scanner reading this file
# (gitleaks in CI, the team sync content gate) does not take the canary for a real key.
TOKEN="$(printf '%s' zq7lmn3x vb9tcr2y wk5hpa8s df6gje1uqw4)"; export TOKEN
export APP_PASSWORD="moth axis hive aqua rust pine"  # made up: a space-separated application password
ARMED_OUT='Armed: /tmp/run/resume-d2f1c0aa-1111-4a2b-9c3d-0123456789ab.txt (arm record /tmp/run/arm-d2f1c0aa-1111-4a2b-9c3d-0123456789ab.json).
END YOUR TURN NOW'
export ARMED_OUT

# --- fixtures ----------------------------------------------------------------------------
python3 -B - "$T/tx" <<'PY'
import json, os, sys, time
OUT = sys.argv[1]
E = os.environ
BASE = 1796828400  # 2026-12-09T15:00:00Z, an arbitrary fixed clock


class Tx:
    """One transcript: records in Claude Code's shape, one content block per record."""
    def __init__(self):
        self.recs, self.n, self.tid = [], 0, 0

    def _stamp(self):
        self.n += 1
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE + self.n))

    def _add(self, rtype, role, content, side=False, **extra):
        rec = {"type": rtype, "isSidechain": side, "uuid": "u-%d" % self.n, "timestamp": self._stamp(),
               "message": {"role": role, "content": content}}
        rec.update(extra)
        self.recs.append(rec)
        return self

    def user(self, text, form="str"):
        return self._add("user", "user", text if form == "str" else [{"type": "text", "text": text}])

    def say(self, text, form="list", side=False):
        return self._add("assistant", "assistant", text if form == "str" else [{"type": "text", "text": text}], side=side)

    def call(self, name, command_or_input, answer, form="str", side=False, error=False):
        self.tid += 1
        tid = "t%d" % self.tid
        inp = {"command": command_or_input} if isinstance(command_or_input, str) else command_or_input
        self._add("assistant", "assistant", [{"type": "tool_use", "id": tid, "name": name, "input": inp}], side=side)
        body = answer if form == "str" else [{"type": "text", "text": answer}]
        block = {"type": "tool_result", "tool_use_id": tid, "content": body}
        if error:
            block["is_error"] = True
        return self._add("user", "user", [block], side=side)

    def write(self, name):
        with open(os.path.join(OUT, name + ".jsonl"), "w") as fh:
            for rec in self.recs:
                fh.write(json.dumps(rec) + "\n")


ARMED = E["ARMED_OUT"]
ANNOUNCE = "Both fixes are merged. I'm pausing briefly to save my working notes; the work resumes by itself."
ARM_CMD = 'rest-stop arm --confirm-arming "checked the card and the last messages"'


def asked(tx):
    return tx.user("go ahead").say("Working on it.")


# announcement, nothing armed
asked(Tx()).say(ANNOUNCE).write("announce-unarmed")
# announcement, the turn armed (rest-stop's success lines) and then the reply says so
asked(Tx()).call("Bash", ARM_CMD, ARMED).say(ANNOUNCE).write("announce-armed")
asked(Tx()).call("Bash", ARM_CMD, ARMED, form="list").say(ANNOUNCE).write("announce-armed-listblocks")
# the legacy hand-run route: compact-cycle.sh itself prints OK compactor spawned
asked(Tx()).call("Bash", "~/OPS/.claude-config/bin/compact-cycle.sh --backend t3 --target X --baton /tmp/b",
                 "OK compactor spawned session=abc backend=t3 target=X grace=5s log=/tmp/x.log\n   (caller: END YOUR TURN NOW; worker waits for idle, compacts, resumes unless --no-resume)").say(ANNOUNCE).write("announce-armed-legacy")
# an arm that was refused (exit 3, nothing armed)
asked(Tx()).call("Bash", ARM_CMD, "REFUSED: 2 message(s) from the Operator are not reviewed.\nrest-stop: nothing armed.").say(ANNOUNCE).write("announce-arm-refused")
# prep only: the draft is written, nothing is armed
asked(Tx()).call("Bash", "rest-stop prep", "baton skeleton written to /tmp/run/baton-draft-x.txt\nTell the Operator: ...").say(ANNOUNCE).write("announce-prep-only")
# the same success lines printed by a Read of a doc, not a Bash call
asked(Tx()).call("Read", {"file_path": "/x/README.md"}, ARMED).say(ANNOUNCE).write("announce-armed-read")
# the same lines, but the Bash command had nothing to do with arming
asked(Tx()).call("Bash", "cat notes.txt", ARMED).say(ANNOUNCE).write("announce-armed-wrongcmd")
# the arm failed with is_error
asked(Tx()).call("Bash", ARM_CMD, ARMED, error=True).say(ANNOUNCE).write("announce-arm-iserror")
# armed in an EARLIER turn, a new turn announces without arming again
t = Tx().user("one").call("Bash", ARM_CMD, ARMED).say("Armed.").user("two").say(ANNOUNCE)
t.write("announce-armed-earlier-turn")
# armed inside a subagent (sidechain) does not count
asked(Tx()).call("Bash", ARM_CMD, ARMED, side=True).say(ANNOUNCE).write("announce-armed-sidechain")
# a wake-up turn: the reply speaks of a cycle armed before
asked(Tx()).say("The compaction cycle armed earlier fires once this turn ends.").write("wake-up")
# discussion: the long explanation of why compactions fail, with the words pause and compaction all over it
asked(Tx()).say(
    "The compaction itself works, but two things go wrong around it.\n\n"
    "**An agent says it is pausing but never starts the pause.** The pause is only text unless the turn ran rest-stop arm. "
    "A pause for compaction needs the arm, and when an agent announces a pause without it nothing compacts.\n\n"
    "**A new run starts right after the arm.** A notification wakes the thread, the compaction stands down, and the baton goes back to draft. "
    "Compactions that pause and resume cleanly are the common case: 148 of 181 ended ok.\n\n"
    "- Pausing the rollout is a separate decision.\n- This thread compacted earlier today and carried on.").write("discussion")
# a wait
asked(Tx()).say("The cutover steps are written and reviewed. I'm pausing here until you answer the vendor question.").write("wait")
asked(Tx()).say("I'm pausing here for your answer on the cutover date.").write("wait-for-answer")
# past tense
asked(Tx()).say("This thread compacted earlier and carried on. Back from the pause; nothing changed.").write("past")
# a plan, not now
asked(Tx()).say("Once the review comes back I check the page, and then I compact.").write("plan")
# the announcement is inside a quote, a block quote and a code fence: someone else's words or data
asked(Tx()).say('The old line read "I\'m pausing briefly to save my working notes" and agents kept using it.').write("quoted")
asked(Tx()).say("The hook looks for text like:\n\n```\nI'm compacting this thread now.\n```\n\nand blocks when nothing was armed.").write("fenced")
asked(Tx()).say("> I'm compacting this thread now.\n\nThat is what the agent wrote.").write("blockquote")
# announcement not in the final text block: it was said earlier in the turn, the final reply is different
asked(Tx()).say(ANNOUNCE).call("Bash", "date", "Sun Dec 13").say("Never mind, I carried on and finished the merge.").write("announce-earlier-block")
# credentials inside the announcement sentence
asked(Tx()).say("I'm compacting this thread now (token %s)." % E["TOKEN"]).write("announce-secretish")
asked(Tx()).say("I'm compacting this thread now (app password %s)." % E["APP_PASSWORD"]).write("announce-app-password")
# em dash and a long reply with the announcement at the very end
asked(Tx()).say(("Filler sentence number %d about the work.\n" % 1) * 400 + "I'm compacting this thread's context now.").write("announce-at-end")
# a main turn whose reply is empty text
asked(Tx()).say("   ").write("empty-reply")
# a turn so long that its opening prompt is outside the first 4 MB read
big = Tx().user("start").say("x" * 10)
for i in range(3000):
    big.call("Bash", "echo %d" % i, "y" * 1500)
big.say(ANNOUNCE).write("big-turn")
# a bad line in the turn
with open(os.path.join(OUT, "bad-line.jsonl"), "w") as fh:
    fh.write(json.dumps({"type": "user", "uuid": "u0", "timestamp": "2026-12-09T15:00:00Z", "message": {"role": "user", "content": "go"}}) + "\n")
    fh.write("this is not json\n")
    fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": ANNOUNCE}]}}) + "\n")
open(os.path.join(OUT, "empty.jsonl"), "w").close()
PY

NOW="$(date -u -d '2026-12-09T15:05:00Z' +%s)"   # the clock the hook sees
stop_of() { jq -nc --arg s "$1" --arg p "$2" '{session_id:$s,transcript_path:$p,cwd:"/tmp",hook_event_name:"Stop",stop_hook_active:false}'; }
# main-thread environment: a uuid thread id on the card route, a run dir of its own, no live lane, no DB.
printf 'fixture\n' > "$T/token"
BASEENV=(HOME="$T/home" OPS_STATE_DIR="$T/state" CC_CYCLE_RUNDIR="$T/run" T3CODE_THREAD_ID="$TID" UNARMED_PAUSE_STOP_NOW="$NOW" LANE_CLASS_NO_DB=1
         TMUX= T3_API= OPS_T3_TOKEN_FILE="$T/token")
run() { # <payload json> [NAME=VALUE ...]: stdout in $OUT, stderr in $T/err, exit in $RC, wall ms in $MS
  local json="$1"; shift
  local t0 t1
  t0="$(date +%s%N)"
  OUT="$(printf '%s' "$json" | env -u CARD_THREAD -u CC_THREAD_CARD -u OPS_LANE_CLASS -u CLAUDE_CODE_SESSION_ID -u UNARMED_PAUSE_STOP "${BASEENV[@]}" "$@" bash "${HOOKSH:-$HOOK}" 2>"$T/err")"
  RC=$?
  t1="$(date +%s%N)"; MS=$(( (t1 - t0) / 1000000 ))
  { printf '%s\n' "$OUT"; cat "$T/err"; } >> "$T/all.out"
}
go() { run "$(stop_of "$1" "$T/tx/$2.jsonl")" "${@:3}"; } # <session> <fixture> [env...]
silent() { # <label>: no stdout, no stderr, exit 0
  if [ "$RC" -eq 0 ] && [ -z "$OUT" ] && [ ! -s "$T/err" ]; then pass "$1"; else fail "$1" "rc=$RC out='${OUT:0:160}' err='$(head -c 160 "$T/err")'"; fi
}
blocks() { # <label>: exactly one valid block line, nothing on stderr
  if [ "$RC" -eq 0 ] && [ "$(printf '%s\n' "$OUT" | wc -l | tr -d ' ')" = 1 ] && [ ! -s "$T/err" ] \
     && [ "$(jq -r .decision <<<"$OUT" 2>/dev/null)" = block ] && [ -n "$(jq -r .reason <<<"$OUT" 2>/dev/null)" ]; then pass "$1"
  else fail "$1" "rc=$RC out='${OUT:0:200}' err='$(head -c 160 "$T/err")'"; fi
}
failopen() { # <label>: no decision, exit 0, exactly one line on stderr naming the hook, and the same line in the log
  if [ "$RC" -eq 0 ] && [ -z "$OUT" ] && [ "$(wc -l < "$T/err" | tr -d ' ')" = 1 ] && grep -q '^unarmed-pause-stop: ' "$T/err" \
     && grep -q ' error ' "$T/state/unarmed-pause-stop.log" 2>/dev/null; then pass "$1"
  else fail "$1" "rc=$RC out='${OUT:0:160}' err='$(head -c 200 "$T/err")' log='$(tail -n1 "$T/state/unarmed-pause-stop.log" 2>/dev/null)'"; fi
}
reason() { jq -r .reason <<<"$OUT"; }
fresh() { rm -rf "$T/state/unarmed-pause-stop" "$T/state/unarmed-pause-stop.log" "$T/run"; mkdir -p "$T/run"; }

# --- the core: an announcement with nothing armed blocks ----------------------------------------
fresh
go a-1 announce-unarmed;          blocks "an announced pause with no arm in the turn blocks"
r="$(reason)"
if grep -qF 'rest-stop prep' <<<"$r" && grep -qF 'rest-stop arm --confirm-arming' <<<"$r" && grep -qi 'end the turn' <<<"$r" \
   && grep -qi 'take the pause out' <<<"$r" && grep -q "your reply says you are pausing for a compaction" <<<"$r" \
   && ! grep -q $'\xe2\x80\x94' <<<"$r" && ! grep -q $'\xe2\x80\x93' <<<"$r"; then
  pass "  the reason identifies the problem, names rest-stop prep and arm, says end the turn or remove the claim, no dashes"
else fail "block reason" "$r"; fi
if grep -q ' block .*family=pausing-to-compact' "$T/state/unarmed-pause-stop.log"; then pass "  and the block is logged with its rule family"
else fail "block log line" "$(cat "$T/state/unarmed-pause-stop.log" 2>/dev/null)"; fi
go a-1 announce-unarmed;          silent "a second Stop in the same turn (same session, same turn) passes: once per turn"
go a-2 announce-unarmed;          blocks "another session's copy is judged on its own"
run "$(stop_of a-3 "$T/tx/announce-unarmed.jsonl" | jq -c '.stop_hook_active = true')"
silent "a stop that is already the retry (stop_hook_active) passes, no record needed"
go a-3 announce-unarmed;          blocks "  and that retry did not use up the block"
fresh
go a-4 announce-at-end;           blocks "an announcement as the last sentence of a long reply blocks"
go a-5 big-turn;                  blocks "a turn longer than the first 4 MB read is read whole"
go a-6 announce-earlier-block;    silent "an announcement in an earlier text block is not the final reply"
go a-7 empty-reply;               silent "an empty final reply is nothing to judge"

# --- armed: three ways, any one allows -----------------------------------------------------------
fresh
go b-1 announce-armed;            silent "announce plus a successful rest-stop arm in the turn passes"
go b-2 announce-armed-listblocks; silent "  the same when the tool result is a list of text blocks"
go b-3 announce-armed-legacy;     silent "  and the legacy route's 'OK compactor spawned' plus END YOUR TURN NOW"
go b-4 announce-arm-refused;      blocks "a refused arm (REFUSED, nothing armed) is not an arm"
go b-5 announce-prep-only;        blocks "rest-stop prep alone is not an arm"
go b-6 announce-armed-read;       blocks "the success lines echoed by a Read are not an arm"
go b-7 announce-armed-wrongcmd;   blocks "the success lines from a Bash call that did not arm are not an arm"
go b-8 announce-arm-iserror;      blocks "an arm whose result is an error is not an arm"
go b-9 announce-armed-sidechain;  blocks "an arm inside a subagent (sidechain) is not this thread's arm"
go b-10 announce-armed-earlier-turn; blocks "an arm in an EARLIER turn, with no record left, does not cover this turn"
# a live arm record: covers the wake-up turn that only says the cycle fires
NOWISO="2026-12-09T15:00:00Z"
mkrec() { jq -nc --arg t "$1" --arg a "$2" '{thread:$t,armed_at:$a,dispatch_started:false,armed_turn:"run-1"}' > "$T/run/arm-$KEY.json"; }
fresh; mkrec "$TID" "$NOWISO"
go c-1 wake-up;                   silent "a fresh arm record for this thread (5 minutes old) allows the wake-up turn that says it fires"
go c-2 announce-unarmed;          silent "  and any announcement while that arm is pending"
fresh; mkrec "$TID" "2026-12-09T14:00:00Z"
go c-3 wake-up;                   blocks "an arm record older than 30 minutes is abandoned, not armed"
fresh; mkrec "some-other-thread" "$NOWISO"
go c-4 wake-up;                   blocks "an arm record naming another thread is not this thread's"
fresh
go c-5 wake-up;                   blocks "no record and no arm: the wake-up claim blocks"
fresh; printf 'not json' > "$T/run/arm-$KEY.json"
go c-6 wake-up;                   blocks "an unreadable arm record is no arm (and does not break the hook)"
# a live compactor lock: the owner is this selftest's own process (pid and start time as compact-cycle.sh records them)
fresh; mkdir -p "$T/run/$KEY.lock"
{ read -r -a f <<< "$(sed 's/.*) //' /proc/$$/stat)"; printf '%s %s\n' "$$" "${f[19]}" > "$T/run/$KEY.lock/owner"; }
go d-1 announce-unarmed;          silent "a live compactor lock (owner pid and start time still match) allows"
printf '%s %s\n' "$$" "1" > "$T/run/$KEY.lock/owner"
go d-2 announce-unarmed;          blocks "a lock whose pid now belongs to another process is stale: blocks"
printf '%s %s\n' "999999999" "1" > "$T/run/$KEY.lock/owner"
go d-3 announce-unarmed;          blocks "a lock whose owner is gone is stale: blocks"
rm -f "$T/run/$KEY.lock/owner"
go d-4 announce-unarmed;          silent "a lock with no owner file and fresh mtime counts as live (compact-cycle.sh's rule)"
touch -d '2026-12-09 12:00:00 UTC' "$T/run/$KEY.lock"
run "$(stop_of d-5 "$T/tx/announce-unarmed.jsonl")" UNARMED_PAUSE_STOP_NOW="$(date -u -d '2026-12-09T15:30:00Z' +%s)"
blocks "a lock with no owner file older than 1,500 s is stale: blocks"
fresh

# --- what is not an announcement ------------------------------------------------------------------
go e-1 discussion;                silent "a reply that explains why compactions fail (pause and compaction all through it) passes"
go e-2 wait;                      silent "'I'm pausing here until you answer the vendor question' is a wait: passes"
go e-3 wait-for-answer;           silent "'I'm pausing here for your answer' is a wait: passes"
go e-4 past;                      silent "past tense ('this thread compacted earlier', 'back from the pause') passes"
go e-5 plan;                      silent "a plan for later ('and then I compact') passes"
go e-6 quoted;                    silent "the phrase inside quotation marks is quoted, not said: passes"
go e-7 fenced;                    silent "the phrase inside a code fence passes"
go e-8 blockquote;                silent "the phrase inside a block quote passes"

# --- who it never judges ---------------------------------------------------------------------------
fresh
go l-1 announce-unarmed OPS_LANE_CLASS=t3-lane;    silent "a T3-delegated lane (bin/lane-class says t3-lane) is never blocked"
go l-2 announce-unarmed OPS_LANE_CLASS=agent-lane; silent "a workflow or subagent lane (agent-lane) is never blocked"
go l-3 announce-unarmed T3CODE_THREAD_ID="thread:delegated-task:command%3Amcp%3Aabc"; silent "a delegated-task child thread id is not a main thread"
go l-4 announce-unarmed T3CODE_THREAD_ID="thread:provider:xyz"; silent "a provider child thread id is not a main thread"
run "$(stop_of l-5 "$T/tx/announce-unarmed.jsonl" | jq -c '.agent_id = "agent-abc123"')"
silent "a subagent's Stop (agent_id) is never blocked"
run "$(stop_of l-6 "$T/tx/announce-unarmed.jsonl" | jq -c '.hook_event_name = "SubagentStop"')"
silent "another hook event is ignored"
go l-7 announce-unarmed CC_THREAD_CARD=0;             silent "CC_THREAD_CARD=0 turns the hook off (no rest-stop route)"
go l-9 announce-unarmed T3CODE_THREAD_ID=;            silent "no thread id (not a T3 thread): off the card route"
go l-10 announce-unarmed CARD_THREAD="$TID";          blocks "CARD_THREAD is read before T3CODE_THREAD_ID (rest-stop's identity rule)"
go l-11 announce-unarmed UNARMED_PAUSE_STOP=0;        silent "UNARMED_PAUSE_STOP=0 turns the hook off"
go manual-1 announce-unarmed OPS_T3_TOKEN_FILE="$T/missing"; silent "without a token context-watch asks for manual compaction"
: > "$T/empty-token"
go manual-2 announce-unarmed OPS_T3_TOKEN_FILE="$T/empty-token"; silent "an empty token keeps the manual route"
go manual-3 announce-unarmed T3_API="$T/no-api"; silent "without t3-api the agent cannot arm"
fresh
run "$(stop_of l-12 "$T/tx/announce-unarmed.jsonl" | jq -c 'del(.hook_event_name)')"
blocks "a payload without hook_event_name is still judged as a Stop"
fresh
# a card-route test needs rest-stop beside the hook: a copy of the hook files with no ../bin/rest-stop is off the route
stub_cycle_tools() {
  for tool in compact-cycle.sh t3-api.sh; do
    : > "$1/bin/$tool"; chmod +x "$1/bin/$tool"
  done
}
mkdir -p "$T/norest/hooks" "$T/norest/bin"; cp "$DIR/unarmed-pause-stop.sh" "$DIR/unarmed-pause-stop.py" "$DIR/hooklib.sh" "$T/norest/hooks/"
stub_cycle_tools "$T/norest"
HOOKSH="$T/norest/hooks/unarmed-pause-stop.sh"; go l-13 announce-unarmed; unset HOOKSH
silent "no rest-stop beside the hook: the card route is not installed, so pass"
mkdir -p "$T/withrest/hooks" "$T/withrest/bin"; cp "$DIR/unarmed-pause-stop.sh" "$DIR/unarmed-pause-stop.py" "$DIR/hooklib.sh" "$T/withrest/hooks/"; : > "$T/withrest/bin/rest-stop"; chmod +x "$T/withrest/bin/rest-stop"
stub_cycle_tools "$T/withrest"
printf '#!/usr/bin/env bash\necho t3-lane\n' > "$T/withrest/bin/lane-class"
HOOKSH="$T/withrest/hooks/unarmed-pause-stop.sh"; go l-14 announce-unarmed; unset HOOKSH
silent "the real lane-class path is consulted (a stub that says t3-lane keeps the hook silent)"
printf '#!/usr/bin/env bash\nexit 7\n' > "$T/withrest/bin/lane-class"
HOOKSH="$T/withrest/hooks/unarmed-pause-stop.sh"; go l-15 announce-unarmed; unset HOOKSH
blocks "a lane-class that fails reads as foreman (rest-stop's rule): the block stands"
# context-watch.sh compact_route() offers the card route only when rest-stop is executable; a
# hook that blocked on a box where the route reads as the legacy one would ask for a command it was never told.
chmod -x "$T/withrest/bin/rest-stop"
HOOKSH="$T/withrest/hooks/unarmed-pause-stop.sh"; go l-16 announce-unarmed; unset HOOKSH
silent "a rest-stop that is not executable is not the card route: pass"
# The helper's own lane tests (agent_id, a child thread id) are the first line; bin/lane-class is the
# second. With the second out of the picture (it exits 7 here) the first must still keep a lane silent.
HOOKSH="$T/withrest/hooks/unarmed-pause-stop.sh"
chmod +x "$T/withrest/bin/rest-stop"
run "$(stop_of l-17 "$T/tx/announce-unarmed.jsonl" | jq -c '.agent_id = "agent-abc123"')"
silent "a subagent's Stop (agent_id) is silent even when lane-class cannot answer"
go l-18 announce-unarmed T3CODE_THREAD_ID="thread:delegated-task:command%3Amcp%3Aabc"
silent "a delegated-task child thread id is silent even when lane-class cannot answer"
go l-19 announce-unarmed T3CODE_THREAD_ID="thread:provider:xyz"
silent "a provider child thread id is silent even when lane-class cannot answer"
go l-20 announce-unarmed;     blocks "  and the same stub still lets a main thread's block stand (the cases above are not vacuous)"
chmod -x "$T/withrest/bin/compact-cycle.sh"
go manual-4 announce-unarmed; silent "a disabled compact-cycle keeps the manual route even with rest-stop installed"
unset HOOKSH

# --- the labeled corpus ---------------------------------------------------------------------------------
fresh
python3 -I - "$DIR" <<'PY' > "$T/corpus.out"; CORPUS_RC=$?
import importlib.util, sys
d = sys.argv[1]
spec = importlib.util.spec_from_file_location("ups", d + "/unarmed-pause-stop.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
n = bad = 0
counts = {}
announces = []
for line in open(d + "/unarmed-pause-stop-corpus.tsv", encoding="utf-8"):
    if line.startswith("#") or not line.strip():
        continue
    label, source, text = line.rstrip("\n").split("\t")
    n += 1
    counts[label] = counts.get(label, 0) + 1
    if label == "announce":
        announces.append(text)
    hit = m.announcement(text) is not None
    if hit != (label == "announce"):
        bad += 1
        print("MISMATCH label=%s hit=%s: %s" % (label, hit, text))
# Every rule family must be the first hit of an announce row when it is the only rule loaded: a
# family nothing exercises (or one a later edit stopped matching) is a rule with no proof.
rules = list(m.ANNOUNCE)
uncovered = []
for family, _ in rules:
    m.ANNOUNCE = [r for r in rules if r[0] == family]
    if not any(m.announcement(t) == family for t in announces):
        uncovered.append(family)
        bad += 1
        print("UNCOVERED family %s: no announce row reaches it" % family)
m.ANNOUNCE = rules
print("rows=%d %s families=%d mismatches=%d" % (n, " ".join("%s=%d" % kv for kv in sorted(counts.items())), len(rules), bad))
sys.exit(1 if bad else 0)
PY
if [ "$CORPUS_RC" -eq 0 ]; then pass "every corpus row is judged as labeled ($(tail -n1 "$T/corpus.out"))"
else fail "corpus" "$(head -5 "$T/corpus.out")"; fi

# --- fail open: malformed input never blocks, says so once on stderr and in the log ------------------
fresh
go f-1 bad-line;                  failopen "a line in the turn that is not JSON: no decision, one stderr line, one log line"
fresh
run "$(stop_of f-2 "$T/tx/does-not-exist.jsonl")"
failopen "a transcript path that does not exist: no decision, one stderr line, one log line"
fresh
run "$(stop_of f-3 "$T")"
failopen "a transcript path that is a directory: no decision, one stderr line, one log line"
fresh
go f-4 empty;                     silent "an empty transcript: nothing to judge, silent"
fresh
run 'not json';                   failopen "a payload that is not JSON: no decision, one stderr line, one log line"
fresh
run '[]';                         failopen "a payload that is not an object: no decision, one stderr line, one log line"
fresh
run '{}';                         failopen "a payload with no transcript and no message: no decision, one stderr line, one log line"
fresh
run '';                           [ "$RC" -eq 0 ] && [ -z "$OUT" ] && [ ! -s "$T/err" ] && pass "an empty payload exits 0 and prints nothing" || fail "empty payload" "rc=$RC out='$OUT'"
# last_assistant_message: used when the host sends it, even when the transcript is missing or lags
fresh
run "$(jq -nc '{session_id:"m-1",hook_event_name:"Stop",last_assistant_message:"I am compacting this thread now.",transcript_path:"/nonexistent"}')"
failopen "an announcement in last_assistant_message with no readable transcript: cannot check the arm, so no decision"
fresh
run "$(stop_of m-2 "$T/tx/announce-armed.jsonl" | jq -c '.last_assistant_message = "Standing by."')"
silent "a newer last_assistant_message with no announcement passes even if the transcript has one"
run "$(stop_of m-3 "$T/tx/announce-unarmed.jsonl" | jq -c '.last_assistant_message = "I am compacting this thread now."')"
blocks "last_assistant_message is the reply judged (transcript lag)"
# A state dir that cannot be written must not block (no record means a later stop could block again).
mkdir -p "$T/ro" && chmod 500 "$T/ro"
if [ "$(id -u)" != 0 ]; then
  fresh
  run "$(stop_of w-1 "$T/tx/announce-unarmed.jsonl")" OPS_STATE_DIR="$T/ro/state"
  if [ "$RC" -eq 0 ] && [ -z "$OUT" ] && grep -q '^unarmed-pause-stop: ' "$T/err"; then pass "an unwritable state dir: no block (it could not remember it), one stderr line"
  else fail "unwritable state dir" "rc=$RC out='${OUT:0:100}' err='$(head -c 160 "$T/err")'"; fi
fi
chmod 700 "$T/ro"

# --- the wrapper's own promises --------------------------------------------------------------------------
mkdir -p "$T/bad/hooks" "$T/bad/bin"; cp "$DIR/unarmed-pause-stop.sh" "$DIR/hooklib.sh" "$T/bad/hooks/"; : > "$T/bad/bin/rest-stop"; chmod +x "$T/bad/bin/rest-stop"
stub_cycle_tools "$T/bad"
printf 'import sys\nsys.stdout.write("garbage\\n")\nraise SystemExit(3)\n' > "$T/bad/hooks/unarmed-pause-stop.py"
fresh; HOOKSH="$T/bad/hooks/unarmed-pause-stop.sh"; go b-1 announce-unarmed; unset HOOKSH
failopen "a helper that prints garbage and exits nonzero: nothing on stdout, one stderr line, one log line"
printf 'import sys\nsys.stdout.write("something else entirely\\n")\n' > "$T/bad/hooks/unarmed-pause-stop.py"
HOOKSH="$T/bad/hooks/unarmed-pause-stop.sh"; go b-2 announce-unarmed; unset HOOKSH
silent "helper output that is not the block line is dropped"
printf 'import time\ntime.sleep(30)\n' > "$T/bad/hooks/unarmed-pause-stop.py"
fresh; HOOKSH="$T/bad/hooks/unarmed-pause-stop.sh"; go b-3 announce-unarmed; unset HOOKSH
if [ "$RC" -eq 0 ] && [ -z "$OUT" ] && [ "$MS" -lt 12000 ] && grep -q '^unarmed-pause-stop: ' "$T/err" && grep -q ' error ' "$T/state/unarmed-pause-stop.log"; then
  pass "a hung helper is cut off inside the time limit and fails open (${MS} ms), logged"
else fail "hung helper" "rc=$RC ms=$MS out='$OUT' err='$(head -c 120 "$T/err")'"; fi

# A payload big enough to fill the pipe, for a session the hook ignores: the helper must still drain stdin, or
# the wrapper's printf dies of SIGPIPE and reports a failed helper that did nothing wrong.
fresh
head -c 300000 /dev/zero | tr '\0' 'x' > "$T/big.txt"
BIGP="$(jq -nc --rawfile m "$T/big.txt" '{session_id:"big-1",hook_event_name:"Stop",last_assistant_message:$m,transcript_path:"/nonexistent"}')"
run "$BIGP" T3CODE_THREAD_ID=
silent "a 300 KB payload for a session off the card route is drained and ignored (no SIGPIPE, no false alarm)"
run "$BIGP"
silent "a 300 KB reply with no announcement passes"

# --- speed: a normal Stop with no announcement is cheap; a long turn is still quick ------------------------
fresh
go p-1 discussion
if [ "$RC" -eq 0 ] && [ -z "$OUT" ] && [ "$MS" -lt 2000 ]; then pass "a Stop with no announcement costs ${MS} ms (limit 2000, a generous floor for a busy box)"
else fail "no-announcement speed" "ms=$MS"; fi
go p-2 big-turn
if [ "$MS" -lt 4000 ]; then pass "a 3,000-record turn with an announcement is judged in ${MS} ms (limit 4000)"; else fail "speed" "ms=$MS"; fi

# --- credentials never reach stdout, stderr, the log or the state dir ---------------------------------------
fresh
go s-1 announce-secretish;        blocks "an announcement with a token-shaped string in its sentence blocks"
go s-2 announce-app-password;    blocks "an announcement with a space-separated password in its sentence blocks"
if [ -s "$T/all.out" ] && ! grep -rFq -e "$TOKEN" -e "$APP_PASSWORD" "$T/all.out" "$T/state"; then
  pass "  neither credential reaches output, the log or the state dir"
else fail "a credential from the announcement reached output or state"; fi

if [ "$fails" -eq 0 ]; then
  echo "unarmed-pause-stop-selftest: ALL CASES PASS"
  exit 0
else
  echo "unarmed-pause-stop-selftest: $fails case(s) failing"
  exit 1
fi
