#!/usr/bin/env python3
"""Behavior tests for bin/card, the per-thread card printed back after a compaction.

A wrong card sends the next session the wrong way, so these cases test the rules
a wrong card would break: identity (no key, a lane), what counts as the Operator's words
(quote verification, harness and unknown-origin messages), the backlog
dispositions, hold provenance, the review cursor and what moves
substantive_updated, the limits, secret refusal, the post-compaction print's cap
and its counts, a corrupt file never replaced, and two processes writing at once.
Every case runs the real script against a throwaway OPS_STATE_DIR,
CC_CYCLE_RUNDIR and HOME, with T3 replaced by a CARD_T3_FIXTURE file and
CARD_T3_API pointed at a path that does not exist, so no case can reach a real
thread or ~/.local/state.
"""
import os, runpy; runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "sandbox_guard.py"))["require"]()

import json
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

CARD = Path(__file__).resolve().parent.parent / "card"
ASKS = Path(__file__).resolve().parent.parent / "asks"
T1 = "aaaaaaaa-1111-4111-8111-111111111111"
M1 = "11111111-0000-4000-8000-000000000001"
M2 = "11111111-0000-4000-8000-000000000002"
M3 = "11111111-0000-4000-8000-000000000003"
SRV = "11111111-0000-4000-8000-0000000000s1"
MCP = "11111111-0000-4000-8000-0000000000m1"
ODD = "11111111-0000-4000-8000-0000000000x1"


def msg(mid, at, text, role="user", by="user", source="web"):
    return {"id": mid, "role": role, "createdBy": by, "creationSource": source, "createdAt": at, "text": text,
            "runId": "run:1", "turnId": "run:1"}


BASE_MESSAGES = [
    msg(SRV, "2026-12-01T09:59:00.000Z", "/compact", source="server"),
    msg(M1, "2026-12-01T10:00:00.000Z", "Build the thread card so   compactions stop\nlosing the mission. "
        "Done when both suites pass on my two boxes."),
    msg("a1", "2026-12-01T10:01:00.000Z", "On it.", role="assistant", by="agent", source="provider"),
    msg(MCP, "2026-12-01T10:30:00.000Z", "Lane report: done.", source="mcp"),
    msg(M2, "2026-12-01T11:00:00.000Z", "Hold the deploy until I say go. Also add a retry test."),
    msg(M3, "2026-12-01T13:00:00.000Z", "Go ahead with the deploy."),
]


class CardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="card-test.")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.cards = self.state / "cards"
        self.rundir = self.root / "run"
        self.fixture = self.root / "t3.json"
        self.history = self.root / "t3-history.json"
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("T3CODE_THREAD_ID", "CARD_THREAD", "ASKS_THREAD", "CARD_ASKS", "CARD_T3_FIXTURE",
                                 "CARD_T3_HISTORY_FIXTURE", "CARD_NOW", "CC_THREAD_CARD", "OPS_LANE_CLASS")}
        self.env.update(OPS_STATE_DIR=str(self.state), CC_CYCLE_RUNDIR=str(self.rundir),
                        HOME=str(self.root / "home"), CARD_THREAD=T1, CARD_T3_FIXTURE=str(self.fixture),
                        CARD_T3_API=str(self.root / "no-such-t3-api.sh"), OPS_LANE_CLASS="foreman",
                        LANE_CLASS_NO_DB="1", CARD_NOW="2026-12-01T12:00:00Z", PYTHONDONTWRITEBYTECODE="1")
        self.set_messages(BASE_MESSAGES)

    # --- helpers -----------------------------------------------------------------

    def set_messages(self, messages, has_more=False, thread=T1):
        self.fixture.write_text(json.dumps({"thread": {"id": thread, "messages": messages},
                                            "page": {"hasMoreHistory": has_more,
                                                     "historyCursor": "c" if has_more else None}}))

    def run_card(self, *args, at=None, env=None, **extra):
        e = dict(env or self.env)
        if at:
            e["CARD_NOW"] = at
        e.update(extra)
        return subprocess.run([sys.executable, str(CARD), *args], capture_output=True, text=True, env=e,
                              timeout=60, stdin=subprocess.DEVNULL)

    def ok(self, *args, **kw):
        p = self.run_card(*args, **kw)
        self.assertEqual(p.returncode, 0, "card %s: %s%s" % (args, p.stderr, p.stdout))
        return p

    def code(self, expected, *args, **kw):
        p = self.run_card(*args, **kw)
        self.assertEqual(p.returncode, expected, "card %s: %s%s" % (args, p.stderr, p.stdout))
        return p

    def card_path(self, thread=T1):
        return self.cards / (thread + ".json")

    def doc(self):
        return json.loads(self.card_path().read_text())

    def init(self):
        self.ok("init", at="2026-12-01T12:00:00Z")

    def snapshot(self):
        return self.card_path().read_bytes()

    # --- identity --------------------------------------------------------------

    def test_no_thread_key_exits_5_for_every_command(self):
        env = dict(self.env)
        env.pop("CARD_THREAD")
        for args in (["init"], ["show"], ["show", "--resume"], ["check", "--json"], ["messages"], ["add", "x"],
                     ["seen-compaction"], ["reviewed", "--through", M1], ["how", "add", "x"]):
            p = self.run_card(*args, env=env)
            self.assertEqual(p.returncode, 5, args)
            self.assertIn("no thread key", p.stderr)
            self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
        self.assertFalse(self.state.exists(), "no key must write nothing")

    def test_t3_thread_id_is_the_key_with_compact_cycle_file_name(self):
        env = dict(self.env)
        env.pop("CARD_THREAD")
        env["T3CODE_THREAD_ID"] = "thread:odd.id x"
        self.set_messages([], thread="thread:odd.id x")
        p = self.run_card("init", env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.cards / "thread-odd-id-x.json").exists())
        self.assertEqual(json.loads((self.cards / "thread-odd-id-x.json").read_text())["thread"], "thread:odd.id x")

    def test_lanes_are_refused_every_write_and_may_still_read(self):
        self.init()
        before = self.snapshot()
        writes = (["init"], ["add", "x"], ["set", "1", "parked"], ["close", "1", "done"], ["milestone", "m"],
                  ["how", "add", "x"], ["plan", "add", "x"], ["seen-compaction"],
                  ["mission", "m", "--words", "Build the thread card", "--source", M1],
                  ["hold", "add", "h", "--by", "Operator", "--words", "w", "--source", "s", "--lifts", "l"],
                  ["reviewed", "--through", M1, "--nothing-changes"])
        for lane in ("t3-lane", "agent-lane"):
            for args in writes:
                p = self.run_card(*args, OPS_LANE_CLASS=lane)
                self.assertEqual(p.returncode, 7, (lane, args, p.stderr))
                self.assertIn("lane", p.stderr)
            self.assertEqual(self.run_card("show", "--line", OPS_LANE_CLASS=lane).returncode, 0)
            self.assertEqual(self.run_card("check", "--json", OPS_LANE_CLASS=lane).returncode, 0)
        self.assertEqual(self.snapshot(), before, "a refused lane changed the card")

    def test_card_file_and_directory_modes(self):
        self.init()
        self.assertEqual(stat.S_IMODE(self.cards.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.card_path().stat().st_mode), 0o600)
        self.ok("add", "item")
        self.assertEqual(stat.S_IMODE(self.card_path().stat().st_mode), 0o600)
        leftovers = [n for n in os.listdir(self.cards) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_off_switch_does_not_stop_card(self):
        self.ok("init", CC_THREAD_CARD="0")
        self.ok("add", "still works", CC_THREAD_CARD="0")
        self.assertEqual(self.doc()["backlog"][0]["text"], "still works")

    # --- init --------------------------------------------------------------------

    def test_init_seeds_mission_from_first_owner_message_not_a_harness_send(self):
        p = self.ok("init", "--json")
        out = json.loads(p.stdout)
        self.assertTrue(out["created"] and out["mission_seeded"])
        mission = self.doc()["mission"]
        self.assertEqual(mission["source"]["message_id"], M1)
        self.assertEqual(mission["source"]["at"], "2026-12-01T10:00:00.000Z")
        self.assertTrue(mission["words"].startswith("Build the thread card so compactions stop losing"))
        self.assertTrue(mission["seeded"])
        self.assertFalse(mission["unverified"])
        self.assertEqual(self.doc()["done_when"]["text"], "")

    def test_init_leaves_mission_unset_when_first_message_is_not_readable(self):
        self.set_messages(BASE_MESSAGES[2:], has_more=True)
        out = json.loads(self.ok("init", "--json").stdout)
        self.assertTrue(out["created"])
        self.assertFalse(out["mission_seeded"])
        self.assertIn("first message is not readable: the older history could not be read", out["why"])
        self.assertEqual(self.doc()["mission"]["text"], "")

    def test_init_leaves_mission_unset_when_t3_fails_and_still_creates(self):
        self.fixture.unlink()
        p = self.ok("init")
        self.assertIn("Mission left unset", p.stdout)
        self.assertIn("T3 could not be read", p.stdout)
        self.assertEqual(self.doc()["mission"]["text"], "")

    def test_init_does_not_seed_from_unknown_origin(self):
        self.set_messages([msg(ODD, "2026-12-01T10:00:00Z", "Mission text", source="cli")])
        out = json.loads(self.ok("init", "--json").stdout)
        self.assertFalse(out["mission_seeded"])
        self.assertIn("unknown origin", out["why"])

    def test_init_twice_changes_nothing(self):
        self.init()
        self.ok("add", "keep me")
        before = self.snapshot()
        p = self.ok("init", at="2026-12-02T00:00:00Z")
        self.assertIn("already exists", p.stdout)
        self.assertEqual(self.snapshot(), before)

    def test_corrupt_card_is_reported_and_never_replaced(self):
        self.cards.mkdir(parents=True)
        self.card_path().write_text("{not json")
        for args in (["init"], ["add", "x"], ["show"], ["seen-compaction"]):
            p = self.code(1, *args)
            self.assertIn("not valid JSON", p.stderr)
        p = self.code(1, "show", "--resume")
        self.assertEqual(len(p.stdout.strip().splitlines()), 1, p.stdout)
        rep = json.loads(self.ok("check", "--json").stdout)
        self.assertFalse(rep["ok"])
        self.assertEqual(self.card_path().read_text(), "{not json")

    def test_card_of_another_thread_is_refused(self):
        self.init()
        doc = self.doc()
        doc["thread"] = "someone-else"
        self.card_path().write_text(json.dumps(doc))
        self.code(1, "add", "x")

    def test_write_without_a_card_exits_5(self):
        for args in (["add", "x"], ["how", "add", "x"], ["seen-compaction"], ["show", "--line"],
                     ["mission", "m", "--words", "Build the thread card", "--source", M1]):
            self.code(5, *args)
        self.assertFalse(self.card_path().exists())

    # --- quotes of the Operator ---------------------------------------------------

    def test_mission_quote_is_verified_whitespace_normalized(self):
        self.init()
        self.ok("mission", "Stop losing the mission", "--words", "compactions stop losing  the\tmission",
                "--source", M1, at="2026-12-01T12:05:00Z")
        m = self.doc()["mission"]
        self.assertEqual((m["text"], m["source"]["message_id"], m["unverified"]),
                         ("Stop losing the mission", M1, False))
        self.assertEqual(m["words"], "compactions stop losing the mission")
        self.assertEqual(len(m["history"]), 1, "the seeded mission is kept as an earlier version")
        self.assertEqual(self.doc()["substantive_updated"], "2026-12-01T12:05:00.000Z")

    def test_first_resolves_to_the_first_owner_message(self):
        self.init()
        self.ok("done-when", "Both suites pass", "--words", "Done when both suites pass", "--source", "first")
        self.assertEqual(self.doc()["done_when"]["source"]["message_id"], M1)

    def test_unverifiable_quotes_are_refused_with_exit_2_and_change_nothing(self):
        self.init()
        before = self.snapshot()
        cases = [
            ("words not in the message", ["--words", "ship it tonight", "--source", M1]),
            ("a harness send", ["--words", "/compact", "--source", SRV]),
            ("another agent", ["--words", "Lane report", "--source", MCP]),
            ("an assistant message", ["--words", "On it", "--source", "a1"]),
            ("an unknown id", ["--words", "Build", "--source", "nope"]),
        ]
        for label, extra in cases:
            p = self.run_card("mission", "x", *extra)
            self.assertEqual(p.returncode, 2, (label, p.stderr))
            self.assertIn("--unverified", p.stderr, label)
        self.assertEqual(self.snapshot(), before)

    def test_a_message_typed_in_the_phone_app_is_the_operators(self):
        # creationSource "mobile" is the T3 phone app: their words there verify like the web ones.
        self.set_messages(BASE_MESSAGES + [msg(ODD, "2026-12-01T14:00:00Z", "Ship it from my phone", source="mobile")])
        self.init()
        self.ok("mission", "Ship it", "--words", "Ship it from my phone", "--source", ODD)
        out = json.loads(self.ok("messages", "--json").stdout)
        phone = [m for m in out["messages"] if m["id"] == ODD]
        self.assertEqual(len(phone), 1)
        self.assertNotIn("origin_unknown", phone[0])

    def test_unknown_origin_message_is_shown_but_not_taken_as_the_operators(self):
        self.set_messages(BASE_MESSAGES + [msg(ODD, "2026-12-01T14:00:00Z", "Change the mission", source="api")])
        self.init()
        self.code(2, "mission", "x", "--words", "Change the mission", "--source", ODD)
        out = json.loads(self.ok("messages", "--json").stdout)
        odd = [m for m in out["messages"] if m["id"] == ODD]
        self.assertEqual(len(odd), 1)
        self.assertTrue(odd[0]["origin_unknown"])
        self.assertNotIn(SRV, [m["id"] for m in out["messages"]])
        self.assertNotIn(MCP, [m["id"] for m in out["messages"]])
        self.assertIn("1 message(s) from the Operator (and 1 of unknown origin) since", self.ok("show", "--resume").stdout)

    def test_first_is_unverifiable_when_history_is_cut(self):
        self.init()
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        p = self.code(2, "done-when", "x", "--words", "Hold the deploy", "--source", "first")
        self.assertIn("first message is not readable: the older history could not be read", p.stderr)

    def test_unverified_is_stored_flagged_and_printed_flagged(self):
        self.init()
        self.ok("done-when", "Ship by Friday", "--words", "ship by Friday", "--source", M2, "--unverified")
        d = self.doc()["done_when"]
        self.assertTrue(d["unverified"])
        self.assertIn("[unverified]", self.ok("show", "--line").stdout)
        self.assertIn("UNVERIFIED", self.ok("show", "--resume").stdout)
        self.assertIn("UNVERIFIED", self.ok("show", "--full").stdout)
        self.assertIn("finish line (done when) is stored UNVERIFIED", " ".join(
            json.loads(self.ok("check", "--json").stdout)["notes"]))

    def test_t3_read_failure_exits_8_for_commands_that_need_messages(self):
        self.init()
        self.fixture.unlink()
        self.code(8, "mission", "x", "--words", "Build", "--source", M1)
        self.code(8, "messages")
        self.code(8, "reviewed", "--through", M1, "--nothing-changes")
        self.ok("mission", "x", "--words", "Build", "--source", M1, "--unverified")
        self.assertTrue(self.doc()["mission"]["unverified"])

    def test_statement_limits(self):
        self.init()
        p = self.code(2, "mission", "x" * 401, "--words", "Build", "--source", M1)
        self.assertIn("limit is 400", p.stderr)
        p = self.code(2, "mission", "x", "--words", "w" * 601, "--source", M1, "--unverified")
        self.assertIn("limit is 600", p.stderr)
        self.ok("mission", "x" * 400, "--words", "Build", "--source", M1)

    # --- secrets -----------------------------------------------------------------

    def test_secret_shapes_are_refused_with_exit_6(self):
        self.init()
        before = self.snapshot()
        token = "ghp_" + "A1b2C3d4" * 5
        for args in (["add", "use " + token], ["how", "add", "export AWS=AKIA" + "ABCDEFGHIJKLMNOP"],
                     ["plan", "add", "password=hunter2hunter2"],
                     ["hold", "add", "h", "--by", "Operator", "--words", "sk-ant-" + "x" * 30, "--source", "s",
                      "--lifts", "l"],
                     ["mission", "m", "--words", "-----BEGIN RSA PRIVATE KEY-----", "--source", M1, "--unverified"],
                     ["close", "1", "done", "--note", "xoxb-1234567890-abc"]):
            p = self.run_card(*args)
            self.assertEqual(p.returncode, 6, (args, p.stderr))
            self.assertIn("secret shape", p.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_an_age_post_quantum_identity_is_refused_with_exit_6(self):
        # age 1.4's age-keygen makes AGE-SECRET-KEY-PQ-1... identities by default; the classical shape alone misses them.
        self.init()
        before = self.snapshot()
        for secret in ("AGE-SECRET-KEY-PQ-" + "1ABCDEFGHIJKLMNOPQRSTUVWX", "AGE-SECRET-KEY-" + "1ABCDEFGHIJKLMNOPQRSTUVWX"):
            p = self.run_card("add", "use " + secret)
            self.assertEqual(p.returncode, 6, (secret[:18], p.stderr))
            self.assertIn("secret shape", p.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_a_pointer_to_a_secret_is_not_refused(self):
        self.init()
        self.ok("how", "add", "password: see the vault entry for the jump box")

    # --- backlog dispositions ----------------------------------------------------

    def test_close_dispositions_and_next_item(self):
        self.init()
        self.ok("add", "first")
        self.ok("add", "second")
        self.ok("add", "third", "--state", "parked")
        p = self.code(2, "close", "1", "declined")
        self.assertIn("--by", p.stderr)
        p = self.code(2, "close", "1", "handed")
        self.assertIn("--to", p.stderr)
        self.code(2, "close", "1", "done", "--by", "Operator")
        self.assertEqual(len(self.doc()["backlog"]), 3, "a refused close removed an item")
        p = self.ok("close", "1", "declined", "--by", "Operator", "--note", "not needed")
        self.assertEqual(p.stdout.strip(), "Next: #2 second")
        p = self.ok("close", "2", "handed", "--to", "tracker#123")
        self.assertEqual(p.stdout.strip(), "Next: #3 third (parked)")
        p = self.ok("close", "3", "done")
        self.assertEqual(p.stdout.strip(), "Backlog is empty")
        closed = {c["id"]: c for c in self.doc()["closed"]}
        self.assertEqual((closed[1]["how"], closed[1]["by"], closed[1]["note"]), ("declined", "Operator", "not needed"))
        self.assertEqual((closed[2]["how"], closed[2]["to"]), ("handed", "tracker#123"))
        self.assertEqual(closed[3]["how"], "done")
        self.code(2, "close", "3", "done")
        self.code(2, "close", "9", "done")

    def test_next_prefers_in_flight_then_next(self):
        self.init()
        self.ok("add", "a")
        self.ok("add", "b", "--waiting-on", "Operator")
        self.ok("add", "c")
        self.ok("set", "3", "flight")
        self.assertEqual(self.ok("milestone", "landed X").stdout.strip(), "Next: #3 c")

    def test_ids_are_never_reused(self):
        self.init()
        self.ok("add", "a")
        self.ok("close", "1", "done")
        self.ok("milestone", "m")
        self.ok("add", "b")
        self.assertEqual(self.doc()["backlog"][0]["id"], 3)

    def test_add_and_set_rules(self):
        self.init()
        self.code(2, "add", "x", "--state", "waiting")
        self.code(2, "add", "x", "--state", "next", "--waiting-on", "Operator")
        self.code(2, "add", "x", "--side")
        self.code(2, "add", "x", "--opened-by", "Operator")
        p = self.code(2, "add", "x" * 161)
        self.assertIn("limit is 160", p.stderr)
        self.ok("add", "side thing", "--side", "--opened-by", "Operator")
        item = self.doc()["backlog"][0]
        self.assertEqual((item["side"], item["opened_by"], item["state"]), (True, "Operator", "next"))
        self.code(2, "set", "1", "waiting")
        self.code(2, "set", "1", "parked", "Operator")
        self.code(2, "set", "1", "done")
        self.ok("set", "1", "waiting", "Operator", at="2026-12-01T12:30:00Z")
        item = self.doc()["backlog"][0]
        self.assertEqual((item["state"], item["waiting_on"], item["since"]),
                         ("waiting", "Operator", "2026-12-01T12:30:00.000Z"))
        self.assertIn("Open: 1 (1 waiting on you)", self.ok("show", "--line").stdout)
        self.assertIn("already open as #1", self.ok("add", "side thing").stdout)
        self.assertEqual(len(self.doc()["backlog"]), 1)

    # --- what moves substantive_updated ------------------------------------------

    def test_substantive_updated_moves_only_on_mission_finish_backlog_and_holds(self):
        self.init()
        self.ok("add", "a")
        self.ok("hold", "add", "h", "--by", "Operator", "--words", "w", "--source", "standing order 2026-11-27",
                "--lifts", "l")
        steps = [
            (False, ["how", "add", "h1"]), (False, ["how", "rm", "1"]), (False, ["plan", "add", "p1"]),
            (False, ["plan", "rm", "1"]), (False, ["milestone", "m"]), (False, ["seen-compaction"]),
            (False, ["reviewed", "--through", M1, "--nothing-changes"]),
            (True, ["mission", "m", "--words", "Build the thread card", "--source", M1]),
            (True, ["done-when", "d", "--words", "both suites pass", "--source", M1]),
            (True, ["add", "b"]), (True, ["set", "1", "parked"]), (True, ["close", "1", "done"]),
            (True, ["hold", "add", "h2", "--by", "Operator", "--words", "Hold the deploy", "--source", M2,
                    "--lifts", "go"]),
            (True, ["hold", "lift", "1", "--words", "Go ahead with the deploy", "--source", M3]),
        ]
        minute = 10
        for moves, args in steps:
            minute += 1
            at = "2026-12-01T12:%02d:00Z" % minute
            before = self.doc()["substantive_updated"]
            self.ok(*args, at=at)
            after = self.doc()
            self.assertEqual(after["updated"], at.replace("Z", ".000Z"), args)
            if moves:
                self.assertEqual(after["substantive_updated"], at.replace("Z", ".000Z"), args)
            else:
                self.assertEqual(after["substantive_updated"], before, args)

    # --- how and plan ------------------------------------------------------------

    def test_how_and_plan_limits(self):
        self.init()
        for i in range(15):
            self.ok("how", "add", "how %d" % i)
        p = self.code(2, "how", "add", "one more")
        self.assertIn("15", p.stderr)
        self.code(2, "how", "add", "x" * 201)
        self.ok("how", "rm", "3")
        self.code(2, "how", "rm", "3")
        self.ok("how", "add", "fits again")
        self.assertEqual(self.doc()["how"][-1]["n"], 16)
        for i in range(12):
            self.ok("plan", "add", "plan %d" % i)
        p = self.code(2, "plan", "add", "one more")
        self.assertIn("12", p.stderr)
        self.code(2, "plan", "add", "x" * 201)

    # --- holds -------------------------------------------------------------------

    def test_hold_needs_every_provenance_field(self):
        self.init()
        full = ["--by", "Operator", "--words", "w", "--source", "s", "--lifts", "l"]
        for drop in range(0, len(full), 2):
            args = full[:drop] + full[drop + 2:]
            self.code(2, "hold", "add", "h", *args)
        self.code(2, "hold", "add", "h", "--by", "", "--words", "w", "--source", "s", "--lifts", "l")
        self.assertEqual(self.doc()["holds"], [])

    def test_hold_words_are_checked_when_the_source_is_a_message(self):
        self.init()
        p = self.code(2, "hold", "add", "No deploy", "--by", "Operator", "--words", "never deploy", "--source", M2,
                      "--lifts", "go")
        self.assertIn("do not occur", p.stderr)
        self.code(2, "hold", "add", "No deploy", "--by", "Operator", "--words", "x", "--source",
                  "22222222-0000-4000-8000-000000000009", "--lifts", "go")
        self.ok("hold", "add", "No deploy", "--by", "Operator", "--words", "Hold the deploy until I say go",
                "--source", M2, "--lifts", "the Operator says go")
        self.ok("hold", "add", "No prod writes", "--by", "Operator", "--words", "no prod writes in work hours",
                "--source", "how-i-work.md standing order 2026-10-21", "--lifts", "after 18:00")
        h1, h2 = self.doc()["holds"]
        self.assertTrue(h1["verified"])
        self.assertEqual(h1["source_at"], "2026-12-01T11:00:00.000Z")
        self.assertFalse(h2["verified"])
        out = self.ok("show", "--resume").stdout
        self.assertIn('set by Operator', out)
        self.assertIn('words: "Hold the deploy until I say go"', out)
        self.assertIn("lifts when: the Operator says go", out)
        self.assertIn("standing order 2026-10-21 (not checked)", out)

    def test_hold_limit_counts_active_holds_and_lift_is_once(self):
        self.init()
        for i in range(12):
            self.ok("hold", "add", "h%d" % i, "--by", "Operator", "--words", "w", "--source", "order %d" % i,
                    "--lifts", "l")
        p = self.code(2, "hold", "add", "h12", "--by", "Operator", "--words", "w", "--source", "o", "--lifts", "l")
        self.assertIn("12", p.stderr)
        self.ok("hold", "lift", "1", "--words", "Go ahead with the deploy", "--source", M3)
        self.code(2, "hold", "lift", "1", "--words", "again")
        self.code(2, "hold", "lift", "99", "--words", "x")
        self.ok("hold", "add", "h12", "--by", "Operator", "--words", "w", "--source", "o", "--lifts", "l")
        lifted = self.doc()["holds"][0]["lifted"]
        self.assertEqual((lifted["words"], lifted["source"], lifted["verified"]),
                         ("Go ahead with the deploy", M3, True))
        self.code(2, "hold", "lift", "2", "--words", "not their words", "--source", M3)
        self.assertNotIn("h0\n", self.ok("show", "--resume").stdout)

    # --- messages and the review cursor ------------------------------------------

    def test_messages_unreviewed_follow_the_cursor(self):
        self.init()
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        self.assertEqual(set(out), {"messages", "more", "history_gap"})
        self.assertEqual([m["id"] for m in out["messages"]], [M1, M2, M3])
        self.assertFalse(out["history_gap"])
        self.ok("reviewed", "--through", M2, "--nothing-changes")
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        self.assertEqual([m["id"] for m in out["messages"]], [M3])
        out = json.loads(self.ok("messages", "--json").stdout)
        self.assertEqual(len(out["messages"]), 3)

    def test_reviewed_through_a_question_card_answer_id(self):
        # T3 ids the answer to a question card with a long runtime-request id (335 characters on
        # 2026-12-13); a 300-character cap refused the id card check itself asked for.
        answer = ("async-answer:runtime-request:provider:claudeAgent:provider-turn:provider-turn%3Aprovider%3A"
                  "claudeAgent%3Anative-turn%3Aturn%253Arun-attempt%253Arun%253Arun%25253Athread%25253A"
                  "154238fa-3884-442a-bf92-8f1499ff8cd3%25253Aordinal%25253A79%253Aattempt%253A1:native-request:"
                  "toolu_014wjLtt29CmRCxh9W4ZMrXk:d6653aa9-2a59-4044-b21a-1e0699a0dc47")
        self.assertGreater(len(answer), 300)
        self.set_messages(BASE_MESSAGES + [msg(answer, "2026-12-01T14:00:00.000Z", "Remove both (Recommended)")])
        self.init()
        self.ok("reviewed", "--through", answer, "--nothing-changes")
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        self.assertEqual(out["messages"], [])

    def test_messages_limit_and_chars(self):
        self.init()
        out = json.loads(self.ok("messages", "--limit", "2", "--chars", "10", "--json").stdout)
        self.assertEqual([m["id"] for m in out["messages"]], [M1, M2])
        self.assertEqual(out["more"], 1)
        self.assertEqual(out["messages"][0]["text"], "Build the ")
        self.assertTrue(out["messages"][0]["cut"])

    def test_history_gap_is_reported_not_guessed(self):
        self.init()
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        self.assertTrue(out["history_gap"])
        # history_error rides only with a gap and says why (rest-stop prep prints it)
        self.assertEqual(set(out), {"messages", "more", "history_gap", "history_error"})
        self.assertTrue(out["history_error"].strip())
        self.assertIn("History gap", self.ok("messages", "--unreviewed").stdout)
        rep = json.loads(self.ok("check", "--json").stdout)
        self.assertTrue(any("earlier messages from the Operator were not checked" in p for p in rep["problems"]))
        self.ok("reviewed", "--through", M2, "--nothing-changes")
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        self.assertFalse(out["history_gap"], "the cursor is inside the window now")
        self.assertEqual([m["id"] for m in out["messages"]], [M3])

    def test_reviewed_needs_a_substantive_change_after_the_message(self):
        self.init()  # created 12:00, after M1 and M2, before M3
        p = self.code(2, "reviewed", "--through", M3, at="2026-12-01T13:05:00Z")
        self.assertIn("--nothing-changes", p.stderr)
        self.assertEqual(self.doc()["review_cursor"]["message_id"], "")
        self.ok("how", "add", "not substantive", at="2026-12-01T13:06:00Z")
        self.code(2, "reviewed", "--through", M3, at="2026-12-01T13:07:00Z")
        self.ok("add", "the retry test", at="2026-12-01T13:08:00Z")
        self.ok("reviewed", "--through", M3, at="2026-12-01T13:09:00Z")
        cur = self.doc()["review_cursor"]
        self.assertEqual((cur["message_id"], cur["at"], cur["set"]),
                         (M3, "2026-12-01T13:00:00.000Z", "2026-12-01T13:09:00.000Z"))
        self.assertIn("already reviewed through a later message",
                      self.ok("reviewed", "--through", M1, "--nothing-changes").stdout)
        self.assertEqual(self.doc()["review_cursor"]["message_id"], M3)
        self.code(2, "reviewed", "--through", SRV, "--nothing-changes")

    def test_check_reports_and_ok_follows_the_cursor(self):
        self.init()
        rep = json.loads(self.ok("check", "--json").stdout)
        for key in ("ok", "unreviewed", "problems", "notes"):
            self.assertIn(key, rep)
        self.assertEqual((rep["ok"], rep["unreviewed"]), (False, 3))
        self.assertTrue(any("finish line" in n and "unset" in n for n in rep["notes"]))
        self.ok("reviewed", "--through", M3, "--nothing-changes")
        rep = json.loads(self.ok("check", "--json").stdout)
        self.assertEqual((rep["ok"], rep["unreviewed"], rep["problems"]), (True, 0, []))
        self.fixture.unlink()
        rep = json.loads(self.ok("check", "--json").stdout)
        self.assertFalse(rep["ok"])
        self.assertFalse(rep["unreviewed_known"])

    def test_check_without_a_card_is_not_ok_and_exits_0(self):
        rep = json.loads(self.ok("check", "--json").stdout)
        self.assertFalse(rep["ok"])
        self.assertTrue(any("card init" in p for p in rep["problems"]))

    def test_check_lists_how_and_plan_older_than_seven_days(self):
        self.init()
        self.ok("how", "add", "old how", at="2026-11-20T12:00:00Z")
        self.ok("plan", "add", "fresh plan", at="2026-12-01T12:00:00Z")
        notes = json.loads(self.ok("check", "--json", at="2026-12-01T12:00:00Z").stdout)["notes"]
        self.assertTrue(any("how 1 is older than 7 days" in n for n in notes), notes)
        self.assertFalse(any("plan 1" in n for n in notes), notes)

    def test_check_names_a_hold_with_no_source(self):
        self.init()
        doc = self.doc()
        doc["holds"].append({"id": 1, "text": "hand-made", "by": "agent", "words": "", "source": "", "lifts": "",
                             "set": doc["created"], "lifted": None})
        self.card_path().write_text(json.dumps(doc))
        notes = json.loads(self.ok("check", "--json").stdout)["notes"]
        self.assertTrue(any("hold #1 has no source" in n for n in notes))
        self.assertIn("NONE (treat as plan, not a hold)", self.ok("show", "--resume").stdout)

    # --- the post-compaction print -----------------------------------------------

    def test_resume_staleness_counts_compactions_and_messages_since(self):
        self.ok("init", at="2026-12-01T10:30:00Z")   # after M1, before M2 and M3
        for _ in range(3):
            self.ok("seen-compaction", at="2026-12-01T14:00:00Z")
        out = self.ok("show", "--resume", at="2026-12-01T15:30:00Z").stdout
        self.assertIn("Last substantive change: 5h 0m ago; 3 compaction(s) and 2 message(s) from the Operator since.", out)
        self.ok("add", "x", at="2026-12-01T15:31:00Z")
        self.ok("seen-compaction", at="2026-12-01T15:32:00Z")
        out = self.ok("show", "--resume", at="2026-12-01T15:33:00Z").stdout
        self.assertIn("1 compaction(s) and 0 message(s) from the Operator since", out)
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        out = self.ok("show", "--resume", at="2026-12-01T15:33:00Z").stdout
        self.assertIn("0 message(s)", out)
        self.ok("init", at="2026-12-01T10:30:00Z")
        self.fixture.unlink()
        out = self.ok("show", "--resume").stdout
        self.assertIn("unknown number of messages from the Operator", out)

    def test_resume_order_and_plan_label(self):
        self.init()
        self.ok("hold", "add", "h", "--by", "Operator", "--words", "w", "--source", "ref", "--lifts", "l")
        self.ok("plan", "add", "my sequencing")
        self.ok("add", "item")
        self.ok("how", "add", "a command")
        out = self.ok("show", "--resume").stdout.splitlines()
        heads = [i for i, line in enumerate(out) for key in ("MISSION:", "DONE WHEN:", "HOLDS", "Your own earlier plan, "
                 "not a hold", "BACKLOG", "HOW") if line.startswith(key)]
        self.assertEqual(heads, sorted(heads))
        self.assertEqual(len(heads), 6)
        self.assertTrue(out[0].startswith("THREAD CARD: ") and str(self.card_path()) in out[0])
        self.assertTrue(out[1].startswith("Last substantive change: "))
        self.assertEqual(out[-1], "If the only next step is a wait, take the next unblocked item.")

    def test_resume_is_capped_and_counts_what_it_cut(self):
        self.init()
        big = "w" * 590
        for i in range(12):
            self.ok("hold", "add", "hold %02d " % i + "t" * 150, "--by", "Operator", "--words", big + " %02d" % i,
                    "--source", "ref %d" % i, "--lifts", "l" * 150)
        for i in range(15):
            self.ok("how", "add", "how %02d " % i + "h" * 180)
        for i in range(40):
            self.ok("add", "item %02d " % i + "b" * 140)
        out = self.ok("show", "--resume").stdout.rstrip("\n")
        self.assertLessEqual(len(out), 8000)
        self.assertTrue(out.endswith("If the only next step is a wait, take the next unblocked item."))
        lines = out.splitlines()
        cut = [int(re.match(r"^\s*\+(\d+) more: card show --full$", line).group(1)) for line in lines
               if re.match(r"^\s*\+(\d+) more: card show --full$", line)]
        self.assertTrue(cut, "nothing was counted as cut")
        holds = sum(1 for line in lines if re.match(r"^  #\d+ hold \d\d ", line))
        items = sum(1 for line in lines if re.match(r"^  #\d+ \[next\] item \d\d ", line))
        hows = sum(1 for line in lines if re.match(r"^  \d+\. how \d\d ", line))
        self.assertGreater(holds, 0, "the holds, printed first, were all cut")
        self.assertEqual(holds + items + hows + sum(cut), 12 + 40 + 15, "shown plus counted-as-cut must be everything")

    def test_resume_prints_a_fresh_baton_line_only(self):
        self.init()
        self.rundir.mkdir()
        baton = self.rundir / ("resume-%s.txt" % T1)
        baton.write_text("MISSION x")
        out = self.ok("show", "--resume", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())).stdout
        self.assertIn(str(baton), out)
        old = time.time() - 31 * 60
        os.utime(baton, (old, old))
        out = self.ok("show", "--resume", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())).stdout
        self.assertNotIn(str(baton), out)
        (self.rundir / ("baton-draft-%s.txt" % T1)).write_text("draft")
        self.assertNotIn("baton-draft", self.ok("show", "--resume").stdout)

    def test_resume_without_a_card_is_one_line(self):
        p = self.code(5, "show", "--resume")
        self.assertEqual(len(p.stdout.strip().splitlines()), 1)
        self.assertIn("card init", p.stdout)

    def test_resume_shows_open_asks_titles_and_survives_an_unreadable_register(self):
        self.init()
        env = dict(self.env, ASKS_THREAD=T1, ASKS_NOW="2026-12-01T12:00:00-05:00")
        subprocess.run([sys.executable, str(ASKS), "add", "Pick the retry count", "--why", "secret detail"],
                       env=env, capture_output=True, check=True, timeout=30)
        out = self.ok("show", "--resume").stdout
        self.assertIn("#1 Pick the retry count", out)
        self.assertNotIn("secret detail", out)
        asks_file = next((self.state / "asks").glob("*.json"))
        asks_file.write_text("{broken")
        out = self.ok("show", "--resume").stdout
        self.assertIn("asks register could not be read", out)
        self.assertTrue(out.rstrip().endswith("take the next unblocked item."))

    # --- paged history (t3-api.sh history behind the bounded read) ---------------

    def set_history(self, messages, reached=True, stopped="start", earliest=None, pages=1, thread=T1):
        """The t3-api.sh history answer the module reads: user messages only, oldest first."""
        self.env["CARD_T3_HISTORY_FIXTURE"] = str(self.history)
        rows = [{"id": m["id"], "role": "user", "text": m["text"], "createdAt": m["createdAt"],
                 "createdBy": m["createdBy"], "creationSource": m["creationSource"], "runId": "run:0"}
                for m in messages if m["role"] == "user"]
        self.history.write_text(json.dumps({
            "threadId": thread, "messages": rows, "reachedStart": reached, "stopped": stopped, "pages": pages,
            "earliestAt": earliest or (messages[0]["createdAt"] if messages else None), "otherThreadItems": 0}))

    def history_requests(self):
        path = Path(str(self.history) + ".requests")
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def test_first_resolves_through_paging(self):
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        self.set_history(BASE_MESSAGES[:4])
        out = json.loads(self.ok("init", "--json").stdout)
        self.assertTrue(out["mission_seeded"], out)
        self.assertEqual(self.doc()["mission"]["source"]["message_id"], M1)
        self.assertEqual(self.history_requests(), [["history", T1]], "first needs the start: no --until")
        self.ok("done-when", "both suites pass", "--words", "Done when both suites pass", "--source", "first")

    def test_quote_check_finds_a_message_only_history_holds(self):
        self.init()
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        self.code(2, "mission", "m", "--words", "Build the thread card", "--source", M1)
        self.set_history(BASE_MESSAGES[:4])
        p = self.ok("mission", "m", "--words", "Build the thread card", "--source", M1)
        self.assertIn("verified in message %s" % M1, p.stdout)
        self.assertFalse(self.doc()["mission"]["unverified"])
        self.ok("hold", "add", "h", "--by", "Operator", "--words", "compactions stop losing", "--source", M1,
                "--lifts", "l")
        self.assertTrue(self.doc()["holds"][0]["verified"])
        self.code(2, "hold", "add", "h", "--by", "Operator", "--words", "x", "--source",
                  "22222222-0000-4000-8000-000000000009", "--lifts", "l")
        self.ok("reviewed", "--through", M1, "--nothing-changes")
        self.assertEqual(self.doc()["review_cursor"]["message_id"], M1)

    def test_pages_merge_in_order_without_duplicates(self):
        self.init()
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        # The history answer repeats M2, which the bounded read already holds.
        self.set_history(BASE_MESSAGES[:5], pages=2)
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        self.assertEqual([m["id"] for m in out["messages"]], [M1, M2, M3])
        self.assertFalse(out["history_gap"])
        rep = json.loads(self.ok("check", "--json").stdout)
        self.assertEqual((rep["unreviewed"], rep["history_gap"]), (3, False))

    def test_until_reads_back_only_to_the_review_cursor(self):
        self.init()
        self.set_history(BASE_MESSAGES[:4])
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        self.ok("reviewed", "--through", M1, "--nothing-changes")
        Path(str(self.history) + ".requests").unlink()
        # The read stops at the cursor's time, short of the start: covered, so no gap.
        self.set_history([BASE_MESSAGES[1], BASE_MESSAGES[3]], reached=False, stopped="until",
                         earliest="2026-12-01T09:59:30.000Z")
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        self.assertEqual([m["id"] for m in out["messages"]], [M2, M3])
        self.assertFalse(out["history_gap"])
        self.assertEqual(self.history_requests(), [["history", T1, "--until", "2026-12-01T10:00:00.000Z"]])
        self.ok("init")
        self.set_history([BASE_MESSAGES[1]], reached=False, stopped="until")
        self.code(2, "done-when", "x", "--words", "Build the thread card", "--source", "first")

    def test_page_cap_keeps_the_gap_and_says_why(self):
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        self.set_history([], reached=False, stopped="max-pages", pages=40, earliest="2026-12-01T10:45:00.000Z")
        out = json.loads(self.ok("init", "--json", at="2026-12-01T10:30:00Z").stdout)
        self.assertFalse(out["mission_seeded"])
        self.assertIn("cap of 40 pages", out["why"])
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        self.assertTrue(out["history_gap"])
        self.assertEqual([m["id"] for m in out["messages"]], [M2, M3])
        self.assertIn("cap of 40 pages", self.ok("messages", "--unreviewed").stdout)
        rep = json.loads(self.ok("check", "--json").stdout)
        self.assertTrue(any("cap of 40 pages" in n for n in rep["notes"]))
        self.assertFalse(any("cap of 40 pages" in p for p in rep["problems"]))
        res = self.ok("show", "--resume", at="2026-12-01T15:00:00Z").stdout
        self.assertIn("unknown number of messages from the Operator (at least 2;", res)

    def test_a_failed_history_read_keeps_the_bounded_window_and_the_gap(self):
        self.init()
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        for broken in ("{not json", json.dumps({"threadId": "another-thread", "messages": [],
                                                "reachedStart": True})):
            self.env["CARD_T3_HISTORY_FIXTURE"] = str(self.history)
            self.history.write_text(broken)
            out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
            self.assertEqual(([m["id"] for m in out["messages"]], out["history_gap"]), ([M2, M3], True))
            rep = json.loads(self.ok("check", "--json").stdout)
            self.assertTrue(any("older history could not be read" in p for p in rep["problems"]), rep["problems"])
        self.assertIn("another thread", self.ok("messages", "--unreviewed").stdout)

    def test_a_failed_required_history_read_blocks_arm_even_with_no_visible_owner_messages(self):
        self.init()
        self.ok("reviewed", "--through", M1, "--nothing-changes")
        wake = msg("harness-wake", "2026-12-01T14:00:00.000Z", "Periodic wake", source="server")
        self.set_messages([wake], has_more=True)
        self.env["CARD_T3_HISTORY_FIXTURE"] = str(self.history)  # history read fails after the bounded read
        rep = json.loads(self.ok("check", "--json").stdout)
        self.assertEqual((rep["ok"], rep["unreviewed"], rep["unreviewed_known"], rep["history_gap"]),
                         (False, 0, False, True), rep)
        self.assertTrue(any("older history could not be read" in p for p in rep["problems"]), rep)

    def test_history_origins_follow_the_owner_rule(self):
        self.init()
        agent = msg("11111111-0000-4000-8000-0000000000a9", "2026-12-01T09:40:00.000Z", "Lane result", by="agent",
                    source="server")
        odd = msg(ODD, "2026-12-01T09:50:00.000Z", "from somewhere", source="cli")
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        self.set_history([agent, odd] + BASE_MESSAGES[:4])
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        self.assertEqual([m["id"] for m in out["messages"]], [ODD, M1, M2, M3])
        self.assertTrue(out["messages"][0]["origin_unknown"])
        self.assertNotIn(True, [m.get("origin_unknown") for m in out["messages"][1:]])
        self.code(2, "mission", "m", "--words", "Lane result", "--source", agent["id"])
        self.code(2, "mission", "m", "--words", "/compact", "--source", SRV)

    def test_resume_paging_stays_inside_the_cap(self):
        stub = self.root / "slow-t3-api.sh"
        pidfile = self.root / "stub.pid"
        stub.write_text("echo $$ > '%s'\nexec sleep 30\n" % pidfile)
        self.ok("init", at="2026-12-01T10:30:00Z")
        self.set_messages(BASE_MESSAGES[4:], has_more=True)
        start = time.monotonic()
        out = self.ok("show", "--resume", CARD_T3_API=str(stub)).stdout
        took = time.monotonic() - start
        self.assertLess(took, 9, "the post-compaction print overran its T3 cap")
        self.assertIn("unknown number of messages from the Operator (at least 2;", out)
        self.assertIn("did not finish within", out)
        pid = int(pidfile.read_text())
        self.assertFalse(os.path.exists("/proc/%d" % pid) and "sleep" in Path("/proc/%d/cmdline" % pid).read_text(),
                         "the timed out history read was left running")

    # --- quote comments (t3-citation links) --------------------------------------

    @staticmethod
    def citation(quoted, comment=None):
        import urllib.parse
        q = {"text": quoted, "start": "98", "end": "589", "prefix": "before ", "suffix": " after"}
        if comment is not None:
            q["comment"] = comment
        return "[Assistant quote](t3-citation://v1/env-1/%s/msg%%3A9?%s)" % (T1, urllib.parse.urlencode(q))

    def quote_messages(self, text):
        mid = "11111111-0000-4000-8000-0000000000c1"
        self.set_messages(BASE_MESSAGES + [msg(mid, "2026-12-01T13:30:00.000Z", text)])
        return mid

    def test_quote_comments_verify_only_the_operators_words(self):
        text = (self.citation("The worker sends /compact itself when the context is full, and the agent never "
                              "has to stop.", "I would rather not force the agent to compact") + " " +
                self.citation("Option B keeps the 92% block.", "B, but say why in the doc") +
                " Also keep the timing as it is.")
        self.init()
        mid = self.quote_messages(text)
        self.ok("hold", "add", "No forced compaction", "--by", "Operator", "--words",
                "I would rather not force the agent to compact", "--source", mid, "--lifts", "the Operator says")
        self.assertTrue(self.doc()["holds"][0]["verified"])
        self.ok("mission", "m", "--words", "keep the timing as it is", "--source", mid)
        self.ok("done-when", "d", "--words", "B, but say why", "--source", mid)
        for assistant_words in ("the agent never has to stop", "Option B keeps the 92% block", "before", "after"):
            p = self.code(2, "hold", "add", "h", "--by", "Operator", "--words", assistant_words, "--source", mid,
                          "--lifts", "l")
            self.assertIn("assistant text they quoted does not count", p.stderr)
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        shown = [m for m in out["messages"] if m["id"] == mid][0]["text"]
        self.assertTrue(shown.startswith('On "The worker sends /compact itself'), shown)
        self.assertIn(": I would rather not force the agent to compact", shown)
        self.assertIn(": B, but say why in the doc", shown)
        self.assertTrue(shown.endswith("Also keep the timing as it is."), shown)
        self.assertNotIn("t3-citation", shown)
        self.assertLess(len(shown), 600)
        self.assertNotIn("t3-citation", self.ok("messages", "--unreviewed").stdout)

    def test_a_quote_without_a_comment_and_a_malformed_link(self):
        bad = "[Assistant quote](t3-citation://v1/env/only-two?text=the+agent+is+fine&start=x)"
        text = self.citation("Ship it on Friday.") + " " + bad + " Hold off on that."
        self.init()
        mid = self.quote_messages(text)
        out = json.loads(self.ok("messages", "--unreviewed", "--json").stdout)
        shown = [m for m in out["messages"] if m["id"] == mid][0]["text"]
        self.assertIn('[Assistant quote: "Ship it on Friday."]', shown)
        self.assertIn(bad, shown, "a link that does not parse stays visible as it is")
        self.ok("hold", "add", "h", "--by", "Operator", "--words", "Hold off on that", "--source", mid, "--lifts", "l")
        for not_his in ("Ship it on Friday", "agent+is+fine", "the agent is fine"):
            self.code(2, "hold", "add", "h", "--by", "Operator", "--words", not_his, "--source", mid, "--lifts", "l")

    def test_seeding_uses_the_readable_message_and_their_own_words(self):
        first = msg(M1, "2026-12-01T10:00:00.000Z",
                    self.citation("Plan: three lanes.", "Do this, and finish by Friday") + " Go.")
        self.set_messages([first] + BASE_MESSAGES[2:])
        self.ok("init")
        mission = self.doc()["mission"]
        self.assertEqual(mission["text"], 'On "Plan: three lanes.": Do this, and finish by Friday Go.')
        self.assertEqual(mission["words"], "Do this, and finish by Friday Go.")

    # --- concurrency -------------------------------------------------------------

    def test_concurrent_writers_lose_nothing(self):
        # Three waves of 16 processes started together, each adding one item: without
        # the lock a read-modify-write overlap drops items (checked on a no-lock copy).
        self.init()
        for wave in range(3):
            procs = [subprocess.Popen([sys.executable, str(CARD), "add", "writer %d item %d" % (wave, i)],
                                      env=self.env, stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
                     for i in range(16)]
            for p in procs:
                self.assertEqual(p.wait(timeout=300), 0)
        doc = self.doc()
        texts = sorted(i["text"] for i in doc["backlog"])
        self.assertEqual(texts, sorted("writer %d item %d" % (w, i) for w in range(3) for i in range(16)))
        self.assertEqual(sorted(i["id"] for i in doc["backlog"]), list(range(1, 49)))

    def test_concurrent_mixed_fields_lose_nothing(self):
        self.init()
        procs = []
        for i in range(10):
            procs.append(subprocess.Popen([sys.executable, str(CARD), "how", "add", "how %d" % i], env=self.env,
                                          stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL))
            procs.append(subprocess.Popen([sys.executable, str(CARD), "plan", "add", "plan %d" % i], env=self.env,
                                          stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL))
            procs.append(subprocess.Popen([sys.executable, str(CARD), "seen-compaction"], env=self.env,
                                          stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL))
        for p in procs:
            self.assertEqual(p.wait(timeout=300), 0)
        doc = self.doc()
        self.assertEqual((len(doc["how"]), len(doc["plan"]), doc["compactions_seen"]), (10, 10, 10))


if __name__ == "__main__":
    unittest.main(verbosity=2)
