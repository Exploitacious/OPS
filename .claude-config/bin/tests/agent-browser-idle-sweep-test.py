#!/usr/bin/env python3
"""agent-browser-idle-sweep-test.py: behavior tests for bin/agent-browser-idle-sweep and the
activity stamp bin/pkc writes for it.

Pinned: a tab the sweep has not seen before starts its clock and is never closed on that run;
a tab idle past the limit is closed page by page through the daemon's own `closepage`, its log
line keeps origin and path only (no query, no fragment); a fresh pkc stamp, an open ask, a
change of address, the owner's hold and the browser's last page each keep a tab; an ask or a
pkc command that arrives after the sweep's first look still stops the close (the sweep looks
again before each page); the shared page is never touched; an unassigned page idle past the limit is bound to the sweep's own tab
with `use` and closed there; --dry-run writes and closes nothing; a real run below one hour is
refused; a browser that is down is exit 0 with nothing done; a stamp of a gone tab goes after a
week and a stamp of a present tab stays; pkc stamps a named tab on a page command, not on the
read-only listings, never without a tab, and warns (and still runs the command) when it cannot.

Hermetic: a fake daemon speaks the socket protocol (one JSON request, one JSON reply) on a
private runtime directory in a temp dir; HOME, XDG_RUNTIME_DIR and XDG_STATE_HOME point there,
so nothing reaches a real browser or the real state directory. The fake records every request.

Needs node. sandbox-run hides a node installed under the real HOME (nvm, fnm), so locally the
suite skips with the way out; in GitHub Actions a missing node is a failure, so the gate can
never pass this suite without running it (the same rule as ci-gate-test.py).

Usage: python3 -B agent-browser-idle-sweep-test.py   (exit 0 all pass)
"""
import json
import os
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
CFG = HERE.parent.parent
# The *_UNDER_TEST overrides run the suite against another copy (a red proof or a mutation run).
SWEEP = Path(os.environ.get("SWEEP_UNDER_TEST") or CFG / "bin" / "agent-browser-idle-sweep")
PKC = Path(os.environ.get("PKC_UNDER_TEST") or CFG / "bin" / "pkc")
DAY = 24 * 3600


class FakeBrowser:
    """The daemon's side of the protocol, for the commands the sweep and pkc send."""

    def __init__(self, sock_path):
        self.lock = threading.Lock()
        self.pages = []      # dicts: id, url, tab ('' shared, None unassigned, else a tab name)
        self.asks = []
        self.hold = False
        self.calls = []
        self.states = 0
        self.on_state = None  # called with the count before each state reply: a change mid-sweep
        fake = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                raw = self.rfile.read()
                try:
                    req = json.loads(raw)
                    out = {"ok": True, "result": fake.answer(req)}
                except Exception as e:  # the reply carries it, like the real daemon
                    out = {"ok": False, "error": str(e)}
                self.wfile.write(json.dumps(out).encode())

        old = os.umask(0o177)
        try:
            self.server = socketserver.ThreadingUnixStreamServer(str(sock_path), Handler)
        finally:
            os.umask(old)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def add(self, pid, url, tab):
        self.pages.append({"id": pid, "url": url, "tab": tab})

    def view(self):
        return [{"i": i, "id": p["id"], "url": p["url"], "title": "", "tab": p["tab"], "front": False}
                for i, p in enumerate(self.pages)]

    def answer(self, req):
        cmd, args, tab = req.get("cmd"), req.get("args", []), req.get("tab")
        with self.lock:
            self.calls.append((cmd, list(args), tab))
            if cmd == "state":
                self.states += 1
                if self.on_state:
                    self.on_state(self.states)
                return json.dumps({"pages": self.view(), "asks": self.asks,
                                   "hold": {"on": self.hold, "until": 0, "pending": False}})
            if cmd == "tab:use":
                p = self.pages[int(args[0])]
                if p["tab"] not in (None, tab):
                    raise RuntimeError(f"page {args[0]} belongs to tab {p['tab']}")
                p["tab"] = tab
                return p["url"]
            if cmd == "tab:closepage":
                mine = [p for p in self.pages if p["tab"] == tab]
                if not mine:
                    return "none"
                self.pages.remove(mine[-1])
                return "none"
            if cmd in ("ping", "pages", "tab:ping", "tab:pages", "tab:state", "goto", "tab:goto"):
                return "ok"
            raise RuntimeError("unknown command " + str(cmd))

    def closes(self):
        return [c for c in self.calls if c[0] == "tab:closepage"]


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")
        if cls.node:
            return
        if os.environ.get("GITHUB_ACTIONS") == "true":
            raise RuntimeError("node is not on PATH in CI: the idle sweep cannot be tested")
        raise unittest.SkipTest(
            "node is not on PATH here (under sandbox-run, a node installed in your HOME is hidden); "
            "bind it in: sandbox-run --ro-bind \"$PWD\" --ro-bind <node dir> -- env PATH=<node dir>/bin:$PATH "
            "python3 -B .claude-config/bin/tests/agent-browser-idle-sweep-test.py")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        self.run_dir = self.t / "run"
        self.run_dir.mkdir(mode=0o700)
        self.home = self.t / "home"
        self.home.mkdir()
        self.state = self.t / "state" / "agent-browser"
        self.activity = self.state / "tab-activity"
        self.record = self.state / "idle-sweep.json"
        self.log = self.state / "idle-sweep.log"
        self.browser = None

    def tearDown(self):
        if self.browser:
            self.browser.stop()

    def start(self):
        self.browser = FakeBrowser(self.run_dir / "agent-browser-ext.sock")
        return self.browser

    def env(self, **extra):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home),
               "XDG_RUNTIME_DIR": str(self.run_dir), "XDG_STATE_HOME": str(self.t / "state")}
        env.update(extra)
        return env

    def sweep(self, *args, **extra):
        return subprocess.run([self.node, str(SWEEP), *args], env=self.env(**extra),
                              capture_output=True, text=True, timeout=60)

    def backdate(self, seconds, kind="tabs"):
        rec = json.loads(self.record.read_text())
        for clock in rec[kind].values():
            clock["lastChange"] -= seconds * 1000
            clock["firstSeen"] -= seconds * 1000
        self.record.write_text(json.dumps(rec))

    def stamp(self, tab, age_seconds):
        self.activity.mkdir(parents=True, exist_ok=True)
        f = self.activity / tab
        f.touch()
        t = time.time() - age_seconds
        os.utime(f, (t, t))
        return f


class SweepTests(Base):
    def idle_tab(self, url="https://portal.example.com/app/home?code=SECRETVALUE#frag"):
        b = self.start()
        b.add("shared", "about:blank", "")
        b.add("p1", url, "a")
        b.add("p2", "https://portal.example.com/other", "a")
        r = self.sweep()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(b.closes(), [], "a tab seen for the first time was closed")
        self.backdate(25 * 3600)
        return b

    def test_new_tab_then_idle_tab_is_closed_page_by_page(self):
        b = self.idle_tab()
        r = self.sweep()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c[2] for c in b.closes()], ["a", "a"])
        self.assertEqual([p["id"] for p in b.pages], ["shared"])
        log = self.log.read_text()
        self.assertIn("closed tab a (idle 25.0 h, 2 of 2 page(s))", log)
        self.assertIn("https://portal.example.com/app/home", log)
        self.assertNotIn("SECRETVALUE", log)
        self.assertNotIn("frag", log)
        self.assertNotIn("SECRETVALUE", self.record.read_text())
        self.assertNotIn("a", json.loads(self.record.read_text())["tabs"])

    def test_a_fresh_pkc_stamp_keeps_the_tab(self):
        b = self.idle_tab()
        self.stamp("a", 60)
        r = self.sweep()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(b.closes(), [])

    def test_an_open_ask_keeps_the_tab_and_restarts_its_clock(self):
        b = self.idle_tab()
        b.asks.append({"id": 1, "tab": "a", "message": "need you", "at": 0})
        r = self.sweep()
        self.assertEqual(b.closes(), [], r.stdout)
        b.asks.clear()
        r = self.sweep()
        self.assertEqual(b.closes(), [], "the clock did not restart when the ask was open")

    def test_an_ask_opened_after_the_first_look_stops_the_close(self):
        b = self.idle_tab()
        b.states = 0  # this run's first look is state call 1, the look before the first close is call 2
        b.on_state = lambda n: n == 2 and b.asks.append({"id": 2, "tab": "a", "message": "x", "at": 0})
        r = self.sweep()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(b.closes(), [])
        self.assertIn("a: kept, an ask opened", r.stdout)

    def test_a_command_after_the_first_look_stops_the_close(self):
        b = self.idle_tab()
        b.states = 0  # this run's first look is state call 1, the look before the first close is call 2
        b.on_state = lambda n: n == 2 and self.stamp("a", 0)
        r = self.sweep()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(b.closes(), [])
        self.assertIn("a: kept, a thread used it", r.stdout)

    def test_a_changed_address_keeps_the_tab(self):
        b = self.idle_tab()
        b.pages[1]["url"] = "https://portal.example.com/app/next"
        r = self.sweep()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(b.closes(), [])

    def test_the_owners_hold_closes_nothing(self):
        b = self.idle_tab()
        b.hold = True
        r = self.sweep()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(b.closes(), [])
        self.assertIn("the owner is driving the browser", r.stdout)

    def test_the_browsers_last_page_is_kept(self):
        b = self.start()
        b.add("p1", "https://portal.example.com/x", "a")
        self.sweep()
        self.backdate(25 * 3600)
        r = self.sweep()
        self.assertEqual(b.closes(), [])
        self.assertIn("a: kept, it holds the browser's last page", r.stdout)

    def test_an_idle_unassigned_page_is_closed_through_the_sweeps_own_tab(self):
        b = self.start()
        b.add("shared", "about:blank", "")
        b.add("pop", "https://remote.example.com/host?token=SECRETVALUE", None)
        self.sweep()
        self.backdate(25 * 3600, kind="pages")
        r = self.sweep()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(("tab:use", ["1"], "idle-sweep"), b.calls)
        self.assertEqual([c[2] for c in b.closes()], ["idle-sweep"])
        self.assertEqual([p["id"] for p in b.pages], ["shared"])
        self.assertIn("closed unassigned page (idle 25.0 h): https://remote.example.com/host", self.log.read_text())
        self.assertNotIn("SECRETVALUE", self.log.read_text())

    def test_dry_run_writes_nothing_and_closes_nothing(self):
        b = self.idle_tab()
        before = self.record.read_text()
        r = self.sweep("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(b.closes(), [])
        self.assertIn("[dry-run] would close tab a", r.stdout)
        self.assertEqual(self.record.read_text(), before)
        self.assertFalse(self.log.exists())

    def test_a_real_run_under_one_hour_is_refused(self):
        self.start()
        self.assertEqual(self.sweep("--hours", "0.5").returncode, 2)
        self.assertEqual(self.sweep("--hours", "0.5", "--dry-run").returncode, 0)
        self.assertEqual(self.sweep("--only", "Not A Tab").returncode, 2)
        self.assertEqual(self.sweep("--bogus").returncode, 2)

    def test_a_browser_that_is_down_is_nothing_to_do(self):
        r = self.sweep()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nothing to do", r.stdout)

    def test_a_gone_tabs_stamp_goes_after_a_week_and_a_present_tabs_stays(self):
        b = self.start()
        b.add("shared", "about:blank", "")
        b.add("p1", "https://portal.example.com/x", "a")
        gone = self.stamp("gone", 8 * DAY)
        recent = self.stamp("recent", 2 * DAY)
        present = self.stamp("a", 8 * DAY)
        r = self.sweep()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(gone.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(present.exists())


class PkcStampTests(Base):
    def pkc(self, *args, **extra):
        env = self.env(**extra)
        env.pop("T3CODE_THREAD_ID", None)
        return subprocess.run([self.node, str(PKC), *args], env=env, capture_output=True, text=True, timeout=30)

    def test_a_page_command_stamps_its_tab(self):
        self.start()
        r = self.pkc("goto", "https://portal.example.com/", AGENT_BROWSER_TAB="t1")
        self.assertEqual(r.returncode, 0, r.stderr)
        f = self.activity / "t1"
        self.assertTrue(f.exists())
        self.assertLess(time.time() - f.stat().st_mtime, 60)
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)

    def test_listings_and_the_shared_page_do_not_stamp(self):
        self.start()
        for cmd in ("state", "pages", "ping"):
            r = self.pkc(cmd, AGENT_BROWSER_TAB="t2")
            self.assertEqual(r.returncode, 0, r.stderr)
        r = self.pkc("goto", "https://portal.example.com/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in self.activity.glob("*")) if self.activity.exists() else [], [])

    def test_a_stamp_that_cannot_be_written_warns_and_the_command_still_runs(self):
        self.start()
        env = self.env(AGENT_BROWSER_TAB="t3", HOME="")
        env.pop("XDG_STATE_HOME")
        r = subprocess.run([self.node, str(PKC), "goto", "https://portal.example.com/"], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "ok")
        self.assertIn("WARNING could not record this tab's use for the idle sweep", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
