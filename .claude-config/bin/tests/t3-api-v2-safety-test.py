"""Focused, network-free regressions for the V2 write guards and settle waiter.

Sandboxed, without a network: these drive t3-api.sh's V2 client,
which can dispatch to and settle threads on a real T3 server, so the suite
refuses to run (exit 97) outside sandbox-run and with any interface but the
sandbox's own loopback; OPS CI runs it inside sandbox-run --no-net, and
verify-ops.sh lists it in OPS_SANDBOX_SUITES.
"""
import os, runpy; runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "sandbox_guard.py"))["require"]()
import socket
import sys


def _require_no_route_to_t3():
    """t3-api-test.sh's rule: loopback is the only interface (read before any
    socket opens), and 127.0.0.1:3773, T3 Code's default port, refuses.
    Anything else prints the refusal and exits 97."""
    def refuse(why):
        sys.stderr.write("refusing to run with a route to a live T3 server: %s\n" % why)
        raise SystemExit(97)
    try:
        with open("/proc/net/dev", encoding="ascii", errors="replace") as f:
            ifaces = sorted(l.split(":", 1)[0].strip() for l in f.read().splitlines()[2:] if ":" in l)
    except OSError as e:
        refuse("cannot read /proc/net/dev (%s)" % e)
    if ifaces != ["lo"]:
        refuse("interfaces %s, not loopback only; run it through sandbox-run --no-net" % (" ".join(ifaces) or "none"))
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(2)
    try:
        s.connect(("127.0.0.1", 3773))
    except ConnectionRefusedError:
        return
    except OSError as e:
        refuse("127.0.0.1:3773 did not refuse (%s: %s)" % (type(e).__name__, e))
    finally:
        s.close()
    refuse("something accepted a connection on 127.0.0.1:3773")


_require_no_route_to_t3()
import copy
import datetime
import http.server
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "lib"))
import t3_api_v2 as api
import t3_ws as ws


class VerdictTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.datetime(2026, 10, 18, tzinfo=datetime.timezone.utc)
        self.shell = {"projects": [], "threads": [{
            "id": "t", "status": "completed", "activityRunStatus": None,
            "activeRunId": None, "pendingRuntimeRequest": None, "pendingBackgroundTasks": [],
        }]}
        self.bounded = {"projection": {
            "thread": {"id": "t", "archivedAt": None, "deletedAt": None},
            "runs": [], "runtimeRequests": [],
        }}

    def test_missing_request_list_never_confirms_idle(self):
        for value in (None, "absent"):
            with self.subTest(value=value):
                bounded = copy.deepcopy(self.bounded)
                if value == "absent":
                    del bounded["projection"]["runtimeRequests"]
                else:
                    bounded["projection"]["runtimeRequests"] = value
                self.assertEqual(api.thread_verdict(self.shell, "t", self.now, "archive", bounded)[0], "busy")

    def test_bounded_tombstone_overrides_an_older_live_shell(self):
        for key in ("archivedAt", "deletedAt"):
            with self.subTest(key=key):
                bounded = copy.deepcopy(self.bounded)
                bounded["projection"]["thread"][key] = "2026-10-18T00:00:00Z"
                for mode in ("archive", "settle"):
                    self.assertEqual(api.thread_verdict(self.shell, "t", self.now, mode, bounded)[0], "missing")

    def test_session_lookup_does_not_choose_from_a_truncated_result(self):
        # The second active match used to lie just beyond SQL's LIMIT 50, so the client
        # selected the first thread even though the session mapped to two live threads.
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "statev2.sqlite")
            with sqlite3.connect(db) as con:
                con.execute("CREATE TABLE orchestration_v2_projection_provider_threads "
                            "(thread_id TEXT, provider_thread_id TEXT, owner_node_id TEXT, payload_json TEXT)")
                con.execute("CREATE TABLE orchestration_v2_projection_threads "
                            "(thread_id TEXT, active_provider_thread_id TEXT)")
                for n in range(51):
                    tid, ptid = f"t{n}", f"pt{n}"
                    con.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, NULL, ?)",
                                (tid, ptid, json.dumps({"nativeThreadRef": {"nativeId": "session"}})))
                    con.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)",
                                (tid, ptid if n in (0, 50) else None))
            with self.assertRaises(api.NotFound):
                api.thread_for_session(db, "session")

    def test_waiter_attempt_accepts_the_documented_maximum_key(self):
        with mock.patch.dict(os.environ, {"OPS_T3_COMMAND_KEY": "k" * 80}):
            first = api._command(["settle", "t", "--attempt", "1"])
            second = api._command(["settle", "t", "--attempt", "2"])
        self.assertNotEqual(first["commandId"], second["commandId"])


class QueuedCancelPlanTests(unittest.TestCase):
    """queued_cancel_plan picks runs by exact userMessageId, cancels only queued ones, and never
    a message that is not a harness send (a sender cancelling its own held pause)."""
    OWN = "pause-sender:msg:t:abcdefabcdef:pause.0123456789abcdef"

    def setUp(self):
        def run(n, status, mid, pos=None):
            return {"id": f"run:thread:t:ordinal:{n}", "ordinal": n, "status": status, "queuePosition": pos,
                    "userMessageId": mid}
        def msg(mid, source):
            return {"id": mid, "role": "user", "creationSource": source, "createdBy": "user", "text": "x"}
        self.bounded = {"projection": {
            "thread": {"id": "t", "archivedAt": None, "deletedAt": None},
            "runs": [run(1, "failed", "m-first"), run(2, "queued", self.OWN, 1), run(3, "queued", "m-user", 2)],
            "messages": [msg("m-first", "server"), msg(self.OWN, "server"), msg("m-user", "web")],
        }}

    def test_only_the_run_carrying_the_exact_id_is_cancelled(self):
        self.assertEqual(api.queued_cancel_plan(self.bounded, "t", self.OWN),
                         [("run:thread:t:ordinal:2", "queued", True)])

    def test_a_prefix_or_a_neighbour_never_matches(self):
        for mid in (self.OWN[:-1], self.OWN + "0", "pause-sender:msg:t", "", "m-first-x"):
            with self.subTest(mid=mid):
                self.assertEqual(api.queued_cancel_plan(self.bounded, "t", mid), [])

    def test_only_queued_runs_are_cancelled(self):
        for status in ("running", "starting", "preparing", "waiting", "completed", "failed", "interrupted",
                       "cancelled", "paused-by-a-future-server", None):
            with self.subTest(status=status):
                bounded = copy.deepcopy(self.bounded)
                bounded["projection"]["runs"][1]["status"] = status
                (rid, _, cancel), = api.queued_cancel_plan(bounded, "t", self.OWN)
                self.assertEqual(rid, "run:thread:t:ordinal:2")
                self.assertFalse(cancel)

    def test_a_queued_message_that_is_not_a_harness_send_is_refused(self):
        with self.assertRaises(api.GuardRefusal):
            api.queued_cancel_plan(self.bounded, "t", "m-user")
        bounded = copy.deepcopy(self.bounded)
        bounded["projection"]["messages"][1]["creationSource"] = "mcp"
        with self.assertRaises(api.GuardRefusal):
            api.queued_cancel_plan(bounded, "t", self.OWN)

    def test_a_queued_run_whose_message_is_not_shown_is_refused(self):
        bounded = copy.deepcopy(self.bounded)
        del bounded["projection"]["messages"][1]
        with self.assertRaises(api.GuardRefusal):
            api.queued_cancel_plan(bounded, "t", self.OWN)

    def test_unreadable_shapes_fail_loud(self):
        for key, value in (("runs", None), ("runs", {}), ("messages", None)):
            with self.subTest(key=key, value=value):
                bounded = copy.deepcopy(self.bounded)
                bounded["projection"][key] = value
                with self.assertRaises(api.ShapeError):
                    api.queued_cancel_plan(bounded, "t", self.OWN)
        bounded = copy.deepcopy(self.bounded)
        bounded["projection"]["runs"][1]["id"] = None
        with self.assertRaises(api.ShapeError):
            api.queued_cancel_plan(bounded, "t", self.OWN)
        with self.assertRaises(api.ShapeError):
            api.queued_cancel_plan(self.bounded, "another-thread", self.OWN)

    def test_cancel_command_has_exactly_the_server_shape(self):
        with mock.patch.dict(os.environ, {"OPS_T3_COMMAND_KEY": "k1"}):
            cmd = api._command(["cancel", "t", "run:thread:t:ordinal:2"])
        self.assertEqual(set(cmd), {"type", "commandId", "threadId", "runId"})
        self.assertEqual((cmd["type"], cmd["threadId"], cmd["runId"]),
                         ("queued-run.cancel", "t", "run:thread:t:ordinal:2"))
        self.assertTrue(cmd["commandId"].startswith("t3-api:cancel:t:") and cmd["commandId"].endswith(":k1"))
        with self.assertRaises(ValueError):
            api._command(["cancel", "t"])


class ReceiptTests(unittest.TestCase):
    def test_malformed_success_is_not_acceptance(self):
        for value in (None, [], {}, "ok", {"sequence": None}, {"sequence": True},
                      {"sequence": "9"}, {"sequence": -1}, {"sequence": 1.5}):
            with self.subTest(value=value), self.assertRaises(ws.BadFrame):
                ws.classify_exit({"_tag": "Success", "value": value})
        with self.assertRaises(ws.BadFrame):
            ws.classify_exit({"_tag": "Success"})

    def test_valid_receipt(self):
        self.assertEqual(ws.classify_exit({"_tag": "Success", "value": {"sequence": 9}}),
                         ("success", {"sequence": 9}))

    def test_lost_response_then_refused_upgrade_remains_ambiguous(self):
        once = mock.Mock(side_effect=[ws.TransportLost("lost response"), ws.UpgradeRefused("HTTP 401")])
        with self.assertRaises(ws.TransportLost) as raised:
            ws.call("http://127.0.0.1:1", "fixture", "orchestration.dispatchCommand",
                    {"commandId": "intent"}, pause=0, _once=once)
        self.assertIn("may already have been accepted", str(raised.exception))
        self.assertEqual(once.call_count, 2)

    def test_a_server_refusal_never_echoes_the_bearer_in_error_details_or_ids(self):
        token = "fixture-websocket-bearer-0123456789abcdef"
        with tempfile.TemporaryDirectory() as td:
            token_file, payload_file = Path(td) / "token", Path(td) / "payload.json"
            token_file.write_text(token)
            payload_file.write_text(json.dumps({"type": "thread.settle", "threadId": "t", "commandId": token}))
            failure = {"_tag": "Refusal:" + token, "message": "permission denied: " + token}
            stderr = io.StringIO()
            with mock.patch.object(ws, "call", return_value=("fail", failure, 1)), \
                    mock.patch.object(sys, "stderr", stderr):
                rc = ws.main(["t3_ws", "call", "http://127.0.0.1:1", str(token_file),
                              "orchestration.dispatchCommand", str(payload_file)])
        self.assertEqual(rc, 11)
        self.assertNotIn(token, stderr.getvalue())
        self.assertIn("permission denied", stderr.getvalue())


class CompactEvidenceTests(unittest.TestCase):
    def test_a_run_without_an_id_cannot_borrow_unattributed_compaction_evidence(self):
        for missing, run_id in ((True, None), (False, None), (False, ""), (False, " \t"), (False, 7)):
            with self.subTest(missing=missing, run_id=run_id):
                run = {"userMessageId": "compact-message", "ordinal": 1, "status": "completed"}
                item = {"type": "compaction", "status": "completed"}
                if not missing:
                    run["id"] = item["runId"] = run_id
                bounded = {"projection": {"thread": {"id": "t"}, "runs": [run], "turnItems": [item]}}
                with self.assertRaises(api.ShapeError):
                    api.compact_evidence(bounded, "t", "compact-message")

    def test_only_a_compaction_attributed_to_the_selected_run_proves_completion(self):
        run = {"id": "compact-run", "userMessageId": "compact-message", "ordinal": 1, "status": "completed"}
        item = {"type": "compaction", "status": "completed"}
        bounded = {"projection": {"thread": {"id": "t"}, "runs": [run], "turnItems": [item]}}
        self.assertEqual(api.compact_evidence(bounded, "t", "compact-message")[0], "failed")
        item["runId"] = run["id"]
        self.assertEqual(api.compact_evidence(bounded, "t", "compact-message")[0], "completed")


class CompactArmGuardTests(unittest.TestCase):
    """compact-arm-check: the armed compactor's last look before /compact (compact-cycle.sh
    ARMED BY REST-STOP and RE-FIRE). The owner's message, or a run after the arming that the owner
    or an unknown input started, stands it down; a run the owner did not start that is still
    active, or not yet named by the worker's last look, is a "retry: " answer the worker waits out;
    an answer it cannot check raises, so nothing is sent."""
    ARM = {"thread": "t", "armed_at": "2026-12-02T15:00:00Z", "armed_turn": "armed-run"}

    def v2(self, messages=(), runs=()):
        return {"projection": {"thread": {"id": "t"}, "messages": list(messages), "runs": list(runs)}}

    def v1(self, messages=(), **thread):
        return {"thread": dict({"id": "t", "messages": list(messages), "latestTurn": None}, **thread)}

    def test_a_clean_v2_thread_is_not_superseded(self):
        answer = self.v2([{"id": "u", "role": "user", "creationSource": "web", "createdAt": "2026-12-02T14:59:00Z"}],
                         [{"id": "r0", "status": "completed", "requestedAt": "2026-12-02T14:59:00Z"}])
        self.assertIsNone(api.compact_arm_guard(answer, "t", self.ARM, "2"))

    def test_a_harness_message_after_the_arming_is_not_the_owner(self):
        for src in ("server", "mcp"):
            answer = self.v2([{"id": "h", "role": "user", "creationSource": src, "createdAt": "2026-12-02T15:00:05Z"}])
            self.assertIsNone(api.compact_arm_guard(answer, "t", self.ARM, "2"), src)

    def test_the_owner_typing_after_the_arming_stands_it_down_on_both_protocols(self):
        late = {"id": "late", "role": "user", "creationSource": "web", "createdAt": "2026-12-02T15:00:01Z"}
        self.assertIn("the owner typed after the arming: message late", api.compact_arm_guard(self.v2([late]), "t", self.ARM, "2"))
        # V1 threads carry no creationSource: any user message counts as the owner's.
        v1_late = {k: v for k, v in late.items() if k != "creationSource"}
        self.assertIn("the owner typed after the arming", api.compact_arm_guard(self.v1([v1_late]), "t", self.ARM, "1"))

    def test_an_unreadable_time_reads_as_a_change(self):
        bad_msg = {"id": "u", "role": "user", "creationSource": "web", "createdAt": "yesterday"}
        self.assertIn("unreadable createdAt", api.compact_arm_guard(self.v2([bad_msg]), "t", self.ARM, "2"))
        bad_run = {"id": "r", "status": "completed", "requestedAt": "2026-12-02T14:00:00Z", "startedAt": 12}
        self.assertIn("unreadable startedAt", api.compact_arm_guard(self.v2(runs=[bad_run]), "t", self.ARM, "2"))

    def test_a_run_after_the_arming_stands_it_down_but_the_arming_turn_does_not(self):
        armed = {"id": "armed-run", "status": "completed", "startedAt": "2026-12-02T15:00:02Z"}
        self.assertIsNone(api.compact_arm_guard(self.v2(runs=[armed]), "t", self.ARM, "2"))
        # Who started late-run is not in the read: still active, it is waited out; finished, it
        # reads as the owner's (the safe side) and stands the cycle down.
        late = {"id": "late-run", "status": "queued", "requestedAt": "2026-12-02T15:00:01Z"}
        why = api.compact_arm_guard(self.v2(runs=[armed, late]), "t", self.ARM, "2")
        self.assertTrue(why.startswith("retry: another run started after the arming and is still active: late-run"), why)
        done = dict(late, status="completed")
        why = api.compact_arm_guard(self.v2(runs=[armed, done]), "t", self.ARM, "2")
        self.assertIn("another run started after the arming: late-run", why)
        self.assertIn("read as the owner (the safe side)", why)
        self.assertFalse(why.startswith("retry: "), why)

    def test_validation_started_at_wins_over_armed_at(self):
        arm = dict(self.ARM, validation_started_at="2026-12-02T15:00:10Z")
        msg = {"id": "u", "role": "user", "creationSource": "web", "createdAt": "2026-12-02T15:00:05Z"}
        self.assertIsNone(api.compact_arm_guard(self.v2([msg]), "t", arm, "2"))

    def test_an_active_run_or_a_question_card_stands_it_down(self):
        running = {"id": "armed-run", "status": "running", "startedAt": "2026-12-02T14:59:00Z"}
        self.assertEqual(api.compact_arm_guard(self.v2(runs=[running]), "t", self.ARM, "2"),
                         "retry: the thread has an active run")
        self.assertEqual(api.compact_arm_guard(self.v1(session={"activeTurnId": "turn-x"}), "t", self.ARM, "1"),
                         "retry: the thread has an active run")
        self.assertEqual(api.compact_arm_guard(self.v1(hasPendingUserInput=True), "t", self.ARM, "1"),
                         "the thread has a pending question card")
        self.assertIsNone(api.compact_arm_guard(self.v1(session={"activeTurnId": None}), "t", self.ARM, "1"))

    # RE-FIRE. Shapes read from T3's own record of the runs that stood an armed cycle down.
    PR = {"id": "pr-msg", "role": "user", "createdBy": "agent", "creationSource": "server",
          "createdAt": "2026-12-02T15:00:20Z", "runId": "pr-run",
          "notification": {"source": {"kind": "monitor"}, "outcome": "completed", "summary": "#1911: merged, stopped watching"}}
    BG = {"id": "bg-msg", "role": "user", "createdBy": "agent", "creationSource": "provider",
          "createdAt": "2026-12-02T15:00:30Z", "runId": "bg-run",
          "notification": {"source": {"kind": "background_command"}, "outcome": "completed", "summary": "Command finished"}}

    def run_of(self, rid, mid, status="completed", at="2026-12-02T15:00:21Z"):
        return {"id": rid, "userMessageId": mid, "status": status, "requestedAt": at, "startedAt": at}

    def test_a_notification_run_after_the_arming_is_not_the_owner(self):
        for msg, rid in ((self.PR, "pr-run"), (self.BG, "bg-run")):
            with self.subTest(source=msg["creationSource"]):
                answer = self.v2([msg], [self.run_of(rid, msg["id"])])
                # Not named by the worker's last look: look again so the notice names it.
                why = api.compact_arm_guard(answer, "t", self.ARM, "2")
                self.assertTrue(why.startswith("retry: a ") and "ran after the last check: " + rid in why, why)
                # Named: dispatch.
                self.assertIsNone(api.compact_arm_guard(answer, "t", dict(self.ARM, refire_seen_runs=[rid]), "2"))
                # Still active: wait.
                active = self.v2([msg], [self.run_of(rid, msg["id"], "running")])
                why = api.compact_arm_guard(active, "t", dict(self.ARM, refire_seen_runs=[rid]), "2")
                self.assertTrue(why.startswith("retry: ") and "is still active" in why, why)

    def test_a_run_the_owner_started_stands_it_down(self):
        # Typed before the arming began (no message-after-arming hit) but run after it.
        typed = {"id": "typed", "role": "user", "createdBy": "user", "creationSource": "web",
                 "createdAt": "2026-12-02T14:59:59Z", "runId": "owner-run"}
        why = api.compact_arm_guard(self.v2([typed], [self.run_of("owner-run", "typed", "running")]), "t", self.ARM, "2")
        self.assertIn("another run started after the arming: owner-run", why)
        self.assertIn("by the owner (creationSource web", why)
        self.assertFalse(why.startswith("retry: "), why)

    def test_run_inputs_fall_back_to_the_runs_first_input_turn_item(self):
        # /bounded keeps only the latest run's message; an earlier run's input is its turn item.
        items = [{"id": "i2", "runId": "bg-run", "ordinal": 2, "type": "notification",
                  "source": {"kind": "subagent"}, "outcome": "completed", "summary": "second"},
                 {"id": "i1", "runId": "bg-run", "ordinal": 1, "type": "notification",
                  "source": {"kind": "background_task", "work": "subagent"}, "outcome": "completed", "summary": "first"},
                 {"id": "i3", "runId": "web-run", "ordinal": 3, "type": "user_message", "messageId": "gone",
                  "createdBy": "user", "creationSource": "web"}]
        proj = {"thread": {"id": "t"}, "messages": [], "turnItems": items,
                "runs": [self.run_of("bg-run", "missing"), self.run_of("web-run", "gone")]}
        inp = api.run_inputs(proj)
        self.assertEqual(inp["bg-run"]["notification"], "background_task")
        self.assertEqual(inp["bg-run"]["summary"], "first")
        self.assertFalse(api.owner_input(inp["bg-run"]))
        self.assertTrue(api.owner_input(inp["web-run"]))
        self.assertIn("by the owner", api.compact_arm_guard({"projection": proj}, "t", self.ARM, "2"))
        proj["runs"] = [self.run_of("bg-run", "missing")]
        self.assertIsNone(api.compact_arm_guard({"projection": proj}, "t", dict(self.ARM, refire_seen_runs=["bg-run"]), "2"))

    def test_owner_input_keeps_the_rest_stop_rule_and_adds_wakes(self):
        cases = ((None, None, None, True), ("web", "user", None, True), ("mobile", "user", None, True),
                 ("server", "user", None, False), ("mcp", "agent", None, False), ("provider", "agent", "command", False),
                 ("provider", "user", None, True), ("web", "agent", "monitor", True), ("unknown-source", "agent", "monitor", False),
                 ("unknown-source", "user", None, True))
        for src, by, kind, owner in cases:
            rec = {"creationSource": src, "createdBy": by, "notification": {"source": {"kind": kind}} if kind else None}
            with self.subTest(rec=rec):
                self.assertEqual(api.owner_input(rec), owner)

    def test_v1_thread_detail_carries_run_inputs(self):
        bounded = {"projection": {"thread": {"id": "t"}, "messages": [self.PR], "runs": [self.run_of("pr-run", "pr-msg")],
                                  "turnItems": [], "visibleTurnItems": []}}
        out = api.v1_thread_detail(bounded, {"threads": [], "projects": []}, "t", datetime.datetime(2026, 12, 2, 15, 5, tzinfo=datetime.timezone.utc))
        self.assertEqual(out["thread"]["runInputs"]["pr-run"]["notification"], "monitor")
        bounded["projection"]["turnItems"] = "not a list"
        out = api.v1_thread_detail(bounded, {"threads": [], "projects": []}, "t", datetime.datetime(2026, 12, 2, 15, 5, tzinfo=datetime.timezone.utc))
        self.assertIsNone(out["thread"]["runInputs"])
        self.assertIn("turnItems", out["thread"]["runInputsError"])

    def test_an_answer_or_record_it_cannot_check_raises(self):
        cases = (
            ({"thread": {"id": "other", "messages": []}}, self.ARM, "1"),
            ({"thread": {"id": "t"}}, self.ARM, "1"),
            ({"projection": {"thread": {"id": "other"}, "messages": [], "runs": []}}, self.ARM, "2"),
            (self.v2(), dict(self.ARM, thread="other"), "2"),
            (self.v2(), dict(self.ARM, armed_at="not a time"), "2"),
            (self.v2(), {"thread": "t"}, "2"),
            ({"thread": {"id": "t", "messages": []}}, self.ARM, "1"),   # neither runs nor latestTurn
        )
        for answer, arm, proto in cases:
            with self.subTest(answer=answer, arm=arm, proto=proto):
                with self.assertRaises(api.ShapeError):
                    api.compact_arm_guard(answer, "t", arm, proto)


class TransportBaseTests(unittest.TestCase):
    def test_a_non_origin_base_never_dispatches_at_the_root_route(self):
        for base in ("http://127.0.0.1:1/other-server", "http://127.0.0.1:1?server=other",
                     "http://127.0.0.1:1#other-server", "http://user:pass@127.0.0.1:1",
                     "http://127.0.0.1:1?", "http://127.0.0.1:1#"):
            with self.subTest(base=base):
                once = mock.Mock(return_value=("success", {"sequence": 1}))
                with self.assertRaises(ValueError):
                    ws.call(base, "fixture", "orchestration.dispatchCommand",
                            {"type": "thread.settle", "commandId": "intent", "threadId": "t"}, _once=once)
                once.assert_not_called()

    def test_an_origin_with_a_root_slash_keeps_its_host_and_port(self):
        self.assertEqual(ws.parse_base("http://127.0.0.1:3790/"), ("127.0.0.1", 3790))


class HTTPErrorRedactionTests(unittest.TestCase):
    TOKEN = "fixture-http-bearer-0123456789abcdef"

    def run_failure(self, error_body, args=("snapshot",)):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/.well-known/t3/environment":
                    status, body = 200, '{"orchestrationProtocolVersion": 2}'
                else:
                    status, body = 401, error_body
                encoded = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/plain" if status == 401 else "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_args):
                pass

        # The module's guard already proved that the sandbox has only loopback and
        # cannot reach a live T3 server. The real CLI talks only to this local stub.
        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with tempfile.TemporaryDirectory() as td:
                    token_file = Path(td) / "token"
                    token_file.write_text(self.TOKEN)
                    env = dict(os.environ, OPS_T3_BASE=f"http://127.0.0.1:{server.server_port}",
                               OPS_T3_TOKEN_FILE=str(token_file), T3CODE_HOME=td,
                               OPS_STATE_DIR=td, OPS_T3_HTTP_TIMEOUT="2")
                    return subprocess.run(["bash", str(HERE.parent / "t3-api.sh"), *args], env=env,
                                          capture_output=True, text=True, timeout=5)
            finally:
                server.shutdown()
                worker.join(timeout=5)

    def assert_safe_failure(self, result):
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertNotIn(self.TOKEN, result.stdout + result.stderr)
        # At byte 290 the old 300-byte preview exposed just the bearer prefix.
        self.assertNotIn(self.TOKEN[:10], result.stdout + result.stderr)
        self.assertIn("HTTP 401", result.stderr)
        self.assertIn("permission denied", result.stderr)

    def test_an_echoed_bearer_at_the_start_of_an_error_body_is_hidden(self):
        self.assert_safe_failure(self.run_failure(self.TOKEN + ": permission denied"))

    def test_an_echoed_bearer_is_hidden_before_cutting_the_error_preview(self):
        prefix = "permission denied: "
        body = prefix + "x" * (290 - len(prefix)) + self.TOKEN + " tail"
        self.assert_safe_failure(self.run_failure(body))

    def test_a_bearer_in_the_failed_request_path_is_hidden(self):
        self.assert_safe_failure(self.run_failure("permission denied", ("thread", self.TOKEN)))


class TrickleSocket:
    """Each byte arrives before the socket timeout, but the whole frame takes much longer."""
    def __init__(self, data, clock, timeout=1):
        self.data = bytearray(data)
        self.clock = clock
        self.timeout = timeout

    def recv(self, _n):
        delay = 0.4
        if self.timeout < delay:
            self.clock[0] += self.timeout
            raise TimeoutError
        self.clock[0] += delay
        if not self.data:
            return b""
        return bytes([self.data.pop(0)])

    def sendall(self, _data):
        pass

    def settimeout(self, timeout):
        self.timeout = timeout

    def gettimeout(self):
        return self.timeout

    def close(self):
        pass


class DeadlineTests(unittest.TestCase):
    def test_trickled_frame_cannot_extend_the_call_deadline(self):
        clock = [0.0]
        payload = json.dumps({"_tag": "Exit", "requestId": "1",
                              "exit": {"_tag": "Success", "value": {"sequence": 9}}}).encode()
        sock = TrickleSocket(bytes([0x81, len(payload)]) + payload, clock)
        with mock.patch.object(ws, "handshake", return_value=ws.Conn(sock, b"")), \
                mock.patch.object(ws.time, "monotonic", side_effect=lambda: clock[0]), \
                self.assertRaises(ws.TransportLost):
            ws.call_once("h", 1, "fixture", "orchestration.dispatchCommand", {}, timeout=1)
        self.assertLessEqual(clock[0], 1.01)

    def test_trickled_upgrade_cannot_extend_the_handshake_deadline(self):
        clock = [0.0]
        sock = TrickleSocket(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n", clock)
        with mock.patch.object(ws.socket, "create_connection", return_value=sock), \
                mock.patch.object(ws.time, "monotonic", side_effect=lambda: clock[0]), \
                self.assertRaises(ws.TransportLost):
            ws.handshake("h", 1, "fixture", timeout=1)
        self.assertLessEqual(clock[0], 1.01)


class WaiterTests(unittest.TestCase):
    @staticmethod
    def function(name):
        # Execute the actual production function, with only its IO dependencies faked.
        # Extracting it avoids the script's CLI and any token, network or detached process.
        source = (HERE.parent / "t3-api.sh").read_text()
        match = re.search(r"^" + name + r"\(\) \{.*?^\}", source, re.MULTILINE | re.DOTALL)
        if match is None:
            raise AssertionError("production function missing: " + name)
        return match.group()

    def run_waiter(self, shell_body, operator_body="printf 'harness|wake\\n'", dispatch_code=0):
        with tempfile.TemporaryDirectory() as td:
            script = "\n".join((
                "set -uo pipefail", "T3_PROTO=2", "STEP_FILE=$1/steps", "CLOCK_FILE=$1/clock",
                "printf '0\\n' > \"$STEP_FILE\"", "printf '0\\n' > \"$CLOCK_FILE\"",
                "poll_ms() { echo 0; }", "sleep() { :; }",
                "now_ms() { local n; read -r n < \"$CLOCK_FILE\"; echo \"$((n + 100))\" > \"$CLOCK_FILE\"; echo \"$n\"; }",
                "waiter_log() { printf '%s\\n' \"$*\"; }",
                "shell_verdict() { local n; read -r n < \"$STEP_FILE\"; n=$((n + 1)); echo \"$n\" > \"$STEP_FILE\"; " + shell_body + "; }",
                "v2_operator_check() { " + operator_body + "; }",
                "settle_dispatch() { printf 'dispatch at %s\\n' \"$(cat \"$STEP_FILE\")\" >&2; return " + str(dispatch_code) + "; }",
                self.function("cmd_settle_waiter"),
                "cmd_settle_waiter t 2 old; rc=$?; printf 'result=%s\\n' \"$rc\"",
            ))
            result = subprocess.run(["bash", "-c", script, "waiter-test", td], capture_output=True,
                                    text=True, timeout=5, check=True)
        return result.stdout, result.stderr

    def test_read_failure_breaks_consecutive_idle_reads(self):
        out, err = self.run_waiter("case $n in 2) return 4 ;; 4) printf 'busy|run|old\\n' ;; "
                                   "*) printf 'idle||old\\n' ;; esac")
        self.assertIn("result=0", out)
        self.assertIn("dispatch at 6", err)
        self.assertNotIn("dispatch at 3", err)

    def test_five_failed_message_reads_end_the_wait(self):
        out, err = self.run_waiter("printf 'busy|run|new\\n'", operator_body="return 4")
        self.assertIn("message read failed (rc=4, 5 of 5 in a row)", out)
        self.assertIn("result=4", out)
        self.assertNotIn("dispatch at", err)

    def test_final_rpc_errors_do_not_get_fresh_command_ids(self):
        for rc in (4, 6, 12):
            with self.subTest(rc=rc):
                out, err = self.run_waiter("printf 'idle||old\\n'", dispatch_code=rc)
                self.assertIn(f"result={rc}", out)
                self.assertEqual(err.count("dispatch at"), 1)

    def test_domain_refusals_still_get_three_attempts(self):
        out, err = self.run_waiter("printf 'idle||old\\n'", dispatch_code=11)
        self.assertIn("result=11", out)
        self.assertEqual(err.count("dispatch at"), 3)


# ---- paged history (t3-api.sh history) ------------------------------------------------------

HT = "mcp:launch:hist%2Ftest"          # a ':' and a literal '%' sequence, as child ids carry
CHILD = "mcp:subagent:child-1"


def h_item(kind, at, tid=HT, mid=None, by="user", source="web", text="t"):
    item = {"type": kind, "id": "turn-item:" + at, "threadId": tid, "startedAt": at, "runId": "run-" + at}
    if kind == "user_message":
        item.update(messageId=mid, createdBy=by, creationSource=source, text=text)
    return {"item": item, "position": 0, "sourceItemId": item["id"], "sourceThreadId": tid, "visibility": "local"}


def h_page(items, more, cursor=None):
    return {"snapshotSequence": 7, "items": items, "nextCursor": cursor, "hasMoreHistory": more, "subagents": []}


# Two pages, newest first as the server returns them; each page is oldest first inside.
PAGE_NEW = h_page([h_item("user_message", "2026-12-01T10:00:00Z", mid="m3", text="third"),
                   h_item("assistant_message", "2026-12-01T10:01:00Z"),
                   h_item("user_message", "2026-12-01T10:02:00Z", tid=CHILD, mid="child-m", text="child"),
                   h_item("user_message", "2026-12-01T10:03:00Z", mid="m4", by="agent", source="server")],
                  True, "second#cursor+")
PAGE_OLD = h_page([h_item("checkpoint", "2026-12-01T08:00:00Z"),
                   h_item("user_message", "2026-12-01T08:30:00Z", mid="m1", text="first"),
                   h_item("user_message", "2026-12-01T09:00:00Z", mid="m2", source="mcp"),
                   h_item("user_message", "2026-12-01T10:00:00Z", mid="m3", text="third")], False)


class HistoryPureTests(unittest.TestCase):
    def test_two_pages_merge_oldest_first_without_duplicates(self):
        out = api.history_messages([PAGE_NEW, PAGE_OLD], HT, "start")
        self.assertEqual([m["id"] for m in out["messages"]], ["m1", "m2", "m3", "m4"])
        self.assertEqual(out["messages"][0], {"id": "m1", "role": "user", "text": "first",
                                              "createdAt": "2026-12-01T08:30:00Z", "createdBy": "user",
                                              "creationSource": "web", "runId": "run-2026-12-01T08:30:00Z"})
        self.assertEqual((out["reachedStart"], out["pages"], out["stopped"], out["earliestAt"]),
                         (True, 2, "start", "2026-12-01T08:00:00Z"))
        # Every origin is kept; the owner rule is the caller's.
        self.assertEqual([(m["createdBy"], m["creationSource"]) for m in out["messages"]][1:],
                         [("user", "mcp"), ("user", "web"), ("agent", "server")])

    def test_an_item_of_another_thread_is_ignored(self):
        out = api.history_messages([PAGE_NEW], HT, "max-pages")
        self.assertNotIn("child-m", [m["id"] for m in out["messages"]])
        self.assertEqual(out["otherThreadItems"], 1)
        older_child = h_page([h_item("assistant_message", "2026-11-01T00:00:00Z", tid=CHILD),
                              h_item("user_message", "2026-12-01T10:00:00Z", mid="m3")], True, "c")
        out = api.history_messages([older_child], HT, "until")
        self.assertEqual(out["earliestAt"], "2026-12-01T10:00:00Z", "a child's time must not move the start read")
        self.assertEqual(api.history_step(older_child, HT, api._until("2026-11-15T00:00:00Z"), "page"),
                         ("more", "c"), "a child's old item must not stop an --until read early")

    def test_until_stops_only_short_of_the_start(self):
        until = api._until("2026-12-01T10:00:30Z")
        self.assertEqual(api.history_step(PAGE_NEW, HT, until, "page"), ("until", None))
        self.assertEqual(api.history_step(PAGE_NEW, HT, api._until("2026-12-01T09:00:00Z"), "page"),
                         ("more", "second#cursor+"))
        self.assertEqual(api.history_step(PAGE_OLD, HT, until, "page"), ("start", None))
        self.assertFalse(api.history_messages([PAGE_NEW], HT, "until")["reachedStart"])
        self.assertFalse(api.history_messages([PAGE_NEW], HT, "max-pages")["reachedStart"])
        with self.assertRaises(ValueError):
            api._until("yesterday")

    def test_unreadable_pages_fail_loud(self):
        cases = {"detached": dict(PAGE_NEW, detached=True), "more without a cursor": dict(PAGE_NEW, nextCursor=None),
                 "hasMoreHistory not a bool": dict(PAGE_NEW, hasMoreHistory="yes"),
                 "items not a list": dict(PAGE_NEW, items={})}
        for name, page in cases.items():
            with self.subTest(name):
                with self.assertRaises(api.ShapeError):
                    api.history_step(page, HT, None, "page")
        bad = h_page([h_item("user_message", "2026-12-01T10:00:00Z", mid="")], False)
        with self.assertRaises(api.ShapeError):
            api.history_messages([bad], HT, "start")


class HistoryCLITests(unittest.TestCase):
    """The real `t3-api.sh history` against a loopback stub. PATH shims record the argv of
    every curl and python3 it starts, so the token can be shown absent from all of them."""
    TOKEN = "fixture-history-bearer-0123456789abcdef"
    C0 = "v1+seq/9=a&b c%2F?x"

    META_THREAD = {"id": HT, "title": "Meta thread", "group": {"id": "g-1", "name": "A group"},
                   "issues": [{"tracker": "example", "key": "EX-1", "url": "https://tracker.example/issue/EX-1"}]}

    def run_history(self, *args, proto=2, bounded_more=True, command=("history", HT), v1_thread=None):
        pages = {self.C0: PAGE_NEW, "second#cursor+": PAGE_OLD}
        bounded_msgs = [{"id": "b1", "role": "user", "text": "latest", "createdAt": "2026-12-01T11:00:00Z",
                         "createdBy": "user", "creationSource": "web", "runId": "run-b1"}]
        bounded = {"projection": {"thread": dict(self.META_THREAD), "messages": bounded_msgs}, "hasMoreHistory": bounded_more,
                   "historyCursor": self.C0 if bounded_more else None, "snapshotSequence": 7}
        seen = []
        qid = "/api/orchestration/threads/" + urllib.parse.quote(HT, safe="")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append({"path": self.path, "auth": self.headers.get("Authorization") == "Bearer " + HistoryCLITests.TOKEN,
                             "proto": self.headers.get("x-t3-orchestration-protocol")})
                path, _, query = self.path.partition("?")
                q = urllib.parse.parse_qs(query, keep_blank_values=True)
                if path == "/.well-known/t3/environment":
                    status, body = 200, {"orchestrationProtocolVersion": proto}
                elif path == qid + "/bounded":
                    status, body = 200, bounded
                elif path == qid + "/history" and q.get("cursor", [""])[0] in pages:
                    status, body = 200, pages[q["cursor"][0]]
                elif v1_thread is not None and path == "/api/orchestration/threads/" + HT:
                    # the V1 route: the raw id, turnLimit in the query
                    status, body = 200, dict(v1_thread, seenQuery=query)
                else:
                    status, body = 404, {"error": "not found"}
                encoded = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_args):
                pass

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with tempfile.TemporaryDirectory() as td:
                    token_file = Path(td) / "token"
                    token_file.write_text(self.TOKEN)
                    shims, arglog = Path(td) / "bin", Path(td) / "argv.log"
                    shims.mkdir()
                    for name in ("curl", "python3"):
                        real = shutil.which(name)
                        (shims / name).write_text("#!/bin/sh\n{ printf '%s' '" + name + "'; for a in \"$@\"; do "
                                                  "printf ' %s' \"$a\"; done; printf '\\n'; } >> '" + str(arglog) +
                                                  "'\nexec '" + real + "' \"$@\"\n")
                        (shims / name).chmod(0o755)
                    env = dict(os.environ, OPS_T3_BASE=f"http://127.0.0.1:{server.server_port}",
                               OPS_T3_TOKEN_FILE=str(token_file), T3CODE_HOME=td, OPS_STATE_DIR=td,
                               OPS_T3_HTTP_TIMEOUT="5", PATH=str(shims) + os.pathsep + os.environ["PATH"])
                    result = subprocess.run(["bash", str(HERE.parent / "t3-api.sh"), *command, *args], env=env,
                                            capture_output=True, text=True, timeout=30)
                    argv = arglog.read_text() if arglog.exists() else ""
            finally:
                server.shutdown()
                worker.join(timeout=5)
        return result, seen, argv

    def assert_no_token(self, result, argv):
        self.assertIn("curl", argv, "the shim saw no curl: the argv proof proves nothing")
        self.assertNotIn(self.TOKEN, argv)
        self.assertNotIn(self.TOKEN[:12], argv)
        self.assertNotIn(self.TOKEN, result.stdout + result.stderr)

    def test_pages_are_followed_with_the_cursor_url_encoded(self):
        result, seen, argv = self.run_history()
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual([m["id"] for m in out["messages"]], ["m1", "m2", "m3", "m4"])
        self.assertEqual((out["pages"], out["stopped"], out["reachedStart"], out["otherThreadItems"]),
                         (2, "start", True, 1))
        hist = [r for r in seen if "/history?" in r["path"]]
        self.assertEqual(len(hist), 2)
        first_query = hist[0]["path"].split("?", 1)[1]
        self.assertEqual(first_query, "cursor=" + urllib.parse.quote(self.C0, safe="") + "&view=conversation")
        self.assertEqual(urllib.parse.parse_qs(hist[1]["path"].split("?", 1)[1])["cursor"], ["second#cursor+"])
        api_reads = [r for r in seen if r["path"].startswith("/api/")]
        self.assertTrue(all(r["auth"] and r["proto"] == "2" for r in api_reads), api_reads)
        self.assertTrue(all(r["auth"] for r in seen))
        self.assert_no_token(result, argv)

    def test_until_stops_early_short_of_the_start(self):
        result, seen, argv = self.run_history("--until", "2026-12-01T10:00:30Z")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual((out["pages"], out["stopped"], out["reachedStart"]), (1, "until", False))
        self.assertEqual([m["id"] for m in out["messages"]], ["m3", "m4"])
        self.assertEqual(len([r for r in seen if "/history?" in r["path"]]), 1)
        self.assert_no_token(result, argv)

    def test_the_page_cap_stops_and_says_so(self):
        result, seen, _ = self.run_history("--max-pages", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual((out["pages"], out["stopped"], out["reachedStart"]), (1, "max-pages", False))

    def test_a_thread_bounded_already_holds_needs_no_page(self):
        result, seen, _ = self.run_history(bounded_more=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual((out["pages"], out["stopped"], out["reachedStart"], out["messages"]),
                         (0, "no-history", True, []))
        self.assertFalse([r for r in seen if "/history" in r["path"]])

    def test_thread_messages_reads_bounded_alone(self):
        result, seen, argv = self.run_history(command=("thread-messages", HT))
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(out["thread"]["id"], HT)
        self.assertEqual([(m["id"], m["turnId"]) for m in out["thread"]["messages"]], [("b1", "run-b1")])
        self.assertEqual((out["page"]["hasMoreHistory"], out["page"]["historyCursor"]), (True, self.C0))
        paths = [r["path"].split("?")[0] for r in seen]
        self.assertFalse([p for p in paths if p.endswith("/shell")], "thread-messages must not read the shell")
        self.assertEqual(len([p for p in paths if p.endswith("/bounded")]), 1)
        self.assert_no_token(result, argv)
        self.assertEqual(self.run_history(command=("thread-messages", "no-such-thread"))[0].returncode, 5)

    def test_thread_meta_reads_bounded_alone_and_keeps_issues_title_group(self):
        # A caller reads thread.issues, title and group through this; the shell (every thread on
        # the box, 10 s on a busy host) must not be read for them.
        result, seen, argv = self.run_history(command=("thread-meta", HT))
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(out["thread"], self.META_THREAD)
        self.assertEqual(out["t3ApiCompat"], "thread-meta-from-v2-bounded")
        self.assertEqual(out["snapshotSequence"], 7)
        paths = [r["path"].split("?")[0] for r in seen]
        self.assertFalse([p for p in paths if p.endswith("/shell")], "thread-meta must not read the shell")
        self.assertEqual(len([p for p in paths if p.endswith("/bounded")]), 1)
        self.assertFalse([p for p in paths if "/history" in p])
        self.assert_no_token(result, argv)

    def test_thread_meta_unknown_thread_is_5_and_bad_arguments_are_usage(self):
        self.assertEqual(self.run_history(command=("thread-meta", "no-such-thread"))[0].returncode, 5)
        self.assertEqual(self.run_history(command=("thread-meta",))[0].returncode, 2)
        self.assertEqual(self.run_history(command=("thread-meta", HT, "extra"))[0].returncode, 2)
        self.assertEqual(self.run_history(command=("thread-meta", ""))[0].returncode, 2)

    def test_thread_meta_a_bounded_for_another_thread_is_refused(self):
        # /bounded answering with a different thread's record must not be taken as this one's
        # (the issue links and group would be the wrong thread's).
        with mock.patch.object(type(self), "META_THREAD", dict(self.META_THREAD, id="someone-else")):
            result, _, _ = self.run_history(command=("thread-meta", HT))
        self.assertEqual(result.returncode, 6, result.stderr)

    def test_thread_meta_on_v1_is_the_old_thread_read(self):
        v1 = {"thread": {"id": HT, "title": "v1 title", "issues": []}}
        result, seen, _ = self.run_history(command=("thread-meta", HT), proto=1, v1_thread=v1)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual((out["thread"]["title"], out["seenQuery"]), ("v1 title", "turnLimit=1"))
        self.assertFalse([r for r in seen if r["path"].endswith("/bounded") or r["path"].endswith("/shell")])

    def test_v1_refuses_and_bad_arguments_are_usage(self):
        result, seen, _ = self.run_history(proto=1)
        self.assertEqual(result.returncode, 8, result.stderr)
        self.assertIn("protocol 2", result.stderr)
        self.assertEqual([r["path"] for r in seen], ["/.well-known/t3/environment"])
        for args in (("--until", "yesterday"), ("--max-pages", "0"), ("--max-pages", "1;id"), ("--detach",)):
            with self.subTest(args=args):
                self.assertEqual(self.run_history(*args)[0].returncode, 2)


if __name__ == "__main__":
    unittest.main()
