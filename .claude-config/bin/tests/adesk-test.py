#!/usr/bin/env python3
"""adesk: the gate and the turn rules, without a desktop. Real sockets, a stand-in TailRemote, a stubbed device lookup.

The live half (video, a real scroll, a file drop during agent work, a crash, a reboot) is by hand: bin/README.md, adesk.
"""
import os, runpy; runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "sandbox_guard.py"))["require"]()

import contextlib
import http.client
import http.server
import importlib.machinery
import importlib.util
import io
import json
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
TMP = tempfile.TemporaryDirectory(prefix="adesk-", dir="/tmp")  # socket paths must stay under 108 bytes
BASE = Path(TMP.name)
os.environ.update(ADESK_RUN=str(BASE / "run"), XDG_CONFIG_HOME=str(BASE / "config"), ADESK_GATE_TIMEOUT="6",
                  ADESK_RELAY=str(BASE / "relay.sock"), AGENT_BROWSER_VIEW_DEVICES=str(BASE / "devices"), ADESK_THREAD="t-one")
(BASE / "run").mkdir()
(BASE / "config/tailremote").mkdir(parents=True)
(BASE / "config/tailremote/local.key").write_text("k" * 64)
(BASE / "devices").write_text("nPHONE phone\n")


def load(name, path):
    spec = importlib.util.spec_from_loader(name, importlib.machinery.SourceFileLoader(name, str(path)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


adesk = load("adesk", ROOT / "bin/adesk")
gate = load("gate", ROOT / "agent-desktop/gate.py")
bar = load("bar", ROOT / "agent-desktop/bar.py")
bar.adesk = adesk

HOST = "box.example.ts.net:7443"
TAILNET = "100.64.0."
PHONE, AGENT_BOX, SERVER = TAILNET + "1", TAILNET + "2", TAILNET + "3"
NODES = {PHONE: {"StableID": "nPHONE", "ComputedName": "phone"}, AGENT_BOX: {"StableID": "nBOX", "ComputedName": "agent-box"},
         SERVER: {"StableID": "nPHONE", "ComputedName": "server", "Tags": ["tag:x"]}}
gate.view_auth.whois = NODES.get


class TailRemote(http.server.BaseHTTPRequestHandler):
    """Stand-in: remembers what arrived, answers /api/status with STATUS."""
    protocol_version = "HTTP/1.1"
    got, status, delay = [], {"sessions": []}, 0

    def log_message(self, *args):
        pass

    def reply(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).got.append((self.command, self.path, dict(self.headers), body))
        time.sleep(self.delay)
        out = json.dumps(self.status).encode() if self.path == "/api/status" else b"page " + self.path.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = do_DELETE = reply


class UnixHTTP(http.server.ThreadingHTTPServer):
    address_family = socket.AF_UNIX

    def server_bind(self):
        self.socket.bind(self.server_address)

    def get_request(self):
        request, _ = self.socket.accept()
        return request, ("relay", 0)

    def handle_error(self, request, client_address):
        pass  # the abandoned upload ends here too


class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(10)
        self.sock.connect(str(BASE / "gate.sock"))


def ask(method, path, source=PHONE, body=None, **headers):
    conn = Client("x")
    with contextlib.suppress(BrokenPipeError):  # a refusal may close the socket before the body is sent; the answer is there
        conn.request(method, path, body, {"Host": "localhost", "X-Forwarded-Host": HOST, "X-Forwarded-For": source, **headers})  # as Serve sends it
    reply = conn.getresponse()
    return reply.status, reply.read(), dict(reply.getheaders())


class GateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.relay = UnixHTTP(str(BASE / "relay.sock"), TailRemote)
        cls.gate = gate.serve(str(BASE / "gate.sock"), str(BASE / "run/person"))
        for server in (cls.relay, cls.gate):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for server in (cls.gate, cls.relay):
            server.shutdown()
            server.server_close()

    def setUp(self):
        TailRemote.got, TailRemote.delay = [], 0
        gate.Gate.seen.clear()
        deadline = time.monotonic() + 10  # the last test's request stamps once more as it ends, after its answer is out
        while gate.Gate.person.open and time.monotonic() < deadline:
            time.sleep(0.02)
        (BASE / "run/person").unlink(missing_ok=True)

    def test_allowed_device_reaches_the_page_unchanged(self):
        code, body, headers = ask("GET", "/display/HEADLESS-1?x=1")
        self.assertEqual((code, body), (200, b"page /display/HEADLESS-1?x=1"))
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        sent = TailRemote.got[0][2]
        self.assertEqual((sent["Host"], sent["X-Forwarded-For"]), (HOST, PHONE))

    def test_everyone_else_is_refused_and_tailremote_never_hears_of_it(self):
        for source in (AGENT_BOX, SERVER, TAILNET + "9", "203.0.113.5", "", f"{PHONE}, {AGENT_BOX}", "nonsense"):
            with self.subTest(source=source):
                self.assertEqual(ask("GET", "/", source)[0], 403)
        self.assertEqual(TailRemote.got, [])

    def test_allow_works_at_once_after_a_refusal(self):
        self.assertEqual(ask("GET", "/", AGENT_BOX)[0], 403)
        (BASE / "devices").write_text("nPHONE phone\nnBOX agent-box\n")
        try:
            self.assertEqual(ask("GET", "/", AGENT_BOX)[0], 200)
        finally:
            (BASE / "devices").write_text("nPHONE phone\n")

    def test_a_second_forwarded_header_cannot_name_an_allowed_device(self):
        with socket.socket(socket.AF_UNIX) as raw:
            raw.connect(str(BASE / "gate.sock"))
            raw.sendall(f"GET / HTTP/1.1\r\nHost: {HOST}\r\nX-Forwarded-For: {PHONE}\r\nX-Forwarded-For: {AGENT_BOX}\r\n\r\n".encode())
            self.assertIn(b" 403 ", raw.recv(200))

    def test_another_site_in_his_own_browser_is_refused(self):
        self.assertEqual(ask("POST", "/api/offer", body=b"{}", Origin="https://evil.example")[0], 403)
        self.assertEqual(ask("POST", "/api/offer", body=b"{}", Origin=f"https://{HOST}")[0], 200)

    def test_management_addresses_are_blocked_for_an_allowed_device(self):
        for method, path in (("POST", "/api/update/install"), ("POST", "/api/wake"), ("POST", "/api/direct"), ("GET", "/api/peers"),
                             ("POST", "/api/unlock"), ("POST", "/api/auth"), ("GET", "/api/new-thing"), ("GET", "/../etc/passwd"),
                             ("GET", "/api/%75pdate/install"), ("GET", "//api/peers"), ("DELETE", "/api/files/upload")):
            with self.subTest(path=path):
                self.assertEqual(ask(method, path, body=b"" if method == "POST" else None)[0], 403)
        self.assertEqual(TailRemote.got, [])

    def test_upload_arrives_whole(self):
        data = os.urandom(300_000)
        self.assertEqual(ask("POST", "/api/files/upload?name=a", body=data)[0], 200)
        self.assertEqual(TailRemote.got[0][3], data)

    def test_two_lengths_or_chunked_are_refused(self):
        for extra in ("Content-Length: 3\r\nContent-Length: 9", "Transfer-Encoding: chunked", "Content-Length: +3"):
            with self.subTest(extra=extra), socket.socket(socket.AF_UNIX) as raw:
                raw.connect(str(BASE / "gate.sock"))
                raw.sendall(f"POST /api/offer HTTP/1.1\r\nHost: {HOST}\r\nX-Forwarded-For: {PHONE}\r\n{extra}\r\n\r\nabc".encode())
                self.assertIn(b" 400 ", raw.recv(200))
        self.assertEqual(TailRemote.got, [])

    def test_a_stalled_upload_counts_as_the_person_until_it_ends(self):
        stamp = BASE / "run/person"
        with socket.socket(socket.AF_UNIX) as raw:
            raw.connect(str(BASE / "gate.sock"))
            raw.sendall(f"POST /api/files/upload HTTP/1.1\r\nHost: {HOST}\r\nX-Forwarded-For: {PHONE}\r\nContent-Length: 9\r\n\r\nabc".encode())
            time.sleep(4.5)  # a stamp made only at the start would be this old
            self.assertLess(time.time() - stamp.stat().st_mtime, 3.5, "a stall let the stamp go stale")
            raw.sendall(b"defghi")
            self.assertIn(b" 200 ", raw.recv(200))
        deadline = time.monotonic() + 5
        while gate.Gate.person.open and time.monotonic() < deadline:
            time.sleep(0.05)
        ended = stamp.stat().st_mtime
        time.sleep(1.6)
        self.assertEqual(stamp.stat().st_mtime, ended, "the stamp kept moving after the upload ended")

    def test_an_abandoned_upload_runs_out(self):
        with socket.socket(socket.AF_UNIX) as raw:
            raw.settimeout(15)
            raw.connect(str(BASE / "gate.sock"))
            raw.sendall(f"POST /api/files/upload HTTP/1.1\r\nHost: {HOST}\r\nX-Forwarded-For: {PHONE}\r\nContent-Length: 9\r\n\r\nabc".encode())
            raw.recv(400)  # the gate gives up after ADESK_GATE_TIMEOUT
        deadline = time.monotonic() + 5
        while gate.Gate.person.open and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(gate.Gate.person.open, 0)

    def test_watching_is_not_using(self):
        ask("GET", "/api/status")
        ask("POST", "/api/offer", body=b"{}")
        self.assertFalse((BASE / "run/person").exists())


class TurnTest(unittest.TestCase):
    """Whose turn it is. Sway is replaced by a dict; TailRemote's answer is served over a real port."""

    @classmethod
    def setUpClass(cls):
        cls.host = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TailRemote)
        threading.Thread(target=cls.host.serve_forever, daemon=True).start()
        adesk.HOST_PORT = cls.host.server_port

    @classmethod
    def tearDownClass(cls):
        cls.host.shutdown()
        cls.host.server_close()

    def setUp(self):
        for f in (BASE / "run").iterdir():
            f.unlink()
        self.screen = {"visible": "Desktop", "windows": []}
        adesk.visible = lambda: self.screen["visible"]
        adesk.windows = lambda: self.screen["windows"]
        adesk.sway = lambda *a, kind=None: self.screen.update(visible=a[1].strip('"')) if a[0] == "workspace" else []
        os.environ["ADESK_THREAD"] = "t-one"
        self.session()

    def session(self, *ages):
        TailRemote.status = {"sessions": [{"id": "s", "lastInputAgoMs": a} for a in ages]}

    def act(self, who="t-one", view=True):
        os.environ["ADESK_THREAD"] = who
        with adesk.turn(view=view):
            return True

    def refused(self, text, who="t-one", view=True):
        with self.assertRaises(adesk.NotNow) as caught:
            self.act(who, view)
        self.assertIn(text, str(caught.exception))

    def test_free_desktop(self):
        self.assertTrue(self.act())
        self.assertEqual(self.screen["visible"], "t-one")

    def test_owner_input_holds_agents_off_for_eight_seconds(self):
        self.session(500)
        self.refused("try again in 8 s")
        self.session(7900)
        self.refused("the owner is using the desktop")
        self.session(8100)
        self.assertTrue(self.act())

    def test_owner_takes_over_while_clip_waits_for_input(self):
        def read():
            self.session(100)
            return "agent clipboard"

        with mock.patch.object(sys, "stdin", read=read), mock.patch.object(adesk, "desktop_env", return_value={}), \
                mock.patch.object(adesk.subprocess, "run") as run:
            with self.assertRaisesRegex(adesk.NotNow, "owner is using"):
                adesk.cmd_clip(["-"])
            run.assert_not_called()
        self.assertEqual(adesk.load("turn"), {})

    def test_watching_without_touching_never_blocks(self):
        self.session(-1)
        self.assertTrue(self.act())

    def test_a_build_without_the_field_refuses(self):
        TailRemote.status = {"sessions": [{"id": "s"}]}
        self.refused("not our build")

    def test_an_unreadable_answer_refuses(self):
        TailRemote.status = ["?"]
        self.refused("cannot tell")

    def test_tailremote_down_means_nobody_is_there(self):
        port, adesk.HOST_PORT = adesk.HOST_PORT, 1
        try:
            self.assertTrue(self.act())
        finally:
            adesk.HOST_PORT = port

    def test_a_file_drop_counts_although_the_input_timer_says_long_ago(self):
        self.session(600_000)
        (BASE / "run/person").touch()
        self.refused("the owner is using the desktop")
        old = time.time() - 9
        os.utime(BASE / "run/person", (old, old))
        self.assertTrue(self.act())

    def test_driving_holds_until_handed_back(self):
        adesk.cmd_hold(["on"])
        self.refused("the owner is driving")
        adesk.cmd_hold(["off"])
        self.assertTrue(self.act())

    def test_driving_ends_after_half_an_hour_without_him(self):
        now = time.time()
        adesk.save("hold", {"since": now - 7200, "last": now - adesk.HOLD_IDLE - 5})
        self.assertTrue(self.act())
        adesk.save("hold", {"since": now - 7200, "last": now - adesk.HOLD_IDLE - 5})
        self.session(60_000)  # the owner touched it a minute ago: the hold stands
        self.refused("the owner is driving")

    def test_one_thread_at_a_time(self):
        self.act("t-one")
        self.refused("'t-one' has the desktop", "t-two")
        os.environ["ADESK_THREAD"] = "t-one"
        adesk.cmd_release([])
        self.assertTrue(self.act("t-two"))

    def shot(self, who):
        os.environ["ADESK_THREAD"] = who
        seen = []
        with mock.patch.object(adesk, "desktop_env", return_value={}), \
                mock.patch.object(adesk.subprocess, "run", lambda *a, **k: seen.append(self.screen["visible"])):
            adesk.cmd_shot(["/tmp/x.png"])
        return seen

    def test_looking_takes_no_turn(self):
        self.screen["windows"] = [{"workspace": "t-one"}, {"workspace": "t-two"}]
        self.assertEqual(self.shot("t-one"), ["t-one"])
        self.assertEqual(adesk.load("turn"), {})
        self.assertTrue(self.act("t-two"), "a screenshot kept another thread out")
        self.assertEqual(self.shot("t-one"), ["t-two"], "a look took the screen from the thread that has the turn")
        self.assertEqual(adesk.load("turn")["thread"], "t-two")

    def test_a_look_does_not_renew_a_turn_that_ran_out(self):
        self.screen["windows"] = [{"workspace": "t-one"}]
        over = {"thread": "t-one", "until": time.time() - 300}
        adesk.save("turn", over)
        self.assertEqual(self.shot("t-one"), ["t-one"])
        self.assertEqual(adesk.load("turn"), over)

    def test_failed_recording_leaves_the_previous_clip_and_its_neighbour_alone(self):
        target = BASE / "run/demo.mp4"
        with mock.patch.object(adesk, "unit_active", return_value=False), \
                mock.patch.object(adesk, "desktop_env", return_value={"WAYLAND_DISPLAY": "test", "PATH": "/usr/bin"}), \
                mock.patch.object(adesk.subprocess, "run") as run:
            adesk.cmd_record([str(target)])
        command = run.call_args.args[0]
        self.assertIn("--expand-environment=no", command[:command.index("--")])
        shell = command[command.index("bash"):]
        # Log the paths instead of deleting anything, and fail before the first frame.
        shell[2] = """rm() { printf '%s\\n' "$@"; }
mv() { printf '%s\\n' "$@"; }
timeout() { return 1; }
""" + shell[2]
        result = subprocess.run(shell, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn(str(target), result.stdout.splitlines())
        self.assertNotIn(f"{target}.part.mp4", result.stdout.splitlines())

    def test_a_release_during_an_action_holds(self):
        with adesk.turn():
            adesk.cmd_release([])
        self.assertEqual(adesk.load("turn"), {})

    def test_a_turn_runs_out(self):
        adesk.save("turn", {"thread": "t-one", "until": time.time() - 1})
        self.assertTrue(self.act("t-two"))

    def test_release_cannot_end_another_threads_turn(self):
        self.act("t-one")
        os.environ["ADESK_THREAD"] = "t-two"
        adesk.cmd_release([])
        self.refused("'t-one' has the desktop", "t-two")

    def test_what_he_is_watching_is_not_taken_away(self):
        self.session(-1)
        self.screen.update(visible="Other thread", windows=[{"workspace": "Other thread"}])
        self.refused("the owner is watching 'Other thread'")
        self.assertEqual(self.screen["visible"], "Other thread")
        self.session()
        self.assertTrue(self.act())

    def test_a_refusal_does_nothing_and_takes_no_turn(self):
        self.session(100)
        self.refused("the owner is using the desktop")
        self.assertEqual((adesk.load("turn"), self.screen["visible"]), ({}, "Desktop"))

    def test_a_second_action_is_refused_while_one_runs_and_the_button_still_works(self):
        with adesk.turn():
            with self.assertRaisesRegex(adesk.NotNow, "still running"), adesk.turn():
                pass
            done = threading.Thread(target=adesk.cmd_hold, args=(["on"],), daemon=True)
            done.start()
            done.join(3)
            self.assertFalse(done.is_alive(), "the owner's button waited for the agent")
        self.refused("the owner is driving")

    def typing(self, after, step_in, command=lambda: adesk.cmd_type(["x" * 200])):
        """Run a typing command whose keystrokes are recorded; `step_in` happens once `after` bursts are out."""
        self.screen.update(windows=[{"id": 7, "workspace": "t-one", "focused": True}, {"id": 8, "workspace": "Desktop", "focused": False}])
        self.sent = []

        def wtype(*args, text=None):
            self.sent.append(text or args)
            if len(self.sent) == after:
                step_in()

        with mock.patch.object(adesk, "wtype", wtype):
            command()

    def test_typing_stops_when_the_owner_steps_in(self):
        def other_window():
            for w in self.screen["windows"]:
                w["focused"] = w["id"] == 8

        for name, step_in, why in (("input", lambda: self.session(50), "the owner is using"), ("button", lambda: adesk.cmd_hold(["on"]), "driving"),
                                   ("focus", other_window, "another window")):
            with self.subTest(name):
                self.setUp()
                with self.assertRaisesRegex(adesk.SteppedIn, f"80 of 200 characters.*{why}"):
                    self.typing(2, step_in)
                self.assertEqual("".join(self.sent), "x" * 80)

    def test_undisturbed_typing_arrives_whole(self):
        self.typing(0, None)
        self.assertEqual("".join(self.sent), "x" * 200)

    def test_key_presses_stop_too(self):
        with self.assertRaisesRegex(adesk.SteppedIn, "stopped after ctrl.a: the owner is using"):
            self.typing(1, lambda: self.session(50), lambda: adesk.cmd_key(["ctrl+a", "Delete"]))
        self.assertEqual(len(self.sent), 1)

    def ask(self, who, text):
        os.environ["ADESK_THREAD"] = who
        with mock.patch.object(adesk, "url", return_value="https://x/"), mock.patch.object(adesk, "why_closed", return_value=None):
            adesk.cmd_ask([text])

    def test_two_threads_can_ask_at_once_and_each_hears_its_own_done(self):
        self.ask("t-one", "pick a logo")
        self.ask("t-two", "check the <menu>")
        names = [(b["name"], b.get("instance")) for b in bar.blocks()[0]]
        self.assertEqual(names[:4], [("ask", "t-one"), ("done", "t-one"), ("ask", "t-two"), ("done", "t-two")])
        self.assertIn("&lt;menu&gt;", bar.blocks()[0][2]["full_text"])
        adesk.cmd_hold(["on"])
        bar.clicked({"name": "done", "instance": "t-two"}, False)
        self.assertEqual(adesk.cmd_wait(["5"]), 0)  # t-two
        self.assertEqual(adesk.load("hold"), {}, "Done hands the desktop back")
        self.assertEqual(list(adesk.load("asks")), ["t-one"])
        os.environ["ADESK_THREAD"] = "t-one"
        with self.assertRaisesRegex(RuntimeError, "still on the bar"):
            adesk.cmd_wait(["1"])

    def test_waiting_without_an_ask_ends_at_once(self):
        with self.assertRaisesRegex(RuntimeError, "no ask"):
            adesk.cmd_wait(["30"])

    def test_the_menu_opens_acts_and_closes(self):
        self.assertTrue(bar.clicked({"name": "menu"}, False))
        self.assertEqual([b["instance"] for b in bar.blocks(True)[0] if b["name"] == "open"], ["terminal", "files", "browser", "close"])
        with mock.patch.object(adesk, "cmd_open") as opened:
            self.assertFalse(bar.clicked({"name": "open", "instance": "files"}, True))
        opened.assert_called_once_with(["files"])

    def mouse(self, command, after=0, step_in=None):
        did = []

        def sway(*args, kind=None):
            if kind == "get_outputs":
                return [{"name": adesk.OUTPUT, "rect": {"width": 1600, "height": 1000}}]
            if args[:1] == ("workspace",):
                self.screen["visible"] = args[1].strip('"')
            elif args[:1] == ("seat",):
                did.append(args[3:])
            return []

        class Mouse(contextlib.nullcontext):
            def move(self, *args):
                did.append(("move", *args))
                if len([d for d in did if d[0] in ("move", "notch")]) == after:
                    step_in()

            def notch(self, *args):
                self.move(*args)
                did[-1] = ("notch", *args)

        adesk.sway = sway
        with mock.patch.object(adesk, "Mouse", lambda: (m := Mouse(), setattr(m, "enter_result", m))[0]):
            try:
                command()
            finally:
                self.did = did

    def test_a_drag_ends_where_asked(self):
        self.mouse(lambda: adesk.cmd_drag(["100", "100", "307", "51"]))
        moves = [d[1:] for d in self.did if d[0] == "move"]
        self.assertEqual((sum(x for x, _ in moves), sum(y for _, y in moves)), (207, -49))
        self.assertEqual([d for d in self.did if d[0] in ("press", "release")], [("press", "button1"), ("release", "button1")])

    def test_a_drag_lets_go_when_the_owner_steps_in(self):
        with self.assertRaisesRegex(adesk.SteppedIn, "letting go there"):
            self.mouse(lambda: adesk.cmd_drag(["100", "100", "500", "100"]), 3, lambda: self.session(50))
        self.assertEqual(self.did[-1], ("release", "button1"))
        self.assertEqual(len([d for d in self.did if d[0] == "move"]), 3)

    def test_a_drag_lets_go_when_the_owner_steps_in_over_the_target(self):
        for after in (20, 21, 22):  # the 20 steps there, then the small moves over the target
            with self.subTest(after):
                self.setUp()
                with self.assertRaisesRegex(adesk.SteppedIn, "dragging to 500,100 and letting go there"):
                    self.mouse(lambda: adesk.cmd_drag(["100", "100", "500", "100"]), after, lambda: self.session(50))
                self.assertEqual(self.did[-1], ("release", "button1"))
                self.assertEqual(len([d for d in self.did if d[0] == "move"]), after)

    def test_a_drag_to_the_left_edge_ends_there(self):
        for x in (0, 1, 2):
            with self.subTest(x):
                self.setUp()
                self.mouse(lambda: adesk.cmd_drag(["100", "100", str(x), "100"]))
                at = 100
                for dx in [d[1] for d in self.did if d[0] == "move"]:
                    at = max(0, at + dx)  # the screen stops the pointer at its edge
                self.assertEqual(at, x)

    def test_a_drag_killed_during_the_press_lets_go(self):
        press = adesk.button

        def button(action, which="button1"):
            press(action, which)
            if action == "press":
                os.kill(os.getpid(), signal.SIGTERM)

        with mock.patch.object(adesk, "button", button), self.assertRaises(SystemExit):
            self.mouse(lambda: adesk.cmd_drag(["100", "100", "500", "100"]))
        self.assertEqual([d for d in self.did if d[0] in ("press", "release")], [("press", "button1"), ("release", "button1")])

    def test_a_drag_keeps_moving_over_the_target_before_letting_go(self):
        # A drop target ignores a release that comes right behind the pointer's arrival: the drop is lost, exit 0.
        self.mouse(lambda: adesk.cmd_drag(["100", "100", "307", "51"]))
        self.assertEqual(self.did[-4:], [("move", -2, 0), ("move", 1, 0), ("move", 1, 0), ("release", "button1")])

    def test_a_killed_drag_lets_go_of_the_button(self):
        # Python skips `finally` on SIGTERM. The suite's own handler stands in for that: it only notes the signal.
        noted = []
        mine = signal.signal(signal.SIGTERM, lambda *_: noted.append(True))
        try:
            with self.assertRaises(SystemExit):
                self.mouse(lambda: adesk.cmd_drag(["100", "100", "500", "100"]), 3, lambda: os.kill(os.getpid(), signal.SIGTERM))
            self.assertEqual(self.did[-1], ("release", "button1"))
            self.assertEqual(len([d for d in self.did if d[0] == "move"]), 3)
            self.assertEqual(noted, [], "the drag must take the signal itself")
            os.kill(os.getpid(), signal.SIGTERM)
            self.assertEqual(noted, [True], "the handler from before the drag is back")
        finally:
            signal.signal(signal.SIGTERM, mine)

    def test_typing_reaches_wtype_in_utf_8_whatever_the_callers_locale(self):
        stubs = BASE / "wtype-stub"
        stubs.mkdir(exist_ok=True)
        (stubs / "wtype").write_text(f'#!/bin/sh\necho "$LC_ALL" > {stubs}/locale\ncat > {stubs}/typed\n')
        (stubs / "wtype").chmod(0o755)
        env = {"PATH": f"{stubs}:{os.environ['PATH']}", "LC_ALL": "C", "LANG": "C"}
        with mock.patch.object(adesk, "desktop_env", return_value=env):
            adesk.wtype("-", text="café Ж 中")
        self.assertEqual((stubs / "locale").read_text().strip(), "C.UTF-8")
        self.assertEqual((stubs / "typed").read_bytes(), "café Ж 中".encode())

    def test_a_windows_line_break_is_typed_as_one_return(self):
        self.typing(0, None, lambda: adesk.cmd_type(["a\r\nb\nc"]))
        self.assertEqual("".join(self.sent), "a\nb\nc")

    def test_the_throwaway_browser_asks_for_no_keyring(self):
        build = BASE / "home/.cache/ms-playwright/chromium-9/chrome-linux64"
        build.mkdir(parents=True, exist_ok=True)
        (build / "chrome").touch()
        with mock.patch.object(adesk.Path, "home", return_value=BASE / "home"):
            command, _ = adesk.chrome(["https://example.com"])
        self.assertIn("--password-store=basic", command)
        self.assertEqual(command[-1], "https://example.com")

    def test_a_program_keeps_the_variables_in_its_own_arguments(self):
        # systemd-run expands ${VAR} in the command it is given unless told not to, to nothing when it lacks the variable.
        with mock.patch.object(adesk, "desktop_env", return_value={}), mock.patch.object(adesk.subprocess, "run") as run:
            adesk.start(["sh", "-c", "x=1; echo ${x}"])
        command = run.call_args.args[0]
        self.assertIn("--expand-environment=no", command[:command.index("--")])
        self.assertEqual(command[-1], "x=1; echo ${x}")

    def refusal(self, argv):
        """(exit status, what was sent to the journal) of one command as the shell runs it."""
        logged = []
        with mock.patch.object(adesk.subprocess, "run", lambda command, **_: logged.append(command)), \
                contextlib.redirect_stderr(io.StringIO()):
            status = adesk.main(argv)
        return status, [c for c in logged if c[0] == "logger"]

    def test_each_refused_action_is_one_journal_line_with_the_class_of_reason_alone(self):
        def driving():
            adesk.cmd_hold(["on"])

        def other_thread():
            self.act("t-two")
            os.environ["ADESK_THREAD"] = "t-one"

        def watched():
            self.session(-1)
            self.screen.update(visible="Secret title", windows=[{"workspace": "Secret title"}])

        def unreadable():
            TailRemote.status = ["?"]

        for kind, arrange in (("owner-input", lambda: self.session(50)), ("owner-driving", driving), ("other-thread", other_thread),
                              ("owner-watching", watched), ("cannot-tell", unreadable)):
            with self.subTest(kind):
                self.setUp()
                arrange()
                self.assertEqual(self.refusal(["move", "1", "1"]),
                                 (4, [["logger", "-t", "adesk", "--", f"refused: {kind}"]]))
        with self.subTest("action-running"):
            self.setUp()
            with adesk.turn():
                self.assertEqual(self.refusal(["move", "1", "1"]),
                                 (4, [["logger", "-t", "adesk", "--", "refused: action-running"]]))

    def test_a_drag_off_the_screen_presses_nothing(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            self.mouse(lambda: adesk.cmd_drag(["100", "100", "1600", "100"]))
        self.assertNotIn(("press", "button1"), self.did)

    def test_scrolling_counts_notches_and_stops(self):
        self.mouse(lambda: adesk.cmd_scroll(["10", "10", "up", "4"]))
        self.assertEqual([d for d in self.did if d[0] == "notch"], [("notch", 0, -1)] * 4)
        with self.assertRaisesRegex(adesk.SteppedIn, "5 of 40 notches"):
            self.mouse(lambda: adesk.cmd_scroll(["10", "10", "right", "40"]), 5, lambda: self.session(50))
        self.assertEqual([d for d in self.did if d[0] == "notch"], [("notch", 1, 1)] * 5)

    def test_names_sway_would_take_as_the_same_or_as_a_command_differ(self):
        titles = {"t-1aaaaaa": "Case label", "t-2bbbbbb": "case label", "t-3cccccc": "current", "t-4dddddd": "Number one",
                  "t-5eeeeee": "desktop", "t-6ffffff": "--no-auto-back-and-forth", "t-7000000": "CASE LABEL"}
        with mock.patch.object(adesk, "thread_title", titles.get):
            names = [adesk.title(short) for short in titles]
        self.assertEqual(len({n.lower() for n in names} | {"desktop"}), len(titles) + 1, names)
        for name in names:
            self.assertNotIn(name.split()[0].lower(), adesk.SWAY_WORDS)
            self.assertNotEqual(name[0], "-")

    def test_two_first_lookups_at_once_keep_both_names(self):
        both = threading.Barrier(2)

        def slow(short):
            both.wait(5)
            return "Same title"

        with mock.patch.object(adesk, "thread_title", slow):
            got = {}
            threads = [threading.Thread(target=lambda s=s: got.update({s: adesk.title(s)})) for s in ("t-1aaaaaa", "t-2bbbbbb")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
        self.assertEqual(adesk.load("names"), got)
        self.assertEqual(len(set(got.values())), 2)

    def test_nothing_happens_when_the_workspace_did_not_come_up(self):
        adesk.sway = lambda *a, kind=None: []
        with self.assertRaisesRegex(RuntimeError, "did not bring up"):
            self.act()
        self.assertEqual(adesk.load("turn"), {})

    def test_a_title_cannot_carry_a_sway_command(self):
        adesk.save("names", {})
        os.environ.pop("ADESK_THREAD")
        os.environ["T3CODE_THREAD_ID"] = "thread-x"
        real = adesk.subprocess.run
        adesk.subprocess.run = lambda *a, **k: type("R", (), {"stdout": json.dumps({"thread": {"title": 'x"; exec rm -rf ~, [app_id=a] kill'}})})
        try:
            name = adesk.title(adesk.me())
        finally:
            adesk.subprocess.run = real
            os.environ.pop("T3CODE_THREAD_ID")
        self.assertRegex(name, r"^[A-Za-z0-9 ._-]{1,32}$")


class DesktopLimitsTest(unittest.TestCase):
    """What `adesk install` writes for the desktop's slice. The installer runs whole, with every program that would
    change the box replaced by a stub."""

    def test_the_slice_caps_swap_as_well_as_memory(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            box = Path(tmp)
            stubs, config, runtime = box / "stubs", box / "config", box / "runtime"
            for folder in (stubs, config, runtime / "adesk", runtime / "adesk-gate"):
                folder.mkdir(parents=True)
            (runtime / "adesk/env").write_text("")
            answers = {"dpkg-query": 'case "$*" in *Version*) echo 1 ;; *) echo "install ok installed" ;; esac', "dpkg-deb": "echo 1",
                       "sudo": "exit 0", "systemctl": 'case "$*" in *MainPID*) echo 1 ;; esac', "swaymsg": "exit 0", "ss": "exit 0",
                       "tailscale": "exit 1"}
            for name, body in answers.items():
                (stubs / name).write_text(f"#!/bin/sh\n{body}\n")
                (stubs / name).chmod(0o755)
            with socket.socket() as host, socket.socket(socket.AF_UNIX) as gate_listener:
                host.bind(("127.0.0.1", 0))
                host.listen(16)
                gate_listener.bind(str(runtime / "adesk-gate/gate.sock"))
                gate_listener.listen(16)
                env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "XDG_CONFIG_HOME": str(config), "XDG_RUNTIME_DIR": str(runtime),
                       "ADESK_RUN": str(runtime / "adesk"), "ADESK_HOST_PORT": str(host.getsockname()[1]), "ADESK_FROM_WORKTREE": "1"}
                done = subprocess.run(["bash", str(ROOT / "agent-desktop/install.sh")], env=env, capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            limits = (config / "systemd/user/agent-desktop.slice").read_text().splitlines()
            self.assertIn("MemorySwapMax=2G", limits)
            self.assertTrue(any(line.startswith("MemoryMax=") for line in limits), limits)


class BoxTest(unittest.TestCase):
    """A box where the owner may or may not have opened the desktop to their own devices."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.state, self.serve, self.ran = {"BackendState": "Running", "Self": {"DNSName": "box.example.ts.net."}}, {}, []
        for name, value in {"CONFIG": Path(self.dir.name), "RUN": Path(self.dir.name) / "run", "why_down": lambda: None,
                            "installed": lambda: True}.items():
            patcher = mock.patch.object(adesk, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(adesk.subprocess, "run", self.run_tool)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_tool(self, command, **_):
        self.ran.append(command)
        if self.state is None:
            raise FileNotFoundError("tailscale")
        if command[:2] == ["sudo", "tailscale"]:
            handlers = self.serve.setdefault("Web", {}).setdefault(HOST, {}).setdefault("Handlers", {})
            if "off" not in command:
                handlers["/"] = {"Proxy": command[-1]}
            elif "--set-path=/" in command:
                handlers.pop("/")
            else:
                handlers.clear()
            if not handlers:
                self.serve = {}
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.CompletedProcess(command, 0, json.dumps(self.state if "status" == command[1] else self.serve), "")

    def said(self, function):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            function([])
        return out.getvalue() + err.getvalue()

    def allow(self):
        (Path(self.dir.name) / "agent-browser").mkdir()
        (Path(self.dir.name) / "agent-browser/view-devices").write_text("phone\n")

    def test_without_tailscale_the_agents_have_it_and_are_told_so(self):
        for state, why in ((None, "not installed"), ({"BackendState": "NeedsLogin"}, "not signed in")):
            self.state = state
            said = self.said(adesk.cmd_briefing)
            self.assertIn("for your own use", said)
            self.assertIn(why, said)
            with self.assertRaisesRegex(RuntimeError, "ask in your reply"):
                adesk.cmd_ask(["look at this"])
            self.assertEqual(adesk.load("asks"), {}, "an ask nobody can see was left on the bar")

    def test_publishing_is_a_step_of_its_own(self):
        self.allow()
        self.assertIn("owner's choice", self.said(adesk.cmd_published))
        self.assertEqual([c for c in self.ran if c[0] == "sudo"], [], "looking published it")
        self.said(adesk.cmd_publish)
        self.assertEqual(self.said(adesk.cmd_published).strip(), "https://box.example.ts.net:7443/")
        self.said(adesk.cmd_unpublish)
        self.assertEqual(self.serve, {})
        # Serve only negotiated the stream. A connected viewer is using TailRemote directly.
        self.assertEqual(self.ran[-1], ["systemctl", "--user", "try-restart", "tailremote-host.service"])

    def test_unpublishing_beside_another_route_closes_the_desktop_and_leaves_the_other(self):
        self.allow()
        files = {"Proxy": "http://127.0.0.1:1"}
        self.serve = {"TCP": {"7443": {"HTTPS": True}}, "Web": {HOST: {"Handlers": {"/": {"Proxy": adesk.route()}, "/files": files}}}}
        self.assertIn("https://", self.said(adesk.cmd_published), "it is open, whatever else is on the port")
        self.assertIn("no longer published", self.said(adesk.cmd_unpublish))
        self.assertEqual(self.serve["Web"][HOST]["Handlers"], {"/files": files})
        self.assertIn("not published", self.said(adesk.cmd_published))

    def test_publishing_leaves_another_route_alone(self):
        for taken in ({"Web": {HOST: {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}}},
                      {"Web": {HOST: {"Handlers": {"/": {"Proxy": adesk.route()}, "/x": {"Proxy": "http://127.0.0.1:1"}}}}},
                      {"TCP": {"7443": {"TCPForward": "127.0.0.1:22"}}}, {"AllowFunnel": {HOST: True}}):
            self.serve = taken
            with self.assertRaisesRegex(RuntimeError, "already serves"):
                adesk.cmd_publish([])
            self.assertEqual(self.serve, taken)

    def test_published_without_a_device_is_not_open(self):
        self.said(adesk.cmd_publish)
        self.assertIn("no device", self.said(adesk.cmd_published))

    def test_tailremote_is_told_to_stay_off_the_lan(self):
        unit = (ROOT / "systemd/tailremote-host-agent-desktop.conf").read_text()
        self.assertRegex(unit, r"(?m)^Environment=.*\bTAILREMOTE_TAILNET_ONLY=1\b")
        self.assertRegex(unit, r"(?m)^ExecStart=/usr/bin/tailremote up --no-serve$")


if __name__ == "__main__":
    unittest.main()
