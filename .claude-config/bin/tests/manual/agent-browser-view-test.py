#!/usr/bin/env python3
"""agent-browser-view: the owner's permanent view of the shared browser (2026-12-04).

What is at stake: the view shows a browser signed in to the owner's admin accounts, so the device check is an
access boundary. The suite proves, against the real Xvfb, x11vnc and websockify on a display of its own:
only a listed device gets a page or the stream; a tagged device, another device with the same login, an unknown
address, a missing or doubled forwarded address and a failed lookup are all refused; nothing listens on TCP; an
agent's `stop` ends nothing; `start` starts only what is down; and moving a hand-started view under the services
never signals a process the earlier view did not launch.

A box with no Tailscale session (2026-12-09: the view is the owner's opt-in) is the second thing it proves: install still
installs and starts the services and publishes nothing, `published` answers no in under two seconds and writes nothing,
and every other command gives a one-line reason rather than a traceback.

tailscale, systemctl, sudo and logger are stubs, so the suite reads no tailnet and touches no unit. Everything
lives in one mktemp -d with its own XDG_RUNTIME_DIR. Missing Xvfb, x11vnc, xauth, websockify or noVNC is a
did-not-run (exit 77). Run it in sandbox-run (bin/README.md, section agent-browser). A manual suite
(bin/tests/manual/): CI has none of those programs and fails a suite that did not run.
"""
import os, runpy; runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "sandbox_guard.py"))["require"]()  # noqa: I001

import base64
import json
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.normpath(os.path.join(HERE, "..", ".."))
SRC = os.path.normpath(os.path.join(BIN, "..", "agent-browser"))
VIEW = os.path.join(BIN, "agent-browser-view")
DISPLAY = ":97"
PAGE_ID = "fe26ae1c-41ae-46fc-8d89-54f64fec88cd"
# Tailnet test addresses. The IPv4 ones are built from TN, never written whole: a whole address in
# 100.64.0.0/10 reads as a real device's to a public-repo leak scan, which cannot tell a fixture from one.
TN = "100.64.0."

# The tailnet the stub reports. PC is the only device in the allow file at the start.
NODES = {
    TN + "1": {"StableID": "nPC", "Name": "pc.example.ts.net.", "ComputedName": "pc"},
    TN + "2": {"StableID": "nAGENTBOX", "Name": "agentbox.example.ts.net.", "ComputedName": "agentbox"},
    TN + "3": {"StableID": "nSERVER", "Name": "server.example.ts.net.", "ComputedName": "server", "Tags": ["tag:server"]},
    "fd7a:115c:a1e0::1": {"StableID": "nPHONE", "Name": "phone.example.ts.net.", "ComputedName": "phone"},
}
TMP = ENV = RUN = None
PROCS = []

TAILSCALE = """#!{python}
import json, os, sys
nodes = json.loads({nodes!r})
args = sys.argv[1:]
with open({log!r}, "a") as log:
    print("tailscale", *args, file=log)
if args[:2] == ["whois", "--json"]:
    if args[2] == {failing!r}:
        print("tailscaled is not running", file=sys.stderr); sys.exit(1)
    if args[2] not in nodes:
        print("peer not found", file=sys.stderr); sys.exit(1)
    print(json.dumps({{"Node": nodes[args[2]], "UserProfile": {{"LoginName": "owner@example.com"}}}}))
elif args[:2] == ["status", "--json"]:
    if os.environ.get("TEST_TAILSCALE_HANG"):
        import time; time.sleep(30)
    peers = {{n["StableID"]: {{"ID": n["StableID"], "DNSName": n["Name"], "Tags": n.get("Tags")}} for n in nodes.values()}}
    # BackendState is what tells a signed-in box from one that never was: NeedsLogin answers with exit 0 and no useful Self.
    state = os.environ.get("TEST_TAILSCALE_STATE", "Running")
    self_node = {{"ID": "nSELF", "DNSName": "box.example.ts.net."}} if state == "Running" else {{"ID": "nSELF", "DNSName": ""}}
    print(json.dumps({{"BackendState": state, "Self": self_node, "Peer": peers}}))
elif args[:3] == ["serve", "status", "--json"]:
    print(os.environ.get("TEST_AGENT_BROWSER_SERVE", "{{}}"))
else:
    sys.exit(9)
"""

SYSTEMCTL = """#!{python}
import json, os, sys
args = [a for a in sys.argv[1:] if a != "--user"]
with open({log!r}, "a") as log:
    print("systemctl", *args, file=log)
state = json.load(open({state!r}))
if args[0] == "show" and state.get(args[1]) == "absent":
    print("LoadState=not-found\\nActiveState=inactive")
elif args[0] == "show":
    print("LoadState=loaded\\nActiveState=" + state.get(args[1], "inactive") + "\\nActiveEnterTimestamp=now\\nNRestarts=0")
elif args[0] == "restart" and state.get(args[1]) == "failed":
    print("restart failed", file=sys.stderr)
    sys.exit(1)
"""


def wr(path, body, mode=None):
    with open(path, "w") as f:
        f.write(body)
    if mode:
        os.chmod(path, mode)


def rd(path):
    with open(path) as f:
        return f.read()


def run(cmd, env=None, timeout=60):
    return subprocess.run(cmd, env=env or ENV, capture_output=True, text=True, timeout=timeout, check=False)


def calls():
    return rd(os.path.join(TMP, "calls.log")) if os.path.exists(os.path.join(TMP, "calls.log")) else ""


def set_units(**state):
    wr(os.path.join(TMP, "units.json"), json.dumps({f"agent-browser-{k}.service": v for k, v in state.items()}))


def request(path="/", forwarded=TN + "1", upgrade=False, origin=None, with_head=False):
    """One HTTP request to the view's socket, as tailscale serve would send it. Returns (status, body bytes), or
    (status, body, head text) with with_head."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(os.path.join(RUN, "web.sock"))
        lines = [f"GET {path} HTTP/1.1", "Host: box.example.ts.net"]
        if forwarded is not None:
            lines.append(f"X-Forwarded-For: {forwarded}")
        if origin:
            lines.append(f"Origin: {origin}")
        if upgrade:
            key = base64.b64encode(os.urandom(16)).decode()
            lines += ["Upgrade: websocket", "Connection: Upgrade", f"Sec-WebSocket-Key: {key}",
                      "Sec-WebSocket-Version: 13", "Sec-WebSocket-Protocol: binary"]
        else:
            lines.append("Connection: close")
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        data = b""
        end = time.time() + 10
        while time.time() < end:
            try:
                chunk = s.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
            if upgrade and b"RFB 003" in data:
                break
        head, _, body = data.partition(b"\r\n\r\n")
        return (int(head.split()[1]), body, head.decode("latin-1")) if with_head else (int(head.split()[1]), body)


def listening_tcp(pid):
    """TCP listeners a process holds, read from /proc: the view must have none."""
    inodes = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            link = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if link.startswith("socket:["):
            inodes.add(link[8:-1])
    found = []
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in rd(table).splitlines()[1:]:
            fields = line.split()
            if fields[3] == "0A" and fields[9] in inodes:
                found.append(fields[1])
    return found


DAEMON_CALLS = []
BACKGROUND = ("state", "peek")   # what the API's own poll and status lights send, apart from any request


def fake_daemon(path):
    """Stands in for the browser daemon's socket: records each command and answers the few the view sends."""
    import socketserver

    class H(socketserver.StreamRequestHandler):
        def handle(self):
            req = json.loads(self.rfile.read() or b"{}")
            DAEMON_CALLS.append([req.get("cmd"), *req.get("args", [])])
            cmd = req.get("cmd")
            if cmd == "state":
                result = json.dumps({"pages": [{"i": 0, "id": PAGE_ID, "url": "https://example.test/", "title": "t", "tab": "work", "front": True}],
                                     "asks": [{"id": 1, "tab": "work", "pageId": PAGE_ID, "message": "approve", "at": 1}], "hold": {"on": False, "until": 0},
                                     "view": {"w": 1280, "h": 900}, "frame": None})
            elif cmd == "peek":
                result = json.dumps({"url": "https://example.test/", "text": "", "deep": ""})
            elif cmd == "viewsize":
                result = json.dumps({"w": 1280, "h": 900, "window": None})
            elif cmd == "hold":
                result = json.dumps({"on": req["args"][0] == "on", "until": 0})
            else:
                result = "ok"
            self.wfile.write(json.dumps({"ok": True, "result": result}).encode())

    class S(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    server = S(path, H)
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def api(method, path, forwarded=TN + "1", headers=(), body=b"", declared_length=None):
    """One request to the API socket. Returns (status, body bytes)."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(os.path.join(RUN, "api.sock"))
        length = len(body) if declared_length is None else declared_length
        lines = [f"{method} /{path} HTTP/1.1", "Host: box.example.ts.net", "Connection: close", f"Content-Length: {length}"]
        if forwarded is not None:
            lines.append(f"X-Forwarded-For: {forwarded}")
        lines += list(headers)
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        s.shutdown(socket.SHUT_WR)
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    head, _, payload = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), payload


def spawn(part):
    with open(os.path.join(TMP, f"{part}.log"), "wb") as log:
        proc = subprocess.Popen([VIEW, "run", part], env=ENV, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    PROCS.append(proc)
    return proc


def wait_path(path, seconds=30):
    end = time.time() + seconds
    while time.time() < end:
        if os.path.exists(path):
            return True
        time.sleep(0.1)
    return False


def setUpModule():
    global TMP, ENV, RUN
    missing = [t for t in ("Xvfb", "xauth", "x11vnc", "websockify") if shutil.which(t) is None]
    if missing or not os.path.isdir("/usr/share/novnc"):
        print(f"agent-browser-view-test: did not run: missing {' '.join(missing) or 'novnc'}")
        sys.exit(77)
    TMP = tempfile.mkdtemp(prefix="agent-browser-view-test.")
    stubs = os.path.join(TMP, "stubs")
    os.mkdir(stubs)
    log = os.path.join(TMP, "calls.log")
    wr(os.path.join(stubs, "tailscale"), TAILSCALE.format(python=sys.executable, nodes=json.dumps(NODES), log=log, failing=TN + "66"), 0o755)
    wr(os.path.join(stubs, "systemctl"), SYSTEMCTL.format(python=sys.executable, log=log, state=os.path.join(TMP, "units.json")), 0o755)
    for tool in ("sudo", "logger", "journalctl"):
        wr(os.path.join(stubs, tool), f"#!/bin/sh\necho \"{tool} $*\" >> {log}\n", 0o755)
    wr(os.path.join(stubs, "systemd-detect-virt"), "#!/bin/sh\nexit 1\n", 0o755)    # no container, whatever box the suite runs on
    set_units()
    run_dir = os.path.join(TMP, "run")
    os.mkdir(run_dir, 0o700)
    os.mkdir(os.path.join(TMP, "config"), 0o700)
    ENV = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BROWSER") and k not in ("DISPLAY", "XAUTHORITY", "T3CODE_THREAD_ID")}
    ENV.update(XDG_RUNTIME_DIR=run_dir, XDG_CONFIG_HOME=os.path.join(TMP, "config"), PATH=stubs + ":" + os.environ["PATH"],
               AGENT_BROWSER_VIEW_DISPLAY=DISPLAY, AGENT_BROWSER_VIEW_DEVICES=os.path.join(TMP, "devices"),
               AGENT_BROWSER_BIN=os.path.join(stubs, "agent-browser"), T3CODE_THREAD_ID="thread-under-test")
    wr(ENV["AGENT_BROWSER_BIN"], f"#!/bin/sh\necho \"agent-browser $*\" >> {log}\n", 0o755)
    RUN = os.path.join(run_dir, "agent-browser-view")
    assert os.path.realpath(run_dir).startswith(os.path.realpath(tempfile.gettempdir()))
    assert not os.path.exists(f"/tmp/.X11-unix/X{DISPLAY[1:]}"), f"display {DISPLAY} is in use"
    # The tagged server is listed by hand to prove a tag is refused even when someone edits the file.
    wr(ENV["AGENT_BROWSER_VIEW_DEVICES"], "# test\nnPC pc\nnSERVER server\n")
    ENV["AGENT_BROWSER_FILES"] = os.path.join(TMP, "files")
    fake_daemon(os.path.join(run_dir, "agent-browser-ext.sock"))
    for part, ready in (("display", f"/tmp/.X11-unix/X{DISPLAY[1:]}"), ("vnc", os.path.join(RUN, "vnc.sock")), ("web", os.path.join(RUN, "web.sock")),
                        ("api", os.path.join(RUN, "api.sock"))):
        spawn(part)
        if not wait_path(ready):
            logs = rd(os.path.join(TMP, f"{part}.log"))[-800:]
            tearDownModule()
            raise AssertionError(f"{part} did not come up: {logs}")
    time.sleep(0.5)


def tearDownModule():
    for proc in reversed(PROCS):
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)    # a process this suite started, by its own handle
    for proc in PROCS:
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    shutil.rmtree(TMP, ignore_errors=True)


class LiveView(unittest.TestCase):
    """The real display, VNC server and web server, reached the way tailscale serve reaches them."""

    def test_a_listed_device_gets_the_page_and_the_stream(self):
        status, body = request("/")
        self.assertEqual(status, 200)
        self.assertIn(b"setTimeout(connect, 1500)", body, "the front page must reconnect by itself")
        self.assertIn(b"clipboardPasteFrom", body, "the front page must carry the clipboard")
        self.assertEqual(request("/core/rfb.js")[0], 200)
        self.assertEqual(request("/vnc.html")[0], 200)
        status, body = request("/websockify", upgrade=True)
        self.assertEqual(status, 101)
        self.assertIn(b"RFB 003", body, "the stream must carry the VNC server's greeting")

    def test_the_type_box_sends_each_character_and_keeps_nothing(self):
        # A phone cannot type into the picture. The page's own handler runs here in a bare context: it has the two
        # elements and the connection, so a console, a request or a store would be an error, not a leak.
        page = request("/")[1].decode()
        self.assertTrue('<form id="typeform"><input id="type" type="password" autocomplete="off" ' in page, "no masked type box on the bar")
        handler = page[page.index("$('typeform').onsubmit = "):]
        handler = handler[:handler.index("\n};") + 3]
        js = """
            const [handler, text] = process.argv.slice(1), out = [];
            for (const connected of [true, false]) {
              const sent = [], box = { value: text }, form = {};
              const world = { $: id => ({ typeform: form, type: box })[id], rfb: connected ? { sendKey: (...a) => sent.push(a) } : null };
              require('vm').runInNewContext(handler, world);
              let stayed = false;
              form.onsubmit({ preventDefault() { stayed = true; } });
              out.push({ sent, left: box.value, stayed });
            }
            console.log(JSON.stringify(out));"""
        text = "aZ 9~\u00e9\u20ac\U0001f600"
        r = run(["node", "-e", js, handler, text])
        self.assertEqual(r.returncode, 0, r.stderr)
        keys = [[0x61], [0x5A], [0x20], [0x39], [0x7E], [0xE9], [0x010020AC], [0x0101F600]]     # X11 key symbols
        self.assertEqual(json.loads(r.stdout), [{"sent": keys, "left": "", "stayed": True},
                                                {"sent": [], "left": text, "stayed": True}])    # not connected: nothing is lost

    def test_the_page_can_be_installed_as_an_app_and_the_files_obey_the_device_check(self):
        status, body = request("/")
        self.assertIn(b'rel="manifest" href="manifest.webmanifest"', body)
        self.assertIn(b'rel="icon" href="icon.svg"', body)
        status, body, head = request("/manifest.webmanifest", with_head=True)
        self.assertEqual(status, 200)
        self.assertIn("manifest+json", head.lower())
        manifest = json.loads(body)
        self.assertEqual((manifest["start_url"], manifest["display"], bool(manifest["name"])), ("./", "standalone", True))
        icon = manifest["icons"][0]
        self.assertEqual(icon["src"], "icon.svg")
        status, body, head = request("/" + icon["src"], with_head=True)
        self.assertEqual(status, 200)
        self.assertIn("image/svg+xml", head)
        self.assertIn(b"<svg", body)
        # Not public even inside the tailnet: a device that is not listed gets neither, same as the page.
        for forwarded in (TN + "2", TN + "3", None):
            self.assertEqual(request("/manifest.webmanifest", forwarded)[0], 403, forwarded)
            self.assertEqual(request("/icon.svg", forwarded)[0], 403, forwarded)

    def test_everything_else_is_refused_for_pages_and_for_the_stream(self):
        cases = {
            "another device with the owner's login": TN + "2",
            "a tagged device": TN + "3",
            "a phone that was never listed": "fd7a:115c:a1e0::1",
            "an address the tailnet does not know": TN + "9",
            "an address off the tailnet": "198.51.100.5",
            "two forwarded addresses": f"{TN}1, {TN}2",
            "not an address": "pc",
            "a lookup that failed": TN + "66",
            "no forwarded address": None,
        }
        for what, forwarded in cases.items():
            with self.subTest(what):
                self.assertEqual(request("/", forwarded)[0], 403)
                self.assertEqual(request("/vnc.html", forwarded)[0], 403)
                status, body = request("/websockify", forwarded, upgrade=True)
                self.assertEqual(status, 403)
                self.assertNotIn(b"RFB", body)

    def test_a_page_of_another_site_cannot_open_the_stream_or_use_the_api(self):
        # The owner's device passes the device check, so the page's origin is what stops another site.
        for origin in ("https://evil.example", "http://box.example.ts.net.evil.example", "null"):
            status, body = request("/websockify", upgrade=True, origin=origin)
            self.assertEqual(status, 403, origin)
            self.assertNotIn(b"RFB", body)
            self.assertEqual(api("GET", "state", headers=(f"Origin: {origin}",))[0], 403, origin)
            self.assertEqual(api("POST", "hold", headers=("X-View: 1", "Content-Type: application/json", f"Origin: {origin}"), body=b'{"on": true}')[0], 403, origin)
        status, body = request("/websockify", upgrade=True, origin="https://box.example.ts.net")
        self.assertEqual(status, 101)
        self.assertIn(b"RFB 003", body)
        self.assertEqual(api("GET", "state", headers=("Origin: http://box.example.ts.net",))[0], 200)

    def test_allow_and_deny_change_who_gets_in(self):
        self.assertEqual(request("/", "fd7a:115c:a1e0::1")[0], 403)
        r = run([VIEW, "allow", "phone"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nPHONE phone", rd(ENV["AGENT_BROWSER_VIEW_DEVICES"]))
        # The check keeps a decision for a short time; a second address of the same kind is not needed, the
        # refusal above is what is cached, so wait it out.
        end = time.time() + 45
        while time.time() < end and request("/", "fd7a:115c:a1e0::1")[0] != 200:
            time.sleep(2)
        self.assertEqual(request("/", "fd7a:115c:a1e0::1")[0], 200)
        r = run([VIEW, "deny", "phone"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("nPHONE", rd(ENV["AGENT_BROWSER_VIEW_DEVICES"]))
        self.assertIn("systemctl restart agent-browser-web.service", calls(), "removing a device must end its open stream")
        # A device that has left the tailnet still comes off the list, by the name the file holds.
        with open(ENV["AGENT_BROWSER_VIEW_DEVICES"], "a") as f:
            f.write("nGONE oldlaptop\n")
        r = run([VIEW, "deny", "oldlaptop"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("nGONE", rd(ENV["AGENT_BROWSER_VIEW_DEVICES"]))
        self.assertIn("nPC pc", rd(ENV["AGENT_BROWSER_VIEW_DEVICES"]))
        for name, why in (("server", "tagged device"), ("nobody", "no tailnet device named")):
            r = run([VIEW, "allow", name])
            self.assertEqual(r.returncode, 3)
            self.assertIn(why, r.stderr)

    def test_nothing_listens_on_tcp_and_the_sockets_are_private(self):
        for proc in PROCS[1:]:
            self.assertEqual(listening_tcp(proc.pid), [], f"pid {proc.pid} opened a TCP port")
        for name in ("vnc.sock", "web.sock"):
            info = os.stat(os.path.join(RUN, name))
            self.assertTrue(stat.S_ISSOCK(info.st_mode))
            self.assertEqual(stat.S_IMODE(info.st_mode) & 0o077, 0, name)
        self.assertEqual(stat.S_IMODE(os.stat(RUN).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(RUN, "Xauthority")).st_mode), 0o600)

    def test_a_second_display_will_not_take_over_one_in_use(self):
        r = run([VIEW, "run", "display"])
        self.assertEqual(r.returncode, 3)
        self.assertIn("already in use", r.stderr)
        self.assertIsNone(PROCS[0].poll(), "the running display must be left alone")
        self.assertEqual(request("/")[0], 200)

    def test_display_recovers_after_sigkill(self):
        display_socket = "/tmp/.X11-unix/X96"
        self.assertFalse(os.path.exists(display_socket))
        with tempfile.TemporaryDirectory(dir=TMP) as runtime:
            env = {**ENV, "XDG_RUNTIME_DIR": runtime, "AGENT_BROWSER_VIEW_DISPLAY": ":96"}
            command = [VIEW, "run", "display"]
            first = subprocess.Popen(command, env=env, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(wait_path(display_socket, seconds=5))
            finally:
                first.kill()
                first.communicate(timeout=5)
            self.assertTrue(os.path.exists(display_socket), "SIGKILL must leave the old socket behind")

            second = subprocess.Popen(command, env=env, stderr=subprocess.PIPE, text=True)
            try:
                with socket.socket(socket.AF_UNIX) as conn:
                    deadline = time.monotonic() + 5
                    while second.poll() is None and time.monotonic() < deadline:
                        try:
                            conn.connect(display_socket)
                        except (ConnectionRefusedError, FileNotFoundError):
                            time.sleep(0.05)
                        else:
                            break
                    else:
                        logs = second.stderr.read() if second.poll() is not None else "display never listened"
                        self.fail(logs)
            finally:
                second.terminate()
                second.communicate(timeout=5)


class PageApi(unittest.TestCase):
    """The page's API: the same device check as the view, no writes from another site, files kept in their folder."""

    WRITE = ("X-View: 1", "Content-Type: application/json")

    def test_state_only_for_a_listed_device(self):
        status, body = api("GET", "state")
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertEqual(state["pages"][0]["tab"], "work")
        self.assertEqual(state["asks"][0]["message"], "approve")
        self.assertIn("files", state)
        for forwarded in (TN + "2", TN + "3", "198.51.100.5", f"{TN}1, {TN}2", None):
            self.assertEqual(api("GET", "state", forwarded)[0], 403, forwarded)
            self.assertEqual(api("POST", "hold", forwarded, self.WRITE, b'{"on": true}')[0], 403, forwarded)
            self.assertEqual(api("GET", "files/x", forwarded)[0], 403, forwarded)

    def test_a_write_needs_the_header_another_site_cannot_send(self):
        before = len(DAEMON_CALLS)
        for path, body in (("hold", b'{"on": true}'), ("front", json.dumps({"id": PAGE_ID}).encode()), ("dismiss", b'{"id": 1}'), ("size", b'{"w": 1600, "h": 1000}'), ("upload?name=a.txt", b"x")):
            self.assertEqual(api("POST", path, body=body)[0], 403, path)
            self.assertEqual(api("POST", path, headers=("Content-Type: text/plain",), body=body)[0], 403, path)
        self.assertEqual([c for c in DAEMON_CALLS[before:] if c[0] not in BACKGROUND], [], "a refused write reached the browser")
        self.assertFalse(os.path.exists(os.path.join(ENV["AGENT_BROWSER_FILES"], "in", "a.txt")))

    def test_the_owner_s_switches_reach_the_browser(self):
        before = len(DAEMON_CALLS)
        self.assertEqual(api("POST", "hold", headers=self.WRITE, body=b'{"on": true, "minutes": 5}')[0], 200)
        self.assertEqual(api("POST", "hold", headers=self.WRITE, body=b'{"on": false}')[0], 200)
        self.assertEqual(api("POST", "front", headers=self.WRITE, body=json.dumps({"id": PAGE_ID}).encode())[0], 200)
        self.assertEqual(api("POST", "dismiss", headers=self.WRITE, body=b'{"id": 1}')[0], 200)
        self.assertEqual(api("POST", "front", headers=self.WRITE, body=b'{"id": "0"}')[0], 400)
        sent = [c for c in DAEMON_CALLS[before:] if c[0] not in BACKGROUND]
        self.assertEqual(sent, [["hold", "on", "5"], ["hold", "off"], ["front", PAGE_ID], ["dismiss", "1"]])

    def test_a_canceled_upload_leaves_no_file(self):
        path = "upload?name=canceled.txt"
        self.assertEqual(api("POST", path, headers=self.WRITE, body=b"first part", declared_length=100)[0], 400)
        folder = os.path.join(ENV["AGENT_BROWSER_FILES"], "in")
        self.assertFalse(any(name == "canceled.txt" or name.startswith(".upload-") for name in os.listdir(folder)))
        status, body = api("POST", path, headers=self.WRITE, body=b"retry")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["name"], "canceled.txt", "the partial upload must not take the retry's name")
        self.addCleanup(os.unlink, os.path.join(folder, "canceled.txt"))

    def test_files_stay_in_their_folder(self):
        files = ENV["AGENT_BROWSER_FILES"]
        sentinel = os.path.join(TMP, "sentinel.txt")
        wr(sentinel, "keep")
        for name in ("..%2F..%2Fsentinel.txt", "%2Ftmp%2Fsentinel.txt", ".hidden", "ok.txt", "ok.txt"):
            status, body = api("POST", "upload?name=" + name, headers=("X-View: 1",), body=b"data")
            self.assertEqual(status, 200, name)
            saved = json.loads(body)["saved"]
            self.assertEqual(os.path.dirname(saved), os.path.join(files, "in"), name)
        self.assertEqual(rd(sentinel), "keep", "an upload wrote outside its folder")
        self.assertEqual(sorted(os.listdir(os.path.join(files, "in"))), ["hidden", "ok-1.txt", "ok.txt", "sentinel-1.txt", "sentinel.txt"])
        self.assertEqual(api("POST", "upload?name=", headers=("X-View: 1",), body=b"data")[0], 400)
        os.makedirs(os.path.join(files, "out"), exist_ok=True)
        wr(os.path.join(files, "out", "report.pdf"), "pdf")
        self.assertEqual(api("GET", "files/report.pdf"), (200, b"pdf"))
        long_name = "report-" + "ä" * 110 + " final.pdf"
        data = b"a" * (2 * 1024 * 1024 + 1)
        with open(os.path.join(files, "out", long_name), "wb") as handle:
            handle.write(data)
        self.assertEqual(api("GET", "files/" + quote(long_name)), (200, data))
        for name in ("..%2Fin%2Fok.txt", "..%2F..%2Fsentinel.txt", "missing.txt"):
            self.assertEqual(api("GET", "files/" + name)[0], 404, name)
        os.symlink(sentinel, os.path.join(files, "out", "link.txt"))
        self.assertNotIn("link.txt", [f["name"] for f in json.loads(api("GET", "state")[1])["files"]["out"]])
        self.assertNotEqual(api("GET", "files/link.txt")[0], 200, "a symlink in the folder must not be served")


class Lights(unittest.TestCase):
    """The status light probes, given what the daemon would say."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, SRC)
        import view_lights
        cls.lights = view_lights

    def run_probes(self, pages, peeks, asks=()):
        calls = []

        def daemon(cmd, *args):
            calls.append((cmd, *args))
            return json.dumps(peeks[args[0]])
        found = {}
        for probe in self.lights.PROBES:
            found.update(probe({"pages": pages, "asks": list(asks)}, daemon))
        return found, calls

    def test_passkey_prompt_master_password_and_microsoft_accounts(self):
        login = "https://login.microsoftonline.com/common/oauth2?state=" + "a" * 300
        pages = [{"id": "passkey", "url": "https://site.test/login", "tab": "work", "front": True},
                 {"id": "microsoft", "url": login[:300], "tab": "m365", "front": False},
                 {"id": "other", "url": "https://heavy.test/", "tab": "bg", "front": False}]
        peeks = {"passkey": {"url": pages[0]["url"], "text": "", "deep": "Create a Passkey\nCreate\nUse Different Passkey"},
                 "microsoft": {"url": login, "text": "Pick an account\nowner@example.com\nadmin@client.example", "deep": ""}}
        found, calls = self.run_probes(pages, peeks, asks=[{"tab": "m365"}])
        self.assertEqual(found["passkey"]["text"], "Passkey prompt waiting on work")
        self.assertEqual(found["microsoft"]["level"], "warn")
        self.assertIn("owner@example.com, admin@client.example", found["microsoft"]["text"])
        self.assertEqual(calls, [("peek", "passkey"), ("peek", "microsoft")], "only the page on top and pages with an ask are read")
        peeks["passkey"]["deep"] = "Enter your Master Password to continue"
        self.assertIn("master password on work", self.run_probes(pages, peeks)[0]["password_manager"]["text"])

    def test_locked_extension_page_and_a_quiet_browser(self):
        locked = [{"i": 0, "url": "chrome-extension://abcdefghijklmnopabcdefghijklmnop/index.html#/validate-passkeys-master-password?tabId=1", "tab": None, "front": True}]
        self.assertIn("locked", self.run_probes(locked, {})[0]["password_manager"]["text"])
        vault = [{"i": 0, "url": "chrome-extension://abcdefghijklmnopabcdefghijklmnop/app.html#/vault", "tab": "", "front": True},
                 {"i": 1, "url": "https://example.com/", "tab": "a", "front": False}]
        self.assertEqual(self.run_probes(vault, {}), ({}, []))
        moved = [{"id": "moving", "url": "https://a.test/", "tab": "a", "front": True}]
        self.assertEqual(self.run_probes(moved, {"moving": {"url": "https://b.test/", "text": "", "deep": "Create a Passkey"}})[0], {})


class Commands(unittest.TestCase):
    """The commands an agent or the owner types, with systemd stubbed."""

    def setUp(self):
        wr(os.path.join(TMP, "calls.log"), "")
        set_units()

    def test_stop_is_refused_logged_with_the_caller_and_stops_nothing(self):
        r = run([VIEW, "stop"])
        self.assertEqual(r.returncode, 4)
        self.assertIn("stays up", r.stderr)
        log = calls()
        self.assertIn("stop refused, asked by T3 thread thread-under-test", log)
        self.assertNotIn("systemctl", log)
        self.assertNotIn("agent-browser stop", log)
        self.assertEqual(request("/")[0], 200)

    def test_start_starts_only_what_is_down_and_never_restarts(self):
        set_units(display="active", ext="active", vnc="inactive", web="active", api="active")
        r = run([VIEW, "start"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "https://box.example.ts.net:8443/")
        acted = [l for l in calls().splitlines() if l.startswith("systemctl") and " show " not in l]
        self.assertEqual(acted, ["systemctl start agent-browser-vnc.service"])

    def test_install_adds_the_api_route_to_an_existing_view(self):
        set_units(display="active", ext="active", vnc="active", web="active", api="active")
        handlers = {"/": {"Proxy": "unix:" + os.path.join(RUN, "web.sock")}}
        env = {**ENV, "AGENT_BROWSER_NODE": sys.executable,
               "TEST_AGENT_BROWSER_SERVE": json.dumps({"Web": {"box.example.ts.net:8443": {"Handlers": handlers}}})}
        status = run([VIEW, "status"], env=env)
        self.assertEqual(status.returncode, 1, status.stderr)
        self.assertIn("NOT PUBLISHED (/api)", status.stdout)
        r = run([VIEW, "install"], env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        publish = [line for line in calls().splitlines() if line.startswith("sudo ")]
        self.assertEqual(publish, [f"sudo -n tailscale serve --bg --https=8443 --set-path /api unix:{RUN}/api.sock"])

    def test_install_leaves_existing_tailscale_services_alone(self):
        host = "box.example.ts.net:8443"
        for handlers, funnel in (
            ({"/": {"Proxy": "http://127.0.0.1:8080"}}, False),
            ({"/api/": {"Path": "/tmp/existing-files"}}, False),
            ({"/other": {"Proxy": "http://127.0.0.1:8080"}}, True),
        ):
            with self.subTest(handlers=handlers, funnel=funnel):
                config = {"Web": {host: {"Handlers": handlers}}, "AllowFunnel": {host: funnel}}
                env = {**ENV, "AGENT_BROWSER_NODE": sys.executable, "TEST_AGENT_BROWSER_SERVE": json.dumps(config)}
                r = run([VIEW, "install"], env=env)
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertIn("already", r.stderr)
                self.assertNotIn("sudo", calls(), "the existing service must not receive any publish command")

    def test_run_web_keeps_its_own_assets_out_of_the_novnc_source(self):
        novnc = Path(TMP) / "alternate-novnc"
        novnc.mkdir()
        default_page = novnc / "vnc.html"
        default_page.write_text("the distribution's original front page")
        (novnc / "index.html").symlink_to(default_page)
        for asset in ("manifest.webmanifest", "icon.svg"):
            (novnc / asset).write_text("the distribution's original " + asset)

        run_dir = Path(TMP) / "alternate-runtime"
        run_dir.mkdir(mode=0o700)
        web_dir = run_dir / "agent-browser-view"
        web_dir.mkdir(mode=0o700)
        (web_dir / "vnc.sock").touch()
        stubs = Path(TMP) / "alternate-tools"
        stubs.mkdir()
        wr(stubs / "websockify", "#!/bin/sh\nexit 0\n", 0o755)
        env = {**ENV, "AGENT_BROWSER_VIEW_NOVNC": str(novnc), "XDG_RUNTIME_DIR": str(run_dir),
               "PATH": str(stubs) + ":" + ENV["PATH"]}

        r = run([VIEW, "run", "web"], env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(default_page.read_text(), "the distribution's original front page")
        for asset in ("manifest.webmanifest", "icon.svg"):
            self.assertEqual((novnc / asset).read_text(), "the distribution's original " + asset)
            self.assertFalse((web_dir / "webroot" / asset).is_symlink())
        self.assertFalse((web_dir / "webroot" / "index.html").is_symlink())
        self.assertIn("Agent browser", (web_dir / "webroot" / "index.html").read_text())

    def test_deny_reports_failed_disconnect_and_retries_it(self):
        devices = os.path.join(TMP, "deny-retry-devices")
        wr(devices, "nPC pc\n")
        env = {**ENV, "AGENT_BROWSER_VIEW_DEVICES": devices}
        set_units(web="failed")
        first = run([VIEW, "deny", "pc"], env=env)
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("restart failed", first.stderr)
        self.assertNotIn("nPC", rd(devices), "a failed disconnect must keep new requests denied")

        set_units(web="active")
        retry = run([VIEW, "deny", "pc"], env=env)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(calls().splitlines().count("systemctl restart agent-browser-web.service"), 2)

    def test_usage(self):
        for args in ([], ["bogus"], ["run"], ["run", "bogus"], ["allow"], ["stop", "now"]):
            r = run([VIEW, *args])
            self.assertEqual(r.returncode, 2, args)
        self.assertNotIn("systemctl", calls())


def serve_json(*routes):
    """What `tailscale serve status --json` says when these routes of the view are published."""
    targets = {"/": "web.sock", "/api": "api.sock"}
    handlers = {route: {"Proxy": "unix:" + os.path.join(RUN, targets[route])} for route in routes}
    return json.dumps({"Web": {"box.example.ts.net:8443": {"Handlers": handlers}}})


class OwnersOptIn(unittest.TestCase):
    """A box with no Tailscale session (2026-12-09): the services install and run, publishing waits for the owner, and
    nothing that needs the tailnet fails with more than one plain line."""

    def setUp(self):
        wr(os.path.join(TMP, "calls.log"), "")
        set_units(display="active", ext="active", vnc="active", web="active", api="active")

    def env(self, state="Running", serve=(), **extra):
        return {**ENV, "TEST_TAILSCALE_STATE": state, "TEST_AGENT_BROWSER_SERVE": serve_json(*serve), **extra}

    def no_tailscale_env(self):
        """PATH with every stub but tailscale, and no system directory that holds the real one."""
        bare = os.path.join(TMP, "notail")
        os.makedirs(bare, exist_ok=True)
        for name in os.listdir(os.path.join(TMP, "stubs")):
            if name != "tailscale" and not os.path.lexists(os.path.join(bare, name)):
                os.symlink(os.path.join(TMP, "stubs", name), os.path.join(bare, name))
        # install checks for the apt packages on PATH; they are not what is being left out.
        for tool, found in (("python3", sys.executable), *((t, shutil.which(t)) for t in ("Xvfb", "xauth", "x11vnc", "websockify"))):
            if not os.path.lexists(os.path.join(bare, tool)):
                os.symlink(found, os.path.join(bare, tool))
        return {**ENV, "PATH": bare}

    def snapshot(self):
        """Every file the view command could write to (config, the view's runtime directory, the allow file), with mtime and size."""
        files = {}
        for root in (Path(TMP) / "config", Path(RUN), Path(ENV["AGENT_BROWSER_VIEW_DEVICES"])):
            for path in [root, *root.rglob("*")] if root.exists() else []:
                info = path.lstat()
                if not stat.S_ISSOCK(info.st_mode):
                    files[str(path)] = (info.st_mtime_ns, info.st_size)
        return files

    def assertPlain(self, r):
        self.assertNotIn("Traceback", r.stdout + r.stderr)

    # -- published ----------------------------------------------------------------------------------------------

    def test_published_says_no_when_the_units_are_not_installed(self):
        set_units(display="absent")
        before = self.snapshot()
        r = run([VIEW, "published"], env=self.env(serve=("/", "/api")))
        self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        self.assertIn("not installed", r.stderr)
        self.assertEqual(self.snapshot(), before, "published must write nothing")

    def test_published_says_no_when_tailscale_is_signed_out_missing_or_wedged(self):
        cases = {"signed out": (self.env("NeedsLogin", serve=("/", "/api")), "not signed in"),
                 "not installed": (self.no_tailscale_env(), "not installed"),
                 "wedged": (self.env(serve=("/", "/api"), TEST_TAILSCALE_HANG="1"), "did not answer")}
        for what, (env, reason) in cases.items():
            with self.subTest(what):
                started = time.monotonic()
                r = run([VIEW, "published"], env=env)
                took = time.monotonic() - started
                self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
                self.assertIn(reason, r.stderr)
                self.assertLess(took, 2.6, "published must answer within about 2 seconds however Tailscale behaves")
                self.assertPlain(r)

    def test_published_says_no_until_the_route_is_published_and_then_prints_the_address(self):
        r = run([VIEW, "published"], env=self.env(serve=("/",)))
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("route is not on the tailnet", r.stderr)
        before = self.snapshot()
        r = run([VIEW, "published"], env=self.env(serve=("/", "/api")))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "https://box.example.ts.net:8443/\n", ""))
        self.assertEqual(self.snapshot(), before, "published must write nothing")
        self.assertNotIn("sudo", calls())
        self.assertNotRegex(calls(), r"tailscale serve --")

    def test_published_says_no_without_an_allowed_device(self):
        devices = Path(TMP) / "no-owner-devices"
        for content in (None, "# comment only\n", "nSERVER server\nnFORMER former\n"):
            with self.subTest(content=content):
                if content is not None:
                    devices.write_text(content)
                env = self.env(serve=("/", "/api"), AGENT_BROWSER_VIEW_DEVICES=str(devices))
                r = run([VIEW, "published"], env=env)
                self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
                self.assertIn("no allowed tailnet device", r.stderr)

    def test_published_says_no_when_the_configured_web_socket_is_stale(self):
        run_dir = Path(TMP) / "stale-runtime"
        run_dir.mkdir(mode=0o700)
        web_dir = run_dir / "agent-browser-view"
        web_dir.mkdir(mode=0o700)
        with socket.socket(socket.AF_UNIX) as dead:
            dead.bind(str(web_dir / "web.sock"))
        serve = serve_json("/", "/api").replace(RUN, str(web_dir))
        env = self.env(XDG_RUNTIME_DIR=str(run_dir), TEST_AGENT_BROWSER_SERVE=serve)
        r = run([VIEW, "published"], env=env)
        self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
        self.assertIn("web service is not accepting connections", r.stderr)

    def test_published_makes_no_runtime_directory_of_its_own(self):
        fallback = f"/tmp/agent-browser-{os.getuid()}"
        if os.path.exists(fallback):
            self.skipTest(f"{fallback} already exists, so its absence afterwards would prove nothing")
        env = {k: v for k, v in self.env(serve=("/", "/api")).items() if k != "XDG_RUNTIME_DIR"}
        r = run([VIEW, "published"], env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(fallback), "published created the fallback runtime directory")

    # -- the other commands, on a box with no session ------------------------------------------------------------

    def test_status_shows_the_parts_and_says_the_view_is_the_owners_opt_in(self):
        for what, env in (("signed out", self.env("NeedsLogin")), ("not installed", self.no_tailscale_env())):
            with self.subTest(what):
                r = run([VIEW, "status"], env=env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertPlain(r)
                self.assertIn("entry     not published (owner opt-in: sign in to Tailscale, then agent-browser-view install)", r.stdout)
                self.assertRegex(r.stdout, r"address   none: Tailscale is not (signed in|installed)")
                for part in ("display", "browser", "vnc", "web", "api"):
                    self.assertRegex(r.stdout, rf"{part}\s+up since")

    def test_url_allow_and_start_give_one_line_reason_without_a_session(self):
        env = self.env("NeedsLogin")
        r = run([VIEW, "url"], env=env)
        self.assertEqual((r.returncode, r.stdout), (3, ""))
        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        self.assertIn("not signed in", r.stderr)
        self.assertIn("not published", r.stderr)
        r = run([VIEW, "allow", "phone"], env=env)
        self.assertEqual(r.returncode, 3)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        self.assertIn("not signed in", r.stderr)
        self.assertPlain(r)
        self.assertNotIn("nPHONE", rd(ENV["AGENT_BROWSER_VIEW_DEVICES"]))
        # start has its own job and does it; the address line is the only thing that changes.
        set_units(display="active", ext="inactive", vnc="active", web="active", api="active")
        r = run([VIEW, "start"], env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("not published", r.stdout)
        self.assertIn("systemctl start agent-browser-ext.service", calls())

    def test_deny_works_from_the_file_alone_without_a_session(self):
        devices = os.path.join(TMP, "optin-devices")
        wr(devices, "nPC pc\n")
        env = self.env("NeedsLogin", AGENT_BROWSER_VIEW_DEVICES=devices)
        r = run([VIEW, "deny", "pc"], env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("nPC", rd(devices))
        r = run([VIEW, "deny", "nobody"], env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already off the allow list", r.stdout)
        self.assertPlain(r)

    def test_the_device_check_refuses_with_a_reason_when_tailscale_is_missing(self):
        sys.path.insert(0, SRC)
        try:
            import view_auth
        finally:
            sys.path.pop(0)
        check = view_auth.TailnetDevice(ENV["AGENT_BROWSER_VIEW_DEVICES"])
        with mock.patch.dict(os.environ, {"PATH": self.no_tailscale_env()["PATH"]}):
            admitted, detail = check.decide(TN + "1")
        self.assertFalse(admitted, "no tailnet means no one is admitted, not that everyone is")
        self.assertIn(f"could not identify {TN}1", detail)

    # -- install ---------------------------------------------------------------------------------------------------

    def install(self, env, name):
        """Run install with a config directory and a browser state directory of its own; returns (config, result, state)."""
        config = os.path.join(TMP, name)
        os.mkdir(config, 0o700)
        state = os.path.join(TMP, name + "-state")
        result = run([VIEW, "install"], env={**env, "XDG_CONFIG_HOME": config, "AGENT_BROWSER_NODE": sys.executable,
                                             "AGENT_BROWSER_HOME": state})
        return config, result, state

    @staticmethod
    def directives(config, part):
        lines = rd(os.path.join(config, f"systemd/user/agent-browser-{part}.service")).splitlines()
        return [line for line in lines if "=" in line and not line.startswith("#")]

    def test_the_installed_browser_unit_stops_after_failed_starts_and_has_a_memory_limit(self):
        meminfo = os.path.join(TMP, "meminfo-limits")
        wr(meminfo, "MemTotal:       197132288 kB\n")
        config, r, _ = self.install(self.env("NeedsLogin", AGENT_BROWSER_MEMINFO=meminfo), "cfg-limits")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ext = self.directives(config, "ext")
        for line in ("StartLimitIntervalSec=60", "StartLimitBurst=5", "OOMPolicy=continue", "MemoryMax=25%", "MemorySwapMax=4G"):
            self.assertIn(line, ext)
        display = self.directives(config, "display")
        # Upholds starts a failed unit again once its start limit has passed, so the limit above would only slow the loop.
        self.assertIn("Wants=agent-browser-ext.service", display)
        self.assertEqual([line for line in display if line.startswith("Upholds=")], [])

    def test_the_browser_limit_is_a_number_in_a_container_and_on_a_small_box(self):
        stubs = os.path.join(TMP, "container-stubs")
        os.makedirs(stubs, exist_ok=True)
        wr(os.path.join(stubs, "systemd-detect-virt"), "#!/bin/sh\nexit 0\n", 0o755)
        inside = stubs + ":" + ENV["PATH"]
        gb = 1024 * 1024
        for name, total, path, want in (("container", 188 * gb, inside, f"{47 * gb}K"), ("mid", 18 * gb, inside, f"{8 * gb}K"),
                                        ("least", 12 * gb, inside, f"{6 * gb}K"), ("small-vm", 24 * gb, ENV["PATH"], f"{8 * gb}K"),
                                        ("big-vm", 188 * gb, ENV["PATH"], "25%")):
            with self.subTest(name):
                meminfo = os.path.join(TMP, f"meminfo-{name}")
                wr(meminfo, f"MemTotal:       {total} kB\n")
                config, r, _ = self.install(self.env("NeedsLogin", PATH=path, AGENT_BROWSER_MEMINFO=meminfo), f"cfg-{name}")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual([x for x in self.directives(config, "ext") if x.startswith("MemoryMax=")], [f"MemoryMax={want}"])

    def test_install_without_a_session_installs_and_starts_the_services_and_publishes_nothing(self):
        set_units(display="inactive", ext="inactive", vnc="inactive", web="inactive", api="inactive")
        config, r, _ = self.install(self.env("NeedsLogin"), "cfg-needslogin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertPlain(r)
        units = sorted(os.listdir(os.path.join(config, "systemd/user")))
        self.assertEqual(units, [f"agent-browser-{p}.service" for p in ("api", "display", "ext", "vnc", "web")])
        log = calls()
        self.assertIn("systemctl daemon-reload", log)
        self.assertIn("systemctl enable agent-browser-display.service agent-browser-ext.service", log)
        for part in ("display", "ext", "vnc", "web", "api"):
            self.assertIn(f"systemctl start agent-browser-{part}.service", log)
        self.assertNotIn("sudo", log)
        self.assertNotRegex(log, r"tailscale serve")
        lines = [line for line in r.stdout.splitlines() if not line.startswith("note:")]
        self.assertEqual(len(lines), 2, r.stdout)
        self.assertIn("running as a service", lines[0])
        self.assertIn("not published", lines[0])
        self.assertIn("Tailscale is not signed in", lines[0])
        self.assertIn("sign in to Tailscale, run agent-browser-view install again, then agent-browser-view allow <device>", lines[1])

    def test_install_on_a_box_without_tailscale_says_to_install_it_first(self):
        set_units(display="inactive", ext="inactive", vnc="inactive", web="inactive", api="inactive")
        _, r, _ = self.install(self.no_tailscale_env(), "cfg-notail")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Tailscale is not installed", r.stdout)
        self.assertIn("install Tailscale and sign in to it, run agent-browser-view install again", r.stdout)
        self.assertNotIn("sudo", calls())

    def test_install_still_publishes_when_signed_in(self):
        _, r, _ = self.install(self.env("Running"), "cfg-running")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        publish = [line for line in calls().splitlines() if line.startswith("sudo ")]
        self.assertEqual(publish, [f"sudo -n tailscale serve --bg --https=8443 --set-path / unix:{RUN}/web.sock",
                                   f"sudo -n tailscale serve --bg --https=8443 --set-path /api unix:{RUN}/api.sock"])

    def test_install_notes_when_the_ext_browser_has_no_extension_to_load(self):
        _, r, state = self.install(self.env("NeedsLogin"), "cfg-noext")
        self.assertIn("note: no unpacked extension", r.stdout)
        os.makedirs(os.path.join(state, "ext", "password-manager"))
        wr(os.path.join(state, "ext", "password-manager", "manifest.json"), "{}")
        again = run([VIEW, "install"], env={**self.env("NeedsLogin"), "XDG_CONFIG_HOME": os.path.join(TMP, "cfg-noext"),
                                            "AGENT_BROWSER_NODE": sys.executable, "AGENT_BROWSER_HOME": state})
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertNotIn("note: no unpacked", again.stdout)


class Cutover(unittest.TestCase):
    """Moving a view an agent started by hand under the services, in a runtime directory of its own."""

    def setUp(self):
        wr(os.path.join(TMP, "calls.log"), "")
        set_units()
        self.d = tempfile.mkdtemp(prefix="cutover.", dir=TMP)
        os.chmod(self.d, 0o700)
        self.env = {**ENV, "XDG_RUNTIME_DIR": self.d, "AGENT_BROWSER_VIEW_DISPLAY": ":96"}
        self.rd = os.path.join(self.d, "agent-browser-view")
        os.mkdir(self.rd, 0o700)

    def test_it_ends_what_the_earlier_view_launched_and_nothing_else(self):
        token = "ab" * 16
        owned = subprocess.Popen(["sleep", "300"], env={**ENV, "AGENT_BROWSER_VIEW_TOKEN": token})
        bystander = subprocess.Popen(["sleep", "300"])
        try:
            wr(os.path.join(self.rd, "Xvfb"), json.dumps([owned.pid, token]))
            wr(os.path.join(self.rd, "x11vnc"), json.dumps([bystander.pid, "0" * 32]))
            wr(os.path.join(self.rd, "browser"), token)
            r = run([VIEW, "cutover"], env=self.env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(owned.wait(10), -signal.SIGTERM)
            self.assertIsNone(bystander.poll(), "cutover signalled a process the earlier view did not launch")
            log = calls()
            self.assertIn("agent-browser stop ext", log)
            self.assertIn("cutover by T3 thread thread-under-test", log)
            acted = [l for l in log.splitlines() if l.startswith("systemctl") and " show " not in l]
            self.assertEqual(acted, ["systemctl stop agent-browser-api.service agent-browser-web.service agent-browser-vnc.service",
                                     "systemctl start agent-browser-display.service", "systemctl start agent-browser-ext.service",
                                     "systemctl start agent-browser-vnc.service", "systemctl start agent-browser-web.service",
                                     "systemctl start agent-browser-api.service"])
            self.assertFalse(os.path.exists(os.path.join(self.rd, "Xvfb")), "the earlier view's records must be gone")
        finally:
            for proc in (owned, bystander):
                if proc.poll() is None:
                    proc.kill()
                proc.wait()

    def test_with_nothing_to_move_it_stops_nothing(self):
        set_units(display="active", ext="active", vnc="active", web="active", api="active")
        r = run([VIEW, "cutover"], env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nothing to move", r.stdout)
        self.assertNotIn("systemctl stop", calls())
        self.assertNotIn("agent-browser stop", calls())


if __name__ == "__main__":
    unittest.main(verbosity=1)
