#!/usr/bin/env bash
# compact-cycle.sh: proactive self-compaction for a T3 Code thread.
#
# A Claude session cannot fire /compact on itself (it is a UI command). This
# script is the deterministic "compactor": it waits for the target thread to go
# idle, requests native compaction through t3-api.sh (T3's orchestration API, V1
# over HTTP or V2 over a WebSocket: t3-api.sh picks the protocol), verifies it
# finished, then dispatches a resume message (the baton) so the session continues
# autonomously. Plain bash, no Claude tokens, no nondeterminism. Pairs with
# `session-end pause` and the agent's own work (lessons, documents, the resume
# baton), all done BEFORE spawning this (the harness skill, "Ending a thread").
#
# T3 is the only backend. The tmux, herdr and pane backends were removed: those sessions
# are run by hand and compacted with a manual /compact, so nothing needs to type into a pane.
#
# Usage:
#   compact-cycle.sh --target <session-or-thread-id> [--backend t3] [options]
#
# Modes:
#   (default)  spawn a detached background compactor process running the worker,
#              print one status line, return immediately. The CALLER MUST END ITS
#              TURN right after spawning: the worker waits for the thread to go
#              idle before dispatching anything. An HTTP client needs no pane to
#              host it, so the compactor is just a setsid process in its own
#              systemd user scope (it must outlive T3 recycling the Claude scope).
#   --worker   run the cycle inline (what the spawned process executes).
#
# Options:
#   --target <id>      a Claude or Codex session id (mapped to a thread via
#                      t3-api.sh thread-for-session) or a T3 thread id. Pass the
#                      thread id: the lock, status, log and default baton key on
#                      the literal --target string, and resume-<thread id>.txt is
#                      the baton the skill writes and context-watch.sh honors.
#   --backend t3       accepted for existing callers; t3 is the default and the
#                      only value. The cycle talks to the sibling t3-api.sh: it
#                      waits for the provider to be idle, sends bare /compact,
#                      waits for t3-api.sh compact-status to say completed for THAT
#                      request (V1: the matching context-compaction activity; V2: the
#                      run of that message completed AND a completed compaction turn
#                      item), then dispatches the resume. That answer is the proof:
#                      the thread need NOT be idle again (see COMPLETED MEANS DONE).
#   --baton <file>     resume text file. Default: $RUNDIR/resume-<Key>.txt if
#                      present. Renamed to *.sent-<ts> after dispatch (one-shot).
#   --resume "<text>"  inline resume text (overrides --baton).
#   --no-resume        compact + verify only; never dispatch a resume.
#   --grace <s>        initial wait so the caller's turn can end. Default 20.
#   --idle-timeout <s> max wait for the thread to go idle. Default 300. Past it,
#                      abort without compacting (a queued /compact is invisible
#                      over the API, so it is never fired into a busy thread).
#   --timeout <s>      max wait for the compaction to complete (the compact-status
#                      answer, not an idle thread). Default 900.
#   --tidy             report the lock and put an abandoned armed baton back; see LOCK LIVENESS.
#
# Runtime dir: ~/.claude-compact-cycle/  (locks, logs, status files, batons); CC_CYCLE_RUNDIR
# overrides. Nothing here names a checkout: the sibling t3-api.sh is found from this script's
# own location (SELF_DIR below), so the same file runs from ~/OPS, a worktree or another clone.
# The box also needs Linux (setsid), T3's protocol 2 (T3 0.1.0 or later) and the harness token
# t3-api.sh reads (TOKEN in its header; DEPLOYMENT.md, "T3 Code hosts"). Without the token
# t3-api.sh exits 3 on its first call, so the cycle stops with ERR_T3API (exit 6) before it
# spawns a worker or sends anything.
#
# KNOWN LIMIT: the target must be a top-level thread. A T3 delegated child thread (an id that
# starts thread:delegated-task:) is not among the shell's root threads, so active-turn and
# thread-for-session both answer exit 5 and the cycle stops with ERR_TARGET (exit 3) before
# anything is sent. A delegated lane checkpoints and returns a remainder instead; the
# context-watch hook never hands such a thread this command.
# On failure/timeout the resume is NEVER dispatched: the session stays paused
# with synthesis already on disk; the reason lands in the log and status file.
#
# COMPLETED MEANS DONE. The cycle used to demand a completed compaction AND a thread idle for
# T3_CONFIRM polls, bounded by --timeout. A thread with background work is woken seconds after
# its compaction (a finished background task posts a notification, which starts a run of 15 to
# 25 minutes), so it never read idle: in the cycles that timed out that way, the completed
# compaction item had landed 75 to 163 s after the request, and the resume baton was never
# sent. Now the compact-status answer `completed` (V2: the run of the /compact message completed
# and a completed compaction turn item belongs to it) ends the wait. One thread read follows, only
# to refuse the resume when the session recorded an error, and to log whether the thread is busy
# again; busy is not an error. The baton goes out either way: on V2 t3-api.sh send uses
# dispatchMode queue_after_active, so it starts at once on an idle thread and queues behind the
# active run on a busy one, and the caller (who ended its turn to wait for it) is woken by it.
# This relies on a send to a busy thread queueing, which t3-api.sh's header states for V2 (T3
# 0.1.0 and later); a protocol-1 server is legacy here and its turn.start behavior on a busy
# thread has not been exercised by this script. A compaction that did NOT complete still sends
# nothing: pending runs to --timeout, failed and every unknown answer end the cycle at once.
#
# EVERY FAILURE LOG CARRIES THE RAW STATUS IT SAW. compact-status prints one word, so the log of
# any non-ok result gets a `raw-status:` line with the last compact-status answer, the last thread
# read (activeTurnId, session status, lastError, how long ago) and the request's message id; a
# timeout, a busy refusal and a compact error also get a `diag:` line, one fresh best-effort read
# of the thread (session, latest turn, background liveness, the last four runs with their status
# and message ids). The timeout cause used to be inferred, because none of this was logged.
#
# NOTHING TO COMPACT (V2). compact-status answers nothing-to-compact when T3 refused the
# request with "Start a conversation before compacting this thread." (the provider session
# has no conversation yet). That is a finished no-op, not a failure and not still pending:
# the cycle says so loudly (and whether the thread is idle), and STILL sends the resume baton,
# because the caller ended its turn to wait for it and nothing else will wake the thread.
# Polling it as pending ran to --timeout and ended ERR_TIMEOUT with no resume, stranding the
# thread. Any answer this script does not know is ERR_COMPACT at once (never a poll to the
# timeout).
#
# T3-API EXIT CODES. Only 0 is success. t3-api.sh's header is the source of truth for the list
# (2 usage, 3 no token, 4 transport or local read error or a refused or lost WebSocket, 5 not
# found, 6 bad answer, 7 refused on a protocol-2 server, 8 unsupported protocol, 9 guard: not
# idle, 10 guard: write refused, 11 refused by the server, 12 server could not decode); the
# test suite derives that list from the header and runs every code through every step, so a new
# code with no phrase in t3_rc_reason fails there. What each step does with a nonzero code:
#   resolve the target, read the session, wait for idle (nothing sent yet):
#       5 -> ERR_TARGET, exit 3; any other code -> ERR_T3API, exit 6
#   the /compact request and the resume (writes): any code -> ERR_DISPATCH, exit 5. Code 4 adds
#       that the outcome is unknown (a lost WebSocket call may have been accepted), so check the
#       thread before sending anything again. The baton is kept.
#   compact status read (after the request went out): any code -> ERR_COMPACT, exit 5; the thread
#       may be compacting or compacted, so check it
#   the idle read after compaction: 5 -> ERR_TARGET, exit 3; any other code -> ERR_T3API, exit 6
# None of them retries or waits out the timeout, except that a transport blip (code 4) on a
# read is retried three times first. No failure ever sends the resume.
#
# ARMED BY REST-STOP (bin/README.md, "rest-stop"). `rest-stop arm` writes
# $RUNDIR/arm-<Key>.json just before it starts this script. With no such file nothing below
# runs and the cycle is exactly the one described above. A record is used only when it names
# this target and its baton_sha256 is the sha256 of the --baton file, and only for a baton
# resume (not --resume or --no-resume); any other record is logged as ignored and the plain
# cycle runs, so a record left by a failed arming cannot change a later legacy cycle. A used
# record adds two steps after the idle confirmation and before /compact, one thread read
# (t3-api.sh thread) for both:
#   1. Stand down when the owner typed after validation began (armed_at for an older record):
#      a user message lib/t3_api_v2.py owner_input reads as the owner's (creationSource not
#      server or mcp, and not a wake: no notification object, not provider written by the agent;
#      a message with no creationSource, as on protocol 1, counts as the owner's: the safe side),
#      or a run other than armed_turn requested or started after validation began by the owner
#      or by an input the read cannot show. Nothing is sent, the baton goes back to
#      baton-draft-<Key>.txt (a newer draft there is never overwritten), the record is removed,
#      the status says superseded, exit 0. WHY: the baton was written before that message or
#      run, so compacting now would wake the thread on a stale picture of what the Operator said.
#      A run a wake started (a notification) is RE-FIRE below, no longer a stand-down.
#   2. Write $RUNDIR/trailer-<Key>.txt: "LAST REPLY TO THE OWNER (delivered <time>)" and the
#      last 1,500 characters of the final assistant message of the newest turn that has one
#      among armed_turn and the notification turns after it (RE-FIRE), then "OPEN ASKS" from
#      the asks register. A reply that cannot be read is one "unavailable (<reason>)" line; an
#      older message is never substituted. Lines that secrets-scan.sh flags are dropped with a
#      note, and a scan that cannot run drops the whole section.
# The resume is then the RE-FIRE notice line when there is one, the baton body (the tool-stamped
# header line dropped) and the trailer, capped at 6,000 characters with the trailer cut first.
# After a successful dispatch the
# record and the trailer are removed. A thread read that fails is a read before anything is
# sent (the table below); a trailer or compose problem never blocks the resume of a verified
# compaction: the baton goes out alone.
# AN ARMED CYCLE THAT ENDS BEFORE /compact WAS ACCEPTED RELEASES ITS BATON. The
# match is made at worker start (the same check as above), so it holds on every early exit:
# the session read, ERR_BUSY (which returns before the gate), the gate's thread read, a refused
# /compact send, an operator abort before dispatch. On the way out the baton goes back to the draft
# path exactly as a stand-down puts it (never over a newer draft) and the record and any
# trailer are removed; the status result and the exit code stay what that failure gives
# unarmed, and the log and the output gain one line saying so. WHY: context-watch.sh reads a
# resume-<key>.txt under 30 minutes old as "a compaction is coming" and silences every
# context note and the 92% stop, so a baton left behind by a cycle that will never compact
# silenced the stop for up to 30 minutes (since LOCK LIVENESS below, only while a live
# compactor holds the lock or inside the 120 s start window). The API's final thread read
# checks for new input or runs again after trailer preparation. Once /compact was accepted
# or may have reached T3 (a lost reply, an unreadable answer or interruption during dispatch),
# the baton and its dispatch marker stay for recovery. The thread may already be compacting.
#
# RE-FIRE. Over eleven days of armed cycles, 22 stood down superseded: 2 because the Operator typed,
# and 20 because a run started 14 to 90 s after the arming. Each of those 20 runs was a wake (read
# from T3's own record of the runs): a pull request watch, a background command or subagent notice,
# a delegated task's result, another thread's message, a scheduled task, a queued harness send. The
# baton went back to the draft and nobody was told, so the Operator saw an agent announce a pause and
# nothing happen. Who started a run comes from T3 itself (lib/t3_api_v2.py run_inputs: the run's
# userMessageId, else its first user_message or notification turn item), and the look (step 1 and
# the dispatch recheck) now tells three cases apart:
#   - the owner (or an input the read cannot show, once that run has finished): stand down, as before;
#   - a run the owner did not start that is still active, or the thread still busy at --idle-timeout:
#     keep the arming, wait for the thread to go idle again (the same confirmed-idle rule as step 1,
#     at most --idle-timeout), re-read the thread and look again. At most REFIRE_LOOKS (3) more looks
#     within REFIRE_MAX_S (1,800 s) of the first idle wait; a thread still busy at --idle-timeout
#     spends time, not a look (its thread read still stands the cycle down if the owner typed). The
#     bounds and their why are beside the variables. Past them the cycle stands down: result
#     refire-exhausted (idle but never clean) or busy (still busy when the time ran out), exit 5,
#     the baton back at the draft path;
#   - only finished runs the owner did not start: compact. The resume opens with one line, "NOTE: N
#     notification turn(s) ran after this baton was written (armed HH:MM UTC): <time> <kind>
#     (<T3's summary>); ...", so the resumed agent checks what they did before acting on NOW. The
#     summaries are dropped when the secret scan flags the line.
# Each REFIRE: line in the log says why and when the cycle gives up; while it waits, refire-<Key>.json
# says so, and rest-stop arm reads it to explain its refusal (this cycle's lock is live, so a second
# arming is refused: the lock is what keeps one compaction per arming). The dispatch recheck
# (t3-api.sh compact --arm-record) answers "retry: <why>" for the same cases, and also for a finished
# notification run the last look did not name (the arm record's refire_seen_runs, written with the
# dispatch marker), so the notice is never missing a turn; a retry clears the dispatch marker (exit 9
# is a definite no-send) and looks again.
# Every look after the first also checks that the arm record and the baton are still this cycle's
# (armed_at and the baton's sha256). When either changed, a newer arming or a file moved by hand, the
# cycle sends nothing (never a second compaction), puts back only what is still its own, leaves a
# newer arming's files as they are, and ends rearmed, exit 0.
#
# STAND-DOWN NOTICE. An armed cycle that ends without compacting (every result but ok,
# ok-* and rearmed: superseded, refire-exhausted, busy, arm-invalid, a failed read, a refused or
# unverified /compact, an abort) writes $RUNDIR/standdown-<Key>.json: thread, at, armed_at, result,
# reason (its last ERR_, SUPERSEDED or STOOD DOWN line), where the baton is, the log, and how many
# unread earlier records it replaced. T3 has no way to put a line in a thread without starting a turn
# (no client command writes a notice or a system message; a message.dispatch always becomes a run), so
# the thread's agent is told instead, once: the UserPromptSubmit hook hooks/rest-stop-notice.sh adds
# it as context to the thread's next turn and consumes the record, and rest-stop prep prints and
# consumes it. A successful armed dispatch removes an older record.
#
# LOCK LIVENESS. The release rule above runs from the worker's traps, and a worker
# killed with no traps (SIGKILL, the out-of-memory killer) runs none: its lock directory stays,
# and so does its armed baton. Neither may be read as a running compactor. So the lock records
# its holder, and one rule (here in bash, in context-watch.sh in Python) says whether it is held:
#   - The worker writes "<pid> <start time>" into a private staging directory and renames it
#     into place without replacing an existing lock. A kill can leave a staging directory,
#     but cannot publish a lock missing its owner. finish removes the published directory.
#     Start time is field 22 of /proc/<pid>/stat (split after the LAST ')', because the
#     command name in field 2 may hold spaces and parentheses).
#   - LIVE: the owner file names a running pid whose /proc/<pid>/stat start time equals the recorded one.
#   - LIVE: no readable owner file, and the directory is younger than LOCK_NO_OWNER_MAX_S, 1,500 s
#     (the longest run the defaults allowed the code before owner files, grace 20 + idle timeout
#     300 + timeout 900 = 1,220 s, plus a margin). A worker started by the code before owner files
#     keeps its lock. Every lock this code writes has an owner file, so RE-FIRE's longer armed run
#     (up to REFIRE_MAX_S more) never meets this bound: its lock is live while its process runs.
#   - STALE: the owner process is gone, the pid now belongs to a process with another start time,
#     or an owner-less directory is older than LOCK_NO_OWNER_MAX_S.
#   /proc/<pid>/stat is the only thing read about the owner; never its command line or its
#   environment. Startup and tidy share a short flock on $LOCK.reclaim so tidy cannot move a
#   baton after a worker takes its lock. The kernel drops the flock if the holder dies.
#   A worker that finds a STALE lock checks again under the flock, renames the directory
#   aside, removes it, and publishes its own lock. A worker that finds the replacement LIVE
#   exits ERR_LOCK. The
#   log gets one line naming the stale owner. The launcher refuses only a LIVE lock. Before
#   reclaiming, an abandoned armed baton is put back (next paragraph).
# AN ABANDONED ARMED BATON GOES BACK. A resume-<Key>.txt older than the start window
# (ARM_START_WINDOW_S, 120 s: rest-stop arm publishes it, then waits up to 10 s for the
# worker's acknowledgement) whose arm record matches it, with no LIVE lock, was armed by a worker
# that is gone. A known dead owner whose lock was written after publication also ends that window.
# If the worker never started dispatching /compact, the baton goes back to the draft
# path exactly as a stand-down puts it (never over a newer draft), the record and any trailer
# are removed, and one line says so. The dispatch marker is written before the T3 call so a
# killed worker leaves its recovery baton in place even if it never got T3's answer. A reclaiming worker does
# this; so does `--tidy` (below), which rest-stop prep and arm run. When the returned baton was
# this worker's own --baton, it is not sent: the worker ends with result abandoned, exit 5.
# context-watch.sh counts a fresh resume baton as "a compaction is coming" only with a LIVE lock or
# inside the start window when the worker may still be starting. The hook moves nothing.
#   --tidy   with --target <thread id>: print "lock <none|live|stale> <why>", then, when the lock
#            is not LIVE and an abandoned armed baton was put back, "returned <path>". No T3 call
#            or worker lock. Exit 0, 2 on a usage error, or 4 if the short file lock failed.
#
# Exit codes: 0 ok, or an armed cycle stood down superseded or rearmed · 2 usage · 3 target/session
#   missing · 4 lock held · 5 compact or dispatch failed, the cycle's own armed baton was abandoned,
#   or an armed cycle stood down arm-invalid or refire-exhausted · 6 T3 API unusable (no token,
#   unreachable, bad answer, unsupported protocol)
# Test seams: CC_REFIRE_LOOKS and CC_REFIRE_MAX_S (RE-FIRE), CC_CYCLE_RUNDIR, T3_API, T3_POLL,
#   T3_CONFIRM, T3_DIAG.
set -uo pipefail

RUNDIR="${CC_CYCLE_RUNDIR:-$HOME/.claude-compact-cycle}"
mkdir -p "$RUNDIR"

TARGET="" BATON="" RESUME_TEXT="" NO_RESUME=0 WORKER=0 REPORT_READY=0 TIDY=0
GRACE=20 IDLE_TIMEOUT=300 TIMEOUT=900
# LOCK LIVENESS above. context-watch.sh carries the same two numbers; change them together.
LOCK_NO_OWNER_MAX_S=1500 ARM_START_WINDOW_S=120
BACKEND="t3"

# The sibling helper, resolved relative to THIS script so a checkout or worktree
# uses its own copy. t3-api.sh carries the auth + JSON; this script only
# sequences the cycle. The tuning knobs are env-overridable (the test shrinks
# them): a few-second poll and a stay-idle confirm count. Native completion is
# verified separately through an activity correlated to the dispatched message ID.
SELF_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
T3_API="${T3_API:-$SELF_DIR/t3-api.sh}"
# Never inherit OPS_T3_COMMAND_KEY. On a protocol-2 server t3-api.sh builds each
# command id from the caller, the verb, the thread, a hash of the text and this key, and the server REPLAYS
# its receipt for an id it has seen. A fixed key in the environment therefore makes the ids deterministic: a
# second cycle on the same thread sends the same '/compact' (and, with the same baton, the same resume) as the
# first, the server replays cycle 1's receipt and starts nothing, and compact-status then finds cycle 1's
# finished compaction under the id both cycles share: a "verified" compaction with nothing compacted, and a
# baton the thread never received. Every write here is a new intent (no t3-api.sh call is ever repeated to
# retry one; t3-api.sh's own single transport retry reuses its frame inside one call), so the right key is the
# fresh random one t3-api.sh mints per call when none is set. Unset rather than pinned per cycle: nothing here
# wants a deterministic key, and one shared per-cycle key would make the two writes of a cycle collide as soon
# as their texts matched (a baton that is exactly '/compact').
unset OPS_T3_COMMAND_KEY
T3_POLL="${T3_POLL:-3}"
T3_CONFIRM="${T3_CONFIRM:-2}"
T3_THREAD=""   # resolved once per process by t3_resolve, then cached

while [ $# -gt 0 ]; do
  case "$1" in
    --target)       TARGET="$2"; shift 2 ;;
    --backend)      BACKEND="$2"; shift 2 ;;
    --baton)        BATON="$2"; shift 2 ;;
    --resume)       RESUME_TEXT="$2"; shift 2 ;;
    --no-resume)    NO_RESUME=1; shift ;;
    --grace)        GRACE="$2"; shift 2 ;;
    --idle-timeout) IDLE_TIMEOUT="$2"; shift 2 ;;
    --timeout)      TIMEOUT="$2"; shift 2 ;;
    --worker)       WORKER=1; shift ;;
    --report-ready) REPORT_READY=1; shift ;;
    --tidy)         TIDY=1; shift ;;
    -h|--help)      sed -n '2,/^set -uo pipefail$/p' "$0" | sed '$d'; exit 0 ;;
    *) echo "compact-cycle: unknown arg: $1" >&2; exit 2 ;;
  esac
done
[ -n "$TARGET" ] || { echo "compact-cycle: --target required" >&2; exit 2; }
# A removed backend fails loud rather than silently compacting some other way:
# a stale caller learns the route is gone instead of waiting on a compactor.
case "$BACKEND" in
  t3) : ;;
  tmux|herdr|pane) echo "compact-cycle: --backend $BACKEND was removed (those sessions compact by hand: fire /compact yourself); only t3 remains" >&2; exit 2 ;;
  *) echo "compact-cycle: --backend must be t3 (got '$BACKEND')" >&2; exit 2 ;;
esac
[ "$TIDY" -eq 1 ] || [ -x "$T3_API" ] || { echo "compact-cycle: needs an executable t3-api.sh at $T3_API" >&2; exit 3; }

# KEY: filesystem-safe identity for lock, log, status and the default baton.
KEY="$(printf '%s' "$TARGET" | tr ':. ' '---' | tr -cd 'A-Za-z0-9-')"
LOCK="$RUNDIR/$KEY.lock"
LOG="$RUNDIR/$KEY-$(date +%Y%m%dT%H%M%S).log"
STATUS="$RUNDIR/$KEY.status"
[ -n "$BATON" ] || { [ -f "$RUNDIR/resume-$KEY.txt" ] && BATON="$RUNDIR/resume-$KEY.txt"; } || true
# rest-stop's files for this target (ARMED BY REST-STOP above). ARMED=1 once a record is used.
ARM="$RUNDIR/arm-$KEY.json" TRAILER="$RUNDIR/trailer-$KEY.txt" DRAFT="$RUNDIR/baton-draft-$KEY.txt"
ARMED=0 ARM_DONE="" ARM_MATCHED=0 COMPACT_MAY_HAVE_SENT=0 ARM_RELEASED=0
# RE-FIRE and STAND-DOWN NOTICE (header). STANDDOWN is the record the rest-stop-notice hook reads;
# REFIRE_STATE says, while this armed cycle waits to look again, what it waits for (rest-stop arm
# reads it to explain its refusal). ARM_AT and ARM_SHA are this cycle's arming (armed_at, baton
# sha256), fixed at its first look. LOOK counts the looks taken after the first: a look is a time
# the thread was idle and still not clean (a wake still active, or one the dispatch recheck found
# unnamed); a thread still busy at --idle-timeout spends only the time budget.
STANDDOWN="$RUNDIR/standdown-$KEY.json" REFIRE_STATE="$RUNDIR/refire-$KEY.json"
ARM_AT="" ARM_SHA="" LOOK=0 REFIRE_DEADLINE=0 ITIMEOUT="$IDLE_TIMEOUT" ARM_WAIT="" REFIRE_NOTICE="" REFIRE_SEEN=""
# WHY these bounds: in the 20 wake stand-downs RE-FIRE was built from, the waking run started 14 to
# 90 s after the arming, and a wake's run is usually minutes; a background task's can run 15 to 25
# minutes (COMPLETED MEANS DONE), which is why a busy thread spends time, not looks. Three more looks
# cover a short chain of wakes landing back to back; a pull request watch on a busy repository can
# wake a thread for as long as CI runs, and the cap ends that chase. 30 minutes in all is
# context-watch.sh's BATON_FRESH_S: past it the hook reads the armed baton as abandoned and its 92%
# stop is back, so the cycle never holds that backstop off longer. The test suite shrinks both.
REFIRE_LOOKS="${CC_REFIRE_LOOKS:-3}" REFIRE_MAX_S="${CC_REFIRE_MAX_S:-1800}"
RESULT_WORD="" LAST_ERR=""

log() { printf '%s %s\n' "$(date -Is)" "$*" >>"$LOG"; }
# LAST_ERR keeps the last line that says why a cycle ended without compacting, for the stand-down record.
say() {
  case "$*" in ERR_*|SUPERSEDED:*|STOOD\ DOWN:*|REARMED:*) LAST_ERR="$*" ;; esac
  echo "$*"; log "$*"
}

# What the cycle last saw, for the log of a failure. compact-status prints one word, so on its
# own the log of a timeout could not say what the thread was doing (the timeout cause was INFERRED
# from DB run times until this was added). P_* are the fields of the last thread read
# (poll_fields), P_AT its time; LAST_EVIDENCE the last compact-status answer; LAST_MID the
# request's message id.
LAST_EVIDENCE="" LAST_MID="" P_ATID="" P_LERR="" P_STATUS="" P_AT=""
raw_state() {
  local thread="none taken"
  [ -n "$P_AT" ] && thread="activeTurnId=${P_ATID:-?} session.status=${P_STATUS:-unknown} lastError=${P_LERR:-none} (read $(( $(date +%s) - P_AT ))s ago)"
  printf 'compact-status=%s messageId=%s; last thread read: %s' "${LAST_EVIDENCE:-none-yet}" "${LAST_MID:-none}" "$thread"
}

# result <code>: write the status file and the log line; every non-ok result also logs the raw
# status it saw (above), and the ones whose cause the status words cannot show (a timeout, a
# thread that never went idle, a compaction error) take one fresh read of the thread (t3_diag).
result() {
  RESULT_WORD="$1"
  printf '%s result=%s target=%s\n' "$(date -Is)" "$1" "$TARGET" >"$STATUS"; log "result=$1"
  case "$1" in
    ok|ok-*) ;;
    *) log "raw-status: $(raw_state)" ;;
  esac
  case "$1" in timeout|busy|compact-error) t3_diag ;; esac
}

# The lastError T3 0.1.0 leaves on a thread whose /compact found nothing to compact (probe a30).
EMPTY_COMPACT_TEXT="Start a conversation before compacting this thread."

# ---- the cycle (orchestration through t3-api.sh; no pane) ----
# Wait for idle, dispatch bare /compact, require the completion evidence matching
# that messageId, then resume. An ordinary finished turn is never proof of
# compaction.
t3api() { "$T3_API" "$@"; }

# t3_retry <command...>: run a READ, again after a transport blip (exit 4), three tries in all.
# Every read of this script goes through it. Until 2026-12-29 the first two (the target and its
# session) did not, and one slow answer there ended the cycle: 13 of the 14 t3-api-error
# cycles from 2026-12-24 to 12-29. Prints the last answer, returns the last code. Never for a write.
t3_retry() {
  local out rc i
  for i in 1 2 3; do
    out="$("$@")"; rc=$?
    [ "$rc" -ne 4 ] && break
    [ "$i" -lt 3 ] && sleep "$T3_POLL"
  done
  printf '%s' "$out"; return "$rc"
}

# t3_rc_reason <t3-api.sh exit code>: what it means, one phrase (see T3-API EXIT CODES above).
t3_rc_reason() {
  case "$1" in
    2)  printf 'usage error: this script called t3-api.sh wrongly, or OPS_T3_CALLER or OPS_T3_COMMAND_KEY is malformed' ;;
    3)  printf 'no harness token file' ;;
    4)  printf 'T3 unreachable, the WebSocket upgrade refused or lost, or a local read failed' ;;
    5)  printf 'not found: the thread is absent from the live shell, or the session maps to no thread or to more than one' ;;
    6)  printf 'T3 answered something this client does not understand (HTML, not JSON, or an unexpected shape)' ;;
    7)  printf 'refused on a protocol-2 server: that command is not ported to V2' ;;
    8)  printf 'the server speaks an orchestration protocol this client does not' ;;
    9)  printf 'refused by a guard: the thread is not idle' ;;
    10) printf 'refused by a guard: archived or deleted thread, empty text, or a text starting with /' ;;
    11) printf 'refused by the server: the command was rejected and its id is spent' ;;
    12) printf 'the server could not decode the command: a client defect, no receipt' ;;
    *)  printf 'an exit code t3-api.sh does not document' ;;
  esac
}

# t3_read_err <what> <rc> <consequence>: the ERR line for a failed READ before or after the
# dispatch. Sets T3_ERR_RESULT (status file), T3_ERR_EXIT (this script's exit) and T3_ERR_LINE.
t3_read_err() {
  if [ "$2" -eq 5 ]; then
    T3_ERR_RESULT=gone; T3_ERR_EXIT=3
    T3_ERR_LINE="ERR_TARGET: $1: t3-api.sh exit 5 ($(t3_rc_reason 5)); $3"
  else
    T3_ERR_RESULT=t3-api-error; T3_ERR_EXIT=6
    T3_ERR_LINE="ERR_T3API: $1 failed: t3-api.sh exit $2 ($(t3_rc_reason "$2")); $3"
  fi
}

# t3_read_fail <what> <rc> <consequence>: worker form of t3_read_err: record, say, return the exit.
t3_read_fail() {
  t3_read_err "$@"
  result "$T3_ERR_RESULT"; say "$T3_ERR_LINE"
  return "$T3_ERR_EXIT"
}

# t3_write_fail <what> <rc> <consequence>: the ERR_DISPATCH line for a failed WRITE (the /compact
# request or the resume). Code 4 is the one write failure whose outcome is unknown: a WebSocket
# call lost twice may have been accepted, so the line says to look before sending again.
t3_write_fail() {
  local note=""
  [ "$2" -eq 4 ] && note="; unless t3-api's line above says nothing was sent, the outcome is UNKNOWN (a lost WebSocket call may have been accepted): check the thread before sending anything again"
  result compact-error
  say "ERR_DISPATCH: $1 failed: t3-api.sh exit $2 ($(t3_rc_reason "$2"))$note; $3"
  return 5
}

# Resolve --target to a T3 thread id and cache it in T3_THREAD. Accept it as a
# thread id when it is present in the snapshot (active-turn exits 0), else treat it
# as a provider session id and map it through t3-api.sh thread-for-session (V1: the
# SQLite runtime table; V2: statev2.sqlite). Returns 0 ok, or the t3-api.sh exit code
# of the step that failed: 5 not found (or an ambiguous session), and every other code
# (3 no token, 4 transport or an unreadable V2 db, 6, 8, ...) as itself, so a dead
# server is never reported as a missing thread. MUST be called un-subshelled so the
# cache lands in this process.
t3_resolve() {
  [ -n "$T3_THREAD" ] && return 0
  local rc out
  t3_retry t3api active-turn "$TARGET" >/dev/null; rc=$?
  if [ "$rc" -eq 0 ]; then T3_THREAD="$TARGET"; return 0; fi
  [ "$rc" -eq 5 ] || return "$rc"
  out="$(t3_retry t3api thread-for-session "$TARGET")"; rc=$?
  [ "$rc" -eq 0 ] || return "$rc"
  [ -n "$out" ] || return 5
  T3_THREAD="$out"
}

# One snapshot read -> "<activeTurnId/provider-busy/null>\t<lastError-or-empty>\t<session.status>"
# for T3_THREAD (poll_fields splits it), read for that thread alone (t3-api.sh snapshot <id>).
# All fields from a single GET so a poll is one request
# (keeps the completion error-check and the idle detection on the same snapshot). Exit 5 if the
# thread has left the snapshot.
t3_poll() {
  local snap rc
  snap="$(t3api snapshot "$T3_THREAD")"; rc=$?
  [ "$rc" -eq 0 ] || return "$rc"
  printf '%s' "$snap" | python3 -c '
import json, sys
d = json.load(sys.stdin)
tid = sys.argv[1]
def flat(v, n=300):   # one line, no tab: the fields below are tab separated
    return " ".join(str(v).split())[:n]
for t in d.get("threads", []):
    if t.get("id") == tid:
        s = t.get("session") or {}
        a = s.get("activeTurnId"); e = s.get("lastError"); st = s.get("status")
        if a is None and st in ("starting", "running"):
            a = "provider-busy"
        print((a if a is not None else "null") + "\t" + (flat(e) if e else "") + "\t" + (flat(st, 40) if st else ""))
        sys.exit(0)
sys.exit(5)' "$T3_THREAD"; rc=$?
  # The parser's own failure (an answer that is not the snapshot shape) is a bad answer, 6.
  case "$rc" in 0|5) return "$rc" ;; *) return 6 ;; esac
}

# Retry a transient poll blip (t3_poll rc 4 = HTTP/transport) a few times before it
# aborts a cycle; rc 0 and rc 5 (thread genuinely absent) pass straight through.
t3_poll_retry() { t3_retry t3_poll; }

# t3_session_present: prints yes or no, whether the thread has a live provider session
# (session != null). Refuse to dispatch into a thread with no session: a turn.start there
# would spawn a fresh provider instead of compacting the one the caller meant. Returns the
# t3-api.sh exit code of the snapshot read when that fails (5 when the thread is absent).
# On V2 the translated snapshot always carries a session object, so this is a V1 guard;
# V2's "no conversation yet" case is the nothing-to-compact answer.
t3_session_present() {
  local snap rc
  snap="$(t3_retry t3api snapshot "$T3_THREAD")"; rc=$?
  [ "$rc" -eq 0 ] || return "$rc"
  printf '%s' "$snap" | python3 -c '
import json, sys
d = json.load(sys.stdin)
tid = sys.argv[1]
for t in d.get("threads", []):
    if t.get("id") == tid:
        print("yes" if t.get("session") else "no")
        sys.exit(0)
sys.exit(5)' "$T3_THREAD"; rc=$?
  case "$rc" in 0|5) return "$rc" ;; *) return 6 ;; esac
}

# t3_status_retry <message-id>: compact-status, retrying a transport blip (exit 4) three
# times like t3_poll_retry: the read is idempotent, and one lost read must not abandon a
# compaction that is already running.
t3_status_retry() { t3_retry t3api compact-status "$T3_THREAD" "$1"; }

# poll_fields <t3_poll line>: split it into P_ATID, P_LERR and P_STATUS (tab separated; t3_poll
# flattens lastError to one line with no tab) and stamp P_AT. Call it in this shell, never in a
# command substitution, or the fields are lost.
poll_fields() {
  local r
  P_ATID="${1%%$'\t'*}"; r="${1#*$'\t'}"
  P_LERR="${r%%$'\t'*}"; P_STATUS="${r#*$'\t'}"
  [ "$P_STATUS" = "$r" ] && P_STATUS=""
  P_AT="$(date +%s)"
}

# t3_diag: one best-effort read of the thread for the log of a failure: its session, latest turn,
# background liveness and last four runs (status and message id). Never fails the cycle and never
# retries; a read that fails is logged as such. Capped at 20 s so a dead server cannot hold the
# lock. T3_DIAG=0 turns it off.
t3_diag() {
  local out rc
  [ "${T3_DIAG:-1}" = 0 ] && return 0
  [ -n "$T3_THREAD" ] || return 0
  out="$(timeout 20 "$T3_API" thread "$T3_THREAD" 1 --no-shell 2>&1)"; rc=$?
  if [ "$rc" -ne 0 ]; then log "diag: thread read failed: t3-api.sh exit $rc"; return 0; fi
  log "diag: $(printf '%s' "$out" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    print("thread read was not JSON"); sys.exit(0)
t = d.get("thread") if isinstance(d.get("thread"), dict) else d
def one(v, n=120):
    return " ".join(str(v).split())[:n]
s = t.get("session") or {}
lt = t.get("latestTurn") or {}
runs = [r for r in (t.get("runs") or []) if isinstance(r, dict)][-4:]
print("session.status=%s activeTurnId=%s lastError=%s latestTurn.state=%s backgroundLiveness=%s runs=[%s]" % (
    one(s.get("status")), one(s.get("activeTurnId")), one(s.get("lastError") or "none"), one(lt.get("state")),
    one(t.get("backgroundLiveness")),
    ", ".join("%s:%s:%s" % (one(r.get("id"), 40)[-24:], one(r.get("status"), 20), one(r.get("userMessageId"), 8)) for r in runs)))
' 2>/dev/null || echo "thread read could not be summarized")"
}

# ---- armed by rest-stop (ARMED BY REST-STOP in the header) ----
# One Python program for the arm files (no network: the thread JSON is read by
# t3-api.sh and handed over as a file):
#   check <arm> <baton> <target> <no-resume> <inline> <trailer> [<armed_at>]
#       "use<TAB>summary", "ignore<TAB>why" (the plain cycle runs), "damaged<TAB>why" or "recovery<TAB>why";
#       with <armed_at> (a later look, RE-FIRE) a record or baton that changed is "rearmed<TAB>why"
#   mark-dispatch <arm> [<run id>...]
#       atomically record that /compact may have been sent, and the notification runs the last look named
#   unmark-dispatch <arm>
#       clear that mark after a definite no-send answer (the dispatch recheck asked to look again)
#   field <arm> <key>
#       one string field of the record, or an empty line
#   gate <arm> <thread.json> <trailer-out> <asks> <secrets-scan> <thread-id>
#       "superseded<TAB>why", "wait<TAB>why" (RE-FIRE) or "go<TAB>summary" (trailer written), then
#       "notice<TAB>line" and "seen<TAB>run ids" when notification turns ran after the arming; exit 6
#       when the thread JSON is not the thread shape
#   compose <baton> <trailer> [<notice>]
#       the resume text: the notice line (when given), the baton body (header line dropped), a blank
#       line, the trailer; 6,000 characters at most, the trailer cut first
#   standdown <file> <thread> <armed_at> <result> <reason> <baton> <log> [<sent> <request>]
#       write the stand-down record (STAND-DOWN NOTICE); sent 1 when /compact may already have gone out
#       (COMPACT_MAY_HAVE_SENT), with its request id
#   refire-state <file> <thread> <armed_at> <look> <looks> <until> <why> <log>
#       write what a waiting armed cycle waits for (RE-FIRE)
ARM_PY="$(cat <<'PY'
import datetime, hashlib, json, os, re, subprocess, sys, tempfile

sys.path.insert(0, sys.argv.pop(1))
from t3_api_v2 import ShapeError, arm_verdict

CAP = 6000
REPLY_TAIL = 1500
NOTICE_CAP = 700
NOTICE_RUNS = 5
HEADER = re.compile(r"^# baton draft \S+ thread \S+$")


def ts(value):
    """(ok, aware datetime or None); None and '' are ok-and-absent."""
    if value is None or value == "":
        return True, None
    if not isinstance(value, str):
        return False, None
    try:
        d = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False, None
    return (True, d) if d.tzinfo is not None else (False, None)


def one(value, n=160):
    return " ".join(str(value).split())[:n]


def load_arm(path):
    with open(path, encoding="utf-8") as fh:
        rec = json.load(fh)
    if not isinstance(rec, dict):
        raise ValueError("not a JSON object")
    return rec


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        h.update(fh.read())
    return h.hexdigest()


def validation_start(rec):
    ok, at = ts(rec.get("validation_started_at", rec.get("armed_at")))
    if not ok or at is None:
        raise ValueError("arm validation time does not parse")
    return at


def check(arm, baton, target, no_resume, inline, trailer, expect=""):
    """EXPECT is the armed_at this cycle armed with, on every look after the first (RE-FIRE): a
    record or baton that no longer matches it is 'rearmed', never a plain cycle."""
    if no_resume == "1":
        return "ignore", "--no-resume sends no baton"
    if inline:
        return "ignore", "an inline --resume text is not the armed baton"
    if not baton or not os.path.isfile(baton):
        if expect:
            return "rearmed", "the baton %s is gone" % baton
        return "ignore", "no baton file to match it against"
    try:
        rec = load_arm(arm)
    except (OSError, ValueError) as exc:
        if expect:
            return "rearmed", "the arm record is gone or unreadable (%s)" % one(exc, 120)
        return "ignore", "unreadable (%s)" % one(exc, 120)
    if expect and rec.get("armed_at") != expect:
        return "rearmed", "the arm record now says armed_at %s, not %s: a newer arming" % (
            one(rec.get("armed_at"), 40), expect)
    if rec.get("thread") != target:
        if expect:
            return "rearmed", "the arm record now names thread %s" % one(rec.get("thread"), 80)
        return "ignore", "it names thread %s, not %s" % (one(rec.get("thread"), 80), target)
    if rec.get("baton_sha256") != sha256(baton):
        if expect:
            return "rearmed", "the baton at %s changed: its sha256 no longer matches the arm record" % baton
        return "ignore", "its baton_sha256 does not match %s" % baton
    if rec.get("dispatch_started") is True:
        return "recovery", "/compact dispatch was started for this baton"
    # In-flight cycles from before the marker wrote their trailer before dispatch.
    # A trailer at least as recent as this arm record may belong to one of them.
    if "dispatch_started" not in rec:
        try:
            if os.stat(trailer).st_mtime_ns >= os.stat(arm).st_mtime_ns:
                return "recovery", "the existing trailer belongs to a cycle that may have dispatched /compact"
        except FileNotFoundError:
            pass
    ok, at = ts(rec.get("armed_at"))
    if not ok or at is None:
        return "damaged", "armed_at %r does not parse" % (rec.get("armed_at"),)
    try:
        validation_start(rec)
    except ValueError as exc:
        return "damaged", str(exc)
    turn = rec.get("armed_turn")
    if turn is not None and not isinstance(turn, str):
        return "damaged", "armed_turn is not a string or null"
    return "use", "armed_at=%s armed_turn=%s asks_open=%s" % (
        rec["armed_at"], turn or "none", ",".join(str(a) for a in rec.get("asks_open") or []) or "none")


def thread_of(doc):
    if not isinstance(doc, dict):
        raise ValueError("the thread answer is not a JSON object")
    t = doc.get("thread") if isinstance(doc.get("thread"), dict) else doc
    msgs = t.get("messages")
    if not isinstance(msgs, list):
        raise ValueError("the thread answer has no messages list")
    return t, [m for m in msgs if isinstance(m, dict)]


def scan(scanner, lines, label):
    """(kept lines, note or None, failure reason or None). secrets-scan.sh prints
    '<label>:<line>: <pattern>' per hit, exit 0 clean, 1 hits, anything else unscanned."""
    if not lines:
        return lines, None, None
    try:
        p = subprocess.run([scanner, "--stdin", label], input="\n".join(lines) + "\n",
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return [], None, "the secret scan could not run (%s)" % one(exc, 80)
    if p.returncode == 0:
        return lines, None, None
    if p.returncode != 1:
        return [], None, "the secret scan could not run (exit %d)" % p.returncode
    hits, kinds = set(), set()
    for h in p.stdout.splitlines():
        m = re.match(r"^.*?:(\d+): (.+)$", h)
        if m:
            hits.add(int(m.group(1))); kinds.add(m.group(2).strip())
    if not hits:
        return [], None, "the secret scan flagged text it did not place"
    kept = [l for i, l in enumerate(lines, 1) if i not in hits]
    return kept, "[%d line%s dropped as secret-shaped: %s]" % (
        len(hits), "" if len(hits) == 1 else "s", ", ".join(sorted(kinds))), None


def replies_of(msgs, turn):
    return [m for m in msgs if m.get("role") == "assistant" and turn in (m.get("runId"), m.get("turnId"))]


def reply_section(msgs, turn, scanner, later=()):
    """The owner's last reply: the final assistant message of the newest turn that has one among
    the armed turn and LATER, the notification turns that ran after it (RE-FIRE). WHY the newest
    and not always the armed turn's: the owner reads a notification turn's reply too, so that is
    what they were last told; the armed turn's own state is in the baton, written in that turn."""
    after = ""
    for rid in reversed(list(later)):
        if replies_of(msgs, rid):
            turn, after = rid, ", in a notification turn after the baton"
            break
    if not turn:
        return "LAST REPLY TO THE OWNER: unavailable (the arm record names no turn)"
    mine = replies_of(msgs, turn)
    if not mine:
        return "LAST REPLY TO THE OWNER: unavailable (no assistant message of turn %s in the thread read)" % turn
    last = mine[-1]
    if last.get("streaming"):
        return "LAST REPLY TO THE OWNER: unavailable (the final message of turn %s was still streaming)" % turn
    text = last.get("text")
    if not isinstance(text, str) or not text.strip():
        return "LAST REPLY TO THE OWNER: unavailable (the final message of turn %s has no text)" % turn
    text = text.strip()
    cut = max(0, len(text) - REPLY_TAIL)
    # Scan the whole first retained line. Cutting first can remove a credential's
    # recognizable prefix while leaving its value in the trailer.
    start = text.rfind("\n", 0, cut) + 1 if cut else 0
    kept, note, fail = scan(scanner, text[start:].splitlines(), "reply")
    if fail:
        return "LAST REPLY TO THE OWNER: unavailable (%s)" % fail
    when = last.get("updatedAt") or last.get("createdAt") or "time unknown"
    body = "\n".join(kept)
    if cut:
        body = "[earlier text cut] " + body[-REPLY_TAIL:]
    if note:
        body = "\n".join(x for x in (body, note) if x)
    return "LAST REPLY TO THE OWNER (delivered %s%s)\n%s" % (when, after, body)


def asks_section(asks, thread_id, rec, scanner):
    try:
        p = subprocess.run([asks, "list", "--thread", thread_id, "--json"], capture_output=True,
                           text=True, timeout=30)
        items = json.loads(p.stdout) if p.returncode in (0, 1) else None
        if not isinstance(items, list):
            raise ValueError("asks exit %d" % p.returncode)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        ids = ", ".join(str(a) for a in rec.get("asks_open") or []) or "none recorded"
        return "OPEN ASKS: unavailable (%s); ids at arming: %s" % (one(exc, 80), ids)
    lines = ["%s  %s" % (one(i.get("ref") or i.get("n"), 40), one(i.get("title") or i.get("text") or "", 160))
             for i in items if isinstance(i, dict)]
    if not lines:
        return "OPEN ASKS\nnone"
    kept, note, fail = scan(scanner, lines, "asks")
    if fail:
        return "OPEN ASKS: unavailable (%s)" % fail
    return "OPEN ASKS\n" + "\n".join(kept + ([note] if note else []))


def write_private(path, text):
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".trailer.", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def utc_clock(value, seconds=True):
    ok, d = ts(value)
    if not ok or d is None:
        return "an unknown time"
    return d.astimezone(datetime.timezone.utc).strftime("%H:%M:%S" if seconds else "%H:%M") + " UTC"


def notice_line(runs, rec, scanner):
    """The one line the resume opens with when notification turns ran after the baton was
    written (RE-FIRE): how many, when, what kind and T3's own summary of each. The summaries are
    T3 text (pull request titles, command names), so a line the secret scan flags, or a scan
    that cannot run, keeps the times and kinds and drops every summary."""
    if not runs:
        return ""
    def build(with_summary):
        parts = []
        for r in runs[:NOTICE_RUNS]:
            p = "%s %s" % (utc_clock(r.get("at")), r.get("label") or "notification")
            if with_summary and r.get("summary"):
                p += " (%s)" % one(r["summary"], 90)
            parts.append(p)
        more = "; and %d more" % (len(runs) - NOTICE_RUNS) if len(runs) > NOTICE_RUNS else ""
        n = len(runs)
        return ("NOTE: %d notification turn%s ran after this baton was written (armed %s): %s%s. What %s did is "
                "not in the baton: check it before acting on NOW." % (
                    n, "" if n == 1 else "s", utc_clock(rec.get("armed_at"), False), "; ".join(parts), more,
                    "it" if n == 1 else "they"))
    line = build(True)
    kept, note, fail = scan(scanner, [line], "notice")
    if fail or note or kept != [line]:
        line = build(False)
    return line[:NOTICE_CAP]


def gate(arm, thread_file, trailer, asks, scanner, thread_id):
    """One look at the thread for an armed cycle. Prints 'superseded<TAB>why' (stand down),
    'wait<TAB>why' (a non-owner run is still active: look again once the thread is idle), or
    'go<TAB>summary' with the trailer written, then 'notice<TAB>line' and 'seen<TAB>ids' when
    notification turns ran after the arming (RE-FIRE)."""
    rec = load_arm(arm)
    at = validation_start(rec)
    turn = rec.get("armed_turn") or None
    try:
        with open(thread_file, encoding="utf-8") as fh:
            t, msgs = thread_of(json.load(fh))
        inputs = t.get("runInputs") if isinstance(t.get("runInputs"), dict) else None
        v = arm_verdict(t, msgs, at, turn, inputs)
    except (OSError, ValueError, ShapeError) as exc:
        sys.stderr.write("thread answer: %s\n" % one(exc, 200))
        return 6
    if inputs is None:
        sys.stderr.write("thread answer: no runInputs (%s): every run after the arming reads as the owner's\n"
                         % one(t.get("runInputsError") or "not given", 160))
    if v["verdict"] == "owner":
        print("superseded\t" + v["why"])
        return 0
    if v["verdict"] != "go":
        print("wait\t" + v["why"])
        return 0
    runs = v["runs"]
    text = (reply_section(msgs, turn, scanner, [r["id"] for r in runs]) + "\n\n"
            + asks_section(asks, thread_id, rec, scanner) + "\n")
    try:
        write_private(trailer, text)
        print("go\ttrailer written (%d characters, reply %s)" % (
            len(text), "unavailable" if text.startswith("LAST REPLY TO THE OWNER: unavailable") else "attached"))
    except OSError as exc:
        print("go\ttrailer NOT written (%s); the baton goes out with an unavailable line" % one(exc, 120))
    if runs:
        print("notice\t" + " ".join(notice_line(runs, rec, scanner).split()))
        print("seen\t" + " ".join(r["id"] for r in runs if isinstance(r.get("id"), str)))
    return 0


def compose(baton, trailer, notice=""):
    """NOTICE (RE-FIRE) opens the resume and is never cut; then the baton body, then the trailer,
    6,000 characters at most with the trailer cut first."""
    with open(baton, encoding="utf-8", errors="replace") as fh:
        lines = fh.read().split("\n")
    if lines and HEADER.match(lines[0]):
        lines = lines[1:]
    body = "\n".join(lines).strip("\n")
    if notice:
        body = notice[:NOTICE_CAP] + "\n\n" + body
    try:
        with open(trailer, encoding="utf-8", errors="replace") as fh:
            tail = fh.read().strip("\n")
    except OSError as exc:
        tail = "LAST REPLY TO THE OWNER: unavailable (the trailer file could not be read: %s)" % one(exc, 80)
    sep = "\n\n"
    if len(body) + len(sep) + len(tail) <= CAP:
        return body + sep + tail
    cut = "\n[trailer cut: the resume is capped at 6,000 characters]"
    room = CAP - len(body) - len(sep) - len(cut)
    if room > 0:
        return body + sep + tail[:room] + cut
    gone = "\n[trailer dropped and baton cut: the resume is capped at 6,000 characters]"
    return body[:CAP - len(gone)] + gone


def write_json(path, doc):
    write_private(path, json.dumps(doc, indent=1, ensure_ascii=False) + "\n")


def standdown(path, thread, armed_at, result, reason, baton, log, sent="0", request=""):
    """STAND-DOWN NOTICE (header): the record the rest-stop-notice hook and rest-stop prep read,
    then consume. One per thread; a newer one replaces an unread older one and counts it.
    compact_sent: the /compact request may already have gone out (a failure after the dispatch:
    an unverifiable or rejected request, a timeout, a session error after it). The notice then
    says to check the thread, not to re-arm: re-arming a thread that did compact would compact it
    twice (a review finding)."""
    earlier = 0
    try:
        old = load_arm(path)
        earlier = int(old.get("earlier") or 0) + 1
    except (OSError, ValueError, TypeError):
        # No unread record (the usual case) or one that cannot be read: none is counted, and the
        # new record replaces it either way.
        earlier = 0
    write_json(path, {"thread": thread, "at": datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z"), "armed_at": armed_at or None, "result": result,
        "reason": one(reason, 400), "baton": baton, "log": log, "earlier": earlier,
        "compact_sent": sent == "1", "request": request or None})


def main(argv):
    mode = argv[1]
    if mode == "check":
        kind, why = check(*argv[2:9])
        print(kind + "\t" + why)
        return 0
    if mode == "mark-dispatch":
        # The run ids the last look accepted go with it: t3-api.sh's dispatch recheck
        # (compact_arm_guard) asks to look again for any finished notification turn not among them.
        rec = load_arm(argv[2])
        rec["dispatch_started"] = True
        rec["refire_seen_runs"] = argv[3:]
        write_json(argv[2], rec)
        return 0
    if mode == "unmark-dispatch":
        # Only after a definite no-send answer (the dispatch recheck's exit 9).
        rec = load_arm(argv[2])
        rec["dispatch_started"] = False
        write_json(argv[2], rec)
        return 0
    if mode == "field":
        rec = load_arm(argv[2])
        value = rec.get(argv[3])
        print(value if isinstance(value, str) else "")
        return 0
    if mode == "gate":
        return gate(*argv[2:8])
    if mode == "compose":
        sys.stdout.write(compose(argv[2], argv[3], argv[4] if len(argv) > 4 else ""))
        return 0
    if mode == "standdown":
        standdown(*argv[2:11])
        return 0
    if mode == "refire-state":
        # path thread armed_at look looks until why log
        path, thread, armed_at, look, looks, until, why, log = argv[2:10]
        write_json(path, {"thread": thread, "armed_at": armed_at or None, "look": int(look), "looks": int(looks),
                          "until": until, "why": one(why, 300), "log": log})
        return 0
    return 2


sys.exit(main(sys.argv))
PY
)"
ASKS_BIN="$SELF_DIR/asks" SCAN_BIN="$SELF_DIR/secrets-scan.sh"
arm_py() { python3 -I -B -c "$ARM_PY" "$SELF_DIR/lib" "$@"; }

# t3_thread_retry: t3-api.sh thread for T3_THREAD, retrying a transport blip (exit 4) three
# times like t3_poll_retry: the read is idempotent.
t3_thread_retry() { t3_retry t3api thread "$T3_THREAD" --no-shell; }

# arm_stand_down <result> <reason> [<label>]: nothing is sent. The baton goes back to the draft path
# (or beside it when a newer draft is there, never over it), the record and any trailer go, and the
# status and log say why (the line starts SUPERSEDED, or LABEL). Sets ARM_DONE to the result so the
# cycle ends here.
arm_stand_down() {
  arm_return_baton
  result "$1"; say "${3:-SUPERSEDED}: $2; no /compact was sent; the baton is now at $ARM_DEST"
  ARM_DONE="$1"
}

# arm_rearmed <why>: RE-FIRE's third rule. The arm record or the baton changed under this armed
# cycle between two looks: a newer arming (rest-stop arm refuses while this cycle's lock is live, so
# only a file moved by hand or a route around the lock gets here), or the files were moved. Nothing
# is sent, so there is never a second compaction, and only what is still this cycle's own is touched:
# the baton goes back to the draft path when its sha256 is still the armed one, the record goes when
# its armed_at is still this cycle's. A newer arming's files are left exactly as they are. No
# stand-down record: whoever moved the files is acting on this thread already.
arm_rearmed() {
  local dest="left where it is (it is not this arming's)"
  ARM_DONE=rearmed
  rm -f "$TRAILER"
  if [ -n "$BATON" ] && [ -f "$BATON" ] && [ "$(sha256sum < "$BATON" 2>/dev/null | cut -d' ' -f1)" = "$ARM_SHA" ]; then
    dest="$DRAFT"
    [ -e "$dest" ] && dest="$DRAFT.superseded-$(date +%Y%m%dT%H%M%S)"
    mv "$BATON" "$dest" || dest="$BATON (the move failed)"
    dest="back at $dest"
  fi
  if [ -f "$ARM" ] && [ "$(arm_py field "$ARM" armed_at 2>/dev/null)" = "$ARM_AT" ]; then rm -f "$ARM"; fi
  result rearmed
  say "REARMED: $1; no /compact was sent, so this thread is never compacted twice; this arming's baton is $dest"
}

# arm_return_baton [file]: the baton (default $BATON) back to the draft path (beside it as
# .superseded-<ts> when a newer draft is there, never over it), the record and any trailer
# removed. Sets ARM_DEST.
arm_return_baton() {
  local b="${1:-$BATON}"
  ARM_DEST="$DRAFT"
  [ -e "$ARM_DEST" ] && ARM_DEST="$DRAFT.superseded-$(date +%Y%m%dT%H%M%S)"
  if [ -n "$b" ] && [ -f "$b" ]; then mv "$b" "$ARM_DEST" || ARM_DEST="$b (the move failed)"; else ARM_DEST="nowhere (no baton file)"; fi
  rm -f "$ARM" "$TRAILER"
}

# arm_return_abandoned: AN ABANDONED ARMED BATON GOES BACK (header). The caller has established
# that no LIVE lock exists. Once the start window ends, a matching unsent baton goes back like a
# stand-down. A known-dead owner whose lock followed the publication ends the window early.
# Returns 0 and sets ABANDONED to where it went; 1 when there was nothing to put back.
ABANDONED=""
arm_return_abandoned() {
  local rp="$RUNDIR/resume-$KEY.txt" mt verdict
  ABANDONED=""
  [ -f "$rp" ] && [ -f "$ARM" ] || return 1
  mt="$(stat -c %Y "$rp" 2>/dev/null)" || return 1
  if [ $(( $(date +%s) - mt )) -lt "$ARM_START_WINDOW_S" ]; then
    [[ "$LOCK_STATE" = stale && -n "$LOCK_PID" && "$LOCK" -nt "$rp" ]] || return 1
  fi
  verdict="$(arm_py check "$ARM" "$rp" "$TARGET" 0 "" "$TRAILER")" || return 1
  case "${verdict%%$'\t'*}" in use|damaged) ;; *) return 1 ;; esac
  arm_return_baton "$rp"
  [ -f "$rp" ] && return 1
  ABANDONED="$ARM_DEST"
}

# ---- the lock and who holds it (LOCK LIVENESS in the header) ----
# proc_start <pid>: print the process's start time (field 22 of /proc/<pid>/stat); exit 1 when no
# such live process can be read. The fields are split after the LAST ')': field 2 (the command name)
# may hold spaces and parentheses. Field 3 is then the first word, so field 22 is the twentieth.
proc_start() {
  local s f
  [[ "${1:-}" =~ ^[1-9][0-9]*$ ]] || return 1
  s="$(cat "/proc/$1/stat" 2>/dev/null)" || return 1
  case "$s" in *')'*) ;; *) return 1 ;; esac
  read -r -a f <<< "${s##*)}"
  case "${f[0]:-}" in Z|X|x) return 1 ;; esac
  [[ "${f[19]:-}" =~ ^[0-9]+$ ]] || return 1
  printf '%s' "${f[19]}"
}

# lock_state: LOCK_STATE none, live or stale for $LOCK; LOCK_WHY says why in words; LOCK_PID is
# the recorded owner (empty without a readable owner file).
lock_state() {
  local pid="" st="" cur="" mt age
  LOCK_STATE=none LOCK_WHY="no lock" LOCK_PID=""
  [ -d "$LOCK" ] || return 0
  { read -r pid st _ < "$LOCK/owner"; } 2>/dev/null || true
  if [[ "$pid" =~ ^[1-9][0-9]*$ && "$st" =~ ^[0-9]+$ ]]; then
    LOCK_PID="$pid"
    cur="$(proc_start "$pid")" || cur=""
    if [ -n "$cur" ] && [ "$cur" = "$st" ]; then
      LOCK_STATE=live LOCK_WHY="held by pid $pid"
    elif [ -n "$cur" ]; then
      LOCK_STATE=stale LOCK_WHY="pid $pid now belongs to another process (started at $cur, the owner at $st)"
    else
      LOCK_STATE=stale LOCK_WHY="its owner, pid $pid, is gone"
    fi
    return 0
  fi
  mt="$(stat -c %Y "$LOCK" 2>/dev/null)" || { LOCK_STATE=none LOCK_WHY="no lock"; return 0; }
  age=$(( $(date +%s) - mt ))
  if [ "$age" -lt "$LOCK_NO_OWNER_MAX_S" ]; then
    LOCK_STATE=live LOCK_WHY="no owner file, ${age}s old (a worker from before atomic owner publication)"
  else
    LOCK_STATE=stale LOCK_WHY="no owner file, ${age}s old, past the longest run (${LOCK_NO_OWNER_MAX_S}s)"
  fi
}

# lock_publish: publish the owner and lock in one no-replace rename. The source
# must disappear because mv -n can return success when a competing lock exists.
lock_publish() {
  local st staging
  if ! st="$(proc_start "$$")"; then log "lock: cannot read the start time for pid $$"; return 1; fi
  staging="$(mktemp -d "$RUNDIR/.lock-$KEY.XXXXXX")" || return 1
  if printf '%s %s\n' "$$" "$st" > "$staging/owner" \
      && mv -Tn -- "$staging" "$LOCK" && [ ! -e "$staging" ]; then
    return 0
  fi
  rm -f -- "$staging/owner"
  rmdir -- "$staging"
  return 1
}

lock_guard_take() {
  exec 8>>"$LOCK.reclaim" || { LOCK_WHY="could not open $LOCK.reclaim"; return 1; }
  if flock -w 10 8; then return 0; fi
  exec 8>&-
  LOCK_WHY="could not take the short file lock at $LOCK.reclaim"
  return 1
}

# lock_take: publish a new worker lock after settling any abandoned baton under the same
# short flock as --tidy. A live lock always wins.
lock_take() {
  local why who aside rc=1
  lock_state
  [ "$LOCK_STATE" != live ] || return 1
  lock_guard_take || return 1
  lock_state
  if [ "$LOCK_STATE" != live ]; then
    why="$LOCK_WHY" who=""
    arm_return_abandoned && log "abandoned armed baton put back at $ABANDONED: its compactor is gone ($why); the arm record was removed"
    if [ "$LOCK_STATE" = stale ]; then
      who="a worker with no owner file"
      [ -n "$LOCK_PID" ] && who="pid $LOCK_PID"
      aside="$LOCK.stale-$$-$(date +%s%N)"
      mv -T "$LOCK" "$aside" 2>/dev/null && rm -rf "${aside:?}"
    fi
    if lock_publish; then
      [ -n "$who" ] && log "stale lock reclaimed: a stale lock from $who ($why) was reclaimed"
      rc=0
    else
      lock_state
      [ "$LOCK_STATE" = none ] && LOCK_WHY="could not publish $LOCK"
    fi
  fi
  exec 8>&-
  return "$rc"
}

arm_recovery_needed() {
  ARM_MATCHED=0
  result recovery-needed
  say "ERR_RECOVERY: $1; the baton at $BATON is kept for recovery. Check the thread before arming again"
  return 5
}

# arm_match: at worker start, is this cycle running an armed baton? The same check the gate
# makes; a record that matches but is damaged counts too (the gate stands it down).
arm_match() {
  local verdict
  verdict="$(arm_py check "$ARM" "${BATON:-}" "$TARGET" "$NO_RESUME" "${RESUME_TEXT:+inline}" "$TRAILER")" || verdict=""
  case "${verdict%%$'\t'*}" in
    use|damaged) ARM_MATCHED=1 ;;
    # Return its 5 here: the RE-FIRE block below ends in an if, which would turn it into 0 and let
    # a replacement worker go on to T3 (with the server down it then reported t3-api-error, not
    # recovery-needed, so the agent was told the pause did not happen).
    recovery) arm_recovery_needed "${verdict#*$'\t'}"; return ;;
  esac
  # This cycle's arming, for every later look (RE-FIRE) and for the stand-down record.
  if [ "${verdict%%$'\t'*}" = use ]; then
    ARM_AT="${verdict#*armed_at=}"; ARM_AT="${ARM_AT%% *}"
    ARM_SHA="$(sha256sum < "$BATON" 2>/dev/null | cut -d' ' -f1)"
  fi
}

# arm_release_unsent: called on every way out of the worker. An armed cycle that ends before
# /compact could have reached T3, and was not already stood down, puts its baton back (header: AN ARMED CYCLE
# THAT ENDS BEFORE /compact WAS ACCEPTED). The status file is left as the failure wrote it.
arm_release_unsent() {
  [ "$ARM_MATCHED" -eq 1 ] && [ "$COMPACT_MAY_HAVE_SENT" -eq 0 ] && [ -z "$ARM_DONE" ] && [ "$ARM_RELEASED" -eq 0 ] || return 0
  ARM_RELEASED=1
  arm_return_baton
  say "armed baton released: the cycle ended before /compact was accepted; the baton is back at $ARM_DEST and nothing is armed"
}

# arm_gate: one look for an armed cycle (stand down, wait, or write the trailer). Returns 0 to go
# on (ARMED or the record ignored; a non-empty ARM_DONE means the cycle stood down and is over; a
# non-empty ARM_WAIT means look again once the thread is idle, RE-FIRE) or the exit of a failed thread
# read, through t3_read_fail like every read before anything is sent. A go sets REFIRE_NOTICE and
# REFIRE_SEEN when notification turns ran after the arming.
arm_gate() {
  local verdict kind what tf out rc k v
  ARM_WAIT="" REFIRE_NOTICE="" REFIRE_SEEN=""
  # A later look drops this cycle's own trailer first: check's rule about a trailer newer than the
  # record is for a cycle from before the dispatch marker, never this cycle's earlier look.
  [ "$ARMED" -eq 1 ] && rm -f "$TRAILER"
  verdict="$(arm_py check "$ARM" "${BATON:-}" "$TARGET" "$NO_RESUME" "${RESUME_TEXT:+inline}" "$TRAILER" "$ARM_AT")" \
    || verdict="damaged"$'\t'"the arm record check could not run"
  kind="${verdict%%$'\t'*}"; what="${verdict#*$'\t'}"
  case "$kind" in
    ignore)
      # A cycle that started armed never falls back to the plain cycle: its record changed under it.
      if [ "$ARM_MATCHED" -eq 1 ]; then arm_rearmed "the arm record no longer matches this cycle ($what)"; return 0; fi
      log "arm record $ARM ignored: $what; running the plain cycle"; return 0 ;;
    rearmed) arm_rearmed "$what"; return 0 ;;
    use)
      if [ "$ARMED" -eq 0 ]; then ARMED=1; log "armed by rest-stop: $what"
      else log "look $((LOOK + 1)): the arm record is still this cycle's ($what)"; fi ;;
    recovery) arm_recovery_needed "$what"; return $? ;;
    *)      arm_stand_down arm-invalid "the arm record cannot be used ($what)"; return 0 ;;
  esac
  tf="$(mktemp "$RUNDIR/.thread-$KEY.XXXXXX")" || { arm_stand_down arm-invalid "no scratch file for the thread read"; return 0; }
  t3_thread_retry >"$tf"; rc=$?
  if [ "$rc" -ne 0 ]; then rm -f "$tf"; t3_read_fail "reading thread $T3_THREAD for the arm check" "$rc" "nothing was sent"; return $?; fi
  rm -f "$TRAILER"   # a trailer left by an earlier failed cycle is never sent
  out="$(arm_py gate "$ARM" "$tf" "$TRAILER" "$ASKS_BIN" "$SCAN_BIN" "$T3_THREAD" 2>>"$LOG")"; rc=$?
  rm -f "$tf"
  if [ "$rc" -eq 6 ]; then t3_read_fail "reading thread $T3_THREAD for the arm check" 6 "nothing was sent"; return $?; fi
  if [ "$rc" -ne 0 ]; then arm_stand_down arm-invalid "the arm check failed (exit $rc, see the log)"; return 0; fi
  kind="" what=""
  while IFS=$'\t' read -r k v; do
    case "$k" in
      superseded|wait|go) kind="$k" what="$v" ;;
      notice) REFIRE_NOTICE="$v" ;;
      seen)   REFIRE_SEEN="$v" ;;
    esac
  done <<< "$out"
  case "$kind" in
    superseded) arm_stand_down superseded "$what"; return 0 ;;
    wait)       ARM_WAIT="$what"; log "arm check: not yet: $what"; return 0 ;;
    go)         log "arm check passed: $what"; [ -z "$REFIRE_NOTICE" ] || log "arm check: the resume opens with: $REFIRE_NOTICE"; return 0 ;;
    *)          arm_stand_down arm-invalid "the arm check gave no verdict (see the log)"; return 0 ;;
  esac
}

# refire_time_left: may this armed cycle keep waiting (RE-FIRE)? The whole wait stays within
# REFIRE_MAX_S of the worker's first idle wait. refire_left: may it also take another look (at most
# REFIRE_LOOKS after the first)?
refire_time_left() {
  [ "$ARM_MATCHED" -eq 1 ] && [ "$(date +%s)" -lt "$REFIRE_DEADLINE" ]
}
refire_left() {
  refire_time_left && [ "$LOOK" -lt "$REFIRE_LOOKS" ]
}

# refire_again <why> [busy]: count a look (not for a thread that was only still busy), size the next
# idle wait (--idle-timeout, never past the deadline), say so, and leave the state file rest-stop arm
# reads while this cycle waits.
refire_again() {
  local left
  [ "${2:-}" = busy ] || LOOK=$((LOOK + 1))
  left=$(( REFIRE_DEADLINE - $(date +%s) ))
  ITIMEOUT="$IDLE_TIMEOUT"; [ "$left" -lt "$ITIMEOUT" ] && ITIMEOUT="$left"
  [ "$ITIMEOUT" -ge 1 ] || ITIMEOUT=1
  say "REFIRE: $1; the arming stands: waiting for the thread to go idle again, then look $((LOOK + 1)) (at most $((REFIRE_LOOKS + 1)); wait at most ${ITIMEOUT}s; the cycle gives up at $(date -u -d "@$REFIRE_DEADLINE" +%H:%M:%S) UTC)"
  arm_py refire-state "$REFIRE_STATE" "$TARGET" "$ARM_AT" "$((LOOK + 1))" "$((REFIRE_LOOKS + 1))" \
    "$(date -u -d "@$REFIRE_DEADLINE" +%Y-%m-%dT%H:%M:%SZ)" "$1" "$LOG" 2>>"$LOG" \
    || log "the re-fire state file $REFIRE_STATE could not be written (rest-stop arm will not explain its refusal)"
}

# refire_exhausted <why>: the last look found the thread still not clean; stand down (RE-FIRE).
refire_exhausted() {
  arm_stand_down refire-exhausted "the thread did not settle for a clean compaction in $((LOOK + 1)) looks over $(( $(date +%s) - REFIRE_DEADLINE + REFIRE_MAX_S ))s (the last: $1)" "STOOD DOWN"
}

# arm_standdown_note: STAND-DOWN NOTICE (header). On the way out of an armed cycle that compacted
# nothing it can vouch for (every result but ok, ok-*, and rearmed), write the record the
# rest-stop-notice hook surfaces to the thread's next turn, once. A record that cannot be written is a
# log line: the cycle's own result stands.
arm_standdown_note() {
  local baton
  [ "$ARM_MATCHED" -eq 1 ] || [ "$ARMED" -eq 1 ] || return 0
  case "$RESULT_WORD" in ""|ok|ok-*|rearmed) return 0 ;; esac
  baton="${ARM_DEST:-$BATON}"
  arm_py standdown "$STANDDOWN" "$TARGET" "$ARM_AT" "$RESULT_WORD" "${LAST_ERR:-the cycle ended with result $RESULT_WORD}" \
    "$baton" "$LOG" "$COMPACT_MAY_HAVE_SENT" "${LAST_MID:-}" 2>>"$LOG" && log "stand-down record written: $STANDDOWN" \
    || log "the stand-down record $STANDDOWN could not be written; this stand-down reaches the thread only through this log"
}

# t3_wait_idle <seconds>: step (1). 0 when activeTurnId is null and STAYS null for T3_CONFIRM
# polls in a row, 1 when the thread is still busy at the deadline, any other code a failed read
# (already recorded through t3_read_fail; never 1).
t3_wait_idle() {
  local deadline idle=0 poll rc
  deadline=$(( $(date +%s) + $1 ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    poll="$(t3_poll_retry)"; rc=$?
    if [ "$rc" -ne 0 ]; then t3_read_fail "waiting for thread $T3_THREAD to go idle" "$rc" "nothing was sent"; return $?; fi
    poll_fields "$poll"
    if [ "$P_ATID" = "null" ]; then idle=$((idle+1)); else idle=0; fi
    [ "$idle" -ge "$T3_CONFIRM" ] && return 0
    sleep "$T3_POLL"
  done
  return 1
}

# arm_done_exit: the exit for a cycle its look stood down. superseded and rearmed are designed
# outcomes (exit 0); an unusable record or a wait that never settled is a defect (exit 5).
arm_done_exit() {
  case "$ARM_DONE" in superseded|rearmed) return 0 ;; esac
  return 5
}

# The full worker cycle. Sets the STATUS via result() and returns an exit code
# on the script's scale (0 ok, 3 target gone, 5 compact or dispatch failed, 6 T3 API unusable).
t3_worker_cycle() {
  local rc has
  t3_resolve; rc=$?
  if [ "$rc" -ne 0 ]; then t3_read_fail "resolving '$TARGET' to a T3 thread" "$rc" "nothing was sent"; return $?; fi
  has="$(t3_session_present)"; rc=$?
  if [ "$rc" -ne 0 ]; then t3_read_fail "reading the session of thread $T3_THREAD" "$rc" "nothing was sent"; return $?; fi
  if [ "$has" != "yes" ]; then
    result no-claude; say "ERR_NO_CLAUDE: thread has no live provider session, refusing to dispatch into it"
    return 3
  fi

  # (1) Wait for idle: activeTurnId null and STAYS null for T3_CONFIRM polls, bounded
  # by --idle-timeout. If still busy, abort without dispatching.
  # This deliberately does NOT adopt T3 V2's idleVerdict (lib/t3_api_v2.py idle_verdict).
  # That verdict reads a queued run in the thread's /bounded projection and any
  # pendingBackgroundTasks as busy, which is right for settle and archive and wrong here,
  # for two reasons. (a) A queue held behind a failed or stopped run does not delay a
  # /compact: a later /compact started and completed at once while an earlier run stayed
  # queued (probe a32, a45, recorded against a scratch 0.1.0 server), so refusing on a held
  # queue only blocks a compaction that would have worked. (b) A thread watching a PR carries
  # a 'monitor' background task for as long as the watch lasts (idle_verdict's docstring
  # names this case), so the verdict would call it busy and its compaction would never run.
  # The probe did not exercise a PR-watch monitor, so (b) rests on idle_verdict, not on a
  # recorded exchange.
  #
  # An ARMED cycle loops over (1), its look at the thread and the dispatch (RE-FIRE in the
  # header): a run the owner did not start makes it wait for idle and look again, at most
  # REFIRE_LOOKS more times within REFIRE_MAX_S. A plain cycle goes through once, as before.
  local atid lerr mid evidence cdeadline ok=0 noop=0 busy_after=0
  local -a compact_args
  REFIRE_DEADLINE=$(( $(date +%s) + REFIRE_MAX_S )) ITIMEOUT="$IDLE_TIMEOUT"
  while :; do
    t3_wait_idle "$ITIMEOUT"; rc=$?
    [ "$rc" -le 1 ] || return "$rc"   # a failed read, already recorded
    if [ "$rc" -eq 1 ]; then
      # Still busy. An armed cycle that may look again reads the thread: the owner's input stands it
      # down now; anything else (a wake still running, or the armed turn itself) is waited out.
      if refire_time_left; then
        arm_gate; rc=$?
        [ "$rc" -eq 0 ] || return "$rc"
        if [ -n "$ARM_DONE" ]; then arm_done_exit; return $?; fi
        refire_again "the thread was still busy after ${ITIMEOUT}s (activeTurnId=${P_ATID:-?})${ARM_WAIT:+: $ARM_WAIT}" busy
        continue
      fi
      # Never dispatch /compact into a busy thread. Over the API a queued turn is
      # invisible, so the gap between the running turn ending and a queued /compact
      # starting would read as "compaction done" and fire the resume early. Only a
      # confirmed-idle thread is compacted; otherwise abort untouched.
      result busy; say "ERR_BUSY: target still active after ${ITIMEOUT}s (activeTurnId=${P_ATID:-?} session.status=${P_STATUS:-unknown}); not dispatching /compact"; return 5
    fi
    # (1b) Armed by rest-stop: stand down, wait, or write the trailer, before anything is sent. With
    # no arm record (and a cycle that did not start armed) this block is skipped: the plain cycle.
    if [ "$ARM_MATCHED" -eq 1 ] || [ -f "$ARM" ]; then
      arm_gate; rc=$?
      [ "$rc" -eq 0 ] || return "$rc"
      if [ -n "$ARM_DONE" ]; then arm_done_exit; return $?; fi
      if [ -n "$ARM_WAIT" ]; then
        if refire_left; then refire_again "$ARM_WAIT"; continue; fi
        refire_exhausted "$ARM_WAIT"; return 5
      fi
    fi
    say "target idle: requesting native compaction"

    # T3 recognizes ONLY bare /compact. Arguments become ordinary model input.
    # Preservation instructions belong in the synthesis/baton, not this command.
    compact_args=("$T3_THREAD")
    if [ "$ARMED" -eq 1 ]; then
      # shellcheck disable=SC2086  # REFIRE_SEEN is a space-separated list of run ids (no spaces in an id)
      if ! arm_py mark-dispatch "$ARM" $REFIRE_SEEN 2>>"$LOG"; then
        arm_stand_down arm-invalid "the arm record could not be marked for dispatch (see the log)"
        return 5
      fi
      compact_args+=(--arm-record "$ARM")
      # A signal or lost reply during dispatch can leave T3 with the request.
      # Clear the marker only on a definite no-send result.
      COMPACT_MAY_HAVE_SENT=1
    fi
    mid="$(t3api compact "${compact_args[@]}")"; rc=$?
    if [ "$ARMED" -eq 1 ]; then
      case "$rc" in
        9)
          # The dispatch recheck refused: nothing was sent. "retry: " is a run the owner did not
          # start (still active, or not yet in the resume notice): look again (RE-FIRE). Anything
          # else is a stand-down, as before.
          COMPACT_MAY_HAVE_SENT=0
          case "$mid" in
            "retry: "*)
              if ! arm_py unmark-dispatch "$ARM" 2>>"$LOG"; then
                arm_stand_down arm-invalid "the dispatch recheck asked to look again, and the arm record could not be unmarked (see the log)"
                return 5
              fi
              if refire_left; then refire_again "the dispatch recheck: ${mid#retry: }"; continue; fi
              refire_exhausted "the dispatch recheck: ${mid#retry: }"; return 5 ;;
          esac
          arm_stand_down superseded "${mid:-the final dispatch check found the thread busy}"; return 0 ;;
        2|3|5|7|8|10|11|12) COMPACT_MAY_HAVE_SENT=0 ;;
      esac
    fi
    break
  done
  [ "$rc" -eq 0 ] && [ -z "$mid" ] && rc=6   # accepted but no message id to verify against
  if [ "$rc" -ne 0 ]; then
    local consequence="no resume"
    [ "$COMPACT_MAY_HAVE_SENT" -eq 0 ] || consequence="no resume; the baton is kept for recovery"
    t3_write_fail "native /compact request" "$rc" "$consequence"; return $?
  fi
  LAST_MID="$mid"
  log "native compact requested messageId=$mid"
  cdeadline=$(( $(date +%s) + TIMEOUT ))
  while [ "$(date +%s)" -lt "$cdeadline" ]; do
    evidence="$(t3_status_retry "$mid")"; rc=$?
    if [ "$rc" -ne 0 ]; then
      result compact-error
      say "ERR_COMPACT: cannot verify request $mid: t3-api.sh exit $rc ($(t3_rc_reason "$rc")); no resume. The request was already sent, so the thread may be compacting or compacted: check it"
      return 5
    fi
    LAST_EVIDENCE="${evidence:0:60}"
    case "$evidence" in
      pending) : ;;
      failed)
        result compact-error; say "ERR_COMPACT: provider rejected request $mid; no resume"; return 5 ;;
      completed|nothing-to-compact)
        # A native compact need not set activeTurnId at all. Its matching completion
        # evidence is required; an old event or an ordinary reply can never satisfy it.
        # nothing-to-compact is the V2 finished no-op (see NOTHING TO COMPACT above).
        if [ "$evidence" = "nothing-to-compact" ]; then
          noop=1
          say "nothing to compact: T3 says the thread has no conversation yet (request $mid); nothing was compacted, and the resume is still sent so the thread continues"
        fi
        # One thread read, for two things and nothing else: refuse the resume when the session
        # recorded an error, and log whether the thread is busy again. This answer is the proof
        # (see COMPLETED MEANS DONE); an idle thread is NOT required, because a thread with
        # background work is woken seconds after its compaction and may stay busy for the rest
        # of --timeout, and the resume queues behind that run.
        poll="$(t3_poll_retry)"; rc=$?
        if [ "$rc" -ne 0 ]; then t3_read_fail "reading thread $T3_THREAD after the compact request" "$rc" "no resume"; return $?; fi
        poll_fields "$poll"; atid="$P_ATID"; lerr="$P_LERR"
        if [ -n "$lerr" ]; then
          # The refusal itself is the thread's lastError after a nothing-to-compact answer, and only
          # that exact text is expected there: any other session error still blocks the resume.
          if [ "$evidence" != "nothing-to-compact" ] || [ "$lerr" != "$EMPTY_COMPACT_TEXT" ]; then
            result compact-error; say "ERR_COMPACT: session error after compaction (lastError: $lerr); no resume"; return 5
          fi
        fi
        [ "$atid" = "null" ] || busy_after=1
        ok=1; break ;;
      *)
        # Unknown answer (a newer t3-api.sh, a damaged helper): fail now, do not poll it to the timeout.
        result compact-error; say "ERR_COMPACT: compact-status answered '${evidence:0:60}' for request $mid, which this script does not know; no resume"; return 5 ;;
    esac
    sleep "$T3_POLL"
  done
  if [ "$ok" -ne 1 ]; then
    # Still pending at the deadline: say what the thread was doing (the status word alone cannot).
    poll="$(t3_poll_retry)" && poll_fields "$poll"
    result timeout; say "ERR_TIMEOUT: no completed compaction for request $mid within ${TIMEOUT}s (last compact-status: ${LAST_EVIDENCE:-none}; thread: activeTurnId=${P_ATID:-unread} session.status=${P_STATUS:-unknown}); no resume"
    return 5
  fi
  if [ "$noop" -eq 1 ]; then
    if [ "$busy_after" -eq 1 ]; then say "no compaction needed (the thread is busy again: activeTurnId=$P_ATID session.status=${P_STATUS:-unknown}) messageId=$mid"
    else say "no compaction needed, thread idle messageId=$mid"; fi
  else
    say "native compaction verified messageId=$mid"
    [ "$busy_after" -eq 1 ] && say "thread busy again after the compaction (activeTurnId=$P_ATID session.status=${P_STATUS:-unknown}), as a thread with background work is: the compaction is done, so the resume is sent now and queues behind the active run"
  fi

  # (4) Resume unless --no-resume. Precedence: inline --resume text, then baton
  # file, then the default continuation nudge.
  if [ "$NO_RESUME" -eq 1 ]; then result ok-no-resume; say "done (no resume)"; return 0; fi
  local msg
  if [ -n "$RESUME_TEXT" ]; then
    msg="$RESUME_TEXT"
  elif [ -n "$BATON" ] && [ -f "$BATON" ]; then
    msg=""
    if [ "$ARMED" -eq 1 ]; then
      # The armed resume: baton body plus the trailer, capped. A compose failure never blocks
      # the resume of a verified compaction: the baton goes out alone and the log says so.
      msg="$(arm_py compose "$BATON" "$TRAILER" "$REFIRE_NOTICE" 2>>"$LOG")" || { log "trailer compose failed; sending the baton alone"; msg=""; }
    fi
    [ -n "$msg" ] || msg="$(cat "$BATON")"
  else
    msg="Continue the standing work. Read the freshest durable anchor (SESSION_HANDOFF.md / handoff baton) and the task list, then execute NEXT ACTION. This is a continuation of one body of work, not a new session."
  fi
  t3api send "$T3_THREAD" "$msg" >/dev/null; rc=$?
  if [ "$rc" -ne 0 ]; then t3_write_fail "resume dispatch" "$rc" "the baton is kept, no resume was recorded"; return $?; fi
  [ -n "$BATON" ] && [ -f "$BATON" ] && mv "$BATON" "$BATON.sent-$(date +%Y%m%dT%H%M%S)"
  # The .prev draft is the one an earlier rest-stop prep set aside; once this baton is sent it is only clutter.
  # An older stand-down record is stale once this thread is compacted and resumed (STAND-DOWN NOTICE).
  if [ "$ARMED" -eq 1 ]; then rm -f "$ARM" "$TRAILER" "$DRAFT.prev" "$STANDDOWN"; log "arm record and trailer removed after the dispatch"; fi
  if [ "$noop" -eq 1 ]; then result ok-nothing-to-compact; else result ok; fi
  say "resume dispatched: cycle complete"
  return 0
}

# ---------------- tidy (LOCK LIVENESS in the header) ----------------
# File work only. rest-stop prep and arm run it before they act.
if [ "$TIDY" -eq 1 ]; then
  lock_state
  if [ "$LOCK_STATE" = live ] || [ ! -f "$RUNDIR/resume-$KEY.txt" ] || [ ! -f "$ARM" ]; then
    printf 'lock %s %s\n' "$LOCK_STATE" "$LOCK_WHY"
    exit 0
  fi
  lock_guard_take || { printf '%s\n' "$LOCK_WHY" >&2; exit 4; }
  lock_state
  printf 'lock %s %s\n' "$LOCK_STATE" "$LOCK_WHY"
  if [ "$LOCK_STATE" != live ] && arm_return_abandoned; then printf 'returned %s\n' "$ABANDONED"; fi
  exec 8>&-
  exit 0
fi

# ---------------- spawner ----------------
if [ "$WORKER" -eq 0 ]; then
  t3_resolve; rc=$?
  if [ "$rc" -ne 0 ]; then
    t3_read_err "resolving '$TARGET' to a T3 thread" "$rc" "no compactor was spawned"
    echo "$T3_ERR_LINE" >&2; exit "$T3_ERR_EXIT"
  fi
  # Only a LIVE lock refuses; the worker reclaims a STALE one (LOCK LIVENESS in the header).
  lock_state
  if [ "$LOCK_STATE" = live ]; then
    echo "ERR_LOCK: a compactor for '$TARGET' is already running ($LOCK, $LOCK_WHY)" >&2; exit 4
  fi
  [ "$LOCK_STATE" = stale ] && echo "note: a stale lock is left at $LOCK ($LOCK_WHY); the worker reclaims it"
  SELF="$(readlink -f "$0")"
  CMD="$(printf '%q --worker --backend t3 --target %q --grace %q --idle-timeout %q --timeout %q' "$SELF" "$TARGET" "$GRACE" "$IDLE_TIMEOUT" "$TIMEOUT")"
  [ -n "$BATON" ]       && CMD="$CMD $(printf -- '--baton %q' "$BATON")"
  [ -n "$RESUME_TEXT" ] && CMD="$CMD $(printf -- '--resume %q' "$RESUME_TEXT")"
  [ "$NO_RESUME" -eq 1 ] && CMD="$CMD --no-resume"
  # setsid so the worker outlives the caller's turn ending; it holds its own lock
  # and self-cleans via finish(). Its output goes to the log.
  # Its own systemd scope as well: setsid leaves the session, not the cgroup. T3 runs
  # each Claude process in a transient scope and stops that scope when it recycles an
  # idle session (an account switch does this), and stopping a scope kills every
  # process in it. In one afternoon that killed three armed compactors in their
  # grace window (result=aborted, to the second of "Stopping t3code-claude-*.scope").
  # CC_CYCLE_OWN_SCOPE=0 turns this off; without a user systemd it falls back to setsid.
  LAUNCH=(setsid)
  if [ "${CC_CYCLE_OWN_SCOPE:-1}" != 0 ] && command -v systemd-run >/dev/null 2>&1 \
     && systemctl --user show-environment >/dev/null 2>&1; then
    LAUNCH=(systemd-run --user --scope --quiet --collect --description "compact-cycle worker for $TARGET" -- setsid)
  fi
  if [ "${CC_CYCLE_WAIT_FOR_START:-0}" = 1 ]; then
    # A successful background launch alone says nothing about setsid or the lock.
    # rest-stop leaves the context backstop suppressed only after the worker acks.
    if ! IFS= read -r -t 10 CSESS < <("${LAUNCH[@]}" bash -c "$CMD --report-ready" </dev/null 2>>"$LOG"); then
      say "ERR_START: armed compactor did not acknowledge startup (see $LOG)"
      exit 5
    fi
  else
    "${LAUNCH[@]}" bash -c "$CMD" </dev/null >>"$LOG" 2>&1 &
    disown 2>/dev/null || true
    CSESS="detached-pid-$!"
  fi
  echo "OK compactor spawned session=$CSESS backend=t3 target=$TARGET grace=${GRACE}s log=$RUNDIR/$KEY-*.log"
  echo "   (caller: END YOUR TURN NOW; worker waits for idle, compacts, resumes unless --no-resume)"
  exit 0
fi

# ---------------- worker ----------------
if [ "$REPORT_READY" -eq 1 ]; then exec 3>&1 >>"$LOG" || exit 5; fi
lock_take || { say "ERR_LOCK: lock held, exiting ($LOCK_WHY)"; exit 4; }
finish() { arm_release_unsent; arm_standdown_note; rm -f "$REFIRE_STATE"; rm -rf "$LOCK"; }
trap finish EXIT
# Operator abort = killing the compactor process -> SIGHUP/TERM. Without these
# traps the EXIT trap never runs on signal death and the lock leaks. SIGKILL runs
# no trap at all: the owner file is what lets the next worker reclaim the lock.
# EXIT alone removes the lock. A second removal could erase a replacement's lock.
trap 'result aborted; exit 1' HUP INT TERM
# Another process may have put the baton back between launch and taking the file lock.
# A missing canonical baton must never become an ordinary compaction.
if [ -n "$BATON" ] && [ ! -e "$BATON" ] \
   && [ "$(readlink -m "$BATON")" = "$(readlink -m "$RUNDIR/resume-$KEY.txt")" ]; then
  if [ -n "$ABANDONED" ]; then
    result abandoned
    say "ERR_ABANDONED: the armed baton $BATON was left by a compactor that is gone; it is back at $ABANDONED and nothing was sent. Re-arm with rest-stop arm"
  else
    result baton-missing
    say "ERR_BATON: $BATON is missing; nothing was sent. Check the draft before arming again"
  fi
  exit 5
fi

say "compact-cycle worker start target=$TARGET grace=${GRACE}s idle-timeout=${IDLE_TIMEOUT}s timeout=${TIMEOUT}s baton=${BATON:-none} no-resume=$NO_RESUME"
if [ -f "$ARM" ]; then arm_match || exit $?; fi
if [ "$REPORT_READY" -eq 1 ]; then
  [ "$ARM_MATCHED" -eq 1 ] || { say "ERR_START: the worker could not match the published arm record"; exit 5; }
  # If the launcher has timed out, the pipe is closed. Exit through the cleanup
  # trap before attempting any T3 action.
  (trap '' PIPE; printf 'detached-pid-%s\n' "$$" >&3) || exit 5
  exec 3>&-
fi
sleep "$GRACE"

t3_worker_cycle; e=$?
exit "$e"
