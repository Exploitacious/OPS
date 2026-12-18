#!/usr/bin/env python3
"""Behavior tests for bin/rest-stop: identity, paths, prep and arm.

Every foreman thread compacts through this command unattended, so the failures that matter
are the quiet ones: a draft that silences the 92% block because it was written to the armed
path, an arming that goes through over an unreviewed message or a dirty worktree, an armed
baton left behind when the compactor never started, and an arm record the worker cannot
match. The card tool is a stub that honors its documented arguments, exit codes
and JSON keys; T3 is a fake t3-api.sh (the T3_API seam); the compactor is a recording stub,
except in the end to end case, which runs the real compact-cycle.sh worker inline against
the fake. Every path is under a temp dir (HOME, OPS_STATE_DIR, CC_CYCLE_RUNDIR); no test
reads ~/.local/state, ~/.claude-compact-cycle or a real thread.

compact-cycle.sh RE-FIRE and STAND-DOWN NOTICE: prep prints and consumes the
stand-down record an armed cycle leaves, arm explains a refusal while an armed cycle waits to look
again, a successful arm clears an unread record, the end to end case compacts over a pull request
watch wake with the notice line, and RestStopNoticeHookTest drives hooks/rest-stop-notice.sh.
"""
import os, runpy; runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "sandbox_guard.py"))["require"]()

import datetime
import hashlib
import json
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent
REST_STOP = BIN / "rest-stop"
NOTICE_HOOK = BIN.parent / "hooks" / "rest-stop-notice.sh"
CYCLE = BIN / "compact-cycle.sh"
ASKS = BIN / "asks"
TID = "aaaaaaaa-1111-4111-8111-111111111111"
KEY = TID  # a uuid survives compact-cycle's key transform unchanged
NOW = datetime.datetime(2026, 12, 2, 15, 0, 0, tzinfo=datetime.timezone.utc)
RUN = "run:thread:%s:ordinal:7" % TID


def iso(d):
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


CARD_STUB = r'''#!/usr/bin/env python3
# card stub: records each call, answers from the CARD_STUB_* environment.
import json, os, sys
args = sys.argv[1:]
with open(os.environ["CARD_STUB_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
sub = args[0] if args else ""
rc = int(os.environ.get("CARD_STUB_RC_" + sub.replace("-", "_"), "0"))
if rc:
    print("card stub: %s failing with %d" % (sub, rc), file=sys.stderr)
    sys.exit(rc)
if sub == "init":
    print("card: exists")
elif sub == "check":
    print(os.environ.get("CARD_STUB_CHECK", '{"ok": true, "unreviewed": 0, "problems": [], "notes": []}'))
elif sub == "messages":
    print(os.environ.get("CARD_STUB_MESSAGES", '{"messages": [], "more": 0, "history_gap": false}'))
elif sub == "show":
    print(os.environ.get("CARD_STUB_LINE", "Mission: ship it | Done when: merged | Open: 2 (1 waiting on you)"))
else:
    sys.exit(2)
'''

# A fake t3-api.sh with enough of the surface for rest-stop's thread read and, in the end to
# end case, the whole compact-cycle.sh worker. FAKE_THREAD_JSON is what `thread` prints.
FAKE_T3 = r'''#!/usr/bin/env bash
sub="${1:-}"; shift || true
printf '%s %s\n' "$sub" "${1:-}" >> "$FAKE_DIR/t3.log"
rcv="FAKE_RC_$(printf '%s' "$sub" | tr '-' '_')"; rc="${!rcv:-0}"
[ "$rc" = 0 ] || { echo "fake t3-api: $sub failing with $rc" >&2; exit "$rc"; }
case "$sub" in
  thread)         cat "$FAKE_THREAD_JSON" ;;
  active-turn)    echo null ;;
  snapshot)       printf '{"threads":[{"id":"%s","session":{"status":"idle","activeTurnId":null,"lastError":null}}]}\n' "$FAKE_TID" ;;
  compact)        [ -f "$FAKE_TRAILER" ] && cp "$FAKE_TRAILER" "$FAKE_DIR/trailer-at-compact"; echo fake-compact-mid ;;
  compact-status) echo completed ;;
  send)           n=$(ls "$FAKE_DIR" | grep -c '^send\.'); printf '%s' "$2" > "$FAKE_DIR/send.$n"; echo '{"sequence":1}' ;;
  *)              echo "fake t3-api: unhandled $sub" >&2; exit 2 ;;
esac
'''

CYCLE_STUB = r'''#!/usr/bin/env bash
# compactor stub: records its arguments and what was on disk when it started.
rd="$CC_CYCLE_RUNDIR"; k="$STUB_KEY"
{
  printf 'args'; printf ' %s' "$@"; printf '\n'
  [ -f "$rd/arm-$k.json" ] && echo "arm=present" || echo "arm=absent"
  [ -f "$rd/resume-$k.txt" ] && echo "resume=present" || echo "resume=absent"
  [ -f "$rd/baton-draft-$k.txt" ] && echo "draft=present" || echo "draft=absent"
} > "$STUB_CYCLE_LOG"
if [ "${STUB_CYCLE_RC:-0}" = 0 ]; then
  echo "OK compactor spawned session=detached-pid-1 backend=t3 target=$4"
else
  echo "ERR_T3API: resolving '$4' to a T3 thread failed: t3-api.sh exit 4 (stub)" >&2
fi
exit "${STUB_CYCLE_RC:-0}"
'''

# The end to end compactor: the real compact-cycle.sh worker, inline, with no grace. It exits 0 and
# keeps the worker's own exit in worker-rc: in real use rest-stop arm sees only the spawner's
# acknowledgement, never how the detached worker ended (a stand-down exits 5).
CYCLE_INLINE = r'''#!/usr/bin/env bash
"$REAL_CYCLE" --worker "$@" --grace 0 --idle-timeout 20 --timeout 15 >/dev/null 2>&1
echo "$?" > "$FAKE_DIR/worker-rc"
exit 0
'''


def thread_doc(active=RUN, messages=None, runs=None, pending_input=False):
    return {"thread": {
        "id": TID,
        "session": {"status": "running" if active else "idle", "activeTurnId": active},
        "latestTurn": {"turnId": RUN, "state": "running" if active else "completed"},
        "hasPendingUserInput": pending_input,
        "messages": messages or [],
        "runs": runs or [],
    }, "page": {"hasMoreHistory": False}}


def write_exec(path, text):
    path.write_text(text)
    path.chmod(0o700)


class RestStopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rest-stop-test.")
        self.addCleanup(self.tmp.cleanup)
        r = self.root = Path(self.tmp.name)
        self.state, self.rd, self.home, self.cwd = r / "state", r / "rundir", r / "home", r / "work"
        for d in (self.state, self.rd, self.home, self.cwd):
            d.mkdir()
        self.fake = r / "fake"
        self.fake.mkdir()
        write_exec(r / "card", CARD_STUB)
        write_exec(r / "t3-api.sh", FAKE_T3)
        write_exec(r / "cycle-stub", CYCLE_STUB)
        write_exec(r / "cycle-inline", CYCLE_INLINE)
        self.thread_json = r / "thread.json"
        self.set_thread(thread_doc())
        self.card_log = r / "card.log"
        self.cycle_log = r / "cycle.log"
        drop = ("T3CODE_THREAD_ID", "CARD_THREAD", "CC_THREAD_CARD", "ASKS_THREAD", "T3_API", "OPS_T3_BASE",
                "OPS_T3_TOKEN_FILE", "REST_STOP_CARD", "REST_STOP_COMPACT_CYCLE", "REST_STOP_NOW")
        self.env = {k: v for k, v in os.environ.items() if k not in drop}
        self.env.update(
            HOME=str(self.home), OPS_STATE_DIR=str(self.state), CC_CYCLE_RUNDIR=str(self.rd),
            CARD_THREAD=TID, OPS_LANE_CLASS="foreman", PYTHONDONTWRITEBYTECODE="1",
            REST_STOP_CARD=str(r / "card"), CARD_STUB_LOG=str(self.card_log),
            T3_API=str(r / "t3-api.sh"), FAKE_DIR=str(self.fake), FAKE_THREAD_JSON=str(self.thread_json),
            FAKE_TID=TID, FAKE_TRAILER=str(self.rd / ("trailer-%s.txt" % KEY)),
            REST_STOP_COMPACT_CYCLE=str(r / "cycle-stub"), STUB_CYCLE_LOG=str(self.cycle_log), STUB_KEY=KEY,
            REST_STOP_NOW=iso(NOW), OPS_T3_TOKEN_FILE=str(r / "no-token"),
            # A route to nowhere: if any seam leaked, a real t3-api.sh would fail here, not reach T3.
            OPS_T3_BASE="http://127.0.0.1:9",
        )
        self.draft = self.rd / ("baton-draft-%s.txt" % KEY)
        self.resume = self.rd / ("resume-%s.txt" % KEY)
        self.arm = self.rd / ("arm-%s.json" % KEY)

    # --- helpers --------------------------------------------------------------

    def set_thread(self, doc):
        self.thread_json.write_text(json.dumps(doc))

    def rest_stop(self, *args, env=None, cwd=None):
        return subprocess.run([sys.executable, str(REST_STOP), *args], capture_output=True, text=True,
                              env=env or self.env, cwd=str(cwd or self.cwd), timeout=120)

    def card_calls(self):
        if not self.card_log.exists():
            return []
        return [json.loads(l) for l in self.card_log.read_text().splitlines() if l.strip()]

    def write_draft(self, made=NOW, now_text="editing rest-stop; next run the suite", expect="the suite green",
                    in_flight="nothing", thread=TID, extra="", header=True):
        lines = []
        if header:
            lines.append("# baton draft %s thread %s" % (iso(made), thread))
        lines += ["MISSION    ship the rest stop  [on mission]", "NOW        %s" % now_text,
                  "EXPECT     %s" % expect, "IN FLIGHT  %s" % in_flight, "CARD       /x/card.json"]
        text = "\n".join(lines) + "\n" + extra
        self.draft.write_text(text)
        return text

    def arm_ok(self, *extra, **kw):
        return self.rest_stop("arm", "--confirm-arming", "no question open outside the register", *extra, **kw)

    def assert_not_armed(self, p, draft_text=None):
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("REFUSED: ", p.stdout)
        self.assertIn("nothing armed", p.stdout)
        self.assertFalse(self.resume.exists(), "a refused arm must not create resume-<key>.txt")
        self.assertFalse(self.arm.exists(), "a refused arm must not write the arm record")
        self.assertFalse(self.cycle_log.exists(), "a refused arm must not start the compactor")
        if draft_text is not None:
            self.assertEqual(self.draft.read_text(), draft_text, "a refused arm must leave the draft as it was")

    def add_ask(self, text, title=None):
        e = dict(self.env, ASKS_THREAD=TID)
        args = [sys.executable, str(ASKS), "add", text] + (["--title", title] if title else [])
        p = subprocess.run(args, capture_output=True, text=True, env=e, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        p = subprocess.run([sys.executable, str(ASKS), "list", "--thread", TID, "--json"], capture_output=True,
                           text=True, env=e, timeout=30)
        return [i["ref"] for i in json.loads(p.stdout)]

    # --- identity, lanes, off switch -----------------------------------------------

    def test_off_switch_prints_the_legacy_route_and_writes_nothing(self):
        for sub in ("prep", "arm"):
            p = self.rest_stop(sub, env=dict(self.env, CC_THREAD_CARD="0"))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("compact-cycle.sh --backend t3 --target %s --baton %s" % (TID, self.resume), p.stdout)
            self.assertIn("END YOUR TURN so the compactor can fire /compact", p.stdout)
        self.assertEqual(list(self.rd.iterdir()), [])
        self.assertEqual(self.card_calls(), [])

    def test_no_thread_key_is_exit_5_and_writes_nothing(self):
        env = {k: v for k, v in self.env.items() if k != "CARD_THREAD"}
        for sub in ("prep", "arm"):
            p = self.rest_stop(sub, env=env)
            self.assertEqual(p.returncode, 5, p.stdout + p.stderr)
            self.assertIn("no thread key", p.stdout)
        self.assertEqual(list(self.rd.iterdir()), [])

    def test_thread_key_falls_back_to_t3code_thread_id_only(self):
        env = {k: v for k, v in self.env.items() if k != "CARD_THREAD"}
        env["T3CODE_THREAD_ID"] = TID
        self.assertEqual(self.rest_stop("prep", env=env).returncode, 0)
        self.assertTrue(self.draft.exists())

    def test_a_lane_is_refused_with_exit_7(self):
        for lane in ("t3-lane", "agent-lane"):
            p = self.rest_stop("prep", env=dict(self.env, OPS_LANE_CLASS=lane))
            self.assertEqual(p.returncode, 7, p.stdout + p.stderr)
            self.assertIn(lane, p.stdout)
        self.write_draft()
        p = self.arm_ok(env=dict(self.env, OPS_LANE_CLASS="t3-lane"))
        self.assertEqual(p.returncode, 7)
        self.assertFalse(self.resume.exists())
        self.assertEqual(list(self.rd.iterdir()), [self.draft])

    def test_usage_errors_are_exit_2(self):
        self.assertEqual(self.rest_stop().returncode, 2)
        self.assertEqual(self.rest_stop("go").returncode, 2)
        self.assertEqual(self.rest_stop("arm", "--bogus").returncode, 2)
        self.assertEqual(self.rest_stop("prep", "--allow-dirty").returncode, 2)
        p = self.rest_stop("arm", "--allow-dirty", "--nope")
        self.assertEqual(p.returncode, 2)
        self.assertIn("[--allow-long] [--allow-dirty]", p.stderr)

    # --- prep -------------------------------------------------------------------

    def test_prep_flags_a_message_of_unknown_origin(self):
        msgs = {"messages": [{"id": "m-1", "at": "2026-12-02T14:00:00.000Z", "text": "typed by the Operator"},
                             {"id": "m-2", "at": "2026-12-02T14:01:00.000Z", "text": "from somewhere else",
                              "origin_unknown": True, "creationSource": "api"}],
                "more": 0, "history_gap": False}
        p = self.rest_stop("prep", env=dict(self.env, CARD_STUB_MESSAGES=json.dumps(msgs)))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        lines = p.stdout.splitlines()
        first = [l for l in lines if "[m-1]" in l][0]
        second = [l for l in lines if "[m-2]" in l][0]
        self.assertNotIn("origin unknown", first)
        self.assertIn("origin unknown, creationSource api: may not be the Operator's", second)

    def test_prep_says_a_history_gap_is_a_failed_or_capped_read(self):
        why = "the older history read stopped at its cap of 40 pages, short of the thread's start"
        for doc, reason in (({"messages": [], "more": 0, "history_gap": True, "history_error": why}, " (%s)" % why),
                            ({"messages": [], "more": 0, "history_gap": True}, "")):
            p = self.rest_stop("prep", env=dict(self.env, CARD_STUB_MESSAGES=json.dumps(doc)))
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("History gap: older messages from the Operator could not be read back to the review cursor%s; "
                          "read the thread in T3 before you mark them reviewed." % reason, p.stdout)
            self.assertNotIn("bounded read", p.stdout)
        p = self.rest_stop("prep")
        self.assertNotIn("History gap", p.stdout)

    def test_prep_writes_the_draft_never_the_armed_baton(self):
        cards = self.state / "cards"
        cards.mkdir()
        (cards / (KEY + ".json")).write_text(json.dumps({"version": 1, "thread": TID,
                                                          "mission": {"text": "Ship the thread card"}, "backlog": []}))
        msgs = {"messages": [{"id": "m-1", "at": "2026-12-02T14:00:00.000Z", "text": "also do the docs"},
                             {"id": "m-2", "at": "2026-12-02T14:10:00.000Z", "text": "and keep timing as is"}],
                "more": 0, "history_gap": False}
        p = self.rest_stop("prep", env=dict(self.env, CARD_STUB_MESSAGES=json.dumps(msgs)))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(self.resume.exists(), "prep must never create resume-<key>.txt")
        self.assertEqual(sorted(x.name for x in self.rd.iterdir()), [self.draft.name])
        self.assertEqual(stat.S_IMODE(self.draft.stat().st_mode), 0o600)
        lines = self.draft.read_text().splitlines()
        self.assertEqual(lines[0], "# baton draft %s thread %s" % (iso(NOW), TID))
        self.assertEqual([re.match(r"^(MISSION|NOW|EXPECT|IN FLIGHT|CARD) ", l).group(1) for l in lines[1:]],
                         ["MISSION", "NOW", "EXPECT", "IN FLIGHT", "CARD"])
        self.assertIn("Ship the thread card  [on mission]", lines[1])
        for l in lines[2:5]:
            self.assertTrue(l.endswith("<fill>"), l)
        self.assertEqual(lines[5], "CARD       %s" % (cards / (KEY + ".json")))
        out = p.stdout
        self.assertIn("also do the docs", out)
        self.assertIn("Does any of these change the mission, the finish line, the list or a hold?", out)
        self.assertIn("card reviewed --through m-2", out)
        self.assertIn("Put this line in your reply to the Operator:\nMission: ship it | Done when: merged | Open: 2 (1 waiting on you)", out)
        self.assertEqual([c[0] for c in self.card_calls()], ["init", "check", "messages", "show"])
        self.assertIn(["messages", "--unreviewed", "--json"], self.card_calls())
        self.assertIn(["show", "--line"], self.card_calls())

    def test_prep_names_a_side_quest_and_keeps_the_previous_draft(self):
        cards = self.state / "cards"
        cards.mkdir()
        (cards / (KEY + ".json")).write_text(json.dumps({"mission": {"text": "M"}, "backlog": [
            {"id": 3, "text": "fix the hook", "state": "flight", "side": True, "opened_by": "Operator"}]}))
        old = self.write_draft()
        p = self.rest_stop("prep")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("[side quest opened by Operator]", self.draft.read_text())
        self.assertEqual(Path(str(self.draft) + ".prev").read_text(), old)
        self.assertFalse(self.resume.exists())

    def test_prep_survives_a_failed_t3_read_and_says_so(self):
        p = self.rest_stop("prep", env=dict(self.env, CARD_STUB_RC_messages="8"))
        self.assertEqual(p.returncode, 0)
        self.assertIn("could not be read from T3", p.stdout)
        self.assertTrue(self.draft.exists())
        self.assertFalse(self.resume.exists())

    # --- arm: success -------------------------------------------------------------

    def test_arm_publishes_the_draft_writes_the_record_and_starts_the_worker(self):
        refs = self.add_ask("Approve the rollout?", title="Rollout")
        text = self.write_draft()
        p = self.arm_ok()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(p.stdout.rstrip().endswith("END YOUR TURN NOW"), p.stdout)
        self.assertIn("OK compactor spawned", p.stdout)
        self.assertFalse(self.draft.exists())
        self.assertEqual(self.resume.read_text(), text)
        rec = json.loads(self.arm.read_text())
        self.assertEqual(stat.S_IMODE(self.arm.stat().st_mode), 0o600)
        for k in ("thread", "armed_at", "armed_turn", "baton_sha256", "asks_open"):
            self.assertIn(k, rec)
        self.assertEqual(rec["thread"], TID)
        self.assertEqual(rec["armed_at"], iso(NOW))
        self.assertEqual(rec["armed_turn"], RUN)
        self.assertEqual(rec["baton_sha256"], hashlib.sha256(self.resume.read_bytes()).hexdigest())
        self.assertEqual(rec["asks_open"], refs)
        self.assertEqual(rec["confirm_arming"], "no question open outside the register")
        log = self.cycle_log.read_text().splitlines()
        self.assertEqual(log[0], "args --backend t3 --target %s --baton %s" % (TID, self.resume))
        self.assertEqual(log[1:], ["arm=present", "resume=present", "draft=absent"],
                         "the record and the published baton must exist before the worker starts")

    def test_an_open_ask_does_not_refuse_the_arm_and_its_id_is_recorded(self):
        # the Operator 2026-12-02, "Relax it": a question in the asks register travels with the baton.
        self.add_ask("Which plan?")
        refs = self.add_ask("Ship on Friday?")
        self.write_draft()
        p = self.arm_ok()
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertNotIn("REFUSED", p.stdout)
        self.assertEqual(json.loads(self.arm.read_text())["asks_open"], refs)
        self.assertEqual(len(refs), 2)
        self.assertIn("Open asks that travel with the baton: " + ", ".join(refs), p.stdout)

    def test_an_unreadable_thread_still_arms_with_no_turn(self):
        self.write_draft()
        p = self.arm_ok(env=dict(self.env, FAKE_RC_thread="4"))
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("the thread could not be read", p.stdout)
        self.assertIsNone(json.loads(self.arm.read_text())["armed_turn"])

    def test_a_draft_29_minutes_old_arms(self):
        draft_time = NOW - datetime.timedelta(minutes=29)
        self.write_draft(made=draft_time)
        os.utime(self.draft, (draft_time.timestamp(), draft_time.timestamp()))
        start = time.time()
        self.assertEqual(self.arm_ok().returncode, 0)
        self.assertGreaterEqual(self.resume.stat().st_mtime, int(start),
                                "context-watch measures freshness from the armed file's mtime")

    def test_a_body_between_2500_and_4000_warns_and_arms(self):
        self.write_draft(extra="x" * 2600 + "\n")
        p = self.arm_ok()
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("warning: the baton body is", p.stdout)

    def test_allow_long_arms_an_oversized_body_and_records_it(self):
        self.write_draft(extra="y" * 4200 + "\n")
        p = self.arm_ok("--allow-long")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertTrue(json.loads(self.arm.read_text())["allow_long"])

    def test_a_clean_git_worktree_arms(self):
        self.git_repo(dirty=False)
        self.write_draft()
        self.assertEqual(self.arm_ok().returncode, 0)

    # --- arm: every refusal ---------------------------------------------------------

    def test_refuses_with_no_draft(self):
        p = self.arm_ok()
        self.assert_not_armed(p)
        self.assertIn("no draft baton", p.stdout)

    def test_refuses_a_draft_without_the_tool_stamped_header(self):
        t = self.write_draft(header=False)
        p = self.arm_ok()
        self.assert_not_armed(p, t)
        self.assertIn("no tool-stamped header", p.stdout)

    def test_refuses_a_draft_over_30_minutes_old(self):
        t = self.write_draft(made=NOW - datetime.timedelta(minutes=31))
        p = self.arm_ok()
        self.assert_not_armed(p, t)
        self.assertIn("31 minutes old (limit 30)", p.stdout)

    def test_refuses_a_draft_for_another_thread(self):
        t = self.write_draft(thread="bbbbbbbb-2222-4222-8222-222222222222")
        p = self.arm_ok()
        self.assert_not_armed(p, t)
        self.assertIn("written for thread bbbbbbbb", p.stdout)

    def test_refuses_now_or_expect_still_fill(self):
        for kw, name in (({"now_text": "<fill>"}, "NOW"), ({"expect": "<fill>"}, "EXPECT")):
            t = self.write_draft(**kw)
            p = self.arm_ok()
            self.assert_not_armed(p, t)
            self.assertIn("REFUSED: %s is still <fill>." % name, p.stdout)

    def test_refuses_a_body_over_4000_without_allow_long(self):
        t = self.write_draft(extra="z" * 4100 + "\n")
        p = self.arm_ok()
        self.assert_not_armed(p, t)
        self.assertIn("limit 4000 without --allow-long", p.stdout)

    def test_refuses_unreviewed_messages_from_the_operator(self):
        t = self.write_draft()
        p = self.arm_ok(env=dict(self.env, CARD_STUB_CHECK='{"ok": false, "unreviewed": 2, "problems": ["2 unreviewed"], "notes": []}'))
        self.assert_not_armed(p, t)
        self.assertIn("2 message(s) from the Operator are not reviewed", p.stdout)

    def test_refuses_when_card_check_says_something_blocks(self):
        t = self.write_draft()
        p = self.arm_ok(env=dict(self.env, CARD_STUB_CHECK='{"ok": false, "unreviewed": 0, "problems": ["no finish line"], "notes": []}'))
        self.assert_not_armed(p, t)
        self.assertIn("no finish line", p.stdout)

    def test_refuses_when_card_check_cannot_run(self):
        t = self.write_draft()
        p = self.arm_ok(env=dict(self.env, CARD_STUB_RC_check="5"))
        self.assert_not_armed(p, t)
        self.assertIn("card check failed (exit 5)", p.stdout)

    def git_repo(self, dirty):
        # The temp HOME and no system config: nothing from the account's git setup (hooks,
        # templates) runs here.
        env = dict(self.env, GIT_CONFIG_NOSYSTEM="1")
        for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"],
                     ["config", "commit.gpgsign", "false"]):
            subprocess.run(["git"] + args, cwd=str(self.cwd), check=True, capture_output=True, env=env)
        (self.cwd / "a.txt").write_text("a\n")
        subprocess.run(["git", "add", "a.txt"], cwd=str(self.cwd), check=True, capture_output=True, env=env)
        subprocess.run(["git", "commit", "-qm", "a"], cwd=str(self.cwd), check=True, capture_output=True, env=env)
        if dirty:
            (self.cwd / "a.txt").write_text("changed\n")
            (self.cwd / "new.txt").write_text("n\n")

    def test_refuses_uncommitted_changes_and_lists_them(self):
        self.git_repo(dirty=True)
        t = self.write_draft()
        p = self.arm_ok()
        self.assert_not_armed(p, t)
        self.assertIn("uncommitted changes", p.stdout)
        self.assertIn("M a.txt", p.stdout)
        self.assertIn("?? new.txt", p.stdout)
        self.assertIn("; commit them, or if they belong to another session pass --allow-dirty.", p.stdout)
        self.assertNotIn("allow_dirty", p.stdout)

    def test_allow_dirty_arms_over_uncommitted_changes_and_records_them(self):
        # A shared checkout (~/OPS, the Tickets repo root) carries other sessions' uncommitted files.
        self.git_repo(dirty=True)
        self.write_draft()
        p = self.arm_ok("--allow-dirty")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("REFUSED", p.stdout)
        self.assertIn("warning: armed over uncommitted changes (--allow-dirty) in ", p.stdout)
        self.assertIn("M a.txt", p.stdout)
        rec = json.loads(self.arm.read_text())
        self.assertIs(rec["allow_dirty"], True)
        self.assertEqual(rec["dirty"], [" M a.txt", "?? new.txt"])
        self.assertTrue(self.resume.exists())

    def test_allow_dirty_keeps_at_most_20_porcelain_lines(self):
        self.git_repo(dirty=False)
        for i in range(25):
            (self.cwd / ("u%02d.txt" % i)).write_text("u\n")
        self.write_draft()
        p = self.arm_ok("--allow-dirty")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn(" and 5 more", p.stdout)
        self.assertEqual(len(json.loads(self.arm.read_text())["dirty"]), 20)

    def test_a_clean_worktree_with_allow_dirty_records_no_changes(self):
        self.git_repo(dirty=False)
        self.write_draft()
        self.assertEqual(self.arm_ok("--allow-dirty").returncode, 0)
        rec = json.loads(self.arm.read_text())
        self.assertEqual((rec["allow_dirty"], rec["dirty"]), (True, []))

    def test_refuses_a_pending_question_card(self):
        self.set_thread(thread_doc(pending_input=True))
        t = self.write_draft()
        p = self.arm_ok()
        self.assert_not_armed(p, t)
        self.assertIn("a T3 question card is pending", p.stdout)

    def test_refuses_without_confirm_arming(self):
        t = self.write_draft()
        for args in (("arm",), ("arm", "--confirm-arming", "  ")):
            p = self.rest_stop(*args)
            self.assert_not_armed(p, t)
            self.assertIn("--confirm-arming", p.stdout)

    def test_refuses_while_a_compactor_holds_the_lock(self):
        (self.rd / (KEY + ".lock")).mkdir()
        t = self.write_draft()
        p = self.arm_ok()
        self.assert_not_armed(p, t)
        self.assertIn("already running", p.stdout)

    # --- the lock is obeyed only while its compactor lives (compact-cycle.sh LOCK LIVENESS) ---------

    def start_of(self, pid):
        st = Path("/proc/%d/stat" % pid).read_text()
        return st[st.rindex(")") + 1:].split()[19]

    def child(self, gone):
        """A child of this test: (pid, start time). gone=True waits for it to exit first. Only this
        recorded pid is ever signalled."""
        c = subprocess.Popen(["sleep", "300"])
        self.addCleanup(lambda: (c.poll() is None and c.kill(), c.wait()))
        start = self.start_of(c.pid)
        if gone:
            c.kill()
            c.wait()
        return c.pid, start

    def lock_owned_by(self, pid, start):
        lock = self.rd / (KEY + ".lock")
        lock.mkdir()
        (lock / "owner").write_text("%d %s\n" % (pid, start))
        return lock

    def abandoned_armed_baton(self, age_s=300):
        """resume-<key>.txt with its matching arm record, as a killed worker leaves them."""
        text = "# baton draft 2026-12-02T14:50:00.000Z thread %s\nMISSION    m\nNOW        OLD_ARMED_NOW\n" % TID
        self.resume.write_text(text)
        self.arm.write_text(json.dumps({"thread": TID, "armed_at": "2026-12-02T14:55:00.000Z",
                                        "baton_sha256": hashlib.sha256(text.encode()).hexdigest(),
                                        "armed_turn": RUN, "asks_open": []}))
        t = time.time() - age_s
        os.utime(self.resume, (t, t))
        return text

    def test_a_stale_lock_does_not_refuse_the_arm(self):
        pid, start = self.child(gone=True)
        lock = self.lock_owned_by(pid, start)
        text = self.write_draft()
        p = self.arm_ok()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("note: a stale compactor lock is left at %s (its owner, pid %d, is gone)" % (lock, pid), p.stdout)
        self.assertNotIn("REFUSED", p.stdout)
        self.assertEqual(self.resume.read_text(), text)
        self.assertIn("args --backend t3", self.cycle_log.read_text())
        self.assertTrue(lock.is_dir(), "rest-stop leaves the stale lock for the worker to reclaim")

    def test_a_lock_whose_pid_now_belongs_to_another_process_does_not_refuse(self):
        pid, _ = self.child(gone=False)
        self.lock_owned_by(pid, "1")
        self.write_draft()
        p = self.arm_ok()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("pid %d now belongs to another process" % pid, p.stdout)

    def test_a_live_lock_still_refuses_and_moves_nothing(self):
        pid, start = self.child(gone=False)
        self.lock_owned_by(pid, start)
        old = self.abandoned_armed_baton()
        t = self.write_draft()
        p = self.arm_ok()
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("REFUSED: a compactor for this thread is already running", p.stdout)
        self.assertIn("held by pid %d" % pid, p.stdout)
        self.assertEqual(self.resume.read_text(), old, "a live compactor's baton is never moved")
        self.assertTrue(self.arm.exists())
        self.assertEqual(self.draft.read_text(), t)
        self.assertFalse(self.cycle_log.exists())

    def test_prep_puts_an_abandoned_armed_baton_back_and_removes_the_record(self):
        pid, start = self.child(gone=True)
        self.lock_owned_by(pid, start)
        old = self.abandoned_armed_baton()
        p = self.rest_stop("prep")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("An armed baton whose compactor is gone was put back at %s and its arm record removed." % self.draft,
                      p.stdout)
        self.assertFalse(self.resume.exists())
        self.assertFalse(self.arm.exists())
        # prep then writes its fresh draft and keeps the returned baton as the previous draft.
        self.assertEqual(Path(str(self.draft) + ".prev").read_text(), old)
        self.assertIn("<fill>", self.draft.read_text())

    def test_arm_puts_an_abandoned_armed_baton_beside_the_new_draft_and_arms(self):
        old = self.abandoned_armed_baton()
        text = self.write_draft()
        p = self.arm_ok()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        moved = sorted(self.rd.glob(self.draft.name + ".superseded-*"))
        self.assertEqual(len(moved), 1, p.stdout)
        self.assertEqual(moved[0].read_text(), old, "the abandoned baton lands beside the newer draft, never over it")
        self.assertIn("An armed baton whose compactor is gone was put back at %s" % moved[0], p.stdout)
        self.assertNotIn(".replaced-", p.stdout)
        self.assertEqual(self.resume.read_text(), text)
        self.assertEqual(json.loads(self.arm.read_text())["baton_sha256"], hashlib.sha256(text.encode()).hexdigest())

    def test_a_baton_inside_the_start_window_is_not_put_back(self):
        old = self.abandoned_armed_baton(age_s=30)
        p = self.rest_stop("prep")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("was put back", p.stdout)
        self.assertEqual(self.resume.read_text(), old)
        self.assertTrue(self.arm.exists())

    def test_every_reason_is_listed_at_once(self):
        self.git_repo(dirty=True)
        t = self.write_draft(now_text="<fill>", expect="<fill>")
        p = self.rest_stop("arm")
        self.assert_not_armed(p, t)
        self.assertGreaterEqual(p.stdout.count("REFUSED: "), 4, p.stdout)

    # --- arm: the worker does not start -------------------------------------------------

    def test_a_worker_that_fails_to_start_puts_the_baton_back(self):
        text = self.write_draft()
        p = self.arm_ok(env=dict(self.env, STUB_CYCLE_RC="6"))
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
        self.assertIn("did not start (exit 6)", p.stdout)
        self.assertIn("ERR_T3API", p.stdout)
        self.assertFalse(self.resume.exists(), "a failed start must not leave resume-<key>.txt behind")
        self.assertFalse(self.arm.exists(), "a failed start must not leave the arm record behind")
        self.assertEqual(self.draft.read_text(), text)
        self.assertIn("args --backend t3", self.cycle_log.read_text())

    def test_a_missing_compactor_puts_the_baton_back(self):
        text = self.write_draft()
        p = self.arm_ok(env=dict(self.env, REST_STOP_COMPACT_CYCLE=str(self.root / "no-such-cycle")))
        self.assertEqual(p.returncode, 4)
        self.assertFalse(self.resume.exists())
        self.assertEqual(self.draft.read_text(), text)

    def test_detach_failure_does_not_leave_a_fresh_resume_baton(self):
        text = self.write_draft()
        write_exec(self.root / "setsid", "#!/usr/bin/env bash\nexit 1\n")
        env = dict(self.env, REST_STOP_COMPACT_CYCLE=str(CYCLE),
                   PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        p = self.arm_ok(env=env)
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
        self.assertFalse(self.resume.exists())
        self.assertFalse(self.arm.exists())
        self.assertEqual(self.draft.read_text(), text)

    def _scope_stubs(self):
        # A recording systemd-run that runs what follows "--", and a systemctl that answers
        # like a live user manager, so the test does not depend on the box's systemd.
        rec = self.root / "systemd-run.args"
        write_exec(self.root / "systemd-run",
                   '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "' + str(rec) + '"\n'
                   'while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do shift; done; shift; exec "$@"\n')
        write_exec(self.root / "systemctl", "#!/usr/bin/env bash\nexit 0\n")
        return rec

    def _arm_and_wait(self, env):
        launcher = self.root / "cycle-launcher"
        write_exec(launcher, '#!/usr/bin/env bash\nexec "$REAL_CYCLE" "$@" --grace 0 --idle-timeout 20 --timeout 15\n')
        env = dict(env, REST_STOP_COMPACT_CYCLE=str(launcher), REAL_CYCLE=str(CYCLE),
                   T3_POLL="0.02", T3_CONFIRM="2",
                   PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        p = self.arm_ok(env=env)
        status = self.rd / (KEY + ".status")
        deadline = time.monotonic() + 10
        while not status.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        return p, status

    def test_worker_runs_in_its_own_systemd_scope(self):
        # T3 stopped the Claude process's scope after an account switch and the setsid
        # worker died with it (result=aborted). The worker must leave that cgroup.
        self.write_draft()
        rec = self._scope_stubs()
        p, status = self._arm_and_wait(dict(self.env))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(rec.exists(), "the worker was not launched through systemd-run")
        self.assertIn("--user --scope", rec.read_text())
        self.assertIn("result=ok", status.read_text())

    def test_own_scope_can_be_turned_off(self):
        self.write_draft()
        rec = self._scope_stubs()
        p, status = self._arm_and_wait(dict(self.env, CC_CYCLE_OWN_SCOPE="0"))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(rec.exists())
        self.assertIn("result=ok", status.read_text())

    def test_detached_worker_acknowledges_start_and_can_resume(self):
        self.write_draft()
        launcher = self.root / "cycle-launcher"
        write_exec(launcher, '#!/usr/bin/env bash\nexec "$REAL_CYCLE" "$@" --grace 0 --idle-timeout 20 --timeout 15\n')
        env = dict(self.env, REST_STOP_COMPACT_CYCLE=str(launcher), REAL_CYCLE=str(CYCLE),
                   T3_POLL="0.02", T3_CONFIRM="2")
        p = self.arm_ok(env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("OK compactor spawned session=detached-pid-", p.stdout)
        status = self.rd / (KEY + ".status")
        lock = self.rd / (KEY + ".lock")
        deadline = time.monotonic() + 10
        while (not status.exists() or lock.is_dir()) and time.monotonic() < deadline:
            time.sleep(0.05)
        logs = "".join(p.read_text() for p in self.rd.glob(KEY + "-*.log"))
        self.assertTrue(status.exists(), logs)
        self.assertFalse(lock.is_dir(), logs)
        self.assertIn("result=ok", status.read_text(), logs)
        self.assertFalse(self.resume.exists())
        self.assertFalse(self.arm.exists())

    def test_owner_message_during_validation_supersedes_the_arm(self):
        self.write_draft(made=datetime.datetime.now(datetime.timezone.utc))
        # card check has already returned when this read sees a new web message. It
        # was queued against the same run, so only the message exposes the change.
        split = self.root / "t3-split"
        write_exec(split, '''#!/usr/bin/env bash
if [ "$1" = thread ] && [ ! -f "$FAKE_DIR/armed" ]; then
    : > "$FAKE_DIR/armed"
    python3 - "$FAKE_THREAD_JSON" <<'PY'
import datetime, json, sys
path = sys.argv[1]
with open(path) as fh:
    doc = json.load(fh)
doc["thread"]["messages"].append({
    "id": "new-web-message", "role": "user", "createdBy": "user", "creationSource": "web",
    "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat(), "text": "Hold the change."
})
with open(path, "w") as fh:
    json.dump(doc, fh)
PY
fi
exec "%s" "$@"
''' % (self.root / "t3-api.sh"))
        env = dict(self.env, REST_STOP_COMPACT_CYCLE=str(self.root / "cycle-inline"), REAL_CYCLE=str(CYCLE),
                   T3_API=str(split), T3_POLL="0.02", T3_CONFIRM="2", REST_STOP_NOW="")
        p = self.arm_ok(env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("result=superseded", (self.rd / (KEY + ".status")).read_text())
        self.assertNotIn("compact ", (self.fake / "t3.log").read_text())
        self.assertTrue(self.draft.exists())
        self.assertFalse(self.resume.exists())
        # STAND-DOWN NOTICE: the record is there, and the next prep says it once.
        rec = json.loads((self.rd / ("standdown-%s.json" % KEY)).read_text())
        self.assertEqual(rec["result"], "superseded")
        self.assertIn("the owner typed after the arming: message new-web-message", rec["reason"])
        out = self.rest_stop("prep", env=dict(self.env, REST_STOP_NOW="")).stdout
        self.assertIn("Harness notice (rest-stop): your rest stop armed at ", out)
        self.assertIn("stood down without compacting (result superseded): the owner typed after the arming", out)
        self.assertNotIn("; no /compact was sent", out)
        self.assertNotIn("Harness notice", self.rest_stop("prep", env=dict(self.env, REST_STOP_NOW="")).stdout)

    def test_new_run_visible_in_the_shell_before_bounded_refresh_is_never_compacted_over(self):
        self.write_draft()
        after = thread_doc(active=None)
        after["thread"]["latestTurn"] = {"turnId": RUN + "-new", "state": "running",
                                         "requestedAt": iso(NOW + datetime.timedelta(seconds=2))}
        # t3-api.sh reads /bounded first. A newer shell read sees the queued run,
        # while the bounded projection still has no entry for it or its message.
        later = self.root / "thread-later.json"
        later.write_text(json.dumps(after))
        split = self.root / "t3-split"
        write_exec(split, '#!/usr/bin/env bash\nif [ "$1" = thread ] && [ ! -f "$FAKE_DIR/armed" ]; then '
                          ': > "$FAKE_DIR/armed"; cat "%s"; exit 0; fi\n'
                          'FAKE_THREAD_JSON="%s" exec "%s" "$@"\n' % (self.thread_json, later, self.root / "t3-api.sh"))
        # RE-FIRE: a run nobody can place that is still running is waited out, not stood down
        # at once; this read never places it, so the cycle stands down at the bound. It never compacts.
        env = dict(self.env, REST_STOP_COMPACT_CYCLE=str(self.root / "cycle-inline"), REAL_CYCLE=str(CYCLE),
                   T3_API=str(split), T3_POLL="0.02", T3_CONFIRM="2", CC_REFIRE_LOOKS="1")
        p = self.arm_ok(env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("result=refire-exhausted", (self.rd / (KEY + ".status")).read_text())
        self.assertEqual((self.fake / "worker-rc").read_text().strip(), "5")
        self.assertNotIn("compact ", (self.fake / "t3.log").read_text())
        self.assertTrue((self.rd / ("standdown-%s.json" % KEY)).exists(), "the stand-down leaves its record")

    # --- end to end: the record rest-stop writes is the one the worker accepts -------------

    def test_end_to_end_the_worker_accepts_the_record_and_attaches_the_reply(self):
        # Real clock here: the worker compares T3's times with the armed_at rest-stop stamps.
        now = datetime.datetime.now(datetime.timezone.utc)
        before = iso(now - datetime.timedelta(minutes=20))
        user = {"id": "u1", "role": "user", "createdBy": "user", "creationSource": "web", "runId": RUN,
                "turnId": RUN, "createdAt": before, "text": "build it"}
        reply = {"id": "a1", "role": "assistant", "createdBy": "agent", "creationSource": "provider", "runId": RUN,
                 "turnId": RUN, "createdAt": iso(now + datetime.timedelta(seconds=30)), "streaming": False,
                 "text": "Armed. Mission: ship it. FINAL_REPLY_SENTINEL"}
        runs = [{"id": RUN, "status": "completed", "requestedAt": before, "startedAt": before}]
        self.add_ask("Approve the rollout?", title="Rollout")
        self.write_draft(made=now)
        # rest-stop reads the thread while its own run is active (the first read); the worker
        # reads it after the armed turn ended, with the final reply in it (every later read).
        self.set_thread(thread_doc(active=RUN, messages=[user], runs=runs))
        after = self.root / "thread-after.json"
        after.write_text(json.dumps(thread_doc(active=None, messages=[user, reply], runs=runs)))
        split = self.root / "t3-split"
        write_exec(split, '#!/usr/bin/env bash\nif [ "$1" = thread ] && [ ! -f "$FAKE_DIR/armed" ]; then '
                          ': > "$FAKE_DIR/armed"; cat "%s"; exit 0; fi\n'
                          'FAKE_THREAD_JSON="%s" exec "%s" "$@"\n' % (self.thread_json, after, self.root / "t3-api.sh"))
        env = dict(self.env, REST_STOP_COMPACT_CYCLE=str(self.root / "cycle-inline"), REAL_CYCLE=str(CYCLE),
                   T3_API=str(split), T3_POLL="0.02", T3_CONFIRM="2", REST_STOP_NOW="")
        p = self.arm_ok(env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        status = (self.rd / (KEY + ".status")).read_text()
        logs = "".join(x.read_text() for x in self.rd.glob(KEY + "-*.log"))
        self.assertIn("result=ok", status, logs)
        self.assertIn("armed by rest-stop: armed_at=", logs)
        sent = sorted(self.fake.glob("send.*"))
        self.assertEqual(len(sent), 1, "exactly one resume")
        text = sent[0].read_text()
        self.assertTrue(text.startswith("MISSION    ship the rest stop"), text[:80])
        self.assertNotIn("# baton draft", text)
        self.assertIn("LAST REPLY TO THE OWNER (delivered ", text)
        self.assertIn("FINAL_REPLY_SENTINEL", text)
        self.assertRegex(text, r"\nOPEN ASKS\naaaaaaaa#1  Approve the rollout\?$")
        self.assertTrue((self.fake / "trailer-at-compact").exists(), "the trailer must exist before /compact")
        self.assertFalse(self.arm.exists())
        self.assertFalse((self.rd / ("trailer-%s.txt" % KEY)).exists())
        self.assertTrue(list(self.rd.glob("resume-%s.txt.sent-*" % KEY)))

    # --- stand-downs and a waiting armed cycle (compact-cycle.sh RE-FIRE, STAND-DOWN NOTICE) ---------

    def standdown(self, **kw):
        rec = {"thread": TID, "at": datetime.datetime.now(datetime.timezone.utc).isoformat(), "armed_at": iso(NOW),
               "result": "refire-exhausted", "baton": str(self.draft), "log": "/x/cycle.log", "earlier": 0,
               "reason": "STOOD DOWN: the thread did not settle for a clean compaction in 4 looks over 900s (the last: "
                         "a pull request watch turn started after the arming and is still active: run-9); no /compact "
                         "was sent; the baton is now at /x/draft"}
        rec.update(kw)
        path = self.rd / ("standdown-%s.json" % KEY)
        path.write_text(json.dumps(rec))
        return path

    def test_prep_prints_a_stand_down_once_and_consumes_it(self):
        path = self.standdown()
        p = self.rest_stop("prep")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("Harness notice (rest-stop): your rest stop armed at 15:00 UTC stood down without compacting "
                      "(result refire-exhausted): the thread did not settle for a clean compaction in 4 looks", p.stdout)
        self.assertIn("Its baton is at %s." % self.draft, p.stdout)
        self.assertIn("tell the Operator in one line that the pause did not happen", p.stdout)
        self.assertFalse(path.exists(), "prep consumes the record")
        self.assertIn("Draft baton written", p.stdout)
        self.assertNotIn("Harness notice", self.rest_stop("prep").stdout)

    def test_prep_says_check_the_thread_when_compact_was_already_sent(self):
        # A failure after the dispatch (ERR_COMPACT, ERR_TIMEOUT): the thread may be compacted with only
        # the resume missing, so the notice must not tell the agent to re-arm (a second compaction).
        self.standdown(result="timeout", compact_sent=True, request="msg-7",
                       reason="ERR_TIMEOUT: no completed compaction for request msg-7 within 600s; no resume")
        p = self.rest_stop("prep")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("your rest stop armed at 15:00 UTC sent /compact (request msg-7) but the cycle could not "
                      "confirm it or send the resume (result timeout)", p.stdout)
        self.assertIn("The thread may already be compacted.", p.stdout)
        self.assertNotIn("Re-arm at the next quiet point", p.stdout)
        self.assertNotIn("the pause did not happen", p.stdout)

    def test_prep_counts_unread_earlier_stand_downs(self):
        self.standdown(earlier=2)
        self.assertIn("(2 earlier stand-downs on this thread went unread)", self.rest_stop("prep").stdout)

    def waiting_cycle(self):
        pid, start = self.child(gone=False)
        self.lock_owned_by(pid, start)
        (self.rd / ("refire-%s.json" % KEY)).write_text(json.dumps({
            "thread": TID, "armed_at": iso(NOW), "look": 2, "looks": 4, "until": "2026-12-02T15:30:00Z",
            "why": "a pull request watch turn started after the arming and is still active: run-9", "log": "/x/l"}))
        return pid

    def test_arm_explains_a_refusal_while_an_armed_cycle_waits_to_look_again(self):
        pid = self.waiting_cycle()
        t = self.write_draft()
        p = self.arm_ok()
        self.assert_not_armed(p, t)
        self.assertIn("REFUSED: the rest stop armed at 15:00 UTC is still armed: notification turns ran after it, so its "
                      "compactor is waiting for this thread to go idle again (look 2 of at most 4, until 15:30 UTC; last: "
                      "a pull request watch turn started after the arming and is still active: run-9)", p.stdout)
        self.assertIn("Nothing new was armed; end the turn and that compaction goes ahead", p.stdout)
        self.assertIn("held by pid %d" % pid, p.stdout)

    def test_prep_notes_an_armed_cycle_that_waits_to_look_again(self):
        self.waiting_cycle()
        p = self.rest_stop("prep")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("Note: the rest stop armed at 15:00 UTC is still armed", p.stdout)
        self.assertIn("rest-stop arm refuses until that compactor ends; nothing new needs arming.", p.stdout)

    def test_a_successful_arm_clears_an_unread_stand_down(self):
        path = self.standdown()
        self.write_draft()
        p = self.arm_ok()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("An earlier rest stop's stand-down notice was cleared: this arming answers it.", p.stdout)
        self.assertFalse(path.exists())

    def test_end_to_end_a_wake_after_the_arming_compacts_with_the_notice(self):
        # RE-FIRE: a pull request watch woke the thread seconds after the arming (20 of 22 stand-downs
        # before RE-FIRE). The worker compacts once it is idle, the resume opening with the notice line.
        sys.path.insert(0, str(BIN / "lib"))
        from t3_api_v2 import run_inputs
        now = datetime.datetime.now(datetime.timezone.utc)
        before = iso(now - datetime.timedelta(minutes=20))
        wake_at = now + datetime.timedelta(seconds=40)
        user = {"id": "u1", "role": "user", "createdBy": "user", "creationSource": "web", "runId": RUN,
                "turnId": RUN, "createdAt": before, "text": "build it"}
        reply = {"id": "a1", "role": "assistant", "createdBy": "agent", "creationSource": "provider", "runId": RUN,
                 "turnId": RUN, "createdAt": iso(now + datetime.timedelta(seconds=30)), "streaming": False,
                 "text": "Pausing. ARMED_REPLY_SENTINEL"}
        wake_run = "run:thread:%s:ordinal:8" % TID
        wake = {"id": "pr-wake", "role": "user", "createdBy": "agent", "creationSource": "server", "runId": wake_run,
                "createdAt": iso(wake_at), "text": "Pull request #12 was merged",
                "notification": {"source": {"kind": "monitor"}, "outcome": "completed", "summary": "#12: merged"}}
        wake_reply = {"id": "a8", "role": "assistant", "createdBy": "agent", "creationSource": "provider",
                      "runId": wake_run, "createdAt": iso(wake_at + datetime.timedelta(seconds=20)), "streaming": False,
                      "text": "Merged, nothing else to do. WAKE_REPLY_SENTINEL"}
        runs = [{"id": RUN, "status": "completed", "requestedAt": before, "startedAt": before},
                {"id": wake_run, "status": "completed", "userMessageId": "pr-wake", "requestedAt": iso(wake_at),
                 "startedAt": iso(wake_at)}]
        self.write_draft(made=now)
        self.set_thread(thread_doc(active=RUN, messages=[user], runs=runs[:1]))
        after_doc = thread_doc(active=None, messages=[user, reply, wake, wake_reply], runs=runs)
        after_doc["thread"]["runInputs"] = run_inputs({"runs": runs, "messages": after_doc["thread"]["messages"]})
        after = self.root / "thread-after.json"
        after.write_text(json.dumps(after_doc))
        split = self.root / "t3-split"
        write_exec(split, '#!/usr/bin/env bash\nif [ "$1" = thread ] && [ ! -f "$FAKE_DIR/armed" ]; then '
                          ': > "$FAKE_DIR/armed"; cat "%s"; exit 0; fi\n'
                          'FAKE_THREAD_JSON="%s" exec "%s" "$@"\n' % (self.thread_json, after, self.root / "t3-api.sh"))
        env = dict(self.env, REST_STOP_COMPACT_CYCLE=str(self.root / "cycle-inline"), REAL_CYCLE=str(CYCLE),
                   T3_API=str(split), T3_POLL="0.02", T3_CONFIRM="2", REST_STOP_NOW="")
        p = self.arm_ok(env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        logs = "".join(x.read_text() for x in self.rd.glob(KEY + "-*.log"))
        self.assertIn("result=ok", (self.rd / (KEY + ".status")).read_text(), logs)
        sent = sorted(self.fake.glob("send.*"))
        self.assertEqual(len(sent), 1, "exactly one resume")
        text = sent[0].read_text()
        first = text.split("\n", 1)[0]
        self.assertTrue(first.startswith("NOTE: 1 notification turn ran after this baton was written (armed "), first)
        self.assertIn(" UTC pull request watch (#12: merged). What it did is not in the baton", first)
        self.assertIn("\n\nMISSION    ship the rest stop", text)
        self.assertIn("in a notification turn after the baton)\nMerged, nothing else to do. WAKE_REPLY_SENTINEL", text)
        self.assertNotIn("ARMED_REPLY_SENTINEL", text)
        self.assertFalse((self.rd / ("standdown-%s.json" % KEY)).exists())


class RestStopNoticeHookTest(unittest.TestCase):
    """hooks/rest-stop-notice.sh (UserPromptSubmit): the stand-down record reaches the thread's next
    turn once, as additionalContext; nothing otherwise, and never a failure."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rest-stop-notice-test.")
        self.addCleanup(self.tmp.cleanup)
        self.rd = Path(self.tmp.name) / "rundir"
        self.rd.mkdir()
        self.path = self.rd / ("standdown-%s.json" % KEY)
        drop = ("T3CODE_THREAD_ID", "CARD_THREAD", "CC_THREAD_CARD")
        self.env = {k: v for k, v in os.environ.items() if k not in drop}
        self.env.update(CC_CYCLE_RUNDIR=str(self.rd), T3CODE_THREAD_ID=TID, HOME=self.tmp.name)

    def hook(self, env=None):
        p = subprocess.run(["bash", str(NOTICE_HOOK)], input='{"hook_event_name": "UserPromptSubmit", "prompt": "hi"}',
                           capture_output=True, text=True, env=env or self.env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def record(self, **kw):
        rec = {"thread": TID, "at": datetime.datetime.now(datetime.timezone.utc).isoformat(), "armed_at": iso(NOW),
               "result": "superseded", "baton": "/x/baton-draft.txt", "log": "/x/cycle.log", "earlier": 0,
               "reason": "SUPERSEDED: the owner typed after the arming: message m9 (creationSource web, "
                         "2026-12-02T15:01:00Z); no /compact was sent; the baton is now at /x/baton-draft.txt"}
        rec.update(kw)
        self.path.write_text(json.dumps(rec))

    def test_the_record_reaches_the_next_turn_once(self):
        self.record()
        out = json.loads(self.hook())
        ctx = out["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "UserPromptSubmit")
        self.assertEqual(ctx["additionalContext"],
                         "Harness notice (rest-stop): your rest stop armed at 15:00 UTC stood down without compacting "
                         "(result superseded): the owner typed after the arming: message m9 (creationSource web, "
                         "2026-12-02T15:01:00Z). Its baton is at /x/baton-draft.txt. Re-arm at the next quiet point "
                         "(rest-stop prep, then rest-stop arm) and tell the Operator in one line that the pause did not happen. "
                         "Detail: /x/cycle.log")
        self.assertFalse(self.path.exists())
        self.assertTrue((self.rd / ("standdown-%s.json.read" % KEY)).exists())
        self.assertEqual(self.hook(), "", "consumed: said once")

    def test_card_thread_wins_over_the_t3_thread_id(self):
        self.record()
        self.assertEqual(self.hook(env=dict(self.env, CARD_THREAD="another-thread")), "")
        self.assertTrue(self.path.exists(), "another thread's turn must not consume it")
        self.assertIn("additionalContext", self.hook(env=dict(self.env, CARD_THREAD=TID)))

    def test_silent_without_a_record_a_thread_or_with_the_route_off(self):
        self.assertEqual(self.hook(), "")
        self.record()
        env = {k: v for k, v in self.env.items() if k != "T3CODE_THREAD_ID"}
        self.assertEqual(self.hook(env=env), "")
        self.assertEqual(self.hook(env=dict(self.env, CC_THREAD_CARD="0")), "")
        self.assertTrue(self.path.exists())

    def test_a_stale_record_is_consumed_and_not_shown(self):
        self.record(at=(datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=25)).isoformat())
        self.assertEqual(self.hook(), "")
        self.assertFalse(self.path.exists())

    def test_an_unreadable_record_still_says_a_rest_stop_stood_down(self):
        self.path.write_text("{not json")
        ctx = json.loads(self.hook())["hookSpecificOutput"]["additionalContext"]
        self.assertIn("a rest stop on this thread stood down without compacting, and its record could not be read", ctx)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
