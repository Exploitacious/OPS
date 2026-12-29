#!/usr/bin/env bash
# compact-cycle-t3-test.sh: behavior test for compact-cycle.sh --backend t3.
#
# Pin the real T3 contract: bare /compact triggers native compaction; appended
# arguments produce ordinary chat. Success requires a matching completion event,
# even when native compaction never sets activeTurnId. The local stub rejects
# false proof from ordinary replies, stale compactions and failed requests.
# Nothing touches a live T3 server. T3 is the only backend; the
# removed tmux/herdr/pane values must fail loud (exit 2) rather than compact some
# other way, and a bare call (no --backend) must run the T3 cycle.
#
# T3 0.1.0 (protocol 2): section 6 runs EVERY t3-api.sh exit code (parsed from its header)
# through every step against a fake t3-api.sh and pins the ERR_ line, the exit code, the status
# result, that no resume is sent and the baton is kept, and that nothing waits out a timeout.
# Section 7 runs the cycle end to end against the real t3-api.sh and lib/t3_ws.py on a stub that
# speaks protocol 2 (HTTP plus the /ws WebSocket, synthetic states in fixtures/t3-v2/write): a
# normal compaction, nothing-to-compact (a thread with no conversation: finished no-op, resume
# still sent), refusals, a session id target through statev2.sqlite, and a dead server.
#
# COMPLETED MEANS DONE (compact-cycle.sh): section 8 runs a compaction that completes
# while the thread is busy again (a thread with background work is woken seconds after its
# compaction), once against the fake t3-api.sh and once end to end against the protocol-2 stub, and
# pins that the resume baton is sent anyway, queued behind the active run. Every failure of the
# section 6 matrix must also log the raw status it saw (a `raw-status:` line), and a timeout or a
# thread that never went idle names the thread's state.
# Sandboxed, without a network: sections 7 and 8 run the real t3-api.sh, which dispatches
# turns into and settles threads on a real T3 server, so the suite refuses to run (exit 97)
# outside sandbox-run (the guard below) and with any route off the sandbox's own loopback
# (the check after it). OPS CI runs every suite as sandbox-run --no-net, and verify-ops.sh
# lists this one in OPS_SANDBOX_SUITES. Run it by hand the same way:
#   .claude-config/bin/sandbox-run --no-bind --no-net --ro-bind "$PWD" -- bash .claude-config/bin/tests/compact-cycle-t3-test.sh
#
# rest-stop: section 9 runs the cycle with an arm record from rest-stop arm: the
# stand-down when the owner typed or another run started after the arming, the trailer (the armed turn's
# final reply and the open asks) written before /compact and sent after the baton body, the 6,000 character
# cap, an unreadable reply, a secret-shaped line, an ignored or damaged record, a failed thread read and a
# refused resume. Sections 1 to 8 have no arm record and pin that the plain cycle is unchanged.
#
# LOCK LIVENESS: section 10 pins the owner file, that only a LIVE lock is obeyed, that a STALE
# one (owner gone, pid reused, an owner-less lock past the longest run) is reclaimed once even when two
# workers race for it, that an armed baton a killed worker left is put back and never sent, and --tidy.
#
# RE-FIRE and STAND-DOWN NOTICE: section 9k runs an armed cycle whose thread a wake (a pull
# request watch, a background command, another agent's message) ran in after the arming: it compacts once
# the thread is idle, with the one-line notice in the resume and the latest reply in the trailer; a wake still
# active is waited out to the bound and then stands down (refire-exhausted); a busy thread is waited out; the
# arming replaced between two looks sends nothing (rearmed); a dispatch recheck that answers "retry: " looks
# again and then compacts; a run nobody can place or the owner started still stands down. 9l pins the
# stand-down record (standdown-<key>.json) every armed stand-down leaves, and that an ok cycle clears an old
# one. 9d also runs a late wake end to end through the real t3-api.sh dispatch recheck (late-notice).
#
# Exit 0 = all pass. Any failure exits 1 and prints the offending case.
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/../sandbox-guard.sh" && sandbox_guard || exit 97
set -uo pipefail
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/../compact-cycle.sh"
command -v python3 >/dev/null 2>&1 || { echo "python3 required" >&2; exit 1; }

# No route to a live T3 server. The sandbox guard proves the mount sandbox, not a
# fresh network namespace (sandbox-run without --no-net shares the host's), so:
# the only interface must be loopback, checked first so nothing here opens a
# socket on a shared network, and then 127.0.0.1:3773, T3 Code's default port,
# must refuse, since in a fresh namespace nothing listens there.
python3 -I - <<'PY' || exit 97
import socket, sys
REFUSE = "refusing to run with a route to a live T3 server"
try:
    with open("/proc/net/dev", encoding="ascii", errors="replace") as f:
        ifaces = sorted(l.split(":", 1)[0].strip() for l in f.read().splitlines()[2:] if ":" in l)
except OSError as e:
    sys.exit("%s: cannot read /proc/net/dev (%s)" % (REFUSE, e))
if ifaces != ["lo"]:
    sys.exit("%s: interfaces %s, not loopback only; run it through sandbox-run --no-net"
             % (REFUSE, " ".join(ifaces) or "none"))
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(2)
try:
    s.connect(("127.0.0.1", 3773))
except ConnectionRefusedError:
    pass
except OSError as e:
    sys.exit("%s: 127.0.0.1:3773 did not refuse (%s: %s)" % (REFUSE, type(e).__name__, e))
else:
    sys.exit("%s: something accepted a connection on 127.0.0.1:3773" % REFUSE)
finally:
    s.close()
PY
command -v python3 >/dev/null 2>&1 || { echo "python3 required" >&2; exit 1; }

PASS=0; FAIL=0
pass() { PASS=$((PASS+1)); }
faild() { FAIL=$((FAIL+1)); echo "FAIL: $1"; [ $# -gt 1 ] && echo "  $2"; }

TMP="$(mktemp -d)"
STUB_PID=""
cleanup() { [ -n "$STUB_PID" ] && kill "$STUB_PID" >/dev/null 2>&1; rm -rf "$TMP"; }
trap cleanup EXIT

TOKENF="$TMP/token"; printf '%s' "SENTINEL_T3_TOKEN_cc" > "$TOKENF"; chmod 600 "$TOKENF"
TARGET_THREAD="11111111-1111-1111-1111-111111111111"

# Publish a minimal arm for the loopback tests. The stub has already seen the
# thread's earlier conversation by the arming time.
write_arm() {
  python3 - "$TARGET_THREAD" "$1" "$2" <<'PYARM'
import hashlib, json, sys
with open(sys.argv[2], "rb") as baton, open(sys.argv[3], "w") as arm:
    json.dump({"thread": sys.argv[1], "baton_sha256": hashlib.sha256(baton.read()).hexdigest(),
               "armed_at": "2026-12-02T15:00:00Z", "dispatch_started": False}, arm)
PYARM
}

# --- stub HTTP server ----------------------------------------------------------
# Initially busy, then idle. A normal turn re-arms the busy window; a bare compact
# instead emits request-correlated evidence without creating an active turn.
# Modes exercise absent proof, provider errors and a starting provider with no
# active turn. Dispatches are logged so each case checks ordering and count.
cat > "$TMP/stub.py" <<'PY'
import json, os, sys, http.server
LOG, PORTF = sys.argv[1], sys.argv[2]
INIT_BUSY = int(os.environ.get("STUB_INIT_BUSY", "4"))
TURN_BUSY = int(os.environ.get("STUB_TURN_BUSY", "3"))
TARGET = os.environ["STUB_TARGET_THREAD"]
state = {"busy": INIT_BUSY, "activities": [], "compact_id": None}
MODE = os.environ.get("STUB_MODE", "native")

def snapshot():
    hold = os.environ.get("STUB_HOLD_FILE")
    if hold and os.path.exists(hold):
        atid = "turn-run"
    elif state["busy"] > 0:
        atid = "turn-run"; state["busy"] -= 1
    else:
        atid = None
    def sess(tid, active):
        return {"threadId": tid, "status": "starting" if MODE == "starting" else ("running" if active else "idle"),
                "providerName": "claudeAgent", "providerInstanceId": "claudeAgent",
                "runtimeMode": "full-access", "activeTurnId": active,
                "lastError": None, "updatedAt": "2026-09-05T00:00:00.000Z"}
    return {"snapshotSequence": 1,
            "projects": [{"id": "p1", "title": "P1", "workspaceRoot": "/tmp", "defaultModelSelection": {}}],
            "threads": [
                {"id": TARGET, "title": "T", "projectId": "p1", "session": sess(TARGET, atid)},
                {"id": "other", "title": "O", "projectId": "p1", "session": sess("other", None)},
            ],
            "updatedAt": "2026-09-05T00:00:00.000Z"}

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def _send(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers()
        self.wfile.write(b)
    def do_GET(self):
        if self.path.startswith("/api/orchestration/snapshot"):
            self._send(snapshot())
        elif self.path.startswith("/api/orchestration/threads/"):
            mid = state["compact_id"]
            activities = [{"kind": "context-compaction", "payload": {"state": "compacted", "requestId": "old-request"}}]
            if mid and MODE != "no-evidence":
                if MODE == "error":
                    activities.append({"kind": "provider.turn.start.failed", "tone": "error", "payload": {"requestId": mid, "detail": "compact failed"}})
                else:
                    activities.append({"kind": "context-compaction", "payload": {"state": "compacted", "requestId": mid}})
            messages = []
            if MODE == "late-owner" and os.path.isfile(os.environ["STUB_ARM_TRAILER"]):
                messages.append({"id": "late-message", "role": "user", "createdAt": "2026-12-02T15:00:01Z"})
            self._send({"page": {}, "snapshotSequence": 1,
                        "thread": {"id": TARGET, "activities": activities, "messages": messages, "latestTurn": None}})
        else:
            self._send({"error": "not found"}, 404)
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode() if n else ""
        if self.path.startswith("/api/orchestration/dispatch"):
            with open(LOG, "a") as f:
                f.write(body + "\n")
            try:
                if json.loads(body).get("type") == "thread.turn.start":
                    cmd = json.loads(body)
                    if cmd.get("message", {}).get("text") == "/compact":
                        state["compact_id"] = cmd["message"]["messageId"]
                        # Native compaction can finish without an activeTurnId.
                        state["busy"] = 0
                    else:
                        state["busy"] = TURN_BUSY
            except Exception:
                pass
            self._send({"sequence": 1})
        else:
            self._send({"error": "not found"}, 404)

srv = http.server.HTTPServer(("127.0.0.1", 0), H)
with open(PORTF, "w") as f:
    f.write(str(srv.server_address[1]))
srv.serve_forever()
PY

start_stub() {  # $1 = dispatch-log path -> exports OPS_T3_BASE, sets STUB_PID
  local disp="$1" portf="$TMP/port.$$.$RANDOM"
  : > "$disp"
  STUB_TARGET_THREAD="$TARGET_THREAD" python3 "$TMP/stub.py" "$disp" "$portf" &
  STUB_PID=$!
  local i
  for i in $(seq 1 50); do [ -s "$portf" ] && break; sleep 0.1; done
  [ -s "$portf" ] || { echo "stub failed to start" >&2; return 1; }
  export OPS_T3_BASE="http://127.0.0.1:$(cat "$portf")"
}
stop_stub() { [ -n "$STUB_PID" ] && kill "$STUB_PID" >/dev/null 2>&1; STUB_PID=""; }

export OPS_T3_TOKEN_FILE="$TOKENF"
export CC_CYCLE_RUNDIR="$TMP/rundir"; mkdir -p "$CC_CYCLE_RUNDIR"
# Shrink the t3 cadence so the cycle runs in ~seconds; keep the completion confirm
# at its default (2) so the busy->idle wait is genuinely exercised.
export T3_POLL="0.25" T3_CONFIRM="2"

# --timeout 15, not 2: this helper serves only the two SUCCESS cases. compact-cycle.sh
# computes its compaction deadline on a whole-second clock (date +%s), so --timeout 2
# leaves 1 to 2 s for a status call plus two 0.25 s polls; a loaded box (the gate
# running every suite) lost that race and the worker timed out before it could see
# "completed". The loop exits the moment it succeeds, so a quiet box pays nothing. The
# failure cases below keep their short --timeout on purpose: they must still reach the
# timeout path quickly.
run_worker() {  # extra args... -> runs the t3 worker inline; STATUS/LOG under CC_CYCLE_RUNDIR
  "$SCRIPT" --worker --backend t3 --target "$TARGET_THREAD" \
    --grace 0 --idle-timeout 20 --timeout 15 "$@" >/dev/null 2>&1
}

status_result() { sed -n 's/.*result=\([^ ]*\).*/\1/p' "$CC_CYCLE_RUNDIR"/*.status 2>/dev/null | tail -1; }

# =============================================================================
# 1. Native success: bare /compact, correlated event, then resume; no active turn.
# =============================================================================
DISP1="$TMP/dispatch1.jsonl"
start_stub "$DISP1" || exit 1
BATON_OK="$TMP/resume-success.txt"; printf '%s\n' "RESUME_SENTINEL_TEXT" > "$BATON_OK"
run_worker --baton "$BATON_OK"; RC=$?
stop_stub

[ "$RC" -eq 0 ] && pass || faild "happy-path worker should exit 0, got $RC"
[ ! -f "$BATON_OK" ] && compgen -G "$BATON_OK.sent-*" >/dev/null \
  && pass || faild "successful resume must consume baton"

RES="$(status_result)"
[ "$RES" = "ok" ] && pass || faild "STATUS result should be ok, got '$RES'"

python3 - "$DISP1" <<'PY'
import json, sys
bodies = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
assert len(bodies) == 2, "expected 2 dispatches, got %d" % len(bodies)
t0 = bodies[0]["message"]["text"]
t1 = bodies[1]["message"]["text"]
errs = []
if bodies[0]["type"] != "thread.turn.start": errs.append("dispatch 0 not thread.turn.start")
if t0 != "/compact": errs.append("dispatch 0 text is not a /compact: %r" % t0[:40])

if t1 != "RESUME_SENTINEL_TEXT": errs.append("dispatch 1 is not the resume text: %r" % t1)
if errs:
    sys.stderr.write("\n".join(errs) + "\n"); sys.exit(1)
PY
[ $? -eq 0 ] && pass || faild "dispatch order/content wrong (see above)"

# =============================================================================
# 2. --no-resume: exactly one dispatch (the /compact), result ok-no-resume.
# =============================================================================
DISP2="$TMP/dispatch2.jsonl"
start_stub "$DISP2" || exit 1
BATON_KEEP="$TMP/resume-no-resume.txt"; printf '%s\n' "KEEP" > "$BATON_KEEP"
run_worker --baton "$BATON_KEEP" --no-resume; RC=$?
stop_stub

[ "$RC" -eq 0 ] && pass || faild "no-resume worker should exit 0, got $RC"
[ -f "$BATON_KEEP" ] && pass || faild "no-resume must retain baton"

RES="$(status_result)"
[ "$RES" = "ok-no-resume" ] && pass || faild "STATUS result should be ok-no-resume, got '$RES'"

N="$(grep -c . "$DISP2" 2>/dev/null || echo 0)"
[ "$N" -eq 1 ] && pass || faild "--no-resume should yield exactly 1 dispatch, got $N"

python3 - "$DISP2" <<'PY'
import json, sys
bodies = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
assert bodies, "no dispatch recorded"
t0 = bodies[0]["message"]["text"]
if not (bodies[0]["type"] == "thread.turn.start" and t0 == "/compact"):
    sys.stderr.write("no-resume single dispatch is not the /compact turn: %r\n" % t0[:40]); sys.exit(1)
PY
[ $? -eq 0 ] && pass || faild "no-resume dispatch is not the /compact turn (see above)"

# =============================================================================
# 3. Never idle: refuse to dispatch /compact into a busy thread (result busy, 0 dispatch).
#    Guards the MAJOR where a queued /compact + the gap before it starts was read
#    as completion and fired the resume early. If the thread never confirms idle,
#    the worker must abort untouched.
# =============================================================================
DISP3="$TMP/dispatch3.jsonl"
STUB_INIT_BUSY=1000000 start_stub "$DISP3" || exit 1
"$SCRIPT" --worker --backend t3 --target "$TARGET_THREAD" \
  --grace 0 --idle-timeout 2 --timeout 5 >/dev/null 2>&1; RC=$?
stop_stub
[ "$RC" -eq 5 ] && pass || faild "never-idle worker should exit 5, got $RC"
RES="$(status_result)"
[ "$RES" = "busy" ] && pass || faild "never-idle result should be 'busy', got '$RES'"
N="$(grep -c . "$DISP3" 2>/dev/null)" || N=0
[ "$N" -eq 0 ] && pass || faild "never-idle must dispatch nothing, got $N"

# Idle/normal replies and old compactions never prove this request completed.
for mode in no-evidence error starting; do
  disp="$TMP/dispatch-$mode.jsonl"
  STUB_MODE="$mode" start_stub "$disp" || exit 1
  failed_baton="$TMP/resume-$mode.txt"; printf '%s\n' "MUST_NOT_RESUME" > "$failed_baton"
  # idle-timeout 20, not 2: these modes test the evidence phase, and the stub is
  # idle from the first poll, so the wait costs nothing when the box is quiet. At 2s
  # a loaded box (the gate running every suite) starved the idle check and
  # the worker aborted busy with 0 dispatches, a flake seen twice.
  "$SCRIPT" --worker --backend t3 --target "$TARGET_THREAD" \
    --grace 0 --idle-timeout 20 --timeout 2 --baton "$failed_baton" >/dev/null 2>&1; RC=$?
  stop_stub
  [ "$RC" -eq 5 ] && pass || faild "$mode must fail, got $RC"
  N="$(wc -l < "$disp")"
  expected=1; [ "$mode" = "starting" ] && expected=0
  [ "$N" -eq "$expected" ] && pass || faild "$mode expected $expected dispatches, got $N"
  [ -f "$failed_baton" ] && pass || faild "$mode must retain baton"
done

# =============================================================================
# 4. T3 is the default: no --backend runs the same native cycle, via the SPAWNER
#    (detached setsid worker), not just --worker. Omit --baton as well so the
#    thread-keyed default file, lock and status contract is exercised end to end.
# =============================================================================
DISP4="$TMP/dispatch4.jsonl"
rm -f "$CC_CYCLE_RUNDIR"/*.status
HOLD4="$TMP/hold-spawn"; : > "$HOLD4"
STUB_HOLD_FILE="$HOLD4" start_stub "$DISP4" || exit 1
BATON_SP="$CC_CYCLE_RUNDIR/resume-$TARGET_THREAD.txt"; printf '%s\n' "SPAWN_RESUME_TEXT" > "$BATON_SP"
SPOUT="$("$SCRIPT" --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 5 2>&1)"; RC=$?
[ "$RC" -eq 0 ] && pass || faild "spawner should exit 0, got $RC" "$SPOUT"
case "$SPOUT" in *"OK compactor spawned"*"backend=t3"*) pass ;; *) faild "spawner status line missing backend=t3" "$SPOUT" ;; esac
for i in $(seq 1 40); do [ -d "$CC_CYCLE_RUNDIR/$TARGET_THREAD.lock" ] && break; sleep 0.05; done
[ -d "$CC_CYCLE_RUNDIR/$TARGET_THREAD.lock" ] && pass || faild "spawned worker must hold the target's lock"
"$SCRIPT" --target "$TARGET_THREAD" --grace 0 >/dev/null 2>&1; RC=$?
[ "$RC" -eq 4 ] && pass || faild "second spawn for locked thread must exit 4, got $RC"
rm -f "$HOLD4"
for i in $(seq 1 120); do [ "$(status_result)" = "ok" ] && break; sleep 0.25; done
stop_stub
RES="$(status_result)"
[ "$RES" = "ok" ] && pass || faild "default-backend spawned cycle should end ok, got '$RES'"
[ -f "$CC_CYCLE_RUNDIR/$TARGET_THREAD.status" ] && pass || faild "spawned cycle must write the target's status"
[ ! -f "$BATON_SP" ] && pass || faild "default-backend spawned cycle must consume baton"
N="$(grep -c . "$DISP4" 2>/dev/null)" || N=0
[ "$N" -eq 2 ] && pass || faild "default-backend spawned cycle expected 2 dispatches, got $N"
python3 - "$DISP4" "$TARGET_THREAD" <<'PY'
import json, sys
bodies = [json.loads(line) for line in open(sys.argv[1]) if line.strip()]
assert [body["threadId"] for body in bodies] == [sys.argv[2]] * 2, bodies
assert [body["message"]["text"] for body in bodies] == ["/compact", "SPAWN_RESUME_TEXT"], bodies
PY
[ $? -eq 0 ] && pass || faild "spawned cycle must resume the target with its default baton"

# =============================================================================
# 5. Removed backends fail loud: exit 2, a message naming the removal, and no
#    dispatch and no status write (nothing was attempted).
# =============================================================================
for be in tmux herdr pane; do
  disp="$TMP/dispatch-removed-$be.jsonl"
  rm -f "$CC_CYCLE_RUNDIR"/*.status
  start_stub "$disp" || exit 1
  OUT="$("$SCRIPT" --worker --backend "$be" --target "$TARGET_THREAD" --grace 0 2>&1)"; RC=$?
  stop_stub
  [ "$RC" -eq 2 ] && pass || faild "--backend $be should exit 2, got $RC"
  case "$OUT" in *"was removed"*) pass ;; *) faild "--backend $be message should name the removal" "$OUT" ;; esac
  N="$(grep -c . "$disp" 2>/dev/null)" || N=0
  [ "$N" -eq 0 ] && pass || faild "--backend $be must dispatch nothing, got $N"
  [ -z "$(status_result)" ] && pass || faild "--backend $be must write no status"
done

# =============================================================================
# 6. EVERY t3-api.sh EXIT CODE, at every step. t3-api.sh exits with codes 2 to 12
#    and the worker used to fold them: a dead server read as a missing thread (ERR_TARGET), a
#    refused resume lost its code, and an answer the loop did not know polled to --timeout. A fake
#    t3-api.sh (the T3_API seam) fails exactly one step with one code. The list of codes is parsed
#    from t3-api.sh's own EXIT CODES header, so a code added there is run through every step here
#    and fails until compact-cycle.sh has a phrase for it. Each run must end fast (no hang), name
#    the code, send no resume, keep the baton, and leave the status file saying why.
# =============================================================================
T3_HEADER="$HERE/../t3-api.sh"
DOC_CODES="$(python3 - "$T3_HEADER" <<'PY'
import re, sys
lines = open(sys.argv[1]).read().splitlines()
start = next(i for i, l in enumerate(lines) if l.startswith("# EXIT CODES:"))
block = []
for l in lines[start:]:
    if not l.startswith("#"):
        break
    if block and not l.startswith("#   "):
        break
    block.append(l.lstrip("# ").strip())
text = " ".join(block)[len("EXIT CODES:"):].strip()
codes = []
for seg in text.split(" | "):
    m = re.match(r"(\d+)\b", seg.strip())
    if m:
        codes.append(int(m.group(1)))
print(" ".join(str(c) for c in codes))
PY
)"
# The documented list must include every code this suite knows (a header that stopped parsing would
# otherwise run an empty matrix and pass). Codes added to the header later are run too.
for c in 0 2 3 4 5 6 7 8 9 10 11 12; do
  case " $DOC_CODES " in
    *" $c "*) pass ;;
    *) faild "c6 the documented t3-api.sh exit codes must include $c" "parsed: [$DOC_CODES]" ;;
  esac
done
FAIL_CODES="$(for c in $DOC_CODES; do [ "$c" -ne 0 ] && printf '%s ' "$c"; done) 99"   # 99: an undocumented code

FAKE="$TMP/fake-t3-api.sh"
cat > "$FAKE" <<'FAKEEOF'
#!/usr/bin/env bash
# fake t3-api.sh: one subcommand fails with FAKE_RC_<sub> (dashes as underscores), optionally only from
# its Nth call on (FAKE_FROM_<sub>=N) and only through call M (FAKE_UNTIL_<sub>=M); everything else succeeds on an idle, healthy thread.
sub="${1:-}"; shift || true
printf '%s %s\n' "$sub" "$*" >> "$FAKE_LOG"
v="$(printf '%s' "$sub" | tr '-' '_')"
n=$(( $(cat "$FAKE_DIR/n.$v" 2>/dev/null || echo 0) + 1 )); printf '%s' "$n" > "$FAKE_DIR/n.$v"
rcv="FAKE_RC_$v"; fromv="FAKE_FROM_$v"; untilv="FAKE_UNTIL_$v"
rc="${!rcv:-0}"; from="${!fromv:-1}"; until="${!untilv:-0}"
if [ "$rc" != 0 ] && [ "$n" -ge "$from" ] && { [ "$until" = 0 ] || [ "$n" -le "$until" ]; }; then echo "fake t3-api: $sub failing with $rc" >&2; exit "$rc"; fi
# FAKE_BUSY_AFTER_COMPACT=1: once `compact` was called the thread reads running with a background
# run (the thread a finished background task woke). FAKE_EVIDENCE_SEQ="a b c": the compact-status
# answers by call number, the last one repeating (pending, pending, completed).
case "$sub" in
  active-turn)        echo null ;;
  thread-for-session) echo "$FAKE_THREAD" ;;
  snapshot)
    if [ -n "${FAKE_BUSY_AFTER_COMPACT:-}" ] && [ -e "$FAKE_DIR/compacted" ]; then
      printf '{"threads":[{"id":"%s","session":{"status":"running","activeTurnId":"turn-background-1","lastError":null}}]}\n' "$FAKE_THREAD"
    else
      printf '{"threads":[{"id":"%s","session":{"status":"idle","activeTurnId":null,"lastError":null}}]}\n' "$FAKE_THREAD"
    fi ;;
  compact)            : > "$FAKE_DIR/compacted"; echo fake-message-id ;;
  compact-status)
    if [ -n "${FAKE_EVIDENCE_SEQ:-}" ]; then
      set -- $FAKE_EVIDENCE_SEQ; i=$n; [ "$i" -gt "$#" ] && i=$#; shift $((i - 1)); echo "$1"
    else echo "${FAKE_EVIDENCE:-completed}"; fi ;;
  send)               printf '%s\n' "$*" >> "$FAKE_SENDS"; echo '{"sequence":1}' ;;
  *) echo "fake t3-api: unhandled $sub" >&2; exit 2 ;;
esac
FAKEEOF
chmod +x "$FAKE"

MXN=0
# mx_run <step> <code> [evidence]: one worker run with <step> failing with <code>. Sets MX_RC, MX_LOG,
# MX_STATUS, MX_SENDS (resume messages sent), MX_BATON (path of the baton, which must survive).
mx_run() {
  local step="$1" code="$2" ev="${3:-}" rd t0
  MXN=$((MXN+1)); rd="$TMP/mx/$MXN"; mkdir -p "$rd"
  : > "$rd/fake.log"; : > "$rd/sends.log"; MX_BATON="$rd/baton.txt"; printf '%s\n' "MX_RESUME_TEXT" > "$MX_BATON"
  local -a fe=( FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" )
  case "$step" in
    resolve)         fe+=( FAKE_RC_active_turn="$code" ) ;;
    resolve-session) fe+=( FAKE_RC_active_turn=5 FAKE_RC_thread_for_session="$code" ) ;;
    session)         fe+=( FAKE_RC_snapshot="$code" ) ;;
    idle)            fe+=( FAKE_RC_snapshot="$code" FAKE_FROM_snapshot=2 ) ;;
    after)           fe+=( FAKE_RC_snapshot="$code" FAKE_FROM_snapshot=4 ) ;;   # 1 session read, 2 idle polls, 4 = the first poll after compaction
    compact)         fe+=( FAKE_RC_compact="$code" ) ;;
    status)          fe+=( FAKE_RC_compact_status="$code" ) ;;
    send)            fe+=( FAKE_RC_send="$code" ) ;;
    evidence)        fe+=( FAKE_EVIDENCE="$ev" ) ;;
    busyafter)       fe+=( FAKE_BUSY_AFTER_COMPACT=1 ) ;;
    busyafter-seq)   fe+=( FAKE_BUSY_AFTER_COMPACT=1 FAKE_EVIDENCE_SEQ="pending pending completed" ) ;;
    busyafter-noop)  fe+=( FAKE_BUSY_AFTER_COMPACT=1 FAKE_EVIDENCE=nothing-to-compact ) ;;
  esac
  t0=$SECONDS
  env "${fe[@]}" T3_API="$FAKE" T3_POLL=0.02 T3_CONFIRM=2 CC_CYCLE_RUNDIR="$rd" \
    timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 30 --baton "$MX_BATON" >/dev/null 2>&1
  MX_RC=$?; MX_ELAPSED=$((SECONDS - t0))
  MX_LOG="$(cat "$rd"/*.log 2>/dev/null)"
  MX_STATUS="$(sed -n 's/.*result=\([^ ]*\).*/\1/p' "$rd"/*.status 2>/dev/null | tail -1)"
  MX_SENDS="$(grep -c . "$rd/sends.log")"
}
# mx_expect <step> <code> <exit> <ERR_ prefix> <status result>: the run's outcome.
mx_expect() {
  local step="$1" code="$2" want_rc="$3" want_err="$4" want_status="$5" who="c6 $1 code $2"
  mx_run "$step" "$code"
  [ "$MX_RC" -eq "$want_rc" ] && pass || faild "$who: worker exit should be $want_rc, got $MX_RC (124 means it hung)" "$MX_LOG"
  grep -q "$want_err: .*t3-api.sh exit $code (" <<< "$MX_LOG" && pass || faild "$who: expected an $want_err line naming 't3-api.sh exit $code ('" "$MX_LOG"
  [ "$code" -ne 99 ] && { grep -q "t3-api.sh exit $code (an exit code t3-api.sh does not document)" <<< "$MX_LOG" && faild "$who: a documented code must have its own phrase, not the fallback" "$MX_LOG" || pass; }
  [ "$code" -eq 99 ] && { grep -q "t3-api.sh exit 99 (an exit code t3-api.sh does not document)" <<< "$MX_LOG" && pass || faild "$who: an undocumented code must say so" "$MX_LOG"; }
  [ "$MX_STATUS" = "$want_status" ] && pass || faild "$who: status result should be '$want_status', got '$MX_STATUS'" "$MX_LOG"
  [ "$MX_SENDS" -eq 0 ] && pass || faild "$who: no resume may be sent after this failure, got $MX_SENDS" "$MX_LOG"
  [ -f "$MX_BATON" ] && pass || faild "$who: the baton must be kept"
  [ "$MX_ELAPSED" -le 20 ] && pass || faild "$who: took ${MX_ELAPSED}s, it must not wait out a timeout" "$MX_LOG"
  grep -q "raw-status: compact-status=[^ ]* messageId=[^;]*; last thread read: " <<< "$MX_LOG" && pass || faild "$who: the failure log must carry the raw status it saw (a raw-status: line)" "$MX_LOG"
}
for code in $FAIL_CODES; do
  # Reads before anything is sent: not found is a missing target (exit 3), everything else a T3 API error (exit 6).
  for step in resolve session idle; do
    if [ "$code" -eq 5 ]; then
      [ "$step" = resolve ] && continue    # resolve with 5 falls through to thread-for-session; covered by resolve-session
      mx_expect "$step" "$code" 3 ERR_TARGET gone
    else
      mx_expect "$step" "$code" 6 ERR_T3API t3-api-error
    fi
  done
  if [ "$code" -eq 5 ]; then mx_expect resolve-session "$code" 3 ERR_TARGET gone
  else mx_expect resolve "$code" 6 ERR_T3API t3-api-error; mx_expect resolve-session "$code" 6 ERR_T3API t3-api-error; fi
  # The two writes and the status read: always ERR_DISPATCH or ERR_COMPACT, exit 5.
  mx_expect compact "$code" 5 ERR_DISPATCH compact-error
  mx_expect status "$code" 5 ERR_COMPACT compact-error
  mx_expect send "$code" 5 ERR_DISPATCH compact-error
done
# Code 4 on a write names the unknown outcome; the read after compaction maps like the reads before it.
mx_run compact 4
grep -q "the outcome is UNKNOWN" <<< "$MX_LOG" && pass || faild "c6 a lost compact request (code 4) must say the outcome is unknown" "$MX_LOG"
mx_run send 4
grep -q "the outcome is UNKNOWN" <<< "$MX_LOG" && pass || faild "c6 a lost resume (code 4) must say the outcome is unknown" "$MX_LOG"
mx_run compact 11
grep -q "the outcome is UNKNOWN" <<< "$MX_LOG" && faild "c6 a server refusal (code 11) is a known outcome" "$MX_LOG" || pass
for code in $FAIL_CODES; do
  if [ "$code" -eq 5 ]; then mx_expect after "$code" 3 ERR_TARGET gone; else mx_expect after "$code" 6 ERR_T3API t3-api-error; fi
done
# A refused resume is not recorded as sent: the fake's send log stays empty (checked above), and the
# status says compact-error, never ok.
# A transport blip (code 4) on the status read is retried: two failures then a good read, the cycle completes
# and the resume goes out once. A persistent outage is retried three times and then ends ERR_COMPACT (5).
rd="$TMP/mx/retry"; mkdir -p "$rd"; : > "$rd/fake.log"; : > "$rd/sends.log"; printf 'RETRY_RESUME\n' > "$rd/baton.txt"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_RC_compact_status=4 FAKE_UNTIL_compact_status=2 \
  T3_API="$FAKE" T3_POLL=0.02 CC_CYCLE_RUNDIR="$rd" timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 30 --baton "$rd/baton.txt" >/dev/null 2>&1; RC=$?
[ "$RC" -eq 0 ] && [ "$(grep -c . "$rd/sends.log")" -eq 1 ] && [ "$(grep -c '^compact-status' "$rd/fake.log")" -ge 3 ] \
  && pass || faild "c6 two transport blips on the status read must be retried and the cycle must complete (rc=$RC)" "$(cat "$rd/fake.log")"
rd="$TMP/mx/retry2"; mkdir -p "$rd"; : > "$rd/fake.log"; : > "$rd/sends.log"; printf 'RETRY_RESUME\n' > "$rd/baton.txt"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_RC_compact_status=4 \
  T3_API="$FAKE" T3_POLL=0.02 CC_CYCLE_RUNDIR="$rd" timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 30 --baton "$rd/baton.txt" >/dev/null 2>&1; RC=$?
[ "$RC" -eq 5 ] && pass || faild "c6 a persistent transport failure on the status read must end ERR_COMPACT (5), got $RC"
[ "$(grep -c '^compact-status' "$rd/fake.log")" -eq 3 ] && pass || faild "c6 a failing status read must be tried exactly three times, no more" "$(cat "$rd/fake.log")"
# 2026-12-29: the first two reads (the target, then its session) had no retry, and one slow answer there ended the
# cycle before it began (13 of 14 t3-api-error cycles that week). Each now rides out two blips and compacts once.
for sub in active_turn snapshot; do
  rd="$TMP/mx/retry-$sub"; mkdir -p "$rd"; : > "$rd/fake.log"; : > "$rd/sends.log"; printf 'RETRY_RESUME\n' > "$rd/baton.txt"
  env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" "FAKE_RC_$sub=4" "FAKE_UNTIL_$sub=2" \
    T3_API="$FAKE" T3_POLL=0.02 CC_CYCLE_RUNDIR="$rd" timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 30 --baton "$rd/baton.txt" >/dev/null 2>&1; RC=$?
  [ "$RC" -eq 0 ] && [ "$(grep -c . "$rd/sends.log")" -eq 1 ] && [ "$(grep -c '^compact ' "$rd/fake.log")" -eq 1 ] \
    && pass || faild "c6 two transport blips on the first $sub read must be retried and the cycle must complete (rc=$RC)" "$(cat "$rd/fake.log")"
done

# An answer the worker does not know ends ERR_COMPACT at once (it used to poll to --timeout).
mx_run evidence 0 "something-new"
[ "$MX_RC" -eq 5 ] && grep -q "ERR_COMPACT: compact-status answered 'something-new'" <<< "$MX_LOG" && [ "$MX_ELAPSED" -le 20 ] \
  && pass || faild "c6 an unknown compact-status answer must be ERR_COMPACT immediately, got rc=$MX_RC after ${MX_ELAPSED}s" "$MX_LOG"
[ "$MX_SENDS" -eq 0 ] && [ -f "$MX_BATON" ] && pass || faild "c6 an unknown compact-status answer must send no resume and keep the baton"
# nothing-to-compact from the fake: finished no-op, resume still sent, status ok-nothing-to-compact. The fake's thread
# carries no lastError, which is fine (the expected refusal text is only tolerated, never required).
mx_run evidence 0 "nothing-to-compact"
[ "$MX_RC" -eq 0 ] && [ "$MX_STATUS" = "ok-nothing-to-compact" ] && [ "$MX_SENDS" -eq 1 ] && [ ! -f "$MX_BATON" ] \
  && pass || faild "c6 nothing-to-compact must finish ok-nothing-to-compact, send the resume once and consume the baton (rc=$MX_RC status=$MX_STATUS sends=$MX_SENDS)" "$MX_LOG"
grep -q "nothing to compact: T3 says the thread has no conversation yet" <<< "$MX_LOG" && pass || faild "c6 nothing-to-compact must say so in the log" "$MX_LOG"
# pending is still pending: it polls until the timeout and ends ERR_TIMEOUT (the contract the old code had for it).
rd="$TMP/mx/pending"; mkdir -p "$rd"; : > "$rd/fake.log"; : > "$rd/sends.log"; printf 'P\n' > "$rd/baton.txt"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_EVIDENCE=pending \
  T3_API="$FAKE" T3_POLL=0.05 CC_CYCLE_RUNDIR="$rd" timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 2 --baton "$rd/baton.txt" >/dev/null 2>&1; RC=$?
[ "$RC" -eq 5 ] && grep -qh "ERR_TIMEOUT" "$rd"/*.log && [ ! -s "$rd/sends.log" ] && pass || faild "c6 a request that stays pending must end ERR_TIMEOUT with no resume, got $RC"
# nothing-to-compact with a lastError that is NOT the expected refusal still blocks the resume.
cat > "$TMP/fake-err-snapshot.sh" <<'EOF2'
#!/usr/bin/env bash
if [ "${1:-}" = snapshot ]; then
  printf '{"threads":[{"id":"%s","session":{"status":"error","activeTurnId":null,"lastError":"%s"}}]}\n' "$FAKE_THREAD" "$FAKE_LASTERR"; exit 0
fi
exec "$FAKE_REAL" "$@"
EOF2
chmod +x "$TMP/fake-err-snapshot.sh"
rd="$TMP/mx/errtext"; mkdir -p "$rd"; : > "$rd/fake.log"; : > "$rd/sends.log"; printf 'E\n' > "$rd/baton.txt"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_EVIDENCE=nothing-to-compact FAKE_REAL="$FAKE" \
  FAKE_LASTERR="Claude could not authenticate" T3_API="$TMP/fake-err-snapshot.sh" T3_POLL=0.02 CC_CYCLE_RUNDIR="$rd" \
  timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 5 --baton "$rd/baton.txt" >/dev/null 2>&1; RC=$?
[ "$RC" -eq 5 ] && grep -qh "ERR_COMPACT: session error after compaction" "$rd"/*.log && [ ! -s "$rd/sends.log" ] \
  && pass || faild "c6 nothing-to-compact on a thread with a DIFFERENT lastError must not send the resume, got $RC"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_EVIDENCE=nothing-to-compact FAKE_REAL="$FAKE" \
  FAKE_LASTERR="Start a conversation before compacting this thread." T3_API="$TMP/fake-err-snapshot.sh" T3_POLL=0.02 CC_CYCLE_RUNDIR="$TMP/mx/errtext2" \
  timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 5 --baton "$rd/baton.txt" >/dev/null 2>&1; RC=$?
[ "$RC" -eq 0 ] && [ "$(grep -c . "$rd/sends.log")" -eq 1 ] && pass || faild "c6 nothing-to-compact with the expected refusal as lastError must send the resume, got $RC"
# A COMPLETED compaction followed by a session error also sends nothing (the thread read after the
# proof exists for exactly this), and the ERR line names the error text.
rd="$TMP/mx/errcompleted"; mkdir -p "$rd"; : > "$rd/fake.log"; : > "$rd/sends.log"; printf 'E\n' > "$rd/baton.txt"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_EVIDENCE=completed FAKE_REAL="$FAKE" \
  FAKE_LASTERR="Claude could not authenticate" T3_API="$TMP/fake-err-snapshot.sh" T3_POLL=0.02 CC_CYCLE_RUNDIR="$rd" \
  timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 5 --baton "$rd/baton.txt" >/dev/null 2>&1; RC=$?
[ "$RC" -eq 5 ] && grep -qh "ERR_COMPACT: session error after compaction (lastError: Claude could not authenticate); no resume" "$rd"/*.log && [ ! -s "$rd/sends.log" ] && [ -f "$rd/baton.txt" ] \
  && pass || faild "c6 a completed compaction followed by a session error must not send the resume and must name the error, got $RC" "$(cat "$rd"/*.log 2>/dev/null)"
# The spawner reports the same classes: not found is exit 3, a dead server exit 6, both before anything spawns.
rd="$TMP/mx/spawn"; mkdir -p "$rd"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_RC_active_turn=5 FAKE_RC_thread_for_session=5 \
  T3_API="$FAKE" CC_CYCLE_RUNDIR="$rd" "$SCRIPT" --target "$TARGET_THREAD" --grace 0 >"$rd/out.txt" 2>&1; RC=$?
[ "$RC" -eq 3 ] && grep -q "^ERR_TARGET: .*t3-api.sh exit 5" "$rd/out.txt" && pass || faild "c6 the spawner must exit 3 with ERR_TARGET for a thread that is not there, got $RC" "$(cat "$rd/out.txt")"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_RC_active_turn=4 \
  T3_API="$FAKE" CC_CYCLE_RUNDIR="$rd" "$SCRIPT" --target "$TARGET_THREAD" --grace 0 >"$rd/out.txt" 2>&1; RC=$?
[ "$RC" -eq 6 ] && grep -q "^ERR_T3API: .*t3-api.sh exit 4" "$rd/out.txt" && ! grep -q "OK compactor spawned" "$rd/out.txt" \
  && pass || faild "c6 the spawner must exit 6 with ERR_T3API for a dead server and spawn nothing, got $RC" "$(cat "$rd/out.txt")"
# A session id target resolves through thread-for-session and the cycle then runs on the thread it names.
mx_run resolve-session 0
[ "$MX_RC" -eq 0 ] && [ "$MX_STATUS" = "ok" ] && pass || faild "c6 active-turn 5 then a thread-for-session hit must resolve and complete (rc=$MX_RC status=$MX_STATUS)" "$MX_LOG"

# =============================================================================
# 7. The same cycle end to end on a protocol-2 server: the real t3-api.sh and lib/t3_ws.py against a
#    stub that speaks HTTP and the /ws WebSocket, serving the synthetic states in
#    fixtures/t3-v2/write/scratch-states.json (real shapes captured from the scratch 0.1.0 server, the
#    scratch ids replaced). Cases: a normal compaction (busy first, a pending run, then the compaction item),
#    a thread with no conversation (nothing-to-compact: finished no-op, resume sent), the same with
#    --no-resume, a run that completes without a compaction item, a refused /compact, a refused resume,
#    a decode defect, an archived thread, a request that stays pending, a session id target through
#    statev2.sqlite (hit, ambiguous, missing database), a dead server, and two cycles on one server with an
#    inherited OPS_T3_COMMAND_KEY (the stub replays a repeated commandId like the real server). No stub
#    request is ever a POST.
# =============================================================================
STATES="$HERE/fixtures/t3-v2/write/scratch-states.json"
[ -f "$STATES" ] || { echo "missing fixture $STATES" >&2; exit 1; }
cat > "$TMP/stub_v2.py" <<'PY'
import base64, copy, hashlib, http.server, json, os, struct, sys, threading, urllib.parse
LOG, PORTF, STATES_PATH, TOKEN_PATH = sys.argv[1:5]
MODE, TID = os.environ["STUB_V2_MODE"], os.environ["STUB_TARGET_THREAD"]
INIT_BUSY, PENDING_READS = int(os.environ.get("STUB_INIT_BUSY", "3")), int(os.environ.get("STUB_PENDING_READS", "2"))
TOKEN = open(TOKEN_PATH).read().strip()
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
S = json.load(open(STATES_PATH))["states"]
LOCK = threading.Lock()
st = {"phase": "pre", "reads": 0, "post_reads": 0, "mid": None, "seq": 600, "dispatches": 0, "seen": set()}

def fix(obj, mid=None):
    text = json.dumps(obj).replace("@TID@", TID)
    if mid:
        text = text.replace(S["compact-ok"]["compactMessageId"], mid).replace(S["compact-empty"]["compactMessageId"], mid)
    return json.loads(text)

def empty_pre():
    s = copy.deepcopy(S["compact-empty"]); e = s["entry"]
    e.update(status="idle", lastError=None, lastErrorClass=None, latestRunId=None, latestRunCompletedAt=None,
             latestRunRequestedAt=None, latestRunStartedAt=None, latestUserMessageAt=None, latestUserAuthoredMessageAt=None,
             itemCount=0, visibleItemCount=0)
    p = s["bounded"]["projection"]
    for k in ("runs", "turnItems", "visibleTurnItems", "messages"):
        p[k] = []
    return s

def pending_variant(s, mid):
    s = copy.deepcopy(s); e = s["entry"]; p = s["bounded"]["projection"]
    run = [r for r in p["runs"] if r["userMessageId"] == mid][0]
    run["status"] = "running"; run["completedAt"] = None
    for k in ("turnItems", "visibleTurnItems"):
        p[k] = [i for i in p.get(k, []) if (i.get("item") or i).get("runId") != run["id"] or (i.get("item") or i).get("type") == "user_message"]
    e.update(status="running", activeRunId=run["id"], activityRunStatus="running", latestRunId=run["id"], latestRunCompletedAt=None)
    return s

def nocomp_variant(s, mid):
    s = copy.deepcopy(s); p = s["bounded"]["projection"]
    for k in ("turnItems", "visibleTurnItems"):
        p[k] = [i for i in p.get(k, []) if (i.get("item") or i).get("type") != "compaction"]
    return s

def busy_variant(s):
    """The compaction run completed, and a third run (a background task's notification) is
    already running: the thread is busy again, as a thread with background work is within
    seconds of its compaction. The compaction run and its completed compaction item stay."""
    s = copy.deepcopy(s); e = s["entry"]; p = s["bounded"]["projection"]
    r3 = copy.deepcopy(p["runs"][-1])
    r3.update(id="run:thread:@TID@:ordinal:3", ordinal=3, status="running", completedAt=None,
              userMessageId="bg-notification-0000-0000-0000-000000000003", queuePosition=None)
    p["runs"].append(r3)
    e.update(status="running", activeRunId=r3["id"], activityRunStatus="running", latestRunId=r3["id"], latestRunCompletedAt=None)
    return s

def current():
    """(shell entry or None, bounded) for the target thread now."""
    mid = st["mid"]
    if st["phase"] == "pre":
        if MODE.startswith("empty"):
            s = empty_pre()
        elif st["reads"] <= INIT_BUSY:
            s = copy.deepcopy(S["running"])
        else:
            s = copy.deepcopy(S["idle"])
        s = fix(s)
        # Archived between the last idle poll and the request: the target and session reads, INIT_BUSY's last busy
        # poll and two idle ones come first, so only the request's own read sees it.
        if MODE == "archived-race" and st["reads"] > INIT_BUSY + 2:
            s["bounded"]["projection"]["thread"]["archivedAt"] = "2026-10-17T19:40:00.000Z"
        notice_mode = MODE in ("late-notice", "late-history-owner", "late-history-clean")
        if notice_mode and os.path.isfile(os.environ["STUB_ARM_TRAILER"]):
            st["late"] = True
        if (MODE in ("late-owner", "late-run") and os.path.isfile(os.environ["STUB_ARM_TRAILER"])) or st.get("late"):
            projection = s["bounded"]["projection"]
            if MODE == "late-owner":
                projection["messages"].append({"id": "late-message", "role": "user",
                                               "creationSource": "web", "createdAt": "2026-12-02T15:00:01Z"})
            elif notice_mode:
                # A pull request watch wake that ran and finished between the worker's look and its
                # dispatch, shaped as T3 records one, and it stays.
                projection["messages"].append({"id": "late-notice-msg", "role": "user", "createdBy": "agent",
                                               "creationSource": "server", "createdAt": "2026-12-02T15:00:01Z",
                                               "runId": "late-notice-run", "text": "Update on pull request #7",
                                               "notification": {"source": {"kind": "monitor"}, "outcome": "completed",
                                                                "summary": "#7: checks passed"}})
                projection["runs"].append({"id": "late-notice-run", "status": "completed", "userMessageId": "late-notice-msg",
                                           "requestedAt": "2026-12-02T15:00:01Z", "startedAt": "2026-12-02T15:00:02Z"})
                if MODE.startswith("late-history-"):
                    s["bounded"].update(hasMoreHistory=True, historyCursor="arm-cut")
                    projection["turnItems"] = [{"type": "assistant_message", "threadId": TID,
                                                "startedAt": "2026-12-02T15:00:03Z"}]
                    projection["visibleTurnItems"] = []
            else:
                projection["runs"].append({"id": "late-run", "status": "queued",
                                           "requestedAt": "2026-12-02T15:00:01Z"})
        return s["entry"], s["bounded"]
    base = fix(S["compact-empty" if MODE.startswith("empty") else "compact-ok"], mid)
    if MODE == "nocomp":
        base = nocomp_variant(base, mid)
    if MODE == "pending-forever":
        # the compact message is accepted but no run ever adopts it: the thread looks like the idle one
        s = fix(S["idle"]); return s["entry"], s["bounded"]
    if MODE in ("ok", "refuse-resume", "busy-after") and st["post_reads"] < PENDING_READS:
        base = pending_variant(base, mid)
    elif MODE == "busy-after":
        base = busy_variant(base)
    return base["entry"], base["bounded"]

def record(rec):
    with open(LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")

def ws_frame(opcode, data):
    head = bytes([0x80 | opcode]); n = len(data)
    head += bytes([n]) if n < 126 else (bytes([126]) + struct.pack(">H", n) if n < 65536 else bytes([127]) + struct.pack(">Q", n))
    return head + data

def read_frame(rf):
    h = rf.read(2)
    if len(h) < 2:
        return None
    op, masked, n = h[0] & 0x0F, h[1] & 0x80, h[1] & 0x7F
    if n == 126: n = struct.unpack(">H", rf.read(2))[0]
    elif n == 127: n = struct.unpack(">Q", rf.read(8))[0]
    key = rf.read(4) if masked else b""
    data = rf.read(n)
    if masked: data = bytes(b ^ key[i % 4] for i, b in enumerate(data))
    return op, data

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _raw(self, code, ctype, text):
        b = text.encode(); self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def _json(self, obj, code=200): self._raw(code, "application/json", json.dumps(obj))
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); self.rfile.read(n) if n else None
        with LOCK: record({"kind": "http", "method": "POST", "path": self.path})
        self._json({"code": "not_found"}, 404)
    def do_GET(self):
        path = self.path.split("?", 1)[0]; auth = self.headers.get("Authorization", "")
        if path == "/ws":
            return self.websocket(auth)
        with LOCK:
            record({"kind": "http", "method": "GET", "path": self.path})
            if path == "/.well-known/t3/environment":
                return self._json({"serverVersion": "0.1.0", "orchestrationProtocolVersion": 2})
            if auth != "Bearer " + TOKEN:
                return self._json({"code": "auth_invalid"}, 401)
            if self.headers.get("x-t3-orchestration-protocol") != "2":
                return self._raw(400, "text/plain", "")
            if path == "/api/orchestration/shell":
                st["reads"] += 1
                entry, _ = current()
                return self._json({"schemaVersion": 1, "snapshotSequence": 3000 + st["reads"], "archivedThreads": [],
                                   "projects": [{"id": "proj-write-lane", "title": "write-lane", "workspaceRoot": "/tmp/wl"}],
                                   "threads": [entry]})
            if path.startswith("/api/orchestration/threads/") and path.endswith("/bounded"):
                tid = urllib.parse.unquote(path[len("/api/orchestration/threads/"):-len("/bounded")])
                if tid != TID:
                    return self._json({"code": "not_found", "reason": "thread_not_found"}, 404)
                st["reads"] += 1
                if st["phase"] == "compact":
                    st["post_reads"] += 1
                _, bounded = current()
                return self._json(bounded)
            if path == f"/api/orchestration/threads/{TID}/history" and MODE.startswith("late-history-"):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if query.get("cursor") != ["arm-cut"]:
                    return self._json({"code": "unexpected_cursor"}, 400)
                stamp = "2026-12-02T15:00:01Z" if MODE == "late-history-owner" else "2026-12-02T14:59:59Z"
                item = {"type": "user_message", "threadId": TID, "startedAt": stamp, "messageId": "paged-steer",
                        "createdBy": "user", "creationSource": "web"}
                return self._json({"hasMoreHistory": False, "items": [{"item": item}]})
        self._raw(200, "text/html; charset=utf-8", "<!doctype html><html></html>")
    def websocket(self, auth):
        if auth != "Bearer " + TOKEN:
            self.close_connection = True
            return self._raw(401, "application/json", '{"_tag":"EnvironmentAuthInvalidError","code":"auth_invalid"}')
        accept = base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] + GUID).encode()).digest()).decode()
        self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
        self.close_connection = True
        while True:
            fr = read_frame(self.rfile)
            if fr is None: return
            op, data = fr
            if op == 0x8: return
            if op != 0x1: continue
            msg = json.loads(data)
            if msg.get("_tag") != "Request": continue
            payload, rid = msg.get("payload") or {}, msg.get("id")
            with LOCK:
                # The server keeps one receipt per commandId and REPLAYS it for an id it has seen: the command is not
                # run again and nothing changes (probe a13, a22). Modeled here, so an id collision between two cycles
                # shows as replayed:true AND as a missing state change, not only as two equal strings.
                replayed = payload.get("commandId") in st["seen"]
                st["seen"].add(payload.get("commandId"))
                record({"kind": "ws", "tag": msg.get("tag"), "payload": payload, "replayed": replayed})
                is_compact = payload.get("text") == "/compact"
                if replayed:
                    ex = {"_tag": "Success", "value": {"sequence": st["seq"]}}
                else:
                    st["dispatches"] += 1
                    if is_compact:
                        st["mid"] = payload["messageId"]; st["phase"] = "compact"
                    if (MODE == "refuse-compact" and is_compact) or (MODE == "refuse-resume" and not is_compact):
                        ex = {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"_tag": "OrchestrationV2DispatchCommandError", "message": "stub refusal of this command"}}]}
                    elif MODE == "die":
                        ex = {"_tag": "Failure", "cause": [{"_tag": "Die", "defect": "stub decode failure"}]}
                    else:
                        st["seq"] += 1; ex = {"_tag": "Success", "value": {"sequence": st["seq"]}}
            self.wfile.write(ws_frame(0x1, json.dumps({"_tag": "Exit", "requestId": rid, "exit": ex}).encode()))

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
srv.daemon_threads = True
with open(PORTF, "w") as f: f.write(str(srv.server_address[1]))
srv.serve_forever()
PY

V2_PID=""
v2_stop() { [ -n "$V2_PID" ] && kill "$V2_PID" >/dev/null 2>&1; V2_PID=""; }
trap 'v2_stop; cleanup' EXIT
# v2_start <mode> <log>: start the stub; exports OPS_T3_BASE.
v2_start() {
  local portf="$TMP/v2port.$RANDOM"
  : > "$2"
  STUB_V2_MODE="$1" STUB_TARGET_THREAD="$TARGET_THREAD" python3 "$TMP/stub_v2.py" "$2" "$portf" "$STATES" "$TOKENF" &
  V2_PID=$!
  local i; for i in $(seq 1 50); do [ -s "$portf" ] && break; sleep 0.1; done
  [ -s "$portf" ] || { echo "V2 stub failed to start" >&2; return 1; }
  export OPS_T3_BASE="http://127.0.0.1:$(cat "$portf")"
}
# A T3 home with no statev2.sqlite and no server-runtime.json: a V2 case that resolves a session id builds its own.
export T3CODE_HOME="$TMP/t3home-empty"; mkdir -p "$T3CODE_HOME/userdata"
unset T3_API
v2_case() {  # <mode> <extra worker args...>: runs the real worker once; sets V2_RC, V2_LOG_TXT, V2_STATUS, V2_WS (dispatch texts)
  local mode="$1"; shift
  local rd="$TMP/v2case/$mode.$RANDOM" wslog="$TMP/v2case/$mode.ws.$RANDOM"
  mkdir -p "$rd" "$TMP/v2case"
  V2_BATON="$rd/baton.txt"; printf '%s\n' "V2_RESUME_BATON_TEXT" > "$V2_BATON"
  if [[ "$mode" == late-* || "$mode" = armed-ok ]]; then
    V2_BATON="$rd/resume-$TARGET_THREAD.txt"; printf '%s\n' "V2_RESUME_BATON_TEXT" > "$V2_BATON"
    write_arm "$V2_BATON" "$rd/arm-$TARGET_THREAD.json"
  fi
  STUB_ARM_TRAILER="$rd/trailer-$TARGET_THREAD.txt" v2_start "$mode" "$wslog" || exit 1
  CC_CYCLE_RUNDIR="$rd" T3_POLL=0.05 T3_CONFIRM=2 timeout 120 "$SCRIPT" --worker --target "${V2_TARGET:-$TARGET_THREAD}" \
    --grace 0 --idle-timeout 30 --timeout "${V2_TIMEOUT:-30}" --baton "$V2_BATON" "$@" >/dev/null 2>&1; V2_RC=$?
  v2_stop
  V2_LOG_TXT="$(cat "$rd"/*.log 2>/dev/null)"
  V2_STATUS="$(sed -n 's/.*result=\([^ ]*\).*/\1/p' "$rd"/*.status 2>/dev/null | tail -1)"
  V2_WSLOG="$wslog"
  V2_WS="$(python3 - "$wslog" <<'PY2'
import json, sys
for l in open(sys.argv[1]):
    r = json.loads(l)
    if r["kind"] == "ws":
        print(r["payload"].get("type"), repr(r["payload"].get("text")))
PY2
)"
  V2_POSTS="$(grep -c '"method": "POST"' "$wslog" 2>/dev/null)"; V2_POSTS="${V2_POSTS:-0}"
}
RESUME_Q="'V2_RESUME_BATON_TEXT'"
v2_ws_is() {  # <label> <expected dispatch lines, newline separated>: the WebSocket dispatches the stub saw
  [ "$V2_WS" = "$2" ] && pass || faild "$1: WebSocket dispatches should be [$(printf '%s' "$2" | tr '\n' ';')], got [$(printf '%s' "$V2_WS" | tr '\n' ';')]" "$V2_LOG_TXT"
}
v2_check() {  # <label> <exit> <status result> <log must contain, or ->
  [ "$V2_RC" -eq "$2" ] && pass || faild "$1: worker exit should be $2, got $V2_RC" "$V2_LOG_TXT"
  [ "$V2_STATUS" = "$3" ] && pass || faild "$1: status result should be '$3', got '$V2_STATUS'" "$V2_LOG_TXT"
  [ "$4" = "-" ] || { grep -qF -- "$4" <<< "$V2_LOG_TXT" && pass || faild "$1: the log must contain '$4'" "$V2_LOG_TXT"; }
  [ "$V2_POSTS" -eq 0 ] && pass || faild "$1: V2 has no HTTP write route and nothing may POST, saw $V2_POSTS"
  # 2026-12-29: the shell is every thread the server ever made (49 MB, 30 to 64 s with 16,861 threads), past the client's
  # request cap, so cycles that read it ended t3-api-error. A cycle is about one thread and reads only that one.
  grep -q '"path": "/api/orchestration/shell' "$V2_WSLOG" && faild "$1: a cycle must never read the whole thread list" "$V2_LOG_TXT" || pass
}

# 7a. A normal compaction: busy for three reads, /compact queues a run that is pending for two reads and then
#     completes with its compaction item; the resume baton goes out once, after the proof, and is consumed.
v2_case ok
v2_check "c7a ok" 0 ok "native compaction verified"
v2_ws_is "c7a ok" "$(printf "message.dispatch '/compact'\nmessage.dispatch %s" "$RESUME_Q")"
[ ! -f "$V2_BATON" ] && compgen -G "$V2_BATON.sent-*" >/dev/null && pass || faild "c7a ok: the baton must be consumed on success"
python3 - "$V2_WSLOG" "$TARGET_THREAD" <<'PY'
import json, sys
ws = [json.loads(l)["payload"] for l in open(sys.argv[1]) if '"kind": "ws"' in l]
assert len(ws) == 2, ws
for p in ws:
    assert p["threadId"] == sys.argv[2] and p["dispatchMode"] == {"type": "queue_after_active"} and "deliveryIntent" not in p, p
assert ws[0]["messageId"] != ws[1]["messageId"] and ws[0]["commandId"] != ws[1]["commandId"], ws
PY
[ $? -eq 0 ] && pass || faild "c7a ok: both dispatches must be queue_after_active message.dispatch on the target with their own ids"

# 7b. THE FINDING: a thread whose provider session has no conversation yet. T3 refuses /compact with
#     "Start a conversation before compacting this thread." and t3-api.sh compact-status says nothing-to-compact.
#     That was polled as pending to --timeout and ended ERR_TIMEOUT with no resume. It is a finished no-op: the
#     cycle says so and STILL sends the resume baton, once, then consumes it.
v2_case empty
v2_check "c7b nothing-to-compact" 0 ok-nothing-to-compact "nothing to compact: T3 says the thread has no conversation yet"
v2_ws_is "c7b nothing-to-compact" "$(printf "message.dispatch '/compact'\nmessage.dispatch %s" "$RESUME_Q")"
[ ! -f "$V2_BATON" ] && compgen -G "$V2_BATON.sent-*" >/dev/null && pass || faild "c7b nothing-to-compact: the resume baton must be sent and consumed"
grep -q "ERR_" <<< "$V2_LOG_TXT" && faild "c7b nothing-to-compact is not an error: no ERR_ line may appear" "$V2_LOG_TXT" || pass
grep -q "no compaction needed, thread idle" <<< "$V2_LOG_TXT" && pass || faild "c7b nothing-to-compact must log that no compaction was needed" "$V2_LOG_TXT"
v2_case empty-nr --no-resume
v2_check "c7b nothing-to-compact --no-resume" 0 ok-no-resume "nothing to compact"
v2_ws_is "c7b nothing-to-compact --no-resume" "message.dispatch '/compact'"
[ -f "$V2_BATON" ] && pass || faild "c7b nothing-to-compact --no-resume must keep the baton"

# 7c. A run that completes without a compaction item is not a compaction (probe a65): ERR_COMPACT, no resume.
v2_case nocomp
v2_check "c7c no compaction item" 5 compact-error "ERR_COMPACT: provider rejected request"
v2_ws_is "c7c no compaction item" "message.dispatch '/compact'"
[ -f "$V2_BATON" ] && pass || faild "c7c no compaction item: the baton must be kept"

# 7d. Refusals on the writes: the server refuses /compact (exit 11), refuses the resume after a good compaction
#     (exit 11; the baton must NOT be consumed and nothing may be recorded as resumed), cannot decode (12), and the
#     client guard refuses an archived thread (10; nothing reaches the socket).
v2_case refuse-compact
v2_check "c7d refused compact" 5 compact-error "ERR_DISPATCH: native /compact request failed: t3-api.sh exit 11 (refused by the server"
v2_ws_is "c7d refused compact" "message.dispatch '/compact'"
[ -f "$V2_BATON" ] && pass || faild "c7d refused compact: the baton must be kept"
v2_case refuse-resume
v2_check "c7d refused resume" 5 compact-error "ERR_DISPATCH: resume dispatch failed: t3-api.sh exit 11 (refused by the server"
v2_ws_is "c7d refused resume" "$(printf "message.dispatch '/compact'\nmessage.dispatch %s" "$RESUME_Q")"
[ -f "$V2_BATON" ] && ! compgen -G "$V2_BATON.sent-*" >/dev/null && pass || faild "c7d refused resume: the baton must NOT be marked sent when the server refused it"
grep -q "resume dispatched" <<< "$V2_LOG_TXT" && faild "c7d refused resume: the log must not claim a resume" "$V2_LOG_TXT" || pass
v2_case die
v2_check "c7d decode defect" 5 compact-error "ERR_DISPATCH: native /compact request failed: t3-api.sh exit 12 (the server could not decode"
v2_case archived-race
v2_check "c7d archived thread" 5 compact-error "ERR_DISPATCH: native /compact request failed: t3-api.sh exit 10 (refused by a guard"
v2_ws_is "c7d archived thread" ""

# 7e. A /compact that no run ever adopts stays pending: ERR_TIMEOUT at --timeout, no resume (unchanged contract).
V2_TIMEOUT=2; v2_case pending-forever; V2_TIMEOUT=""
v2_check "c7e pending forever" 5 timeout "ERR_TIMEOUT:"
v2_ws_is "c7e pending forever" "message.dispatch '/compact'"
[ -f "$V2_BATON" ] && pass || faild "c7e pending forever: the baton must be kept"
# The timeout log says what the cycle saw (it used to say only that it timed out, so the
# cause had to be inferred from the T3 database), and takes one fresh read of the thread.
grep -q "raw-status: compact-status=pending messageId=[^;]*; last thread read: activeTurnId=null session.status=[a-z]* lastError=none" <<< "$V2_LOG_TXT" \
  && pass || faild "c7e pending forever: the log must carry the last compact-status and the last thread read" "$V2_LOG_TXT"
grep -q "ERR_TIMEOUT: no completed compaction for request .* (last compact-status: pending; thread: activeTurnId=null session.status=" <<< "$V2_LOG_TXT" \
  && pass || faild "c7e pending forever: the ERR_TIMEOUT line must name the thread's state" "$V2_LOG_TXT"
grep -q "diag: session.status=.* latestTurn.state=.* runs=\[" <<< "$V2_LOG_TXT" \
  && pass || faild "c7e pending forever: the log must carry a fresh summary of the thread (diag:)" "$V2_LOG_TXT"

# 7f. A session id as the target resolves through statev2.sqlite (never the V1 table) and the cycle then runs on
#     the thread it names; an ambiguous session is ERR_TARGET (3) naming the refusal; a missing V2 database is
#     ERR_T3API (6) saying it did not fall back, never a "thread not found"; a dead server is ERR_T3API too.
SID_HOME="$TMP/t3home-sid"; mkdir -p "$SID_HOME/userdata"
python3 - "$SID_HOME/userdata/statev2.sqlite" "$TARGET_THREAD" <<'PY'
import json, sqlite3, sys
con = sqlite3.connect(sys.argv[1]); tid = sys.argv[2]
con.execute("""CREATE TABLE orchestration_v2_projection_provider_threads (
  provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, owner_node_id TEXT, provider TEXT NOT NULL,
  provider_session_id TEXT, status TEXT NOT NULL, first_run_ordinal INTEGER, last_run_ordinal INTEGER,
  updated_at TEXT NOT NULL, payload_json TEXT NOT NULL, driver TEXT, provider_instance_id TEXT)""")
con.execute("""CREATE TABLE orchestration_v2_projection_threads (
  thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL, default_provider TEXT NOT NULL,
  runtime_mode TEXT NOT NULL, interaction_mode TEXT NOT NULL, active_provider_thread_id TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT, deleted_at TEXT,
  payload_json TEXT NOT NULL, provider_instance_id TEXT)""")
def thread(t, active):
    con.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t, "p", "fixture", "claudeAgent", "full-access", "default", active, "2026-10-01T11:00:00.000Z",
                 "2026-10-01T12:00:00.000Z", None, None, "{}", "claudeAgent"))
def pthread(ptid, t, native):
    con.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (ptid, t, None, "claudeAgent", None, "idle", 1, 1, "2026-10-01T12:00:00.000Z",
                 json.dumps({"nativeThreadRef": {"driver": "claudeAgent", "nativeId": native}}), "claudeAgent", "claudeAgent"))
thread(tid, "pt-hit"); pthread("pt-hit", tid, "sess-cc-hit-0001")
thread("amb-1", "pt-a1"); thread("amb-2", "pt-a2"); pthread("pt-a1", "amb-1", "sess-cc-amb-0001"); pthread("pt-a2", "amb-2", "sess-cc-amb-0001")
con.commit(); con.close()
PY
export T3CODE_HOME="$SID_HOME"; V2_TARGET="sess-cc-hit-0001"; v2_case ok; V2_TARGET=""; export T3CODE_HOME="$TMP/t3home-empty"
v2_check "c7f session id target" 0 ok "native compaction verified"
v2_ws_is "c7f session id target" "$(printf "message.dispatch '/compact'\nmessage.dispatch %s" "$RESUME_Q")"
python3 - "$V2_WSLOG" "$TARGET_THREAD" <<'PY'
import json, sys
ws = [json.loads(l)["payload"] for l in open(sys.argv[1]) if '"kind": "ws"' in l]
assert [p["threadId"] for p in ws] == [sys.argv[2]] * 2, ws
PY
[ $? -eq 0 ] && pass || faild "c7f session id target: both dispatches must name the thread the session maps to"
v2_start ok "$TMP/v2case/spawn.ws" || exit 1
SP="$TMP/v2case/spawn-rd"; mkdir -p "$SP"
OUT="$(CC_CYCLE_RUNDIR="$SP" T3CODE_HOME="$SID_HOME" "$SCRIPT" --target sess-cc-amb-0001 --grace 0 2>&1)"; RC=$?
[ "$RC" -eq 3 ] && grep -q "^ERR_TARGET: .*t3-api.sh exit 5" <<< "$OUT" && grep -q "refusing to guess" <<< "$OUT" \
  && pass || faild "c7f an ambiguous session id must be ERR_TARGET (3) naming the refusal, got $RC" "$OUT"
OUT="$(CC_CYCLE_RUNDIR="$SP" T3CODE_HOME="$TMP/t3home-empty" "$SCRIPT" --target sess-cc-hit-0001 --grace 0 2>&1)"; RC=$?
[ "$RC" -eq 6 ] && grep -q "^ERR_T3API: .*t3-api.sh exit 4" <<< "$OUT" && grep -q "not falling back to the V1 table" <<< "$OUT" \
  && ! grep -q "ERR_TARGET" <<< "$OUT" \
  && pass || faild "c7f a missing V2 database must be ERR_T3API (6), not a missing thread, got $RC" "$OUT"
v2_stop
OUT="$(OPS_T3_BASE="http://127.0.0.1:1" CC_CYCLE_RUNDIR="$SP" "$SCRIPT" --target "$TARGET_THREAD" --grace 0 2>&1)"; RC=$?
[ "$RC" -eq 6 ] && grep -q "^ERR_T3API: .*t3-api.sh exit 4" <<< "$OUT" && ! grep -q "OK compactor spawned" <<< "$OUT" \
  && pass || faild "c7f a dead server must be ERR_T3API (6) and spawn nothing, got $RC" "$OUT"

# 7g. An inherited OPS_T3_COMMAND_KEY is never passed on. t3-api.sh builds each command id
#     from the caller, the verb, the thread, a hash of the text and that key, and the server replays its receipt for an
#     id it has seen. With a fixed key in the environment a second cycle on the same thread would send the SAME
#     '/compact' ids and the same baton ids: the server replays cycle 1's receipt (no new run; the stub models this),
#     compact-status finds cycle 1's finished compaction under the id both cycles share, and the second cycle ends ok,
#     "verified", having compacted nothing and never delivered its baton. Two worker cycles with the key exported, on
#     one server, the same baton text both times (the worst case for a collision): all four commands must have their
#     own ids, none may be a replay, none may carry the key, and both cycles must still succeed (so the distinct ids
#     did not come from a failing run). The second cycle must also have started its own compaction (two /compact and
#     two resume dispatches reached the server).
K_KEY="inherited-intent-key-0001"
kd="$TMP/v2case/keyed"; mkdir -p "$kd/rd1" "$kd/rd2"
declare -a KRC KST
v2_start ok "$kd/ws.log" || exit 1
export OPS_T3_COMMAND_KEY="$K_KEY"
for n in 1 2; do
  printf '%s\n' "V2_RESUME_BATON_TEXT" > "$kd/baton$n.txt"
  CC_CYCLE_RUNDIR="$kd/rd$n" T3_POLL=0.05 T3_CONFIRM=2 timeout 120 "$SCRIPT" --worker --target "$TARGET_THREAD" \
    --grace 0 --idle-timeout 30 --timeout 30 --baton "$kd/baton$n.txt" >/dev/null 2>&1; KRC[$n]=$?
  KST[$n]="$(sed -n 's/.*result=\([^ ]*\).*/\1/p' "$kd/rd$n"/*.status 2>/dev/null | tail -1)"
done
unset OPS_T3_COMMAND_KEY
v2_stop
for n in 1 2; do
  [ "${KRC[$n]}" -eq 0 ] && [ "${KST[$n]}" = "ok" ] && pass || faild "c7g cycle $n with the key exported should end ok (exit 0), got exit ${KRC[$n]} status '${KST[$n]}'" "$(cat "$kd/rd$n"/*.log 2>/dev/null)"
  compgen -G "$kd/baton$n.txt.sent-*" >/dev/null && pass || faild "c7g cycle $n must have its baton consumed (delivered)"
done
python3 - "$kd/ws.log" "$K_KEY" <<'PY'
import json, sys
ws = [json.loads(l) for l in open(sys.argv[1]) if '"kind": "ws"' in l]
bad = []
if len(ws) != 4: bad.append("expected 4 dispatches (a /compact and a resume per cycle), got %d" % len(ws))
cids = [r["payload"]["commandId"] for r in ws]; mids = [r["payload"]["messageId"] for r in ws]
if len(set(cids)) != len(cids): bad.append("commandIds repeat: %d distinct of %d" % (len(set(cids)), len(cids)))
if len(set(mids)) != len(mids): bad.append("messageIds repeat: %d distinct of %d" % (len(set(mids)), len(mids)))
if any(r.get("replayed") for r in ws): bad.append("the server replayed a receipt: %s" % [r["payload"]["commandId"] for r in ws if r.get("replayed")])
if any(sys.argv[2] in c or sys.argv[2] in m for c, m in zip(cids, mids)): bad.append("an id carries the inherited key")
if [r["payload"].get("text") for r in ws].count("/compact") != 2: bad.append("expected two /compact dispatches")
if bad:
    sys.stderr.write("; ".join(bad) + "\n"); sys.exit(1)
PY
[ $? -eq 0 ] && pass || faild "c7g with OPS_T3_COMMAND_KEY exported, two cycles must send four commands with their own ids, none replayed (see above)"

# =============================================================================
# 8. COMPLETED MEANS DONE. A thread with background work is woken seconds after its
#    compaction and then runs for 15 to 25 minutes, so the cycle's old success test (a completed
#    compaction AND a thread idle for T3_CONFIRM polls) never passed: in the cycles that timed out
#    that way, the completed compaction item had landed 75 to 163 s after the request, and the baton
#    was never sent. A completed compaction is now success on its own; the resume is sent, queued behind
#    the busy run (V2 send is queue_after_active), and the log says the thread was busy.
# =============================================================================
# 8a. Against the fake t3-api.sh: the compaction completes at once, or after two pending answers, and
#     the thread reads busy from the moment /compact was sent until the end. --timeout 30 and the
#     20 s elapsed bound prove the cycle did not wait for an idle thread that never comes.
for step in busyafter busyafter-seq; do
  mx_run "$step" 0
  who="c8a $step"
  [ "$MX_RC" -eq 0 ] && pass || faild "$who: a completed compaction on a busy thread must end ok (exit 0), got $MX_RC" "$MX_LOG"
  [ "$MX_STATUS" = "ok" ] && pass || faild "$who: status result should be ok, got '$MX_STATUS'" "$MX_LOG"
  [ "$MX_SENDS" -eq 1 ] && pass || faild "$who: the resume must be sent once, got $MX_SENDS" "$MX_LOG"
  [ ! -f "$MX_BATON" ] && compgen -G "$MX_BATON.sent-*" >/dev/null && pass || faild "$who: the baton must be consumed" "$MX_LOG"
  grep -q "MX_RESUME_TEXT" "$TMP/mx/$MXN/sends.log" && pass || faild "$who: the baton text must be what was sent" "$(cat "$TMP/mx/$MXN/sends.log")"
  grep -q "thread busy again after the compaction (activeTurnId=turn-background-1 session.status=running)" <<< "$MX_LOG" \
    && pass || faild "$who: the log must say the thread was busy again, with what it saw" "$MX_LOG"
  grep -q "native compaction verified" <<< "$MX_LOG" && pass || faild "$who: the log must say the compaction was verified" "$MX_LOG"
  grep -q "ERR_\|raw-status:" <<< "$MX_LOG" && faild "$who: a success must log no ERR_ and no raw-status line" "$MX_LOG" || pass
  [ "$MX_ELAPSED" -le 20 ] && pass || faild "$who: took ${MX_ELAPSED}s, it must not wait for an idle thread" "$MX_LOG"
done
# The pending answers were polled before the success (the sequence ran, not just its last word).
[ "$(grep -c '^compact-status' "$TMP/mx/$MXN/fake.log")" -eq 3 ] && pass || faild "c8a busyafter-seq: expected three compact-status reads (pending, pending, completed)" "$(cat "$TMP/mx/$MXN/fake.log")"
# nothing-to-compact on a thread that is busy again is the same finished no-op: still ok, baton sent.
mx_run busyafter-noop 0
[ "$MX_RC" -eq 0 ] && [ "$MX_STATUS" = "ok-nothing-to-compact" ] && [ "$MX_SENDS" -eq 1 ] && [ ! -f "$MX_BATON" ] \
  && pass || faild "c8a nothing-to-compact on a busy thread must still finish ok-nothing-to-compact and send the baton (rc=$MX_RC status=$MX_STATUS sends=$MX_SENDS)" "$MX_LOG"
grep -q "no compaction needed (the thread is busy again: activeTurnId=turn-background-1" <<< "$MX_LOG" && pass || faild "c8a nothing-to-compact on a busy thread must say so" "$MX_LOG"
# --no-resume on a busy thread: success, nothing sent, baton kept.
rd="$TMP/mx/busy-nr"; mkdir -p "$rd"; : > "$rd/fake.log"; : > "$rd/sends.log"; printf 'KEEP\n' > "$rd/baton.txt"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_BUSY_AFTER_COMPACT=1 \
  T3_API="$FAKE" T3_POLL=0.02 CC_CYCLE_RUNDIR="$rd" timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 30 --baton "$rd/baton.txt" --no-resume >/dev/null 2>&1; RC=$?
[ "$RC" -eq 0 ] && [ ! -s "$rd/sends.log" ] && [ -f "$rd/baton.txt" ] && grep -qh "result=ok-no-resume" "$rd"/*.status \
  && pass || faild "c8a --no-resume on a busy thread must end ok-no-resume, send nothing and keep the baton (rc=$RC)" "$(cat "$rd"/*.log 2>/dev/null)"
# A compaction that does NOT complete is still no success, busy or not: pending to the timeout ends
# ERR_TIMEOUT with no resume, and the log names what the thread was doing (the old log did not).
rd="$TMP/mx/busy-pending"; mkdir -p "$rd"; : > "$rd/fake.log"; : > "$rd/sends.log"; printf 'P\n' > "$rd/baton.txt"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_BUSY_AFTER_COMPACT=1 FAKE_EVIDENCE=pending \
  T3_API="$FAKE" T3_POLL=0.05 CC_CYCLE_RUNDIR="$rd" timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 2 --baton "$rd/baton.txt" >/dev/null 2>&1; RC=$?
BP_LOG="$(cat "$rd"/*.log 2>/dev/null)"
[ "$RC" -eq 5 ] && [ ! -s "$rd/sends.log" ] && [ -f "$rd/baton.txt" ] && grep -q "result=timeout" <<< "$BP_LOG" \
  && pass || faild "c8a a compaction that stays pending must end ERR_TIMEOUT with no resume and the baton kept, got $RC" "$BP_LOG"
grep -q "ERR_TIMEOUT: .*(last compact-status: pending; thread: activeTurnId=turn-background-1 session.status=running)" <<< "$BP_LOG" \
  && pass || faild "c8a the timeout line must carry the last compact-status and the thread's state" "$BP_LOG"
grep -q "raw-status: compact-status=pending messageId=fake-message-id; last thread read: activeTurnId=turn-background-1 session.status=running lastError=none (read [0-9]*s ago)" <<< "$BP_LOG" \
  && pass || faild "c8a the raw-status line must carry the raw answers it saw" "$BP_LOG"
grep -q "^[^ ]* diag: " <<< "$BP_LOG" && pass || faild "c8a a timeout must log a diag: line (here the fake has no thread read, which the line says)" "$BP_LOG"
# A thread that never goes idle BEFORE the compaction (nothing sent) names the thread's state too.
rd="$TMP/mx/neveridle"; mkdir -p "$rd"; : > "$rd/fake.log"; : > "$rd/sends.log"; printf 'N\n' > "$rd/baton.txt"
cat > "$TMP/fake-busy-snapshot.sh" <<'EOF3'
#!/usr/bin/env bash
if [ "${1:-}" = snapshot ]; then
  printf '{"threads":[{"id":"%s","session":{"status":"running","activeTurnId":"turn-bg-9","lastError":null}}]}\n' "$FAKE_THREAD"; exit 0
fi
exec "$FAKE_REAL" "$@"
EOF3
chmod +x "$TMP/fake-busy-snapshot.sh"
env FAKE_LOG="$rd/fake.log" FAKE_DIR="$rd" FAKE_SENDS="$rd/sends.log" FAKE_THREAD="$TARGET_THREAD" FAKE_REAL="$FAKE" \
  T3_API="$TMP/fake-busy-snapshot.sh" T3_POLL=0.05 CC_CYCLE_RUNDIR="$rd" timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 1 --timeout 2 --baton "$rd/baton.txt" >/dev/null 2>&1; RC=$?
NI_LOG="$(cat "$rd"/*.log 2>/dev/null)"
[ "$RC" -eq 5 ] && [ ! -s "$rd/sends.log" ] && ! grep -q '^compact ' "$rd/fake.log" && pass || faild "c8a a thread that never goes idle must end ERR_BUSY with nothing sent (rc=$RC)" "$NI_LOG"
grep -q "ERR_BUSY: target still active after 1s (activeTurnId=turn-bg-9 session.status=running)" <<< "$NI_LOG" \
  && pass || faild "c8a the ERR_BUSY line must name what the thread was doing" "$NI_LOG"
grep -q "raw-status: compact-status=none-yet messageId=none; last thread read: activeTurnId=turn-bg-9 session.status=running" <<< "$NI_LOG" \
  && pass || faild "c8a the ERR_BUSY log must carry the raw status" "$NI_LOG"

# 8b. End to end on the protocol-2 stub with the real t3-api.sh and lib/t3_ws.py: busy for three shell
#     reads, /compact queues a run that is pending for two reads and then completes with its compaction
#     item, and from that read on a third run (a background notification) is running for good. The
#     baton must go out once, as a queue_after_active message.dispatch, and be consumed.
v2_case busy-after
v2_check "c8b busy after compaction" 0 ok "thread busy again after the compaction"
v2_ws_is "c8b busy after compaction" "$(printf "message.dispatch '/compact'\nmessage.dispatch %s" "$RESUME_Q")"
[ ! -f "$V2_BATON" ] && compgen -G "$V2_BATON.sent-*" >/dev/null && pass || faild "c8b busy after compaction: the baton must be consumed" "$V2_LOG_TXT"
grep -q "native compaction verified" <<< "$V2_LOG_TXT" && pass || faild "c8b busy after compaction: the compaction must be reported verified" "$V2_LOG_TXT"
grep -q "ERR_" <<< "$V2_LOG_TXT" && faild "c8b busy after compaction is not an error: no ERR_ line may appear" "$V2_LOG_TXT" || pass
python3 - "$V2_WSLOG" "$TARGET_THREAD" <<'PY'
import json, sys
ws = [json.loads(l)["payload"] for l in open(sys.argv[1]) if '"kind": "ws"' in l]
assert len(ws) == 2, ws
assert [p["text"] for p in ws][0] == "/compact" and ws[1]["text"] == "V2_RESUME_BATON_TEXT", ws
# The resume rides queue_after_active (starts at once on an idle thread, waits behind an active run on a
# busy one) and never deliveryIntent, which would inject into the live run.
assert ws[1]["dispatchMode"] == {"type": "queue_after_active"} and "deliveryIntent" not in ws[1], ws[1]
assert ws[1]["threadId"] == sys.argv[2], ws[1]
PY
[ $? -eq 0 ] && pass || faild "c8b busy after compaction: the resume must be a queue_after_active message.dispatch on the target thread"

# =============================================================================
# 9. ARMED BY REST-STOP. With an arm-<key>.json whose baton_sha256 matches
#    the baton, the worker reads the thread once after the idle confirmation and before /compact. It
#    stands down (no /compact, no resume, baton back at baton-draft-<key>.txt, result superseded,
#    exit 0) when the owner typed after armed_at or another run started after it; otherwise it writes
#    trailer-<key>.txt from the armed turn's final reply and the asks register, sends baton body plus
#    trailer capped at 6,000 characters, and removes the record and the trailer after the dispatch.
#    The fake t3-api.sh of section 6 serves everything but `thread`, which a wrapper adds; the asks
#    register is the real bin/asks on a temp OPS_STATE_DIR. Sections 1 to 8 run with no arm record
#    and pin that the plain cycle is unchanged.
# =============================================================================
cat > "$TMP/fake-arm.sh" <<'EOF9'
#!/usr/bin/env bash
# section 9 wrapper: `thread` prints FAKE_THREAD_JSON (or fails with FAKE_THREAD_RC); `compact` keeps a
# copy of the trailer as it was when /compact went out; `send` keeps each message whole, one file each;
# FAKE_ARM_BUSY=1 makes every snapshot read running (a thread that never goes idle).
# RE-FIRE (9k): FAKE_ARM_BUSY_UNTIL_READ=1 makes every snapshot read running until the first thread read (so the
# first idle wait always times out, however fast the box is); FAKE_THREAD_SEQ="a b" serves
# thread read n from the nth file (the last repeats); FAKE_REARM=1 replaces the arm record and the baton (a
# newer arming) at the first snapshot read after a thread read; FAKE_COMPACT9="<reason>" refuses the first
# `compact` with exit 9 and that reason, as t3-api.sh's dispatch recheck does.
count() { local n; n=$(( $(cat "$FAKE_DIR/n9.$1" 2>/dev/null || echo 0) + 1 )); printf '%s' "$n" > "$FAKE_DIR/n9.$1"; echo "$n"; }
case "${1:-}" in
  snapshot)
    sn="$(count snapshot)"
    if [ "${FAKE_REARM:-0}" = 1 ] && [ -e "$FAKE_DIR/n9.thread" ] && [ ! -e "$FAKE_DIR/rearmed" ]; then
      : > "$FAKE_DIR/rearmed"
      printf 'NEWER ARMED BATON\n' > "$FAKE_BATON"
      python3 - "$FAKE_ARM_RECORD" "$FAKE_BATON" <<'PYRE'
import hashlib, json, sys
rec = json.load(open(sys.argv[1]))
rec.update(armed_at="2026-12-02T15:20:00.000Z", validation_started_at="2026-12-02T15:19:59.000Z",
           baton_sha256=hashlib.sha256(open(sys.argv[2], "rb").read()).hexdigest(), dispatch_started=False)
json.dump(rec, open(sys.argv[1], "w"))
PYRE
    fi
    if [ "${FAKE_ARM_BUSY:-0}" = 1 ] || { [ "${FAKE_ARM_BUSY_UNTIL_READ:-0}" = 1 ] && [ ! -e "$FAKE_DIR/n9.thread" ]; }; then
      printf 'snapshot \n' >> "$FAKE_LOG"
      printf '{"threads":[{"id":"%s","session":{"status":"running","activeTurnId":"turn-busy-9","lastError":null}}]}\n' "$FAKE_THREAD"; exit 0
    fi ;;
  thread)
    printf 'thread %s\n' "${2:-}" >> "$FAKE_LOG"
    tn="$(count thread)"
    if [ -n "${FAKE_THREAD_RC:-}" ]; then echo "fake: thread failing with $FAKE_THREAD_RC" >&2; exit "$FAKE_THREAD_RC"; fi
    if [ -n "${FAKE_THREAD_SEQ:-}" ]; then set -- $FAKE_THREAD_SEQ; [ "$tn" -gt "$#" ] && tn=$#; shift $((tn - 1)); cat "$1"; exit 0; fi
    cat "$FAKE_THREAD_JSON"; exit 0 ;;
  compact)
    cn="$(count compact)"
    if [ -f "${FAKE_ARM_RECORD:-}" ]; then cp "$FAKE_ARM_RECORD" "$FAKE_DIR/record-at-compact"; cp "$FAKE_ARM_RECORD" "$FAKE_DIR/record-at-compact.$cn"; fi
    if [ -n "${FAKE_COMPACT9:-}" ] && [ "$cn" -eq 1 ]; then
      printf 'compact %s\n' "${2:-}" >> "$FAKE_LOG"; printf '%s\n' "$FAKE_COMPACT9"; exit 9
    fi
    if [ -f "$FAKE_TRAILER" ]; then cp "$FAKE_TRAILER" "$FAKE_DIR/trailer-at-compact"; else : > "$FAKE_DIR/no-trailer-at-compact"; fi ;;
  send)
    if [ "${FAKE_RC_send:-0}" = 0 ]; then n=$(ls "$FAKE_DIR" | grep -c '^msg\.'); printf '%s' "$3" > "$FAKE_DIR/msg.$n"; fi ;;
esac
exec "$FAKE_REAL" "$@"
EOF9
chmod +x "$TMP/fake-arm.sh"
ASKS_BIN="$HERE/../asks"
ARM_RUN="run:thread:$TARGET_THREAD:ordinal:7"

# arm_setup <case> [<dir>]: a run dir (named <case>, or <dir> to run one case twice) with the armed baton, its arm
# record and the thread JSON for <case>.
# Sets AR (run dir), AB (baton), AD (draft path), AA (arm record), AT (trailer path).
arm_setup() {
  AR="$TMP/arm/${2:-$1}"; mkdir -p "$AR/fake" "$AR/state"; : > "$AR/fake/fake.log"; : > "$AR/fake/sends.log"
  AB="$AR/resume-$TARGET_THREAD.txt" AD="$AR/baton-draft-$TARGET_THREAD.txt"
  AA="$AR/arm-$TARGET_THREAD.json" AT="$AR/trailer-$TARGET_THREAD.txt"
  python3 - "$1" "$AR" "$TARGET_THREAD" "$ARM_RUN" "$HERE/../lib" <<'PY'
import hashlib, json, os, sys
case, rd, tid, run, lib = sys.argv[1:6]
sys.path.insert(0, lib)
from t3_api_v2 import run_inputs
A = "2026-12-02T15:00:00.000Z"
body = "MISSION    ship the rest stop  [on mission]\nNOW        NOW_SENTINEL\nEXPECT     EXPECT_SENTINEL\nIN FLIGHT  nothing\nCARD       /x/card.json"
if case == "cap":
    body += "\n" + "b" * 4500
if case == "hugebaton":
    body += "\n" + "B" * 7000
baton = "# baton draft 2026-12-02T14:59:00.000Z thread %s\n%s\n" % (tid, body)
with open(os.path.join(rd, "resume-%s.txt" % tid), "w") as fh:
    fh.write(baton)
sha = hashlib.sha256(baton.encode()).hexdigest()
rec = {"thread": tid, "armed_at": A, "armed_turn": run, "baton_sha256": sha, "asks_open": ["aaaa#9"],
       "dispatch_started": False, "confirm_arming": "none open"}
if case == "stale":
    rec["baton_sha256"] = "0" * 64
if case == "damaged":
    rec["armed_at"] = "not-a-time"
if case == "noturn":
    rec["armed_turn"] = None
if case == "tidy-legacy":
    del rec["dispatch_started"]
with open(os.path.join(rd, "arm-%s.json" % tid), "w") as fh:
    json.dump(rec, fh)
def msg(mid, role, src, at, text, run_id=run, **kw):
    m = {"id": mid, "role": role, "createdBy": "user" if role == "user" else "agent", "creationSource": src,
         "runId": run_id, "turnId": run_id, "createdAt": at, "updatedAt": at, "streaming": False, "text": text}
    m.update(kw)
    return m
old = "run:thread:%s:ordinal:6" % tid
final = "HEAD_OF_REPLY " + "r" * 1800 + "\nFINAL_REPLY_TEXT"
if case == "secret":
    final = "kept line one\ntoken ghp_" + "a" * 36 + "\nkept line three"
if case == "secret-cut":
    final = "token ghp_" + "SyntheticCredentialTail" + "a" * 36 + "\nkept line three " + "r" * 1424
    final = final.ljust(1510, "r")
if case == "cap":
    final = "c" * 1500
msgs = [msg("u0", "user", "web", "2026-12-02T14:00:00.000Z", "older ask", old),
        msg("a0", "assistant", "provider", "2026-12-02T14:01:00.000Z", "OLD_TURN_TEXT", old),
        msg("u1", "user", "web", "2026-12-02T14:40:00.000Z", "build it"),
        msg("a1", "assistant", "provider", "2026-12-02T14:59:00.000Z", "INTERMEDIATE_TEXT"),
        msg("a2", "assistant", "provider", "2026-12-02T15:00:05.000Z", final,
            streaming=(case == "streaming"))]
if case == "noreply":
    msgs = msgs[:3]
runs = [{"id": old, "status": "completed", "requestedAt": "2026-12-02T14:00:00.000Z", "startedAt": "2026-12-02T14:00:00.000Z"},
        {"id": run, "status": "completed", "requestedAt": "2026-12-02T14:40:00.000Z", "startedAt": "2026-12-02T14:40:01.000Z"}]
if case in ("owner", "occupied"):
    msgs.append(msg("u2", "user", "web", "2026-12-02T15:01:00.000Z", "wait, one more thing"))
if case == "owner-unknown":
    m = msg("u2", "user", None, "2026-12-02T15:01:00.000Z", "typed somewhere new")
    del m["creationSource"]
    msgs.append(m)
if case == "mcp":
    msgs.append(msg("u2", "user", "mcp", "2026-12-02T15:01:00.000Z", "another agent", "run:thread:%s:ordinal:8" % tid))
    runs.append({"id": "run:thread:%s:ordinal:8" % tid, "status": "running", "requestedAt": "2026-12-02T15:01:00.000Z", "startedAt": None})
if case == "newrun":
    msgs.append(msg("w1", "user", "server", "2026-12-02T15:02:00.000Z", "wake: lane finished", "run:thread:%s:ordinal:8" % tid))
    runs.append({"id": "run:thread:%s:ordinal:8" % tid, "status": "completed", "requestedAt": "2026-12-02T15:02:00.000Z", "startedAt": "2026-12-02T15:02:01.000Z"})
if case == "servermsg":
    msgs.append(msg("s1", "user", "server", "2026-12-02T15:01:00.000Z", "harness note in the armed run"))
# RE-FIRE (9k): runs after the arming that a wake started, shaped as T3 records them: the
# run's userMessageId names a user message written by the agent, with T3's notification object.
run8, run9 = "run:thread:%s:ordinal:8" % tid, "run:thread:%s:ordinal:9" % tid
def wake(mid, src, at, rid, kind, summary):
    m = msg(mid, "user", src, at, "wake text " + mid, rid)
    m["createdBy"] = "agent"
    if kind:
        m["notification"] = {"source": {"kind": kind}, "outcome": "completed", "summary": summary}
    return m
if case.startswith("notify"):
    status8 = "running" if case == "notify-active" else "completed"
    if case == "notify-mcp":
        msgs.append(wake("w8", "mcp", "2026-12-02T15:02:00.000Z", run8, None, None))
    else:
        msgs.append(wake("w8", "server", "2026-12-02T15:02:00.000Z", run8, "monitor", "#1911: merged, stopped watching"))
    runs.append({"id": run8, "status": status8, "userMessageId": "w8", "requestedAt": "2026-12-02T15:02:00.000Z",
                 "startedAt": "2026-12-02T15:02:01.000Z"})
    if status8 == "completed":
        msgs.append(msg("a8", "assistant", "provider", "2026-12-02T15:02:30.000Z", "NOTIFY_REPLY_TEXT", run8))
    if case == "notify-two":
        msgs.append(wake("w9", "provider", "2026-12-02T15:03:00.000Z", run9, "command", 'Command "Run the suite" finished'))
        runs.append({"id": run9, "status": "completed", "userMessageId": "w9", "requestedAt": "2026-12-02T15:03:00.000Z",
                     "startedAt": "2026-12-02T15:03:10.000Z"})
        msgs.append(msg("a9", "assistant", "provider", "2026-12-02T15:03:40.000Z", "SECOND_REPLY_TEXT", run9))
if case == "owner-run":
    # Typed just before the arming began, so no message after it, but its run started after it.
    msgs.append(msg("t8", "user", "web", "2026-12-02T14:59:30.000Z", "one more thing", run8))
    runs.append({"id": run8, "status": "completed", "userMessageId": "t8", "requestedAt": "2026-12-02T14:59:30.000Z",
                 "startedAt": "2026-12-02T15:01:00.000Z"})
doc = {"thread": {"id": tid, "session": {"status": "ready", "activeTurnId": None}, "latestTurn": {"turnId": run, "state": "completed"},
                  "messages": msgs, "runs": runs}, "page": {"hasMoreHistory": False}}
# What the real `t3-api.sh thread` adds (lib v1_thread_detail): who started each run. Left out for the cases
# that pin the older read (a protocol-1 server, or a projection whose turn items could not be read).
if case.startswith("notify") and case != "notify-noinputs" or case == "owner-run":
    doc["thread"]["runInputs"] = run_inputs({"runs": runs, "messages": msgs})
with open(os.path.join(rd, "thread.json"), "w") as fh:
    json.dump(doc, fh)
PY
  if [ "$1" = occupied ]; then printf 'NEWER DRAFT\n' > "$AD"; fi
  ASKS_THREAD="$TARGET_THREAD" OPS_STATE_DIR="$AR/state" "$ASKS_BIN" add "ASK_TITLE_SENTINEL ship on Friday?" >/dev/null 2>&1
  AS="$AR/standdown-$TARGET_THREAD.json"
}
# arm_run [VAR=value ...]: one worker run on the current case. Sets AR_RC, AR_LOG, AR_STATUS,
# AR_COMPACTS (compact requests the fake saw), AR_MSGS (resume messages kept whole).
# The RE-FIRE bounds are CC_REFIRE_LOOKS 3 and CC_REFIRE_MAX_S 60 here (a loaded box needs seconds per
# look); a case that waits out a thread that never goes idle passes CC_REFIRE_MAX_S=3 so it ends quickly.
arm_run() {
  env FAKE_LOG="$AR/fake/fake.log" FAKE_DIR="$AR/fake" FAKE_SENDS="$AR/fake/sends.log" FAKE_THREAD="$TARGET_THREAD" \
    FAKE_REAL="$FAKE" FAKE_THREAD_JSON="$AR/thread.json" FAKE_TRAILER="$AT" FAKE_ARM_RECORD="$AA" FAKE_BATON="$AB" \
    CC_REFIRE_LOOKS=3 CC_REFIRE_MAX_S=60 OPS_STATE_DIR="$AR/state" "$@" \
    T3_API="$TMP/fake-arm.sh" T3_POLL=0.02 T3_CONFIRM=2 CC_CYCLE_RUNDIR="$AR" \
    timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout "${ARM_IDLE:-20}" --timeout 30 --baton "$AB" >/dev/null 2>&1
  AR_RC=$?
  AR_LOG="$(cat "$AR/$TARGET_THREAD"-*.log 2>/dev/null)"
  AR_STATUS="$(sed -n 's/.*result=\([^ ]*\).*/\1/p' "$AR/$TARGET_THREAD.status" 2>/dev/null | tail -1)"
  AR_COMPACTS="$(grep -c '^compact ' "$AR/fake/fake.log")"
  AR_MSGS="$(ls "$AR/fake" | grep -c '^msg\.')"
}

# 9a. Armed, nothing intervened: the trailer is on disk before /compact, the resume is the baton body (header
#     dropped) plus that trailer, the reply is the LAST assistant message of the armed turn (its tail), and the
#     record and the trailer are gone after the dispatch.
arm_setup ok; ARM_BATON_ORIG="$(cat "$AB")"; printf 'an earlier draft\n' > "$AD.prev"; arm_run
[ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = ok ] && pass || faild "c9a armed cycle should end ok (exit 0), got $AR_RC '$AR_STATUS'" "$AR_LOG"
[ "$AR_COMPACTS" -eq 1 ] && [ "$AR_MSGS" -eq 1 ] && pass || faild "c9a one /compact and one resume, got $AR_COMPACTS and $AR_MSGS" "$AR_LOG"
[ -f "$AR/fake/trailer-at-compact" ] && pass || faild "c9a the trailer must be written before /compact is sent" "$AR_LOG"
python3 - "$AR/fake/msg.0" "$AR/fake/trailer-at-compact" <<'PY'
import sys
msg = open(sys.argv[1]).read(); tr = open(sys.argv[2]).read().strip("\n")
bad = []
body = "MISSION    ship the rest stop  [on mission]\nNOW        NOW_SENTINEL\nEXPECT     EXPECT_SENTINEL\nIN FLIGHT  nothing\nCARD       /x/card.json"
if msg != body + "\n\n" + tr: bad.append("the resume is not baton body + blank line + trailer: %r" % msg[:300])
if not tr.startswith("LAST REPLY TO THE OWNER (delivered 2026-12-02T15:00:05.000Z)\n[earlier text cut] "): bad.append("reply header or cut marker wrong: %r" % tr[:120])
if "FINAL_REPLY_TEXT" not in tr: bad.append("the final reply is missing")
for absent in ("INTERMEDIATE_TEXT", "OLD_TURN_TEXT", "HEAD_OF_REPLY", "# baton draft"):
    if absent in msg: bad.append("%s must not be in the resume" % absent)
reply = tr.split("\n\nOPEN ASKS")[0].split("\n", 1)[1]
if len(reply) > 1500 + len("[earlier text cut] "): bad.append("the reply tail is %d characters" % len(reply))
if "\n\nOPEN ASKS\n" not in tr or "#1  ASK_TITLE_SENTINEL ship on Friday?" not in tr: bad.append("open asks missing: %r" % tr[-200:])
if bad:
    sys.stderr.write("\n".join(bad) + "\n"); sys.exit(1)
PY
[ $? -eq 0 ] && pass || faild "c9a the resume must be the baton body plus the trailer (see above)"
[ ! -f "$AA" ] && [ ! -f "$AT" ] && pass || faild "c9a the arm record and the trailer must be removed after the dispatch"
[ ! -f "$AB" ] && compgen -G "$AB.sent-*" >/dev/null && pass || faild "c9a the baton keeps its .sent-<ts> rename"
[ ! -e "$AD.prev" ] && pass || faild "c9a the draft an earlier prep set aside (.prev) must be removed once the baton is sent"
grep -q "armed by rest-stop: armed_at=2026-12-02T15:00:00.000Z armed_turn=$ARM_RUN" <<< "$AR_LOG" && pass || faild "c9a the log must say the cycle was armed" "$AR_LOG"

# 9b. Stand down: the owner typed after armed_at (web; and a message with no creationSource, read as the
#     owner's), a run after it that the thread read cannot place (newrun: no runInputs, as a protocol-1 server
#     or an unreadable projection gives) or that the owner started (owner-run: typed before the arming, run
#     after it). No /compact, no resume, the baton back at the draft path byte for byte, the record gone,
#     result superseded, exit 0. A run a wake started is RE-FIRE (9k), no longer a stand-down.
for c in owner owner-unknown newrun owner-run; do
  arm_setup "$c"; ARM_BATON_ORIG="$(cat "$AB")"; arm_run
  who="c9b $c"
  [ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = superseded ] && pass || faild "$who: must stand down with superseded and exit 0, got $AR_RC '$AR_STATUS'" "$AR_LOG"
  [ "$AR_COMPACTS" -eq 0 ] && [ "$AR_MSGS" -eq 0 ] && [ ! -s "$AR/fake/sends.log" ] && pass || faild "$who: nothing may be sent (compacts $AR_COMPACTS, resumes $AR_MSGS)" "$AR_LOG"
  [ ! -f "$AB" ] && [ -f "$AD" ] && [ "$(cat "$AD")" = "$ARM_BATON_ORIG" ] && pass || faild "$who: the baton must be back at the draft path, unchanged" "$AR_LOG"
  [ ! -f "$AA" ] && [ ! -f "$AT" ] && pass || faild "$who: the arm record must be removed and no trailer left" "$AR_LOG"
  case "$c" in
    owner|owner-unknown) grep -q "SUPERSEDED: the owner typed after the arming: message u2" <<< "$AR_LOG" && pass || faild "$who: the log must name the owner's message" "$AR_LOG" ;;
    *) grep -q "SUPERSEDED: another run started after the arming: run:thread:$TARGET_THREAD:ordinal:8" <<< "$AR_LOG" && pass || faild "$who: the log must name the other run" "$AR_LOG" ;;
  esac
  case "$c" in
    newrun)    grep -q "who started it is not in the thread read, read as the owner (the safe side)" <<< "$AR_LOG" && pass || faild "$who: the log must say the run could not be placed" "$AR_LOG" ;;
    owner-run) grep -q "ordinal:8 (status completed, startedAt 2026-12-02T15:01:00.000Z), by the owner (creationSource web" <<< "$AR_LOG" && pass || faild "$who: the log must say the owner started the run" "$AR_LOG" ;;
  esac
  grep -q "REFIRE:" <<< "$AR_LOG" && faild "$who: a stand-down must not look again" "$AR_LOG" || pass
done
# A newer draft at the draft path is never overwritten: the stood-down baton lands beside it.
arm_setup occupied; ARM_BATON_ORIG="$(cat "$AB")"; arm_run
[ "$AR_STATUS" = superseded ] && [ "$(cat "$AD")" = "NEWER DRAFT" ] && compgen -G "$AD.superseded-*" >/dev/null \
  && [ "$(cat "$AD".superseded-*)" = "$ARM_BATON_ORIG" ] && pass || faild "c9b a newer draft must survive and the baton land beside it" "$AR_LOG"
# A harness message (creationSource server) in the armed run, with no new run, is not the owner: the cycle goes on.
arm_setup servermsg; arm_run
[ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = ok ] && [ "$AR_COMPACTS" -eq 1 ] && pass || faild "c9b a server message with no new run must not stand the cycle down, got $AR_RC '$AR_STATUS'" "$AR_LOG"

# 9c. The reply cannot be read: no assistant message of the armed turn, a record with no turn, a final message
#     still streaming. The trailer is the one "unavailable (<reason>)" line, nothing later is substituted, and the
#     cycle still completes and sends the baton with it.
for c in noreply noturn streaming; do
  arm_setup "$c"; arm_run
  who="c9c $c"
  [ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = ok ] && [ "$AR_MSGS" -eq 1 ] && pass || faild "$who: the cycle must complete and resume once, got $AR_RC '$AR_STATUS' $AR_MSGS" "$AR_LOG"
  case "$c" in
    noreply)   want="LAST REPLY TO THE OWNER: unavailable (no assistant message of turn $ARM_RUN in the thread read)" ;;
    noturn)    want="LAST REPLY TO THE OWNER: unavailable (the arm record names no turn)" ;;
    streaming) want="LAST REPLY TO THE OWNER: unavailable (the final message of turn $ARM_RUN was still streaming)" ;;
  esac
  grep -qxF "$want" "$AR/fake/msg.0" && pass || faild "$who: the resume must carry '$want'" "$(cat "$AR/fake/msg.0")"
  grep -q "INTERMEDIATE_TEXT\|OLD_TURN_TEXT\|FINAL_REPLY_TEXT" "$AR/fake/msg.0" && faild "$who: no other message may stand in for the reply" "$(cat "$AR/fake/msg.0")" || pass
done

# 9d. Secret-shaped text: the flagged line is dropped with a note, the other lines stay.
arm_setup secret; arm_run
grep -q "kept line one" "$AR/fake/msg.0" && grep -q "kept line three" "$AR/fake/msg.0" && ! grep -q "ghp_" "$AR/fake/msg.0" \
  && grep -q "^\[1 line dropped as secret-shaped: github-token\]$" "$AR/fake/msg.0" && pass || faild "c9d a secret-shaped line must be dropped with a note" "$(cat "$AR/fake/msg.0")"

# The first thread read sees neither change. T3's next /bounded read, while
# preparing the actual compact dispatch, sees the message or a newly queued run.
v2_case armed-ok
v2_check "c9d armed-ok" 0 ok "native compaction verified"
[ "$(grep -c '"kind": "ws"' "$V2_WSLOG")" -eq 2 ] \
  && pass || faild "c9d armed-ok must dispatch one compact and one resume" "$V2_LOG_TXT"
v2_case late-owner
v2_check "c9d late-owner" 0 superseded "SUPERSEDED: the owner typed after the arming: message late-message"
v2_ws_is "c9d late-owner" ""
[ ! -f "$V2_BATON" ] && [ -f "${V2_BATON%/*}/baton-draft-$TARGET_THREAD.txt" ] \
  && pass || faild "c9d late-owner must put the superseded baton back" "$V2_LOG_TXT"
# A run nobody can place, queued between the look and the dispatch: the real dispatch recheck answers
# "retry: " (it is still active), the worker looks again each time, and at the bound it stands down. Nothing
# is ever dispatched. (Before RE-FIRE this was an immediate superseded.)
CC_REFIRE_LOOKS=2 v2_case late-run
v2_check "c9d late-run" 5 refire-exhausted "STOOD DOWN: the thread did not settle for a clean compaction in 3 looks"
v2_ws_is "c9d late-run" ""
[ "$(grep -c '^.* REFIRE: the dispatch recheck: another run started after the arming and is still active: late-run' <<< "$V2_LOG_TXT")" -eq 2 ] \
  && pass || faild "c9d late-run must look again twice, each time on the recheck's retry answer" "$V2_LOG_TXT"
[ ! -f "$V2_BATON" ] && [ -f "${V2_BATON%/*}/baton-draft-$TARGET_THREAD.txt" ] \
  && pass || faild "c9d late-run must put the baton back at the bound" "$V2_LOG_TXT"
# A wake that ran and finished between the look and the dispatch (a pull request watch): the real dispatch
# recheck answers "retry: " because the worker's look did not name it; the next look names it and the cycle
# compacts, the resume opening with the notice line. Exactly one /compact and one resume reach T3.
v2_case late-notice
v2_check "c9d late-notice" 0 ok "native compaction verified"
grep -q "REFIRE: the dispatch recheck: a pull request watch turn ran after the last check: late-notice-run" <<< "$V2_LOG_TXT" \
  && pass || faild "c9d late-notice must look again on the recheck's retry answer" "$V2_LOG_TXT"
python3 - "$V2_WSLOG" <<'PY'
import json, sys
ws = [json.loads(l)["payload"] for l in open(sys.argv[1]) if '"kind": "ws"' in l]
assert [p["text"] == "/compact" for p in ws] == [True, False], [p.get("text", "")[:40] for p in ws]
first = ws[1]["text"].split("\n", 1)[0]
assert first.startswith("NOTE: 1 notification turn ran after this baton was written (armed 15:00 UTC): "
                        "15:00:02 UTC pull request watch (#7: checks passed). What it did is not in the baton"), first
assert "V2_RESUME_BATON_TEXT" in ws[1]["text"], ws[1]["text"][:300]
PY
[ $? -eq 0 ] && pass || faild "c9d late-notice: one /compact, then a resume opening with the notice line" "$V2_LOG_TXT"

# T3 can page out a web message steered into the armed turn while its later tool items stay in
# /bounded. A finished scheduled wake then lets that stale baton through unless the guard pages back.
v2_case late-history-owner
v2_check "c9d late-history-owner" 0 superseded "SUPERSEDED: the owner typed after the arming: message paged-steer"
v2_ws_is "c9d late-history-owner" ""
v2_case late-history-clean
v2_check "c9d late-history-clean" 0 ok "native compaction verified"
[ "$(grep -c '"kind": "ws"' "$V2_WSLOG")" -eq 2 ] && grep -q '/history?cursor=arm-cut' "$V2_WSLOG" \
  && pass || faild "c9d late-history-clean must page back and send one compact and one resume" "$V2_LOG_TXT"

# A V1 thread with no creationSource is also checked just before its POST.
arm_setup v1-late-owner; DISP_LATE="$AR/dispatch.jsonl"
STUB_MODE=late-owner STUB_ARM_TRAILER="$AT" start_stub "$DISP_LATE" || exit 1
CC_CYCLE_RUNDIR="$AR" run_worker --baton "$AB"; rc=$?
stop_stub
[ "$rc" -eq 0 ] && [ "$(CC_CYCLE_RUNDIR="$AR" status_result)" = superseded ] \
  && [ ! -s "$DISP_LATE" ] && [ ! -f "$AB" ] && [ -f "$AD" ] \
  && pass || faild "c9d V1 must stand down after a late Operator message" "$(cat "$AR"/*.log)"

arm_setup secret-cut; arm_run
grep -q "kept line three" "$AR/fake/msg.0" && ! grep -q "SyntheticCredentialTail" "$AR/fake/msg.0" \
  && grep -q "dropped as secret-shaped: github-token" "$AR/fake/msg.0" \
  && pass || faild "c9d the scanner must see the whole line crossing the reply-tail boundary"

# 9e. The 6,000 character cap: the trailer is cut first, with a marker; a baton over the cap is cut too.
arm_setup cap; arm_run
python3 - "$AR/fake/msg.0" <<'PY'
import sys
m = open(sys.argv[1]).read()
assert len(m) <= 6000, len(m)
assert m.endswith("\n[trailer cut: the resume is capped at 6,000 characters]"), m[-120:]
assert ("b" * 4500) in m and "EXPECT_SENTINEL" in m, "the baton body must survive whole"
assert "LAST REPLY TO THE OWNER (delivered" in m
PY
[ $? -eq 0 ] && pass || faild "c9e the trailer must be cut first, under 6,000 characters, with a marker"
arm_setup hugebaton; arm_run
python3 - "$AR/fake/msg.0" <<'PY'
import sys
m = open(sys.argv[1]).read()
assert len(m) <= 6000, len(m)
assert m.endswith("\n[trailer dropped and baton cut: the resume is capped at 6,000 characters]"), m[-120:]
assert "LAST REPLY" not in m
PY
[ $? -eq 0 ] && [ "$AR_STATUS" = ok ] && pass || faild "c9e a baton over the cap must be cut and still sent (status '$AR_STATUS')"

# 9f. A record that does not match (another baton's sha256) is ignored: the plain cycle runs and sends the baton
#     file exactly as it is, header line included, as it always did.
arm_setup stale; ARM_BATON_ORIG="$(cat "$AB")"; arm_run
[ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = ok ] && [ "$(cat "$AR/fake/msg.0")" = "$ARM_BATON_ORIG" ] && ! grep -q '^thread ' "$AR/fake/fake.log" \
  && pass || faild "c9f a stale record must leave the plain cycle untouched (no thread read, baton sent as is)" "$AR_LOG"
grep -q "arm record $AA ignored: its baton_sha256 does not match" <<< "$AR_LOG" && pass || faild "c9f the log must say the record was ignored" "$AR_LOG"
[ ! -f "$AR/fake/trailer-at-compact" ] && pass || faild "c9f no trailer may be written for an ignored record"

# 9g. A record that matches but cannot be used (armed_at does not parse): nothing sent, baton back at the draft
#     path, result arm-invalid, exit 5.
arm_setup damaged; ARM_BATON_ORIG="$(cat "$AB")"; arm_run
[ "$AR_RC" -eq 5 ] && [ "$AR_STATUS" = arm-invalid ] && [ "$AR_COMPACTS" -eq 0 ] && [ "$AR_MSGS" -eq 0 ] && [ "$(cat "$AD")" = "$ARM_BATON_ORIG" ] \
  && pass || faild "c9g a damaged record must send nothing and put the baton back (rc=$AR_RC status=$AR_STATUS)" "$AR_LOG"

# 9h. The thread read fails: the reads-before-anything-is-sent table applies (4 -> ERR_T3API exit 6 after three
#     tries, 5 -> ERR_TARGET exit 3) and nothing is sent. The cycle ended before /compact, so the armed baton is
#     released (9j): back at the draft path, the record gone, the result and exit code those of the failure.
for code in 4 5; do
  arm_setup "readfail$code"; ARM_BATON_ORIG="$(cat "$AB")"; arm_run FAKE_THREAD_RC="$code"
  want_rc=6; want_err=ERR_T3API; want_st=t3-api-error; [ "$code" -eq 5 ] && { want_rc=3; want_err=ERR_TARGET; want_st=gone; }
  [ "$AR_RC" -eq "$want_rc" ] && [ "$AR_STATUS" = "$want_st" ] && grep -q "$want_err: reading thread $TARGET_THREAD for the arm check.*t3-api.sh exit $code" <<< "$AR_LOG" \
    && pass || faild "c9h thread read exit $code must be $want_err (exit $want_rc, $want_st), got $AR_RC '$AR_STATUS'" "$AR_LOG"
  [ "$AR_COMPACTS" -eq 0 ] && [ "$AR_MSGS" -eq 0 ] && [ ! -f "$AB" ] && [ "$(cat "$AD")" = "$ARM_BATON_ORIG" ] && [ ! -f "$AA" ] && [ ! -f "$AT" ] \
    && pass || faild "c9h thread read exit $code: nothing sent, the baton back at the draft path, no record" "$AR_LOG"
  grep -q "armed baton released: the cycle ended before /compact was accepted; the baton is back at $AD and nothing is armed" <<< "$AR_LOG" \
    && pass || faild "c9h thread read exit $code: the log must say the baton was released" "$AR_LOG"
done
[ "$(grep -c '^thread ' "$TMP/arm/readfail4/fake/fake.log")" -eq 3 ] && pass || faild "c9h a transport failure on the thread read is tried exactly three times"

# 9i. The resume is refused after a verified compaction: no second /compact, the baton, the record and the
#     trailer are all kept (the header's rule: no failure sends anything again).
arm_setup sendfail; arm_run FAKE_RC_send=11
[ "$AR_RC" -eq 5 ] && [ "$AR_COMPACTS" -eq 1 ] && [ "$AR_MSGS" -eq 0 ] && [ -f "$AB" ] && [ -f "$AA" ] && [ -f "$AT" ] \
  && grep -q "ERR_DISPATCH: resume dispatch failed: t3-api.sh exit 11" <<< "$AR_LOG" \
  && pass || faild "c9i a refused resume must keep the baton, record and trailer and send no second /compact (rc=$AR_RC compacts=$AR_COMPACTS)" "$AR_LOG"

arm_setup lost-compact-receipt; arm_run FAKE_RC_compact=4
[ "$AR_RC" -eq 5 ] && [ "$AR_COMPACTS" -eq 1 ] && [ -f "$AB" ] && [ -f "$AA" ] \
  && grep -q '"dispatch_started": true' "$AA" \
  && pass || faild "c9i a lost /compact receipt must keep the recovery baton and its dispatch marker" "$AR_LOG"
arm_run
[ "$AR_RC" -eq 5 ] && [ "$AR_STATUS" = recovery-needed ] && [ "$AR_COMPACTS" -eq 1 ] && [ -f "$AB" ] \
  && pass || faild "c9i a retry of an arm with a lost receipt must not send /compact again" "$AR_LOG"

# 9j. AN ARMED CYCLE THAT ENDS BEFORE /compact WAS ACCEPTED RELEASES ITS BATON. A resume-<key>.txt
#     under 30 minutes old silences context-watch.sh's notes and 92% stop, so a cycle that will never compact
#     must not leave one. Never idle (ERR_BUSY returns before the gate) and a refused /compact: the baton goes
#     back to the draft path (beside a newer draft, never over it), no record or trailer is left, and the result
#     and exit code equal the same failure with no arm record, whose baton stays where it was (the plain cycle).
#     After /compact was accepted, a failure keeps the baton at the resume path (the thread may be compacted).
# arm_unarmed_twin <case> [VAR=value ...]: the same failure with the arm record removed. Sets UN_RC, UN_STATUS, UN_KEPT.
arm_unarmed_twin() {
  local c="$1"; shift
  arm_setup "$c"; rm -f "$AA"; arm_run "$@"
  UN_RC="$AR_RC"; UN_STATUS="$AR_STATUS"; UN_KEPT=0; [ -f "$AB" ] && [ ! -e "$AD" ] && UN_KEPT=1
}
for c in busy refuse-compact; do
  case "$c" in
    busy)           set -- FAKE_ARM_BUSY=1 CC_REFIRE_MAX_S=3; ARM_IDLE=1; want_rc=5; want_st=busy; want_err="ERR_BUSY: target still active after 1s" ;;
    refuse-compact) set -- FAKE_RC_compact=11; ARM_IDLE=20; want_rc=5; want_st=compact-error; want_err="ERR_DISPATCH: native /compact request failed: t3-api.sh exit 11" ;;
  esac
  who="c9j $c"
  arm_unarmed_twin "$c-plain" "$@"
  [ "$UN_RC" -eq "$want_rc" ] && [ "$UN_STATUS" = "$want_st" ] && [ "$UN_KEPT" -eq 1 ] \
    && pass || faild "$who: the unarmed twin must end $want_st (exit $want_rc) with its baton untouched, got $UN_RC '$UN_STATUS' kept=$UN_KEPT" "$AR_LOG"
  arm_setup "$c"; ARM_BATON_ORIG="$(cat "$AB")"; arm_run "$@"
  [ "$AR_RC" -eq "$UN_RC" ] && [ "$AR_STATUS" = "$UN_STATUS" ] && grep -q "$want_err" <<< "$AR_LOG" \
    && pass || faild "$who: armed, the result and exit code must equal the unarmed case ($UN_RC '$UN_STATUS'), got $AR_RC '$AR_STATUS'" "$AR_LOG"
  [ ! -f "$AB" ] && [ -f "$AD" ] && [ "$(cat "$AD")" = "$ARM_BATON_ORIG" ] && pass || faild "$who: no resume file may be left and the baton must be back at the draft path" "$AR_LOG"
  [ ! -f "$AA" ] && [ ! -f "$AT" ] && pass || faild "$who: no arm record or trailer may be left" "$AR_LOG"
  [ "$AR_MSGS" -eq 0 ] && pass || faild "$who: no resume may be sent" "$AR_LOG"
  grep -q "armed baton released: the cycle ended before /compact was accepted; the baton is back at $AD and nothing is armed" <<< "$AR_LOG" \
    && pass || faild "$who: the log must say the baton was released" "$AR_LOG"
done
ARM_IDLE=20; set --
# A newer draft at the draft path survives: the released baton lands beside it as .superseded-<ts>.
arm_setup busy-occupied; printf 'NEWER DRAFT\n' > "$AD"; ARM_BATON_ORIG="$(cat "$AB")"; ARM_IDLE=1; arm_run FAKE_ARM_BUSY=1 CC_REFIRE_MAX_S=3; ARM_IDLE=20
[ "$AR_STATUS" = busy ] && [ ! -f "$AB" ] && [ "$(cat "$AD")" = "NEWER DRAFT" ] && compgen -G "$AD.superseded-*" >/dev/null \
  && [ "$(cat "$AD".superseded-*)" = "$ARM_BATON_ORIG" ] && [ ! -f "$AA" ] \
  && pass || faild "c9j a released baton must land beside a newer draft, never over it (status '$AR_STATUS')" "$AR_LOG"
# After /compact was accepted: a failed verification keeps the armed baton (and its record) at the resume path.
arm_setup status-fail; ARM_BATON_ORIG="$(cat "$AB")"; arm_run FAKE_RC_compact_status=11
[ "$AR_RC" -eq 5 ] && [ "$AR_STATUS" = compact-error ] && [ "$AR_COMPACTS" -eq 1 ] && [ "$AR_MSGS" -eq 0 ] \
  && [ -f "$AB" ] && [ "$(cat "$AB")" = "$ARM_BATON_ORIG" ] && [ ! -e "$AD" ] && [ -f "$AA" ] \
  && pass || faild "c9j a failure after /compact was accepted must keep the baton at the resume path (rc=$AR_RC status=$AR_STATUS)" "$AR_LOG"
grep -q '"dispatch_started": true' "$AR/fake/record-at-compact" \
  && pass || faild "c9j the worker must mark the arm before calling T3, in case it dies before getting the answer" "$AR_LOG"
grep -q "armed baton released" <<< "$AR_LOG" && faild "c9j nothing may be released after /compact was accepted" "$AR_LOG" || pass

# =============================================================================
# 9k. RE-FIRE (compact-cycle.sh header). 20 of the 22 armed stand-downs RE-FIRE was built from were
#     a wake that started a run seconds after the arming; the baton went back to the draft and nothing happened.
#     A run the owner did not start no longer stands the cycle down: once the thread is idle and every such run
#     has finished, it compacts, the resume opening with one line that names them, and the trailer carrying the
#     latest reply the owner saw. Each case below stood down superseded before this change.
# =============================================================================
# 9k-a. One pull request watch wake, finished: compacts; the notice opens the resume; LAST REPLY is the wake's.
arm_setup notify; arm_run
who="c9k notify"
[ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = ok ] && [ "$AR_COMPACTS" -eq 1 ] && [ "$AR_MSGS" -eq 1 ] \
  && pass || faild "$who: must compact once and resume once, got rc=$AR_RC '$AR_STATUS' compacts=$AR_COMPACTS resumes=$AR_MSGS" "$AR_LOG"
python3 - "$AR/fake/msg.0" <<'PY'
import sys
m = open(sys.argv[1]).read()
first, rest = m.split("\n", 1)
want = ("NOTE: 1 notification turn ran after this baton was written (armed 15:00 UTC): 15:02:01 UTC pull request watch "
        "(#1911: merged, stopped watching). What it did is not in the baton: check it before acting on NOW.")
assert first == want, first
assert rest.startswith("\nMISSION    ship the rest stop"), rest[:80]
assert "LAST REPLY TO THE OWNER (delivered 2026-12-02T15:02:30.000Z, in a notification turn after the baton)\nNOTIFY_REPLY_TEXT" in m, m[-400:]
assert "FINAL_REPLY_TEXT" not in m, "the armed turn's reply must give way to the newer one the owner saw"
PY
[ $? -eq 0 ] && pass || faild "$who: the resume must open with the notice and carry the wake's reply" "$(cat "$AR/fake/msg.0")"
grep -q '"refire_seen_runs": \[' "$AR/fake/record-at-compact" && grep -q "ordinal:8" "$AR/fake/record-at-compact" \
  && pass || faild "$who: the dispatch marker must name the runs the notice names" "$(cat "$AR/fake/record-at-compact")"
[ ! -f "$AA" ] && [ ! -f "$AT" ] && [ ! -f "$AS" ] && [ ! -f "$AR/refire-$TARGET_THREAD.json" ] \
  && pass || faild "$who: no record, trailer, stand-down or re-fire state may be left after a compaction" "$AR_LOG"
grep -q "SUPERSEDED" <<< "$AR_LOG" && faild "$who: must not stand down" "$AR_LOG" || pass

# 9k-b. Two wakes (a pull request watch, then a background command): both named, oldest first; LAST REPLY is the
#       newest one. Another agent's message (creationSource mcp) is a wake too.
arm_setup notify-two; arm_run
[ "$AR_STATUS" = ok ] && head -1 "$AR/fake/msg.0" | grep -q '^NOTE: 2 notification turns ran after this baton was written (armed 15:00 UTC): 15:02:01 UTC pull request watch (#1911: merged, stopped watching); 15:03:10 UTC background command (Command "Run the suite" finished)\. What they did is not in the baton' \
  && grep -q "SECOND_REPLY_TEXT" "$AR/fake/msg.0" && ! grep -q "NOTIFY_REPLY_TEXT" "$AR/fake/msg.0" \
  && pass || faild "c9k notify-two: both wakes named in order and the newest reply kept (status '$AR_STATUS')" "$(cat "$AR/fake/msg.0" 2>/dev/null; echo; echo "$AR_LOG")"
arm_setup notify-mcp; arm_run
[ "$AR_STATUS" = ok ] && head -1 "$AR/fake/msg.0" | grep -q '^NOTE: 1 notification turn ran .*15:02:01 UTC message from another agent\. ' \
  && pass || faild "c9k notify-mcp: another agent's message is a wake (status '$AR_STATUS')" "$(cat "$AR/fake/msg.0" 2>/dev/null; echo; echo "$AR_LOG")"

# 9k-c. The same wake, but the read cannot say who started the run (no runInputs): read as the owner, stood down.
arm_setup notify-noinputs; arm_run
[ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = superseded ] && [ "$AR_COMPACTS" -eq 0 ] \
  && grep -q "who started it is not in the thread read" <<< "$AR_LOG" \
  && pass || faild "c9k notify-noinputs: a run nobody can place must still stand down (rc=$AR_RC '$AR_STATUS')" "$AR_LOG"

# 9k-d. Busy, then a wake finishes: the thread is still busy at the first --idle-timeout (1 s), so the cycle reads
#       the thread (no owner input), waits again within its time budget, and compacts once it is idle. A busy
#       wait spends time, not a look: the next look is still look 1.
arm_setup notify notify-busy; ARM_IDLE=1; arm_run FAKE_ARM_BUSY_UNTIL_READ=1; ARM_IDLE=20
[ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = ok ] && [ "$AR_COMPACTS" -eq 1 ] \
  && grep -q "REFIRE: the thread was still busy after 1s (activeTurnId=turn-busy-9); the arming stands: waiting for the thread to go idle again, then look 1 " <<< "$AR_LOG" \
  && pass || faild "c9k busy-then-idle: must wait out a busy thread and compact (rc=$AR_RC '$AR_STATUS')" "$AR_LOG"

# 9k-e. A wake still active at every look: looks again up to the bound, then stands down refire-exhausted (exit 5,
#       nothing sent, the baton back at the draft path) and leaves the stand-down record.
arm_setup notify-active; ARM_BATON_ORIG="$(cat "$AB")"; arm_run CC_REFIRE_LOOKS=2
who="c9k exhausted"
[ "$AR_RC" -eq 5 ] && [ "$AR_STATUS" = refire-exhausted ] && [ "$AR_COMPACTS" -eq 0 ] && [ "$AR_MSGS" -eq 0 ] \
  && pass || faild "$who: must stand down refire-exhausted (exit 5) with nothing sent, got rc=$AR_RC '$AR_STATUS' compacts=$AR_COMPACTS" "$AR_LOG"
[ "$(grep -c "REFIRE: a pull request watch turn started after the arming and is still active: run:thread:$TARGET_THREAD:ordinal:8" <<< "$AR_LOG")" -eq 2 ] \
  && grep -q "STOOD DOWN: the thread did not settle for a clean compaction in 3 looks" <<< "$AR_LOG" \
  && pass || faild "$who: two REFIRE lines, then the STOOD DOWN line" "$AR_LOG"
[ ! -f "$AB" ] && [ "$(cat "$AD")" = "$ARM_BATON_ORIG" ] && [ ! -f "$AA" ] && [ ! -f "$AR/refire-$TARGET_THREAD.json" ] \
  && pass || faild "$who: the baton back at the draft path, no record or re-fire state left" "$AR_LOG"
python3 - "$AS" "$AD" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
assert r["result"] == "refire-exhausted" and r["armed_at"] == "2026-12-02T15:00:00.000Z", r
assert r["reason"].startswith("STOOD DOWN: the thread did not settle"), r["reason"]
assert r["baton"] == sys.argv[2], r
PY
[ $? -eq 0 ] && pass || faild "$who: the stand-down record names the result, the arming and where the baton went" "$(cat "$AS" 2>/dev/null)"

# 9k-f. Re-armed meanwhile: the first look waits on an active wake; before the next look the arm record and the
#       baton are replaced by a newer arming. The old cycle sends nothing (no double compaction), leaves the
#       newer arming's files exactly as they are, and ends rearmed, exit 0, with no stand-down record.
arm_setup notify-active notify-rearmed; arm_run FAKE_REARM=1
who="c9k rearmed"
[ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = rearmed ] && [ "$AR_COMPACTS" -eq 0 ] && [ "$AR_MSGS" -eq 0 ] \
  && pass || faild "$who: must end rearmed with nothing sent, got rc=$AR_RC '$AR_STATUS' compacts=$AR_COMPACTS" "$AR_LOG"
[ "$(cat "$AB")" = "NEWER ARMED BATON" ] && grep -q '"armed_at": "2026-12-02T15:20:00.000Z"' "$AA" && [ ! -e "$AD" ] && [ ! -f "$AS" ] \
  && pass || faild "$who: the newer baton and record must be untouched, nothing moved to the draft, no stand-down record" "$(ls "$AR"; cat "$AA")"
grep -q "REARMED: the arm record now says armed_at 2026-12-02T15:20:00.000Z, not 2026-12-02T15:00:00.000Z: a newer arming" <<< "$AR_LOG" \
  && pass || faild "$who: the log must say a newer arming replaced it" "$AR_LOG"

# 9k-g. The dispatch recheck answers "retry: " (a wake ran between the look and the dispatch): the dispatch marker is
#       cleared (exit 9 is a definite no-send), the cycle looks again and compacts. Two compact calls reach the
#       recheck, one /compact goes out.
arm_setup notify notify-rc9; arm_run FAKE_COMPACT9="retry: a pull request watch turn ran after the last check: run:thread:$TARGET_THREAD:ordinal:8"
who="c9k rc9-retry"
[ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = ok ] && [ "$AR_COMPACTS" -eq 2 ] && [ "$AR_MSGS" -eq 1 ] \
  && grep -q "REFIRE: the dispatch recheck: a pull request watch turn ran after the last check" <<< "$AR_LOG" \
  && pass || faild "$who: must look again and compact, got rc=$AR_RC '$AR_STATUS' compacts=$AR_COMPACTS resumes=$AR_MSGS" "$AR_LOG"
grep -q '"dispatch_started": true' "$AR/fake/record-at-compact.1" && grep -q '"dispatch_started": true' "$AR/fake/record-at-compact.2" \
  && pass || faild "$who: each dispatch is marked first" "$(cat "$AR/fake/record-at-compact".*)"
# An owner answer from the recheck (no "retry: ") still stands it down at once, as before.
arm_setup notify notify-rc9-owner; arm_run FAKE_COMPACT9="the owner typed after the arming: message late (creationSource web, 2026-12-02T15:05:00Z)"
[ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = superseded ] && [ "$AR_COMPACTS" -eq 1 ] && [ "$AR_MSGS" -eq 0 ] && [ -f "$AD" ] && [ -f "$AS" ] \
  && pass || faild "c9k rc9-owner: an owner answer at the recheck must stand down with a record, got rc=$AR_RC '$AR_STATUS'" "$AR_LOG"

# =============================================================================
# 9l. STAND-DOWN NOTICE. Every armed cycle that ends without compacting leaves standdown-<key>.json for
#     the rest-stop-notice hook and rest-stop prep; a successful one clears an older record; a plain cycle never
#     writes one.
# =============================================================================
arm_setup owner owner-note; arm_run
python3 - "$AS" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
assert r["result"] == "superseded" and r["reason"].startswith("SUPERSEDED: the owner typed after the arming: message u2"), r
assert r["thread"] and r["at"] and r["log"] and r["earlier"] == 0, r
PY
[ $? -eq 0 ] && pass || faild "c9l owner: the stand-down record must say superseded and why" "$(cat "$AS" 2>/dev/null)"
# A second stand-down before the first was read replaces it and counts it.
arm_setup damaged damaged-note; printf '{"result": "superseded", "earlier": 0}\n' > "$AS"; arm_run
python3 - "$AS" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
assert r["result"] == "arm-invalid" and r["earlier"] == 1, r
PY
[ $? -eq 0 ] && pass || faild "c9l damaged: arm-invalid leaves a record that counts the unread one" "$(cat "$AS" 2>/dev/null)"
arm_setup busy-note; ARM_IDLE=1; arm_run FAKE_ARM_BUSY=1 CC_REFIRE_MAX_S=3; ARM_IDLE=20
grep -q '"result": "busy"' "$AS" 2>/dev/null && grep -q 'ERR_BUSY: target still active' "$AS" \
  && pass || faild "c9l busy: a busy stand-down leaves a record" "$(cat "$AS" 2>/dev/null)"
arm_setup readfail-note; arm_run FAKE_THREAD_RC=5
grep -q '"result": "gone"' "$AS" 2>/dev/null && pass || faild "c9l a failed read leaves a record" "$(cat "$AS" 2>/dev/null)"
# A failure after the /compact went out (here the provider rejects it): the record says the request was sent, so the
# notice tells the agent to check the thread rather than re-arm (a re-arm on a compacted thread compacts it twice).
arm_setup sentfail-note; arm_run FAKE_EVIDENCE=failed
python3 - "$AS" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
assert r["result"] == "compact-error" and r["compact_sent"] is True and r["request"] == "fake-message-id", r
PY
[ $? -eq 0 ] && pass || faild "c9l sent: a failure after the dispatch leaves a record with compact_sent and the request" "$(cat "$AS" 2>/dev/null)"
arm_setup readfail-sent; arm_run FAKE_THREAD_RC=5
python3 -c 'import json,sys; r=json.load(open(sys.argv[1])); assert r["compact_sent"] is False and r["request"] is None, r' "$AS" \
  && pass || faild "c9l unsent: a stand-down before the dispatch says compact_sent false" "$(cat "$AS" 2>/dev/null)"
arm_setup ok-clears; printf '{"result": "superseded"}\n' > "$AS"; arm_run
[ "$AR_STATUS" = ok ] && [ ! -f "$AS" ] && pass || faild "c9l a successful armed cycle must clear an older stand-down record" "$AR_LOG"
arm_setup plain-none; rm -f "$AA"; ARM_IDLE=1; arm_run FAKE_ARM_BUSY=1; ARM_IDLE=20
[ "$AR_STATUS" = busy ] && [ ! -f "$AS" ] && pass || faild "c9l a plain (unarmed) cycle never writes a stand-down record" "$AR_LOG"

# =============================================================================
# 10. LOCK LIVENESS (compact-cycle.sh header). A worker killed with no traps (SIGKILL, the
#     out-of-memory killer) leaves its lock directory and its armed baton. The lock now records its holder
#     (pid and /proc start time) and only a LIVE lock is obeyed: a STALE one is reclaimed with one log line,
#     two workers reclaiming at once leave one cycle, and an armed baton the dead worker left is put back,
#     never sent. Every case runs in its own run dir with the fake t3-api.sh; the only processes signalled
#     are this test's own children, by recorded pid.
# =============================================================================
# start_of <pid>: field 22 of /proc/<pid>/stat, split after the last ')'.
start_of() { python3 -c 'import sys; s=open("/proc/%s/stat" % sys.argv[1]).read(); print(s[s.rindex(")")+1:].split()[19])' "$1"; }
# dead_owner <lockdir>: a lock whose owner file names a child of this test that has since exited.
dead_owner() {
  local dp dst
  sleep 30 & dp=$!; dst="$(start_of "$dp")"; kill "$dp" 2>/dev/null; wait "$dp" 2>/dev/null
  mkdir -p "$1"; printf '%s %s\n' "$dp" "$dst" > "$1/owner"; DEAD_PID="$dp"
}
# lk_run <case-dir> [VAR=value ...] [-- worker args]: a worker on a plain baton in its own run dir, inline.
lk_setup() {
  LR="$TMP/lock/$1"; mkdir -p "$LR/fake"; : > "$LR/fake/fake.log"; : > "$LR/fake/sends.log"
  LB="$LR/resume-$TARGET_THREAD.txt"; LK="$LR/$TARGET_THREAD.lock"; printf 'LOCK_CASE_BATON\n' > "$LB"
}
lk_env() { echo FAKE_LOG="$LR/fake/fake.log" FAKE_DIR="$LR/fake" FAKE_SENDS="$LR/fake/sends.log" FAKE_THREAD="$TARGET_THREAD" \
  FAKE_REAL="$FAKE" FAKE_THREAD_JSON="$LR/none.json" FAKE_TRAILER="$LR/none" T3_API="$TMP/fake-arm.sh" T3_POLL=0.02 T3_CONFIRM=2 CC_CYCLE_RUNDIR="$LR"; }
lk_run() {
  # shellcheck disable=SC2046
  env $(lk_env) "$@" timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 30 --baton "$LB" >/dev/null 2>&1
  LK_RC=$?
  LK_LOG="$(cat "$LR/$TARGET_THREAD"-*.log 2>/dev/null)"
  LK_STATUS="$(sed -n 's/.*result=\([^ ]*\).*/\1/p' "$LR/$TARGET_THREAD.status" 2>/dev/null | tail -1)"
  LK_COMPACTS="$(grep -c '^compact ' "$LR/fake/fake.log")"
}

# 10a. The worker writes $LOCK/owner, "<its pid> <its start time>", and finish removes the lock. A second
#      worker and the spawner both refuse the LIVE lock (exit 4) and touch nothing.
lk_setup owner
# shellcheck disable=SC2046
env $(lk_env) FAKE_ARM_BUSY=1 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 4 --timeout 30 --baton "$LB" >/dev/null 2>&1 &
W1=$!
for i in $(seq 1 100); do [ -s "$LK/owner" ] && break; sleep 0.05; done
OWN="$(cat "$LK/owner" 2>/dev/null)"
[ "$OWN" = "$W1 $(start_of "$W1")" ] && pass || faild "c10a the owner file must hold the worker's pid and start time" "owner='$OWN' worker=$W1"
[ -z "$(ls -A "$LK" | grep -v '^owner$')" ] && pass || faild "c10a the lock holds only the owner file (the temp file was renamed)" "$(ls -A "$LK")"
# shellcheck disable=SC2046
env $(lk_env) timeout 30 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 2 --timeout 5 --baton "$LB" >/dev/null 2>&1; RC=$?
[ "$RC" -eq 4 ] && pass || faild "c10a a second worker against a LIVE lock must exit 4, got $RC"
grep -q "ERR_LOCK: lock held, exiting (held by pid $W1)" "$LR/$TARGET_THREAD"-*.log && pass || faild "c10a the second worker's log must name the live holder" "$(cat "$LR/$TARGET_THREAD"-*.log)"
# shellcheck disable=SC2046
SPOUT="$(env $(lk_env) "$SCRIPT" --target "$TARGET_THREAD" --grace 0 --baton "$LB" 2>&1)"; RC=$?
[ "$RC" -eq 4 ] && grep -q "ERR_LOCK: a compactor for '$TARGET_THREAD' is already running" <<< "$SPOUT" && pass || faild "c10a the spawner must refuse a LIVE lock with exit 4, got $RC" "$SPOUT"
[ "$(cat "$LK/owner" 2>/dev/null)" = "$OWN" ] && pass || faild "c10a a refused worker must not touch the holder's lock"
wait "$W1"; RC=$?
[ "$RC" -eq 5 ] && [ ! -e "$LK" ] && pass || faild "c10a the holder ends busy (exit 5) and finish removes the lock and its owner file, got $RC" "$(ls -A "$LR")"
[ -f "$LB" ] && [ "$(grep -c '^compact ' "$LR/fake/fake.log")" -eq 0 ] && pass || faild "c10a nothing was compacted and the plain baton stays"

# 10b. STALE locks are reclaimed and the cycle runs: the owner process is gone; the pid now belongs to another
#      process (this shell, with a start time that is not its own); an owner-less lock past the longest run.
#      A young owner-less lock (a worker from before owner files) is still obeyed.
for c in gone reused oldlegacy; do
  lk_setup "stale-$c"
  case "$c" in
    gone)      dead_owner "$LK"; want="a stale lock from pid $DEAD_PID (its owner, pid $DEAD_PID, is gone) was reclaimed" ;;
    reused)    mkdir -p "$LK"; printf '%s 1\n' "$$" > "$LK/owner"; want="a stale lock from pid $$ (pid $$ now belongs to another process" ;;
    oldlegacy) mkdir -p "$LK"; touch -d '30 minutes ago' "$LK"; want="a stale lock from a worker with no owner file (no owner file, 18" ;;
  esac
  lk_run
  [ "$LK_RC" -eq 0 ] && [ "$LK_STATUS" = ok ] && [ "$LK_COMPACTS" -eq 1 ] && pass || faild "c10b $c: a stale lock must be reclaimed and the cycle run, got $LK_RC '$LK_STATUS' compacts=$LK_COMPACTS" "$LK_LOG"
  grep -qF "stale lock reclaimed: $want" <<< "$LK_LOG" && pass || faild "c10b $c: the log must say the stale lock was reclaimed" "$LK_LOG"
  [ "$(grep -c 'stale lock reclaimed' <<< "$LK_LOG")" -eq 1 ] && pass || faild "c10b $c: exactly one reclaim line" "$LK_LOG"
  [ ! -e "$LK" ] && [ -z "$(ls "$LR" | grep '\.stale-')" ] && pass || faild "c10b $c: no lock and no renamed-aside directory may be left" "$(ls -A "$LR")"
done
lk_setup younglegacy; mkdir -p "$LK"; lk_run
[ "$LK_RC" -eq 4 ] && [ "$LK_COMPACTS" -eq 0 ] && [ -d "$LK" ] && [ -f "$LB" ] && pass || faild "c10b a young lock with no owner file must still be obeyed (exit 4), got $LK_RC" "$LK_LOG"
grep -q "ERR_LOCK: lock held, exiting (no owner file, " <<< "$LK_LOG" && pass || faild "c10b the refusal must say the lock has no owner file" "$LK_LOG"
# The spawner says a stale lock is left and starts the worker, which reclaims it.
lk_setup spawner; dead_owner "$LK"
# shellcheck disable=SC2046
SPOUT="$(env $(lk_env) "$SCRIPT" --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 15 --baton "$LB" 2>&1)"; RC=$?
[ "$RC" -eq 0 ] && grep -q "note: a stale lock is left at $LK (its owner, pid $DEAD_PID, is gone); the worker reclaims it" <<< "$SPOUT" \
  && grep -q "OK compactor spawned" <<< "$SPOUT" && pass || faild "c10b the spawner must start a worker over a stale lock, with a note" "$SPOUT"
for i in $(seq 1 200); do [ -f "$LR/$TARGET_THREAD.status" ] && [ ! -e "$LK" ] && break; sleep 0.05; done
grep -q "result=ok" "$LR/$TARGET_THREAD.status" 2>/dev/null && pass || faild "c10b the spawned worker must reclaim the stale lock and end ok" "$(cat "$LR/$TARGET_THREAD"-*.log)"

# 10c. Two workers race for one stale lock: exactly one cycle runs (one /compact, one resume), the other
#      exits 4 (ERR_LOCK), and no lock is left. --grace 2 keeps the winner holding the lock while the loser
#      looks. Three rounds.
for r in 1 2 3; do
  lk_setup "race$r"; dead_owner "$LK"
  # shellcheck disable=SC2046
  env $(lk_env) "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 2 --idle-timeout 20 --timeout 30 --baton "$LB" >/dev/null 2>&1 & RA=$!
  # shellcheck disable=SC2046
  env $(lk_env) "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 2 --idle-timeout 20 --timeout 30 --baton "$LB" >/dev/null 2>&1 & RB=$!
  wait "$RA"; A=$?; wait "$RB"; B=$?
  N="$(grep -c '^compact ' "$LR/fake/fake.log")"; S="$(grep -c . "$LR/fake/sends.log")"
  RECL="$(cat "$LR/$TARGET_THREAD"-*.log | grep -c 'stale lock reclaimed')"
  { [ "$A" -eq 0 ] && [ "$B" -eq 4 ]; } || { [ "$A" -eq 4 ] && [ "$B" -eq 0 ]; } && [ "$N" -eq 1 ] && [ "$S" -eq 1 ] && [ "$RECL" -eq 1 ] && [ ! -e "$LK" ] \
    && pass || faild "c10c round $r: two workers on a stale lock must leave exactly one cycle (exits $A and $B, compacts $N, sends $S, reclaims $RECL)" "$(cat "$LR/$TARGET_THREAD"-*.log)"
done

# 10d. A stale lock left with an armed baton (the forced-kill case): the record matches, the baton is past the
#      120 s start window. The reclaiming worker puts it back at the draft path (beside a newer draft, never
#      over it), removes the record, sends nothing, and ends abandoned (exit 5). A baton inside the start window
#      is a fresh arming (rest-stop arm has just published it): the cycle runs it.
arm_setup lk-abandoned; ARM_BATON_ORIG="$(cat "$AB")"; touch -d '5 minutes ago' "$AB"; dead_owner "$AR/$TARGET_THREAD.lock"; arm_run
[ "$AR_RC" -eq 5 ] && [ "$AR_STATUS" = abandoned ] && [ "$AR_COMPACTS" -eq 0 ] && [ "$AR_MSGS" -eq 0 ] && pass || faild "c10d an abandoned armed baton must not be sent (exit 5, abandoned), got $AR_RC '$AR_STATUS'" "$AR_LOG"
[ ! -f "$AB" ] && [ "$(cat "$AD")" = "$ARM_BATON_ORIG" ] && [ ! -f "$AA" ] && [ ! -f "$AT" ] && [ ! -e "$AR/$TARGET_THREAD.lock" ] \
  && pass || faild "c10d the baton must be back at the draft path, the record gone, no lock left" "$(ls -A "$AR")"
grep -q "abandoned armed baton put back at $AD: its compactor is gone (its owner, pid $DEAD_PID, is gone)" <<< "$AR_LOG" \
  && grep -q "stale lock reclaimed: a stale lock from pid $DEAD_PID" <<< "$AR_LOG" && grep -q "ERR_ABANDONED: the armed baton $AB" <<< "$AR_LOG" \
  && pass || faild "c10d the log must say the baton went back and the lock was reclaimed" "$AR_LOG"
arm_setup lk-abandoned-occupied; ARM_BATON_ORIG="$(cat "$AB")"; printf 'NEWER DRAFT\n' > "$AD"; touch -d '5 minutes ago' "$AB"; dead_owner "$AR/$TARGET_THREAD.lock"; arm_run
[ "$AR_STATUS" = abandoned ] && [ "$(cat "$AD")" = "NEWER DRAFT" ] && compgen -G "$AD.superseded-*" >/dev/null && [ "$(cat "$AD".superseded-*)" = "$ARM_BATON_ORIG" ] \
  && pass || faild "c10d an abandoned baton must land beside a newer draft, never over it (status '$AR_STATUS')" "$AR_LOG"
arm_setup lk-fresh-arm; dead_owner "$AR/$TARGET_THREAD.lock"; touch -d '30 seconds ago' "$AR/$TARGET_THREAD.lock"; arm_run
[ "$AR_RC" -eq 0 ] && [ "$AR_STATUS" = ok ] && [ "$AR_COMPACTS" -eq 1 ] && [ "$AR_MSGS" -eq 1 ] && grep -q "stale lock reclaimed" <<< "$AR_LOG" \
  && ! grep -q "abandoned armed baton" <<< "$AR_LOG" && pass || faild "c10d a fresh armed baton over a stale lock must run its cycle, got $AR_RC '$AR_STATUS'" "$AR_LOG"

# 10e. --tidy: file work only. It reports the lock, and with no LIVE lock it puts an abandoned armed baton back;
#      with a LIVE lock, inside the start window, or with a record that does not match, it moves nothing.
tidy() { CC_CYCLE_RUNDIR="$AR" T3_API="$TMP/no-such-t3-api" "$SCRIPT" --target "$TARGET_THREAD" --tidy 2>&1; }
arm_setup tidy-none; touch -d '5 minutes ago' "$AB"; OUT="$(tidy)"; RC=$?
[ "$RC" -eq 0 ] && [ "$OUT" = "lock none no lock"$'\n'"returned $AD" ] && [ ! -f "$AB" ] && [ ! -f "$AA" ] && [ -f "$AD" ] \
  && pass || faild "c10e --tidy with no lock must put an abandoned armed baton back" "rc=$RC $OUT"
arm_setup tidy-stale; touch -d '5 minutes ago' "$AB"; dead_owner "$AR/$TARGET_THREAD.lock"; OUT="$(tidy)"
[ "$OUT" = "lock stale its owner, pid $DEAD_PID, is gone"$'\n'"returned $AD" ] && [ ! -f "$AB" ] && [ -d "$AR/$TARGET_THREAD.lock" ] \
  && pass || faild "c10e --tidy with a stale lock must put the baton back and leave the lock for the worker" "$OUT"
arm_setup tidy-live; touch -d '5 minutes ago' "$AB"; mkdir "$AR/$TARGET_THREAD.lock"; printf '%s %s\n' "$$" "$(start_of $$)" > "$AR/$TARGET_THREAD.lock/owner"; OUT="$(tidy)"
[ "$OUT" = "lock live held by pid $$" ] && [ -f "$AB" ] && [ -f "$AA" ] && pass || faild "c10e --tidy must move nothing under a LIVE lock" "$OUT"
arm_setup tidy-young; OUT="$(tidy)"
[ "$OUT" = "lock none no lock" ] && [ -f "$AB" ] && [ -f "$AA" ] && pass || faild "c10e --tidy must move nothing inside the start window" "$OUT"
arm_setup tidy-young-dead; touch -d '30 seconds ago' "$AB"; printf 'prepared trailer\n' > "$AT"
dead_owner "$AR/$TARGET_THREAD.lock"; OUT="$(tidy)"
[ "$OUT" = "lock stale its owner, pid $DEAD_PID, is gone"$'\n'"returned $AD" ] && [ ! -f "$AB" ] && [ -f "$AD" ] \
  && pass || faild "c10e a known-dead worker that took the lock after publication has no start window" "$OUT"
arm_setup stale; touch -d '5 minutes ago' "$AB"; OUT="$(tidy)"
[ "$OUT" = "lock none no lock" ] && [ -f "$AB" ] && pass || faild "c10e --tidy must move nothing when the record does not match the baton" "$OUT"

# A verification failure after dispatch leaves the baton for card resume. Neither prep's
# tidy nor a later worker with a stale lock may treat this as an unsent arming.
AR="$TMP/arm/status-fail"; AB="$AR/resume-$TARGET_THREAD.txt"; AD="$AR/baton-draft-$TARGET_THREAD.txt"
AA="$AR/arm-$TARGET_THREAD.json"; AT="$AR/trailer-$TARGET_THREAD.txt"
touch -d '5 minutes ago' "$AB"
OUT="$(tidy)"
[ "$OUT" = "lock none no lock" ] && [ -f "$AB" ] && [ -f "$AA" ] && [ -f "$AT" ] && [ ! -e "$AD" ] \
  && pass || faild "c10e tidy after a failed verification must preserve the recovery baton and trailer" "$OUT"
# With the server down, a worker that finds this recovery baton must stop at recovery-needed (exit 5)
# before any T3 call, not fall through to the API and report t3-api-error (review finding, the port
# of RE-FIRE): t3-api-error tells the agent the pause did not happen, when /compact may have gone out.
printf '#!/usr/bin/env bash\nexit 3\n' > "$TMP/t3-down.sh"; chmod +x "$TMP/t3-down.sh"
env OPS_STATE_DIR="$AR/state" T3_API="$TMP/t3-down.sh" T3_POLL=0.02 T3_CONFIRM=2 CC_CYCLE_RUNDIR="$AR" \
  timeout 60 "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --timeout 30 --baton "$AB" >/dev/null 2>&1
DOWN_RC=$?
DOWN_STATUS="$(sed -n 's/.*result=\([^ ]*\).*/\1/p' "$AR/$TARGET_THREAD.status" 2>/dev/null | tail -1)"
[ "$DOWN_RC" -eq 5 ] && [ "$DOWN_STATUS" = recovery-needed ] && [ -f "$AB" ] \
  && pass || faild "c10e with the server down the replacement must stop at recovery-needed (exit 5), got $DOWN_RC '$DOWN_STATUS'" "$(cat "$AR/$TARGET_THREAD"-*.log 2>/dev/null)"
dead_owner "$AR/$TARGET_THREAD.lock"; arm_run
[ "$AR_RC" -eq 5 ] && [ "$AR_STATUS" = recovery-needed ] && [ "$AR_COMPACTS" -eq 1 ] && [ "$AR_MSGS" -eq 0 ] && [ -f "$AB" ] \
  && pass || faild "c10e the replacement must preserve the recovery baton without sending a second /compact" "$AR_LOG"
arm_setup tidy-legacy; touch -d '5 minutes ago' "$AB"; printf 'legacy trailer\n' > "$AT"; OUT="$(tidy)"
[ "$OUT" = "lock none no lock" ] && [ -f "$AB" ] && [ -f "$AA" ] && [ -f "$AT" ] \
  && pass || faild "c10e a trailer from before dispatch markers must preserve the recovery baton" "$OUT"

# After a TERM, schedule a replacement lock at the earliest possible instant:
# the first worker's rm has succeeded, but the first worker has not exited.
lk_setup term-replacement
mkdir "$LR/stubs"
cat > "$LR/stubs/rm" <<'EOF10'
#!/usr/bin/env bash
if [ "$#" -eq 2 ] && [ "$2" = "$TERM_LOCK" ] && [ ! -e "$TERM_LOCK.replaced" ]; then
  /bin/rm "$@" || exit
  mkdir "$TERM_LOCK" || exit
  printf '%s\n' "$TERM_NEXT_OWNER" > "$TERM_LOCK/owner"
  : > "$TERM_LOCK.replaced"
  exit
fi
exec /bin/rm "$@"
EOF10
chmod +x "$LR/stubs/rm"
# shellcheck disable=SC2046
env $(lk_env) PATH="$LR/stubs:$PATH" TERM_LOCK="$LK" TERM_NEXT_OWNER="$$ $(start_of "$$")" FAKE_ARM_BUSY=1 \
  "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 0 --idle-timeout 20 --baton "$LB" >/dev/null 2>&1 & W1=$!
for i in $(seq 1 100); do grep -qs 'worker start' "$LR/$TARGET_THREAD"-*.log && break; sleep 0.03; done
kill "$W1" 2>/dev/null; wait "$W1"; RC=$?
[ "$RC" -eq 1 ] && [ -e "$LK.replaced" ] && [ -f "$LK/owner" ] \
  && pass || faild "c10f a worker exiting after TERM must leave a replacement's lock in place (exit $RC)"

# Stop the process while it is reading its start time, before it can publish
# an owner. A new worker must see no lock, rather than an ownerless legacy lock.
lk_setup kill-before-owner
mkdir "$LR/stubs"
cat > "$LR/stubs/cat" <<'EOF11'
#!/usr/bin/env bash
if [[ "${1:-}" == /proc/*/stat ]]; then
  : > "$OWNER_PROBE"
  for ((i = 0; i < 100; i++)); do
    [ -e "$OWNER_PROBE.done" ] && break
    sleep 0.03
  done
fi
exec /bin/cat "$@"
EOF11
chmod +x "$LR/stubs/cat"
# shellcheck disable=SC2046
env $(lk_env) PATH="$LR/stubs:$PATH" OWNER_PROBE="$LR/reading-owner" \
  "$SCRIPT" --worker --target "$TARGET_THREAD" --grace 20 --baton "$LB" >/dev/null 2>&1 & W1=$!
for i in $(seq 1 100); do [ -e "$LR/reading-owner" ] && break; sleep 0.03; done
kill -KILL "$W1" 2>/dev/null; wait "$W1" 2>/dev/null
: > "$LR/reading-owner.done"
OUT="$(CC_CYCLE_RUNDIR="$LR" "$SCRIPT" --target "$TARGET_THREAD" --tidy)"
[ -e "$LR/reading-owner" ] && [ "$OUT" = 'lock none no lock' ] \
  && pass || faild "c10g a worker killed before publishing its owner must leave no live lock" "$OUT"

# Tidy has read the lock and is about to check the old baton. Start a worker
# for that baton while tidy owns the short file lock.
arm_setup tidy-crossing; touch -d '5 minutes ago' "$AB"
mkdir "$AR/stubs"
REAL_PYTHON="$(command -v python3)"; REAL_FLOCK="$(command -v flock)"
export REAL_PYTHON REAL_FLOCK
cat > "$AR/stubs/python3" <<'EOF12'
#!/usr/bin/env bash
# Find the operation itself so interpreter flags or the library path can change.
for arg in "$@"; do
  [ "$arg" = check ] || continue
  : > "$TIDY_PAUSE"
  for ((i = 0; i < 200; i++)); do
    [ -e "$TIDY_PAUSE.done" ] && break
    sleep 0.025
  done
  break
done
exec "$REAL_PYTHON" "$@"
EOF12
cat > "$AR/stubs/flock" <<'EOF13'
#!/usr/bin/env bash
: > "$FLOCK_ATTEMPT"
exec "$REAL_FLOCK" "$@"
EOF13
chmod +x "$AR/stubs/python3" "$AR/stubs/flock"
PATH="$AR/stubs:$PATH" FLOCK_ATTEMPT="$AR/tidy-flock" TIDY_PAUSE="$AR/tidy-paused" tidy >"$AR/tidy-out" &
TP=$!
for i in $(seq 1 100); do [ -f "$AR/tidy-paused" ] && break; sleep 0.025; done
rm -f "$AR/stubs/python3"
(
  arm_run PATH="$AR/stubs:$PATH" FLOCK_ATTEMPT="$AR/worker-flock"
  printf '%s %s %s %s\n' "$AR_RC" "$AR_STATUS" "$AR_COMPACTS" "$AR_MSGS"
) >"$AR/worker-out" & WP=$!
for i in $(seq 1 100); do [ -f "$AR/worker-flock" ] && break; sleep 0.025; done
[ -f "$AR/worker-flock" ] && [ ! -e "$AR/$TARGET_THREAD.lock" ] && [ -f "$AB" ] \
  && pass || faild "c10h a worker must wait until tidy finishes before taking the worker lock"
: > "$AR/tidy-paused.done"
wait "$TP"; wait "$WP"
grep -qF "returned $AD" "$AR/tidy-out" && [ "$(cat "$AR/worker-out")" = '5 baton-missing 0 0' ] \
  && pass || faild "c10h a worker whose baton was returned must stop before dispatch" "$(cat "$AR/tidy-out" "$AR/worker-out")"

echo "compact-cycle-t3-test: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
