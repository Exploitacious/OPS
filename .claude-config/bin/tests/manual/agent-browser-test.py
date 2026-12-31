#!/usr/bin/env python3
"""agent-browser: the daemon, `pkc` and `agent-browser` (Tier 2, 2026-11-24; named tabs the same day).

The default instance is ext since 2026-12-09, so ENV below pins AGENT_BROWSER_MODE=virtual for the cases written when
virtual was the default; the cases for the new default (DefaultInstanceAndTab, ExtensionMode) take the variable out.

Starts real browsers, so it needs node, the lockfile's playwright-core (installed here by `agent-browser install
--no-browsers` into a scratch state directory, which needs npm and a registry or cache) and a Chromium and a
headless-shell build in the Playwright cache. Anything missing is a did-not-run (exit 77, one line).

Every instance lives in its own mktemp -d: its own XDG_RUNTIME_DIR (so its sockets are never the live ones under
/run/user/UID), its own AGENT_BROWSER_HOME, and no DISPLAY (so nothing draws on the shared view's :77).
`agent-browser-view` has its own suite, agent-browser-view-test.py.
Every browser the suite starts is stopped by a recorded pid. See bin/README.md for the sandbox-run command.
Chrome's sandbox is off here (AGENT_BROWSER_NO_SANDBOX=1) because sandbox-run makes no user namespace; the Sandbox cases
take the variable out and see the browser refuse to start, which is the sign that it asked for one.

A manual suite (bin/tests/manual/): CI and the contributing loop run every bin/tests/*-test.py and fail a suite that
did not run, and this one needs browser builds and an npm registry a CI runner does not have.
"""
import os, runpy; runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "sandbox_guard.py"))["require"]()  # noqa: I001

import contextlib
import glob
import hashlib
import http.server
import json
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.normpath(os.path.join(HERE, "..", ".."))
SRC = os.path.normpath(os.path.join(BIN, "..", "agent-browser"))
AB = os.path.join(BIN, "agent-browser")
PKC = os.path.join(BIN, "pkc")
VIEW = os.path.join(BIN, "agent-browser-view")

TMP = None      # mktemp -d root of everything the suite makes
ENV = None      # the environment every command runs in
SERVER = None
PORT = 0
SEEN = set()    # every daemon pid the suite has read from a pidfile, so teardown can end it even if its pidfile was overwritten
INSTALL_OUT = ""

PAGE = b"""<!doctype html><title>page %s</title>
<input id=user><input id=pw type=password>
<button id=go onclick="document.getElementById('out').textContent='clicked:'+document.getElementById('user').value">go</button>
<div id=out>idle</div>
<script>
async function mk() { const c = await navigator.credentials.create({publicKey: {challenge: new Uint8Array(32),
  rp: {name: 't', id: 'localhost'}, user: {id: new Uint8Array(8), name: 'u', displayName: 'u'},
  pubKeyCredParams: [{type: 'public-key', alg: -7}], authenticatorSelection: {residentKey: 'required', userVerification: 'required'}}}); return c.id.length; }
async function use() { const a = await navigator.credentials.get({publicKey: {challenge: new Uint8Array(32), rpId: 'localhost', userVerification: 'required'}}); return a.id.length; }
</script>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGE % self.path.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def rd(path):
    with open(path) as f:
        return f.read()


def wr(path, text):
    with open(path, "w") as f:
        f.write(text)


def url(path="/"):
    return f"http://localhost:{PORT}{path}"


def run(cmd, env=None, stdin=None, timeout=120):
    return subprocess.run(cmd, env=env or ENV, input=stdin, capture_output=True, text=True, timeout=timeout, check=False)


def bare(**extra):
    """ENV as an agent on a box sees it: no AGENT_BROWSER_MODE at all, so the default instance applies."""
    return {**{k: v for k, v in ENV.items() if k != "AGENT_BROWSER_MODE"}, **extra}


def pkc(*args, env_extra=None, stdin=None):
    return run([PKC, *args], env={**ENV, **(env_extra or {})}, stdin=stdin)


def pid_alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


def is_daemon(pid):
    """True while pid is still a pkb.js: a recorded pid may have been reused by something else, which must never be signalled."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"pkb.js" in f.read()
    except OSError:
        return False


def descendants(pid):
    """Pids below pid, read from /proc, so a browser's children can be ended by exact pid."""
    parent = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                with open(f"/proc/{d}/stat") as f:
                    parent[int(d)] = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, IndexError, ValueError):
                pass
    out, todo = set(), [pid]
    while todo:
        cur = todo.pop()
        for p, pp in parent.items():
            if pp == cur and p not in out:
                out.add(p)
                todo.append(p)
    return out


def wait_gone(pids, seconds):
    end = time.time() + seconds
    while time.time() < end and any(pid_alive(p) for p in pids):
        time.sleep(0.1)
    return [p for p in pids if pid_alive(p)]


def prereq_problem():
    for tool in ("node", "npm", "timeout", "flock"):
        if shutil.which(tool) is None:
            return f"{tool} is not installed"
    root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.path.expanduser("~/.cache/ms-playwright")
    if not glob.glob(f"{root}/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"):
        return f"no Playwright chromium_headless_shell build under {root} (run: agent-browser install)"
    if not glob.glob(f"{root}/chromium-*/chrome-linux64/chrome"):
        return f"no Playwright chromium build under {root} (run: agent-browser install)"
    return None


def setUpModule():
    global TMP, ENV, SERVER, PORT, INSTALL_OUT
    TMP = tempfile.mkdtemp(prefix="agent-browser-test.")
    run_dir = os.path.join(TMP, "run")
    os.mkdir(run_dir, 0o700)
    stubs = os.path.join(TMP, "sudo-stub")
    os.mkdir(stubs)
    wr(os.path.join(stubs, "sudo"), f"#!/bin/sh\necho \"$@\" >> {TMP}/sudo.log\nexit 1\n")
    os.chmod(os.path.join(stubs, "sudo"), 0o755)
    # T3CODE_THREAD_ID is dropped: with the mode unset, pkc derives a tab from it, and a suite run inside a T3 thread would
    # otherwise put the ext cases in a tab the case did not ask for.
    ENV = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BROWSER") and k not in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "T3CODE_THREAD_ID")}
    userns = os.path.join(TMP, "userns-off")
    wr(userns, "0\n")    # "not Ubuntu", so the install below never reaches for sudo whatever box the suite runs on
    ENV.update(XDG_RUNTIME_DIR=run_dir, AGENT_BROWSER_HOME=os.path.join(TMP, "state"), PATH=stubs + ":" + os.environ["PATH"],
               AGENT_BROWSER_MODE="virtual", AGENT_BROWSER_NO_SANDBOX="1", AGENT_BROWSER_USERNS_SYSCTL=userns)
    # The two guards that keep this suite off the live browsers: a private socket directory, and no display.
    assert os.path.realpath(ENV["XDG_RUNTIME_DIR"]).startswith(os.path.realpath(tempfile.gettempdir()))
    assert "DISPLAY" not in ENV
    r = run([AB, "install", "--no-browsers"])
    INSTALL_OUT = r.stdout + r.stderr
    if r.returncode != 0:
        print("agent-browser-test: did not run: agent-browser install --no-browsers failed (npm offline?): " + INSTALL_OUT.strip().splitlines()[-1])
        shutil.rmtree(TMP)
        sys.exit(77)
    SERVER = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    PORT = SERVER.server_address[1]
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()


def tearDownModule():
    # Every instance still listening is stopped through the command, then by the exact pid its pidfile names.
    pids = set()
    for pf in glob.glob(os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser*.pid")):
        try:
            SEEN.add(int(rd(pf)))
        except (OSError, ValueError):
            pass
    for pid in SEEN:
        if is_daemon(pid):
            pids |= {pid} | descendants(pid)
    for sock in glob.glob(os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser*.sock")):
        base = os.path.basename(sock)[len("agent-browser"):-len(".sock")]
        mode, _, name = base.lstrip("-").partition("-")
        run([AB, "stop", *([mode] if mode else ["virtual"]), *([name] if name else [])])
    for p in pids:
        if p in SEEN and is_daemon(p):
            os.kill(p, signal.SIGTERM)    # the daemon closes its browser on SIGTERM
    for p in wait_gone(pids, 8):
        os.kill(p, signal.SIGKILL)    # a pid collected above while it was a daemon or one of its browser's processes
    SERVER.shutdown()
    SERVER.server_close()
    leftover = [p for p in pids if pid_alive(p)]
    shutil.rmtree(TMP)
    assert not leftover, f"browser processes survived teardown: {leftover}"


def daemon_pid(env_extra=None):
    mode = (env_extra or {}).get("AGENT_BROWSER_MODE", "virtual")
    name = (env_extra or {}).get("AGENT_BROWSER_NAME", "")
    base = "agent-browser" if mode == "virtual" else f"agent-browser-{mode}" + (f"-{name}" if name else "")
    pid = int(rd(os.path.join(ENV["XDG_RUNTIME_DIR"], base + ".pid")))
    SEEN.add(pid)
    return pid


class VirtualBrowser(unittest.TestCase):
    """One virtual instance (headless shell, ephemeral, virtual authenticator) for the commands, the secret and the passkey cases."""

    @classmethod
    def setUpClass(cls):
        r = run([AB, "start", "virtual"])
        assert r.returncode == 0, r.stdout + r.stderr
        cls.pid = daemon_pid()
        cls.kids = descendants(cls.pid)

    @classmethod
    def tearDownClass(cls):
        run([AB, "stop", "virtual"])

    def test_goto_fill_click_text_eval(self):
        self.assertEqual(pkc("goto", url("/one")).stdout.strip(), url("/one"))
        self.assertEqual(pkc("fill", "#user", "alice").returncode, 0)
        self.assertEqual(pkc("click", "#go").returncode, 0)
        self.assertIn("clicked:alice", pkc("text").stdout)
        self.assertEqual(pkc("eval", "document.title").stdout.strip(), '"page /one"')
        self.assertEqual(json.loads(pkc("eval", "1 + 2").stdout), 3)
        self.assertEqual(pkc("title").stdout.strip(), "page /one")

    def test_unknown_command_and_no_browser(self):
        r = pkc("nosuchcommand")
        self.assertEqual((r.returncode, r.stderr.strip()), (1, "ERR unknown command nosuchcommand"))
        r = pkc("url", env_extra={"AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "nothere"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("agent browser not running", r.stderr)
        r = pkc("url", env_extra={"AGENT_BROWSER_MODE": "extt"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("AGENT_BROWSER_MODE=extt", r.stderr)

    def test_stdin_argument_reaches_the_field_and_never_argv(self):
        secret = "s3cret-" + os.urandom(8).hex()
        pkc("goto", url("/secret"))
        p = subprocess.Popen([PKC, "fill", "#pw", "-"], env=ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            p.stdin.write(secret + "\n")
            p.stdin.flush()      # the client now blocks reading stdin to EOF: its argv is on show
            time.sleep(0.5)
            with open(f"/proc/{p.pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
            self.assertNotIn(secret.encode(), b" ".join(argv))
            self.assertEqual(argv[-3:-1], [b"#pw", b"-"], "the placeholder, not the secret, is what argv holds")
        finally:
            p.stdin.close()
            _, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, err)
        self.assertEqual(json.loads(pkc("eval", "document.getElementById('pw').value").stdout), secret)
        # Nor does it reach any process's argv anywhere on the box (the daemon, its browser, a shell).
        ps = run(["ps", "-eo", "args"]).stdout
        self.assertNotIn(secret, ps)

    def test_stdin_value_is_not_quoted_in_an_error(self):
        secret = "test-stdin-" + os.urandom(8).hex()
        r = pkc("addcred", "-", stdin=secret)
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertEqual(r.stderr.strip(), "ERR browser command failed with stdin input")

    def test_invalid_page_index_preserves_active_page(self):
        before = pkc("url").stdout
        self.assertEqual(pkc("use", "9999").returncode, 1)
        self.assertEqual(pkc("url").stdout, before)

    def test_socket_and_pidfile_are_private(self):
        run_dir = ENV["XDG_RUNTIME_DIR"]
        for name in ("agent-browser.sock", "agent-browser.pid"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(run_dir, name)).st_mode), 0o600, name)

    def test_second_daemon_will_not_replace_a_live_socket(self):
        r = run(["node", os.path.join(SRC, "pkb.js")], timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("FATAL already running", r.stderr)
        self.assertEqual(pkc("ping").stdout.strip(), "pong")
        self.assertEqual(daemon_pid(), self.pid)
        self.assertIn("already running", run([AB, "start", "virtual"]).stdout)

    def test_passkey_create_use_export_and_reload_on_localhost(self):
        pkc("goto", url("/passkey"))
        self.assertEqual(json.loads(pkc("eval", "window.isSecureContext").stdout), True, "http://localhost must be a secure context")
        pkc("clearcreds")
        self.assertGreater(json.loads(pkc("eval", "mk()").stdout), 0)
        info = json.loads(pkc("credinfo").stdout)
        self.assertEqual([(c["rpId"], c["resident"]) for c in info], [("localhost", True)])
        before = info[0]["signCount"]
        self.assertGreater(json.loads(pkc("eval", "use()").stdout), 0)
        self.assertGreater(json.loads(pkc("credinfo").stdout)[0]["signCount"], before, "using the key advances its counter")
        # The convention: export the key, drop it from the browser, load it back from stdin, sign in again.
        exported = pkc("creds").stdout
        self.assertEqual(len(json.loads(exported)), 1)
        pkc("clearcreds")
        self.assertEqual(json.loads(pkc("credinfo").stdout), [])
        r = pkc("eval", "use().then(() => 'signed in', e => e.name)")
        self.assertNotEqual(json.loads(r.stdout), "signed in", "with the key gone the sign-in must fail")
        self.assertEqual(pkc("addcred", "-", stdin=exported).returncode, 0)
        self.assertGreater(json.loads(pkc("eval", "use()").stdout), 0)
        original = json.loads(pkc("credinfo").stdout)
        r = pkc("newpage", "about:blank")
        self.assertEqual(r.returncode, 0, r.stderr)
        try:
            self.assertEqual(json.loads(pkc("credinfo").stdout), [])
            r = pkc("use", "0")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(pkc("credinfo").stdout), original)
        finally:
            if pkc("use", "1").returncode == 0:
                pkc("closepage")

    def test_client_that_vanishes_mid_reply_does_not_take_the_daemon_down(self):
        kids = descendants(self.pid)
        vanish(os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser.sock"))
        time.sleep(2.2)
        self.assertTrue(pid_alive(self.pid), "the daemon died when a client hung up before its reply")
        self.assertTrue(kids <= {p for p in kids if pid_alive(p)}, "the browser's processes went with it")
        self.assertEqual(pkc("ping").stdout.strip(), "pong")


def vanish(sock_path):
    """Send `wait 1500`, half-close, then close the whole connection before the reply is written (the EPIPE of 2026-11-24)."""
    s = socket.socket(socket.AF_UNIX)
    s.connect(sock_path)
    s.sendall(json.dumps({"cmd": "wait", "args": ["1500"]}).encode())
    s.shutdown(socket.SHUT_WR)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    time.sleep(0.3)
    s.close()


class RedProofEpipe(unittest.TestCase):
    """The same disconnect against a copy of the daemon without its error handler must kill it: proof the case above can fail."""

    def test_daemon_without_the_socket_error_handler_dies_on_a_vanished_client(self):
        mutant = os.path.join(TMP, "mutant")
        shutil.copytree(SRC, mutant, ignore=shutil.ignore_patterns("node_modules"))
        text = rd(os.path.join(mutant, "pkb.js"))
        handler = "sock.on('error', () => {});"
        self.assertEqual(text.count(handler), 1, "pkb.js no longer has the socket error handler this proof removes; update the proof")
        wr(os.path.join(mutant, "pkb.js"), text.replace(handler, ""))
        run_dir = os.path.join(TMP, "run-mutant")
        os.mkdir(run_dir, 0o700)
        env = {**ENV, "XDG_RUNTIME_DIR": run_dir}
        with open(os.path.join(TMP, "mutant.log"), "w") as log:
            proc = subprocess.Popen(["node", os.path.join(mutant, "pkb.js")], env=env, stdout=log, stderr=subprocess.STDOUT)
        kids = set()
        try:
            end = time.time() + 60
            sock = os.path.join(run_dir, "agent-browser.sock")
            while not os.path.exists(os.path.join(run_dir, "agent-browser.pid")) and time.time() < end:
                time.sleep(0.2)
            self.assertTrue(os.path.exists(sock), rd(os.path.join(TMP, "mutant.log")))
            kids = descendants(proc.pid)
            vanish(sock)
            self.assertIsNotNone(wait_exit(proc, 8), "the daemon without the handler survived: the EPIPE case cannot fail")
            self.assertNotEqual(proc.returncode, 0)
            self.assertRegex(rd(os.path.join(TMP, "mutant.log")), r"EPIPE|ECONNRESET")
        finally:
            if proc.poll() is None:
                proc.kill()
            for p in wait_gone(kids, 5):
                os.kill(p, signal.SIGKILL)
            proc.wait(timeout=5)


def wait_exit(proc, seconds):
    try:
        return proc.wait(seconds)
    except subprocess.TimeoutExpired:
        return None


class PlainInstances(unittest.TestCase):
    """Named plain instances: full Chromium, one socket each, independent pages."""

    def test_two_named_instances_have_distinct_sockets_and_independent_pages(self):
        a = run([AB, "start", "plain", "wa1"])
        b = run([AB, "start", "plain", "wb2"])
        self.assertEqual((a.returncode, b.returncode), (0, 0), a.stdout + a.stderr + b.stdout + b.stderr)
        ea, eb = {"AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "wa1"}, {"AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "wb2"}
        try:
            run_dir = ENV["XDG_RUNTIME_DIR"]
            sa, sb = os.path.join(run_dir, "agent-browser-plain-wa1.sock"), os.path.join(run_dir, "agent-browser-plain-wb2.sock")
            self.assertTrue(stat.S_ISSOCK(os.stat(sa).st_mode) and stat.S_ISSOCK(os.stat(sb).st_mode))
            self.assertEqual(stat.S_IMODE(os.stat(sa).st_mode), 0o600)
            self.assertNotEqual(daemon_pid(ea), daemon_pid(eb))
            pkc("goto", url("/a"), env_extra=ea)
            pkc("goto", url("/b"), env_extra=eb)
            self.assertEqual(pkc("title", env_extra=ea).stdout.strip(), "page /a")
            self.assertEqual(pkc("title", env_extra=eb).stdout.strip(), "page /b")
            status = run([AB, "status"]).stdout
            self.assertRegex(status, rf"plain\s+wa1\s+live pid {daemon_pid(ea)}")
            self.assertRegex(status, rf"plain\s+wb2\s+live pid {daemon_pid(eb)}")
            # A bad tab name in the caller's environment must not make a live instance read as dead (and so cleared).
            status = run([AB, "status"], env={**ENV, "AGENT_BROWSER_TAB": ""}).stdout
            self.assertRegex(status, rf"plain\s+wa1\s+live pid {daemon_pid(ea)}")
            # Stopping one leaves the other.
            self.assertEqual(run([AB, "stop", "plain", "wa1"]).returncode, 0)
            self.assertFalse(os.path.exists(sa))
            self.assertEqual(pkc("title", env_extra=eb).stdout.strip(), "page /b")
        finally:
            run([AB, "stop", "plain", "wa1"])
            run([AB, "stop", "plain", "wb2"])

    def test_bad_names_and_modes_are_refused_before_anything_starts(self):
        for args in (["start", "plain", "Bad_Name"], ["start", "plain", "waytoolonganame1"], ["start", "virtual", "x"], ["start", "weird"], ["stop", "ext", "x"]):
            r = run([AB, *args])
            self.assertEqual(r.returncode, 2, (args, r.stderr))
        r = pkc("url", env_extra={"AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "Bad"})
        self.assertEqual(r.returncode, 2)
        r = pkc("url", env_extra={"AGENT_BROWSER_MODE": "ext", "AGENT_BROWSER_NAME": "typo"})
        self.assertEqual(r.returncode, 2)
        self.assertEqual(glob.glob(os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-plain-*")), [])
        self.assertEqual(run([AB]).returncode, 2)
        self.assertEqual(run([AB, "install", "--bogus"]).returncode, 2)

    def test_status_names_a_stale_socket_and_stop_clears_only_that(self):
        stale = os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-plain-zz.sock")
        s = socket.socket(socket.AF_UNIX)
        s.bind(stale)
        os.chmod(stale, 0o600)
        s.close()   # the file stays behind, nothing listens: what a crashed daemon leaves
        self.assertRegex(run([AB, "status"]).stdout, r"plain\s+zz\s+stale")
        r = run([AB, "stop", "plain", "zz"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("removed stale socket", r.stdout)
        self.assertFalse(os.path.exists(stale))
        self.assertIn("not running", run([AB, "stop", "plain", "zz"]).stdout)

    def test_insecure_socket_is_refused_without_deleting_it(self):
        env = {**ENV, "AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "unsafe"}
        sock = os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-plain-unsafe.sock")
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(sock)
            os.chmod(sock, 0o666)
            listener.listen()
            for cmd in ([PKC, "fill", "#pw", "-"], [AB, "start", "plain", "unsafe"],
                        [AB, "stop", "plain", "unsafe"], ["node", os.path.join(SRC, "pkb.js")]):
                r = run(cmd, env=env, stdin="fixture", timeout=10)
                self.assertNotEqual(r.returncode, 0, cmd)
                self.assertTrue(os.path.exists(sock), cmd)
        os.unlink(sock)

    def test_long_socket_path_is_refused(self):
        runtime = os.path.join(TMP, "a" * 100)
        os.mkdir(runtime, 0o700)
        r = pkc("ping", env_extra={"XDG_RUNTIME_DIR": runtime})
        self.assertEqual(r.returncode, 2)
        self.assertIn("socket path is too long", r.stderr)

    def test_missing_runtime_uses_private_uid_directory(self):
        env = {key: value for key, value in ENV.items() if key != "XDG_RUNTIME_DIR"}
        runtime = f"/tmp/agent-browser-{os.getuid()}"
        r = run([AB, "status"], env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(runtime, r.stdout)
        self.assertEqual(stat.S_IMODE(os.stat(runtime).st_mode), 0o700)

    def test_concurrent_starts_share_one_daemon(self):
        cmd = [AB, "start", "plain", "race"]
        a = subprocess.Popen(cmd, env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            b = run(cmd)
            out, err = a.communicate(timeout=60)
            self.assertEqual((a.returncode, b.returncode), (0, 0), out + err + b.stdout + b.stderr)
            self.assertEqual(sum(s.startswith("started:") for s in (out, b.stdout)), 1)
            self.assertEqual(sum(s.startswith("already running:") for s in (out, b.stdout)), 1)
        finally:
            run([AB, "stop", "plain", "race"])
            if a.poll() is None:
                a.kill()
                a.wait()

    def test_concurrent_direct_daemons_do_not_replace_each_other(self):
        env = {**ENV, "AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "direct"}
        cmd = ["node", os.path.join(SRC, "pkb.js")]
        with (
            subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as a,
            subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as b,
        ):
            try:
                deadline = time.monotonic() + 20
                while a.poll() is None and b.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                exited = a if a.poll() is not None else b
                self.assertEqual(exited.poll(), 1)
                self.assertIn("FATAL already running", exited.stderr.read())
                while time.monotonic() < deadline and run([PKC, "ping"], env=env).returncode != 0:
                    time.sleep(0.05)
                self.assertEqual(run([PKC, "ping"], env=env).stdout.strip(), "pong")
                self.assertEqual(daemon_pid(env), b.pid if exited is a else a.pid)
            finally:
                run([AB, "stop", "plain", "direct"], env=env)
                for proc in (a, b):
                    if proc.poll() is None:
                        proc.terminate()

    def test_inherited_playwright_tracing_does_not_log_stdin_input(self):
        env = {**ENV, "DEBUG": "pw:protocol", "AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "trace"}
        r = run([AB, "start", "plain", "trace"], env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        try:
            self.assertEqual(run([PKC, "goto", url("/tracing")], env=env).returncode, 0)
            secret = "tracing-" + os.urandom(8).hex()
            self.assertEqual(run([PKC, "fill", "#pw", "-"], env=env, stdin=secret).returncode, 0)
            self.assertNotIn(secret, rd(os.path.join(env["AGENT_BROWSER_HOME"], "pkb-plain-trace.log")))
            r = run([PKC, "eval", "document.getElementById('pw').value"], env=env)
            self.assertEqual(json.loads(r.stdout), secret)
        finally:
            run([AB, "stop", "plain", "trace"], env=env)

    def test_browser_exit_removes_daemon_socket(self):
        name = {"AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "closed"}
        r = run([AB, "start", "plain", "closed"])
        self.assertEqual(r.returncode, 0, r.stderr)
        try:
            pid = daemon_pid(name)
            children = rd(f"/proc/{pid}/task/{pid}/children").split()
            browsers = [int(child) for child in children if os.path.basename(os.readlink(f"/proc/{child}/exe")) == "chrome"]
            self.assertEqual(len(browsers), 1)
            os.kill(browsers[0], signal.SIGTERM)
            self.assertEqual(wait_gone([pid], 5), [])
            self.assertEqual(pkc("ping", env_extra=name).returncode, 2)
            self.assertFalse(os.path.exists(os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-plain-closed.sock")))
        finally:
            run([AB, "stop", "plain", "closed"])

    def test_stop_uses_socket_peer_when_pidfile_names_a_different_process(self):
        state = os.path.join(TMP, "legacy-fixture")
        os.mkdir(state, 0o700)
        script = os.path.join(state, "pkb.js")
        sock = os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-plain-sigtest.sock")
        wr(script, """const net = require('net'), fs = require('fs');
const sock = process.argv[2];
const server = net.createServer({ allowHalfOpen: true }, c => {
  c.on('data', () => {});
  c.on('end', () => c.end('{"ok":true,"result":"ack"}'));
}).listen(sock, () => fs.chmodSync(sock, 0o600));
process.on('SIGTERM', () => { server.close(() => process.exit(0)); });
""")
        env = {**ENV, "AGENT_BROWSER_HOME": state}
        with (
            subprocess.Popen(["node", script, sock], env=env) as peer,
            subprocess.Popen(["node", "-e", "setInterval(() => {}, 1000)", "pkb.js"]) as other,
        ):
            try:
                end = time.monotonic() + 5
                while not os.path.exists(sock) and time.monotonic() < end:
                    time.sleep(0.05)
                self.assertTrue(os.path.exists(sock))
                wr(sock.replace(".sock", ".pid"), str(other.pid))
                r = run([AB, "stop", "plain", "sigtest"], env=env, timeout=40)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(peer.wait(timeout=5), 0)
                self.assertIsNone(other.poll(), "stop signalled the unrelated process from the PID file")
            finally:
                other.terminate()
                if peer.poll() is None:
                    peer.terminate()


def tab(name, **extra):
    """The environment of a client that works in the named tab (AGENT_BROWSER_TAB)."""
    return {"AGENT_BROWSER_TAB": name, **extra}


def until(fn, seconds=10):
    """Poll fn until it returns something truthy; a popup arrives a moment after the click that opened it."""
    end = time.time() + seconds
    while True:
        value = fn()
        if value or time.time() > end:
            return value
        time.sleep(0.1)


class NamedTabs(unittest.TestCase):
    """AGENT_BROWSER_TAB: agents share one instance, each in its own tab, and a tab's popups stay with it (the 2026-11-24 newpage that
    redirected another agent's commands). Every case uses its own tab names; the unnamed client is the shared page."""

    @classmethod
    def setUpClass(cls):
        r = run([AB, "start", "virtual"])
        assert r.returncode == 0, r.stdout + r.stderr
        daemon_pid()

    @classmethod
    def tearDownClass(cls):
        run([AB, "stop", "virtual"])

    def drop(self, *names):
        for n in names:
            while pkc("closepage", env_extra=tab(n)).stdout.strip() not in ("none", ""):
                pass

    def pages(self, name=None):
        r = pkc("pages", env_extra=tab(name) if name else None)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip().splitlines()

    def current(self, name=None):
        """Index of the caller's current page, from the `*` mark in `pages`."""
        indices = (line.split(" ", 1)[0] for line in self.pages(name))
        return next(index for index in indices if index.endswith("*")).rstrip("*")

    def test_two_tabs_on_one_instance_keep_their_own_pages(self):
        shared = pkc("url").stdout
        self.addCleanup(self.drop, "ta1", "tb1")
        self.assertEqual(pkc("goto", url("/a"), env_extra=tab("ta1")).stdout.strip(), url("/a"))
        self.assertEqual(pkc("goto", url("/b"), env_extra=tab("tb1")).stdout.strip(), url("/b"))
        self.assertEqual(pkc("url", env_extra=tab("ta1")).stdout.strip(), url("/a"))
        self.assertEqual(pkc("url", env_extra=tab("tb1")).stdout.strip(), url("/b"))
        self.assertEqual(pkc("title", env_extra=tab("ta1")).stdout.strip(), "page /a")
        self.assertEqual(pkc("title", env_extra=tab("tb1")).stdout.strip(), "page /b")
        for name in ("ta1", "tb1"):
            pkc("eval", f"document.getElementById('out').textContent = 'mark-{name}'", env_extra=tab(name))
        self.assertIn("mark-ta1", pkc("text", env_extra=tab("ta1")).stdout)
        self.assertIn("mark-tb1", pkc("text", env_extra=tab("tb1")).stdout)
        self.assertNotIn("mark-tb1", pkc("text", env_extra=tab("ta1")).stdout)
        # What one tab types lands only in its own page (the piped-secret case), and the shared page sees none of it.
        self.assertEqual(pkc("fill", "#pw", "-", env_extra=tab("ta1"), stdin="secret-a").returncode, 0)
        self.assertEqual(json.loads(pkc("eval", "document.getElementById('pw').value", env_extra=tab("ta1")).stdout), "secret-a")
        self.assertEqual(json.loads(pkc("eval", "document.getElementById('pw').value", env_extra=tab("tb1")).stdout), "")
        self.assertEqual(pkc("url").stdout, shared, "a tab's navigation must not move the shared page")
        # Each page has its own virtual authenticator, even while serving the same relying party.
        r = pkc("eval", "mk()", env_extra=tab("ta1"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreater(json.loads(r.stdout), 0)
        self.assertEqual([c["rpId"] for c in json.loads(pkc("credinfo", env_extra=tab("ta1")).stdout)], ["localhost"])
        self.assertEqual(json.loads(pkc("credinfo", env_extra=tab("tb1")).stdout), [])
        self.assertEqual(json.loads(pkc("credinfo").stdout), [])

    def test_popup_from_a_tab_becomes_that_tabs_current_page_only(self):
        shared = pkc("url").stdout
        self.addCleanup(self.drop, "ta2", "tb2")
        pkc("goto", url("/a"), env_extra=tab("ta2"))
        pkc("goto", url("/b"), env_extra=tab("tb2"))
        self.assertEqual(pkc("eval", "window.open('/popup') && 1", env_extra=tab("ta2")).returncode, 0)
        self.assertTrue(until(lambda: pkc("url", env_extra=tab("ta2")).stdout.strip() == url("/popup")), "the popup must become tab ta2's current page")
        time.sleep(0.5)    # a late hijack would land after the popup event
        self.assertEqual(pkc("url", env_extra=tab("tb2")).stdout.strip(), url("/b"))
        self.assertEqual(pkc("url").stdout, shared, "a tab's popup must not become the shared page")
        r = pkc("credinfo", env_extra=tab("ta2"))
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, []), "the popup has its authenticator")
        # pages lists every page, names the owner of each and marks the caller's current one.
        mine = self.pages("ta2")
        self.assertEqual(sum("[tab ta2]" in line for line in mine), 2)
        self.assertTrue(any(line.split(" ")[0].endswith("*") and url("/popup") in line for line in mine), mine)
        self.assertTrue(any(url("/b") in line and "[tab tb2]" in line and not line.split(" ")[0].endswith("*") for line in mine), mine)
        # closepage returns to the opener.
        self.assertEqual(pkc("closepage", env_extra=tab("ta2")).stdout.strip(), url("/a"))
        self.assertEqual(pkc("url", env_extra=tab("ta2")).stdout.strip(), url("/a"))
        self.assertEqual(pkc("url", env_extra=tab("tb2")).stdout.strip(), url("/b"))

    def test_popup_from_a_background_page_returns_to_its_opener(self):
        name = tab("opener")
        self.addCleanup(self.drop, "opener")
        self.assertEqual(pkc("goto", url("/opener"), env_extra=name).returncode, 0)
        setup = "window.signal = new BroadcastChannel('open'); signal.onmessage = () => window.open('/child', '_blank', 'noopener'); 1"
        self.assertEqual(pkc("eval", setup, env_extra=name).returncode, 0)
        self.assertEqual(pkc("newpage", url("/foreground"), env_extra=name).returncode, 0)
        self.assertEqual(pkc("eval", "new BroadcastChannel('open').postMessage(1) || 1", env_extra=name).returncode, 0)
        self.assertTrue(until(lambda: pkc("url", env_extra=name).stdout.strip() == url("/child")), self.pages())
        self.assertEqual(pkc("closepage", env_extra=name).stdout.strip(), url("/opener"))

    def test_popup_with_a_closed_opener_cannot_become_the_shared_page(self):
        name = tab("closing")
        self.addCleanup(self.drop, "closing")
        shared = pkc("url").stdout.strip()
        self.assertEqual(pkc("newpage", url("/retained")).returncode, 0)
        self.assertEqual(pkc("goto", url("/opener"), env_extra=name).returncode, 0)
        self.assertEqual(pkc("eval", "window.open('/closer') && 1", env_extra=name).returncode, 0)
        self.assertTrue(until(lambda: pkc("url", env_extra=name).stdout.strip() == url("/closer")))
        pkc("eval", "window.open('/unattached'); window.close(); 1", env_extra=name)
        self.assertTrue(until(lambda: any(url("/unattached") in line for line in self.pages())))
        self.assertEqual(pkc("url").stdout.strip(), url("/retained"))
        self.assertEqual(pkc("closepage").stdout.strip(), shared)
        line = next(line for line in self.pages() if url("/unattached") in line)
        self.assertTrue(line.endswith("[unassigned]"), line)
        self.assertEqual(pkc("use", line.split()[0], env_extra=name).stdout.strip(), url("/unattached"))

    def test_named_use_cannot_take_a_page_with_a_running_shared_command(self):
        name = tab("busy")
        self.addCleanup(self.drop, "busy")
        self.assertEqual(pkc("goto", url("/busy")).returncode, 0)
        old_page = self.current()
        pending = subprocess.Popen([PKC, "eval", "new Promise(resolve => { window.finish = resolve })"],
                                   env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(until(lambda: pkc("eval", "typeof window.finish").stdout.strip() == '"function"'))
            self.assertEqual(pkc("newpage", url("/next")).returncode, 0)
            next_page = self.current()
            r = pkc("use", old_page, env_extra=name)
            self.assertEqual((r.returncode, r.stderr.strip()), (1, f"ERR page {old_page} has a shared command in progress"))
            self.assertEqual(pkc("use", old_page).returncode, 0)
            self.assertEqual(pkc("eval", "window.finish(17) || 1").returncode, 0)
            self.assertEqual(pending.communicate(timeout=5), ("17\n", ""))
            self.assertEqual(pending.returncode, 0)
            self.assertEqual(pkc("use", next_page).returncode, 0)
            self.assertEqual(pkc("use", old_page, env_extra=name).stdout.strip(), url("/busy"))
        finally:
            if pending.poll() is None:
                pending.kill()
                pending.communicate()

    def test_unnamed_client_keeps_todays_behaviour(self):
        self.assertFalse(any("[tab" in line for line in self.pages()), self.pages())
        self.addCleanup(self.drop, "tc3")
        pkc("goto", url("/shared"))
        pkc("goto", url("/c"), env_extra=tab("tc3"))
        self.assertEqual(pkc("url").stdout.strip(), url("/shared"))
        # An unnamed popup and an unnamed newpage still become the shared page.
        pkc("eval", "window.open('/legacy-popup') && 1")
        self.assertTrue(until(lambda: pkc("url").stdout.strip() == url("/legacy-popup")))
        r = pkc("newpage", url("/legacy-new"))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, url("/legacy-new")))
        self.assertEqual(pkc("url").stdout.strip(), url("/legacy-new"))
        # closepage falls back to the newest page no tab owns, never to tc3's.
        self.assertEqual(pkc("closepage").stdout.strip(), url("/legacy-popup"))
        self.assertEqual(pkc("closepage").stdout.strip(), url("/shared"))
        self.assertEqual(pkc("url", env_extra=tab("tc3")).stdout.strip(), url("/c"))

    def test_invalid_tab_name_exits_2_before_connecting(self):
        n = len(self.pages())
        for bad in ("Bad", "a_b", "a b", "x" * 25, "", "../x"):
            r = pkc("url", env_extra={"AGENT_BROWSER_TAB": bad})
            self.assertEqual(r.returncode, 2, bad)
            self.assertIn("AGENT_BROWSER_TAB", r.stderr)
        # Refused even where no browser listens: the check comes first, so a typo never reaches a socket.
        r = pkc("url", env_extra={"AGENT_BROWSER_TAB": "Bad", "AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "nothere"})
        self.assertEqual((r.returncode, "AGENT_BROWSER_TAB" in r.stderr, "not running" in r.stderr), (2, True, False))
        self.assertEqual(len(self.pages()), n, "a refused name must not open a page")
        for good in ("a", "a-b-9", "x" * 24):
            self.assertEqual(pkc("url", env_extra=tab(good)).returncode, 0, good)
            self.drop(good)

    def test_use_refuses_a_page_another_tab_owns(self):
        shared = pkc("url").stdout
        self.addCleanup(self.drop, "ta4", "tb4")
        pkc("goto", url("/a"), env_extra=tab("ta4"))
        pkc("goto", url("/b"), env_extra=tab("tb4"))
        a, b = self.current("ta4"), self.current("tb4")
        self.assertNotEqual(a, b)
        r = pkc("use", b, env_extra=tab("ta4"))
        self.assertEqual((r.returncode, r.stderr.strip()), (1, f"ERR page {b} belongs to tab tb4"))
        self.assertEqual(pkc("url", env_extra=tab("ta4")).stdout.strip(), url("/a"))
        # The shared page cannot take it either, and a tab cannot take the shared page.
        r = pkc("use", b)
        self.assertEqual((r.returncode, r.stderr.strip()), (1, f"ERR page {b} belongs to tab tb4"))
        self.assertEqual(pkc("url").stdout, shared)
        shared_index = self.current()
        r = pkc("use", shared_index, env_extra=tab("ta4"))
        self.assertEqual((r.returncode, r.stderr.strip()), (1, f"ERR page {shared_index} is the shared page"))
        # Its own page it may take again, and a free page it may rebind to.
        self.assertEqual(pkc("use", a, env_extra=tab("ta4")).stdout.strip(), url("/a"))
        self.assertEqual(pkc("newpage", url("/free"), env_extra=tab("ta4")).stdout.strip(), url("/free"))
        self.assertEqual(pkc("use", a, env_extra=tab("ta4")).stdout.strip(), url("/a"))
        self.assertEqual(pkc("url", env_extra=tab("tb4")).stdout.strip(), url("/b"))

    def test_newpage_binds_to_the_tab_and_the_name_goes_with_its_last_page(self):
        shared = pkc("url").stdout
        self.assertEqual(pkc("newpage", url("/n"), env_extra=tab("td5")).stdout.strip(), url("/n"))
        self.assertEqual(pkc("url", env_extra=tab("td5")).stdout.strip(), url("/n"))
        self.assertEqual(pkc("url").stdout, shared, "a tab's newpage must not become the shared page")
        self.assertTrue(any("[tab td5]" in line for line in self.pages()))
        self.assertEqual(pkc("show", env_extra=tab("td5")).stdout.strip(), "showing " + url("/n"))
        self.assertEqual(pkc("url").stdout, shared, "showing a tab must not change the shared page")
        self.assertEqual(pkc("closepage", env_extra=tab("td5")).stdout.strip(), "none")
        self.assertFalse(any("[tab td5]" in line for line in self.pages()), "the name must be dropped with its last page")
        # The next command under that name opens a fresh page.
        self.assertEqual(pkc("goto", url("/again"), env_extra=tab("td5")).stdout.strip(), url("/again"))
        self.drop("td5")
        # A page the site closes itself also leaves the tab, and the opener is current again.
        pkc("goto", url("/x"), env_extra=tab("te5"))
        pkc("eval", "window.open('/pop') && 1", env_extra=tab("te5"))
        self.assertTrue(until(lambda: pkc("url", env_extra=tab("te5")).stdout.strip() == url("/pop")))
        pkc("eval", "window.close() || 1", env_extra=tab("te5"))
        self.assertTrue(until(lambda: pkc("url", env_extra=tab("te5")).stdout.strip() == url("/x")), "the opener becomes current again")
        self.drop("te5")
        self.assertFalse(any("[tab te5]" in line for line in self.pages()))

    def test_ask_hold_and_state_for_the_owners_view(self):
        self.addCleanup(self.drop, "tv0", "tv1")
        self.addCleanup(pkc, "hold", "off")
        self.assertEqual(pkc("ask", "look here").returncode, 1, "an ask needs a tab name")
        self.assertEqual(pkc("ask", "look here", env_extra=tab("tv1")).returncode, 1, "an ask needs an open page in the tab")
        self.assertEqual(pkc("goto", url("/first"), env_extra=tab("tv0")).returncode, 0)
        pkc("goto", url("/v"), env_extra=tab("tv1"))
        self.assertIn("asked", pkc("ask", "approve  the\npasskey", env_extra=tab("tv1")).stdout)
        state = json.loads(pkc("state").stdout)
        mine = [p for p in state["pages"] if p["tab"] == "tv1"]
        self.assertEqual((len(mine), mine[0]["url"]), (1, url("/v")))
        self.assertEqual([(a["tab"], a["message"]) for a in state["asks"]], [("tv1", "approve the passkey")])
        self.assertEqual(state["asks"][0]["pageId"], mine[0]["id"])
        self.assertEqual(state["view"], {"w": 1280, "h": 900})
        # While the owner drives, nothing acts on a page; reads still answer; the switch ends on request.
        self.assertTrue(json.loads(pkc("hold", "on", "5").stdout)["on"])
        blocked = pkc("goto", url("/w"), env_extra=tab("tv1"))
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("owner is driving", blocked.stderr)
        self.assertEqual(pkc("click", "body", env_extra=tab("tv1")).returncode, 1)
        self.assertEqual(pkc("url", env_extra=tab("tv1")).stdout.strip(), url("/v"))
        self.assertEqual(pkc("text", env_extra=tab("tv1")).returncode, 0)
        self.assertEqual(pkc("title", env_extra=tab("tv2")).returncode, 1, "a read must not create a tab during the hold")
        self.assertFalse(any("[tab tv2]" in line for line in self.pages()))
        self.assertFalse(json.loads(pkc("hold", "off").stdout)["on"])
        self.assertEqual(pkc("goto", url("/w"), env_extra=tab("tv1")).returncode, 0)
        # The owner's click reaches any page; a closed tab takes its ask with it.
        index = next(p["i"] for p in json.loads(pkc("state").stdout)["pages"] if p["tab"] == "tv1")
        self.assertEqual(pkc("front", str(index)).stdout.strip(), url("/w"))
        self.drop("tv0")
        self.assertEqual(pkc("front", mine[0]["id"]).stdout.strip(), url("/w"), "closing an earlier page must not redirect the owner's click")
        self.drop("tv1")
        self.assertEqual(pkc("front", mine[0]["id"]).returncode, 1)
        self.assertEqual(json.loads(pkc("state").stdout)["asks"], [])

    def test_hold_blocks_new_actions_while_an_earlier_action_finishes(self):
        name = "handoff"
        self.addCleanup(self.drop, name)
        self.addCleanup(pkc, "hold", "off")
        self.assertEqual(pkc("goto", url("/handoff"), env_extra=tab(name)).returncode, 0)
        action = "document.title = 'running'; new Promise(done => setTimeout(() => { document.querySelector('#go').click(); done() }, 3000))"
        with subprocess.Popen([PKC, "eval", action], env={**ENV, **tab(name)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as pending:
            self.assertTrue(until(lambda: pkc("title", env_extra=tab(name)).stdout.strip() == "running", seconds=5))
            hold = pkc("hold", "on")
            self.assertEqual(hold.returncode, 0, hold.stderr)
            self.assertTrue(json.loads(hold.stdout)["pending"])
            self.assertEqual(pkc("click", "#go", env_extra=tab(name)).returncode, 1)
            _, error = pending.communicate(timeout=10)
            self.assertEqual(pending.returncode, 0, error)
        state = json.loads(pkc("hold", "state").stdout)
        self.assertTrue(state["on"])
        self.assertFalse(state["pending"])

    def test_a_slow_command_in_one_tab_does_not_block_another(self):
        self.addCleanup(self.drop, "tf6", "tg6")
        pkc("goto", url("/f"), env_extra=tab("tf6"))
        pkc("goto", url("/g"), env_extra=tab("tg6"))
        slow = subprocess.Popen([PKC, "wait", "4000"], env={**ENV, **tab("tf6")}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(0.5)
            t0 = time.monotonic()
            self.assertEqual(pkc("url", env_extra=tab("tg6")).stdout.strip(), url("/g"))
            self.assertEqual(pkc("url").returncode, 0)
            self.assertLess(time.monotonic() - t0, 2.0, "a 4 s wait in tab tf6 held up tab tg6")
            self.assertIsNone(slow.poll(), "the slow command must still be running")
        finally:
            slow.communicate(timeout=30)
        self.assertEqual(slow.returncode, 0)


class NamedTabBoundaries(unittest.TestCase):
    def test_named_stdin_command_is_rejected_by_a_legacy_daemon(self):
        path = os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-plain-legacy.sock")
        env = {"AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "legacy"}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(path)
            os.chmod(path, 0o600)
            server.listen()
            server.settimeout(5)
            try:
                for extra in ({}, tab("named")):
                    with self.subTest(extra=extra), subprocess.Popen(
                        [PKC, "fill", "#pw", "-"], env={**ENV, **env, **extra}, stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    ) as client:
                        client.stdin.write("test input\n")
                        client.stdin.flush()
                        client.stdin.close()
                        client.stdin = None
                        conn, _ = server.accept()
                        with conn:
                            conn.settimeout(5)
                            with conn.makefile("rb") as stream:
                                request = json.load(stream)
                            # The old daemon ignores extra fields and dispatches known commands by cmd.
                            executed = request["cmd"] == "fill"
                            reply = {"ok": True, "result": "ok"} if executed else {
                                "ok": False, "error": "unknown command " + request["cmd"],
                            }
                            conn.sendall(json.dumps(reply).encode())
                        out, err = client.communicate(timeout=5)
                        self.assertEqual(executed, not extra)
                        self.assertEqual((client.returncode, out, err),
                                         (1, "", "ERR restart the agent browser to enable named tabs\n")
                                         if extra else (0, "ok\n", ""))
            finally:
                os.unlink(path)

    def test_pending_named_pages_keep_their_owner_through_use_and_close(self):
        # Hold the real Playwright newPage reply after the daemon receives the page event.
        # This makes the overlap with other socket requests deterministic.
        launcher = """
const { chromium } = require(process.env.AGENT_BROWSER_HOME + '/node_modules/playwright-core');
const launch = chromium.launch.bind(chromium);
chromium.launch = async (...options) => {
  const browser = await launch(...options);
  const newContext = browser.newContext.bind(browser);
  browser.newContext = async (...options) => {
    const context = await newContext(...options);
    const newPage = context.newPage.bind(context);
    let initial = true;
    context.newPage = async () => {
      const page = await newPage();
      if (initial) initial = false;
      else await new Promise(resolve => process.stdin.once('data', resolve));
      return page;
    };
    return context;
  };
  return browser;
};
require(process.argv[1]);
"""
        env = {"AGENT_BROWSER_MODE": "plain", "AGENT_BROWSER_NAME": "pending"}
        with subprocess.Popen(["node", "-e", launcher, os.path.join(SRC, "pkb.js")],
                              env={**ENV, **env}, stdin=subprocess.PIPE, text=True) as daemon:
            try:
                self.assertTrue(until(lambda: pkc("ping", env_extra=env).stdout.strip() == "pong"))
                daemon_pid(env)
                with subprocess.Popen([PKC, "newpage", url("/pending")], env={**ENV, **env, **tab("owner")},
                                      text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as opening:
                    try:
                        self.assertTrue(until(lambda: len(pkc("pages", env_extra=env).stdout.splitlines()) == 2))
                        r = pkc("use", "1", env_extra={**env, **tab("other")})
                        closed = pkc("closepage", env_extra=env)
                        unnamed = pkc("use", "0", env_extra=env)
                        self.assertEqual((closed.returncode, closed.stdout.strip(), r.returncode, r.stderr.strip()),
                                         (0, "none", 1, "ERR page 1 is still opening"))
                        self.assertEqual((unnamed.returncode, unnamed.stderr.strip()), (1, "ERR page 0 is still opening"))
                    finally:
                        daemon.stdin.write("continue\n")
                        daemon.stdin.flush()
                    out, err = opening.communicate(timeout=5)
                    self.assertEqual((opening.returncode, out.strip(), err), (0, url("/pending"), ""))
                    r = pkc("url", env_extra=env)
                    self.assertEqual((r.returncode, r.stderr.strip()), (1, "ERR no active page"))

                owner = {**env, **tab("owner")}
                with subprocess.Popen([PKC, "newpage", url("/replacement")], env={**ENV, **owner},
                                      text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as opening:
                    try:
                        self.assertTrue(until(lambda: len(pkc("pages", env_extra=env).stdout.splitlines()) == 2))
                        self.assertEqual(pkc("closepage", env_extra=owner).stdout.strip(), "none")
                    finally:
                        daemon.stdin.write("continue\n")
                        daemon.stdin.flush()
                    out, err = opening.communicate(timeout=5)
                    self.assertEqual((opening.returncode, out.strip(), err), (0, url("/replacement"), ""))
                self.assertEqual(pkc("pages", env_extra=owner).stdout.strip(), f"0* {url('/replacement')} [tab owner]")
            finally:
                daemon.terminate()
                daemon.wait(timeout=10)
                # A direct daemon launch leaves its lifetime lock; later tests expect no plain-* files in the run dir.
                for suffix in (".sock", ".pid", ".sock.lock"):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-plain-pending" + suffix))


class DefaultInstanceAndTab(unittest.TestCase):
    """What an agent gets with no variables set (2026-12-09): the ext instance, and inside a T3 thread a tab named from the thread.
    None of these starts a browser; the real daemon agreeing with the derived name is in ExtensionMode."""

    @staticmethod
    def derived(thread):
        return "t-" + hashlib.sha256(thread.encode()).hexdigest()[:10]

    def tab_line(self, **extra):
        r = run([PKC, "tab"], env=bare(**extra))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_an_unset_mode_is_the_ext_instance_and_the_socket_names_did_not_move(self):
        script = "const s = require(process.argv[1]); console.log(require('path').basename(s.instance(JSON.parse(process.argv[2])).sock))"
        sockets = {}
        for mode in (None, "ext", "virtual", "plain"):
            env = {"XDG_RUNTIME_DIR": ENV["XDG_RUNTIME_DIR"], "HOME": TMP, **({"AGENT_BROWSER_MODE": mode} if mode else {})}
            sockets[mode] = run(["node", "-e", script, os.path.join(SRC, "sock.js"), json.dumps(env)]).stdout.strip()
        self.assertEqual(sockets, {None: "agent-browser-ext.sock", "ext": "agent-browser-ext.sock",
                                   "virtual": "agent-browser.sock", "plain": "agent-browser-plain.sock"})
        # The client reads the same rule: with no mode and no daemon, the socket it names is the ext one.
        r = run([PKC, "ping"], env=bare())
        self.assertEqual(r.returncode, 2)
        self.assertIn("agent-browser-ext.sock", r.stderr)
        r = run([PKC, "ping"], env=bare(AGENT_BROWSER_MODE="virtual"))
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("agent-browser-ext.sock", r.stderr)

    def test_a_thread_gets_a_tab_named_from_its_id(self):
        for thread in ("thread-a", "3f8c2a1e-9b7d-4c55-8a10-2d6e5f7b9c01", "x"):
            line = self.tab_line(T3CODE_THREAD_ID=thread)
            self.assertEqual(line, f"{self.derived(thread)} (from T3CODE_THREAD_ID)")
            self.assertRegex(line.split()[0], r"^t-[0-9a-f]{10}$")
        self.assertNotEqual(self.tab_line(T3CODE_THREAD_ID="thread-a"), self.tab_line(T3CODE_THREAD_ID="thread-b"))
        self.assertEqual(self.tab_line(T3CODE_THREAD_ID="thread-a"), self.tab_line(T3CODE_THREAD_ID="thread-a"), "the name must be stable")

    def test_an_explicit_tab_wins_and_an_empty_one_is_an_error(self):
        self.assertEqual(self.tab_line(T3CODE_THREAD_ID="thread-a", AGENT_BROWSER_TAB="mine"), "mine (from AGENT_BROWSER_TAB)")
        r = run([PKC, "tab"], env=bare(T3CODE_THREAD_ID="thread-a", AGENT_BROWSER_TAB=""))
        self.assertEqual(r.returncode, 2, "an empty tab must not fall back to the thread's tab or to the shared page")
        self.assertIn("AGENT_BROWSER_TAB", r.stderr)
        r = run([PKC, "url"], env=bare(T3CODE_THREAD_ID="thread-a", AGENT_BROWSER_TAB="Bad Name"))
        self.assertEqual(r.returncode, 2)

    def test_without_a_thread_or_outside_ext_there_is_no_derived_tab(self):
        self.assertTrue(self.tab_line().startswith("none"))
        self.assertTrue(self.tab_line(T3CODE_THREAD_ID="").startswith("none"), "an empty thread id is no thread")
        for mode in ("virtual", "plain"):
            self.assertTrue(self.tab_line(T3CODE_THREAD_ID="thread-a", AGENT_BROWSER_MODE=mode).startswith("none"), mode)
        self.assertTrue(self.tab_line(T3CODE_THREAD_ID="thread-a", AGENT_BROWSER_MODE="ext").startswith("t-"))

    def test_a_bad_mode_still_fails_before_a_tab_is_named(self):
        r = run([PKC, "tab"], env=bare(AGENT_BROWSER_MODE="extt", T3CODE_THREAD_ID="thread-a"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("AGENT_BROWSER_MODE=extt", r.stderr)

    def test_a_thread_id_in_the_caller_does_not_make_a_live_instance_read_as_dead(self):
        # agent-browser's liveness probe must ask about the instance, not a derived tab (an old daemon answers a tab with an error).
        stale = os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-plain-zt.sock")
        s = socket.socket(socket.AF_UNIX)
        s.bind(stale)
        os.chmod(stale, 0o600)
        s.close()
        try:
            r = run([AB, "status"], env=bare(T3CODE_THREAD_ID="thread-a"))
            self.assertRegex(r.stdout, r"plain\s+zt\s+stale")
        finally:
            os.unlink(stale)


class ExtensionMode(unittest.TestCase):
    """Ext mode loads every unpacked extension in ext/ and keeps its profile across a restart."""

    def setUp(self):
        self.state = os.path.join(TMP, "ext-state")
        os.makedirs(os.path.join(self.state, "ext", "testext"), exist_ok=True)
        os.makedirs(os.path.join(self.state, "ext", "second"), exist_ok=True)
        os.makedirs(os.path.join(self.state, "ext", "empty"), exist_ok=True)
        for d, marker in (("testext", "one"), ("second", "two")):
            base = os.path.join(self.state, "ext", d)
            wr(os.path.join(base, "manifest.json"), json.dumps({"manifest_version": 3, "name": f"ab {d}", "version": "1.0", "background": {"service_worker": "sw.js"},
                                                                 "content_scripts": [{"matches": ["http://localhost/*"], "js": ["cs.js"]}]}))
            wr(os.path.join(base, "sw.js"), "// background worker\n")
            wr(os.path.join(base, "cs.js"), f"document.documentElement.dataset.ab{marker} = 'loaded';\n")
        wr(os.path.join(self.state, "ext", "stray.crx"), "not an unpacked extension")
        link = os.path.join(self.state, "node_modules")
        if not os.path.lexists(link):
            os.symlink(os.path.join(ENV["AGENT_BROWSER_HOME"], "node_modules"), link)
        self.env = {**ENV, "AGENT_BROWSER_HOME": self.state}

    def tearDown(self):
        run([AB, "stop", "ext"], env=self.env)

    def test_every_unpacked_extension_loads_and_the_profile_persists(self):
        r = run([AB, "start", "ext"], env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        e = {**self.env, "AGENT_BROWSER_MODE": "ext"}
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-ext.sock")).st_mode), 0o600)
        run([PKC, "goto", url("/ext")], env=e)
        loaded = run([PKC, "eval", "[document.documentElement.dataset.abone, document.documentElement.dataset.abtwo]"], env=e).stdout
        self.assertEqual(json.loads(loaded), ["loaded", "loaded"], "both unpacked extensions must load, not one fixed path")
        end = time.time() + 20
        extid = "none"
        while extid == "none" and time.time() < end:
            extid = run([PKC, "extid"], env=e).stdout.strip()
            time.sleep(0.3)
        self.assertRegex(extid, r"^[a-p]{32}$")
        other_view = {**self.env, "AGENT_BROWSER_VIEW_TOKEN": "0" * 32}
        self.assertNotEqual(run([AB, "start", "ext"], env=other_view).returncode, 0)
        self.assertEqual(run([AB, "stop", "ext"], env=other_view).returncode, 0)
        self.assertEqual(run([PKC, "ping"], env=e).stdout.strip(), "pong")
        run([PKC, "eval", "document.cookie = 'kept=yes; max-age=3600'"], env=e)
        self.assertEqual(run([AB, "stop", "ext"], env=self.env).returncode, 0)
        self.assertEqual(run([AB, "start", "ext"], env=self.env).returncode, 0)
        run([PKC, "goto", url("/ext")], env=e)
        self.assertIn("kept=yes", json.loads(run([PKC, "eval", "document.cookie"], env=e).stdout), "the persistent profile must survive a restart")

    def test_the_default_instance_and_a_thread_tab_need_no_variables(self):
        bare_env = {k: v for k, v in self.env.items() if k != "AGENT_BROWSER_MODE"}
        r = run([AB, "start"], env=bare_env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("started: ext", r.stdout, "agent-browser start with no mode is the ext instance")
        self.assertTrue(os.path.exists(os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-ext.sock")))
        self.assertEqual(run([PKC, "ping"], env=bare_env).stdout.strip(), "pong")
        a, b = {**bare_env, "T3CODE_THREAD_ID": "thread-a"}, {**bare_env, "T3CODE_THREAD_ID": "thread-b"}
        tab_a = "t-" + hashlib.sha256(b"thread-a").hexdigest()[:10]
        tab_b = "t-" + hashlib.sha256(b"thread-b").hexdigest()[:10]
        explicit = {**a, "AGENT_BROWSER_TAB": "helper"}
        try:
            # The daemon accepts the derived names (it checks every request) and keeps each thread on its own page.
            self.assertEqual(run([PKC, "goto", url("/a")], env=a).stdout.strip(), url("/a"))
            self.assertEqual(run([PKC, "goto", url("/b")], env=b).stdout.strip(), url("/b"))
            self.assertEqual(run([PKC, "url"], env=a).stdout.strip(), url("/a"))
            self.assertEqual(run([PKC, "url"], env=b).stdout.strip(), url("/b"))
            pages = run([PKC, "pages"], env=a).stdout
            self.assertIn(f"[tab {tab_a}]", pages)
            self.assertIn(f"[tab {tab_b}]", pages)
            self.assertEqual(run([PKC, "tab"], env=a).stdout.strip(), f"{tab_a} (from T3CODE_THREAD_ID)")
            # An explicit name wins over the thread's, in the same thread.
            self.assertEqual(run([PKC, "goto", url("/h")], env=explicit).stdout.strip(), url("/h"))
            self.assertIn("[tab helper]", run([PKC, "pages"], env=explicit).stdout)
            self.assertEqual(run([PKC, "url"], env=a).stdout.strip(), url("/a"), "the helper's page is not the thread's")
            # No thread and no tab: the shared page, as before.
            self.assertEqual(run([PKC, "url"], env=bare_env).returncode, 0)
            self.assertIn("agent-browser-ext.sock", run([AB, "status"], env=a).stdout)
            self.assertRegex(run([AB, "status"], env=a).stdout, r"ext\s+-\s+live pid")
        finally:
            for env in (a, b, explicit):
                for _ in range(5):
                    if run([PKC, "closepage"], env=env).stdout.strip() in ("none", ""):
                        break
            run([AB, "stop"], env=bare_env)
        self.assertFalse(os.path.exists(os.path.join(ENV["XDG_RUNTIME_DIR"], "agent-browser-ext.sock")), "agent-browser stop with no mode is the ext instance")

    def test_no_unpacked_extension_starts_the_shared_browser_without_one(self):
        empty = os.path.join(TMP, "ext-none")
        os.makedirs(os.path.join(empty, "ext", "dl"), exist_ok=True)
        wr(os.path.join(empty, "ext", "dl", "x.crx"), "x")
        if not os.path.lexists(os.path.join(empty, "node_modules")):
            os.symlink(os.path.join(ENV["AGENT_BROWSER_HOME"], "node_modules"), os.path.join(empty, "node_modules"))
        env = {**self.env, "AGENT_BROWSER_MODE": "ext", "AGENT_BROWSER_HOME": empty}
        r = run([AB, "start", "ext"], env=env)
        try:
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(run([PKC, "goto", url("/")], env=env).returncode, 0)
        finally:
            run([AB, "stop", "ext"], env=env)

    def test_both_downloads_with_the_same_name_survive(self):
        files = os.path.join(TMP, "ext-download-files")
        env = {**self.env, "AGENT_BROWSER_MODE": "ext", "AGENT_BROWSER_FILES": files}
        started = run([AB, "start", "ext"], env=env)
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertEqual(run([PKC, "goto", url("/downloads")], env=env).returncode, 0)
        for payload, filename in (("first", "report.txt"), ("second", "report-1.txt")):
            action = f"Object.assign(document.createElement('a'), {{ href: 'data:text/plain,{payload}', download: 'report.txt' }}).click()"
            result = run([PKC, "eval", action], env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            target = os.path.join(files, "out", filename)
            self.assertTrue(until(lambda target=target: os.path.isfile(target)), filename)
            self.assertEqual(rd(target), payload)
        self.assertEqual(rd(os.path.join(files, "out", "report.txt")), "first")

    def test_a_kept_download_leaves_no_copy_behind(self):
        # The shared browser runs for weeks, and what Playwright holds until it closes sat under /tmp, which can be memory.
        files, tmpdir = os.path.join(TMP, "ext-keep-files"), os.path.join(TMP, "ext-keep-tmp")
        os.makedirs(tmpdir)
        env = {**self.env, "AGENT_BROWSER_MODE": "ext", "AGENT_BROWSER_FILES": files, "TMPDIR": tmpdir}
        started = run([AB, "start", "ext"], env=env)
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertEqual(run([PKC, "goto", url("/downloads")], env=env).returncode, 0)
        payload = "keep-" + os.urandom(8).hex()
        action = f"Object.assign(document.createElement('a'), {{ href: 'data:text/plain,{payload}', download: 'kept.txt' }}).click()"
        self.assertEqual(run([PKC, "eval", action], env=env).returncode, 0)
        target = os.path.join(files, "out", "kept.txt")
        self.assertTrue(until(lambda: os.path.isfile(target)))
        self.assertEqual(rd(target), payload)
        waiting = os.path.join(files, ".downloading")
        self.assertTrue(until(lambda: os.path.isdir(waiting) and not os.listdir(waiting)), "the copy stayed after the file was kept")
        copies = [f for f in glob.glob(f"{tmpdir}/**", recursive=True)
                  if os.path.isfile(f) and not os.path.islink(f) and os.path.getsize(f) == len(payload) and rd(f) == payload]
        self.assertEqual(copies, [], "the download passed through TMPDIR")

    def test_chrome_gets_no_session_bus_so_it_stays_in_the_callers_cgroup(self):
        # With a bus, Chrome asks systemd for a scope of its own, outside the service's memory limit. Chrome writes over its
        # own /proc environ, so a stand-in notes the address it was started with and then becomes the real browser.
        real = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.path.expanduser("~/.cache/ms-playwright")
        root, note = os.path.join(TMP, "noting-browsers"), os.path.join(TMP, "bus-address")
        for folder, exe in (("chromium", "chrome-linux64/chrome"), ("chromium_headless_shell", "chrome-headless-shell-linux64/chrome-headless-shell")):
            actual = max(glob.glob(f"{real}/{folder}-*/{exe}"))
            stand_in = os.path.join(root, f"{folder}-1", exe)
            os.makedirs(os.path.dirname(stand_in), exist_ok=True)
            wr(stand_in, f'#!/bin/sh\necho "$DBUS_SESSION_BUS_ADDRESS" > {note}\nexec {actual} "$@"\n')
            os.chmod(stand_in, 0o755)
        for mode in ("ext", "plain", "virtual"):
            with self.subTest(mode):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(note)
                env = {**self.env, "AGENT_BROWSER_MODE": mode, "PLAYWRIGHT_BROWSERS_PATH": root,
                       "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/0/bus"}
                started = run([AB, "start", mode], env=env)
                try:
                    self.assertEqual(started.returncode, 0, started.stderr)
                    self.assertEqual(rd(note).strip(), "unix:path=/nonexistent/agent-browser-no-bus")
                finally:
                    run([AB, "stop", mode], env=env)

    def test_client_cannot_end_a_service_browser(self):
        env = {**self.env, "AGENT_BROWSER_MODE": "ext"}
        r = run([AB, "start", "ext"], env={**env, "AGENT_BROWSER_SERVICE": "agent-browser-ext.service"})
        self.assertEqual(r.returncode, 0, r.stderr)
        pid = daemon_pid({"AGENT_BROWSER_MODE": "ext"})
        try:
            quit_reply = run([PKC, "quit"], env=env)
            self.assertEqual(quit_reply.returncode, 1, quit_reply.stdout + quit_reply.stderr)
            self.assertIn("stays up", quit_reply.stdout + quit_reply.stderr)
            # sandbox-run hides the user systemd bus, but the normal CLI can still reach the daemon.
            stop_reply = run([AB, "stop", "ext"], env=env)
            self.assertEqual(stop_reply.returncode, 4, stop_reply.stdout + stop_reply.stderr)
            self.assertIn("stays up", stop_reply.stderr)

            named_env = {**env, "AGENT_BROWSER_TAB": "service-test"}
            opened = run([PKC, "newpage"], env=named_env)
            self.assertEqual(opened.returncode, 0, opened.stderr)
            with subprocess.Popen([PKC, "closepage"], env=named_env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as named_close:
                shared_close = run([PKC, "closepage"], env=env)
                _, error = named_close.communicate(timeout=15)
                self.assertEqual(named_close.returncode, 0, error)
            self.assertEqual(shared_close.returncode, 0, shared_close.stderr)
            self.assertEqual(run([PKC, "pages"], env=env).stdout.strip(), "0* about:blank")
            self.assertEqual(run([PKC, "ping"], env=env).stdout.strip(), "pong")
            self.assertTrue(is_daemon(pid), "the managed browser's daemon must stay up")
        finally:
            if is_daemon(pid):
                os.kill(pid, signal.SIGTERM)    # the unit's own stop: the daemon closes its browser
            self.assertEqual(wait_gone([pid], 15), [])


class Sandbox(unittest.TestCase):
    """Chrome's own sandbox is on unless a suite says otherwise. sandbox-run refuses the user namespace it needs, so a launch
    that asks for the sandbox fails here: that is how these see the switch. A launch that succeeds with it is checked by hand
    (`agent-browser sandbox-test` on a box)."""

    def test_every_mode_asks_chrome_for_its_sandbox(self):
        env = {k: v for k, v in ENV.items() if k != "AGENT_BROWSER_NO_SANDBOX"}
        for mode in ("ext", "plain", "virtual"):
            with self.subTest(mode):
                r = run([AB, "start", mode], env=env)
                try:
                    self.assertNotEqual(r.returncode, 0, "the browser started with its sandbox off")
                    self.assertIn("FATAL No usable sandbox!", r.stderr, "the reason must be on the line start shows")
                finally:
                    run([AB, "stop", mode], env=env)

    def test_sandbox_test_launches_with_the_sandbox_on_whatever_the_environment_says(self):
        before = sorted(os.listdir(ENV["XDG_RUNTIME_DIR"]))
        for mode in ("ext", "virtual"):
            with self.subTest(mode):
                r = run([AB, "sandbox-test", mode])    # ENV has AGENT_BROWSER_NO_SANDBOX=1
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertRegex(r.stdout, r"^failed: No usable sandbox!")
        self.assertEqual(sorted(os.listdir(ENV["XDG_RUNTIME_DIR"])), before, "the check must start no daemon")
        r = run([AB, "sandbox-test"], env={**ENV, "PLAYWRIGHT_BROWSERS_PATH": os.path.join(TMP, "no-builds")})
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"^failed: no chromium build under ")


class AppArmorRule(unittest.TestCase):
    """`agent-browser install` on a box that restricts user namespaces (Ubuntu) puts the rule Chrome's sandbox needs. The
    sysctl file and the rules folder are the suite's own, and sudo is a stub that records and copies."""

    def install(self, name, restrict="1", sudo_fails=False):
        box = os.path.join(TMP, "aa-" + name)
        etc, stubs, log = (os.path.join(box, d) for d in ("etc", "stubs", "sudo.log"))
        if not os.path.isdir(box):
            os.makedirs(etc)
            os.makedirs(stubs)
        if restrict is not None:
            wr(os.path.join(box, "userns"), restrict + "\n")
        wr(os.path.join(stubs, "sudo"), f"#!/bin/sh\necho \"$*\" >> {log}\n" + ("exit 1\n" if sudo_fails else '[ "$1" != install ] || cp "$4" "$5"\n'))
        os.chmod(os.path.join(stubs, "sudo"), 0o755)
        env = {**ENV, "AGENT_BROWSER_HOME": os.path.join(box, "state"), "AGENT_BROWSER_USERNS_SYSCTL": os.path.join(box, "userns"),
               "AGENT_BROWSER_APPARMOR_DIR": etc, "PATH": stubs + ":" + ENV["PATH"]}
        r = run([AB, "install", "--no-browsers"], env=env, timeout=180)
        calls = rd(log).splitlines() if os.path.exists(log) else []
        return r, os.path.join(etc, "agent-desktop-chrome"), calls

    def test_the_rule_covers_both_builds_in_this_home_and_is_written_once(self):
        r, rule, calls = self.install("on")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = rd(rule)
        self.assertNotIn("@HOME@", text)
        attach = next(line for line in text.splitlines() if line.startswith("profile "))
        self.assertIn(f" {ENV['HOME']}/.cache/ms-playwright/{{chromium-*/chrome-linux64/chrome,"
                      "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell} ", attach)
        self.assertEqual([c.split()[0] for c in calls], ["apparmor_parser", "install"], "load first, then write")
        if shutil.which("apparmor_parser"):    # parsed, never loaded
            parsed = run(["apparmor_parser", "-Q", "-K", rule])
            self.assertEqual(parsed.returncode, 0, parsed.stderr)
        again, _, after = self.install("on")
        self.assertIn("in place", again.stdout)
        self.assertEqual(after, calls, "a second run must not ask for sudo")

    def test_a_box_that_does_not_restrict_user_namespaces_is_left_alone(self):
        for name, restrict in (("off", "0"), ("debian", None)):    # None: the kernel has no such setting (Debian)
            with self.subTest(name):
                r, rule, calls = self.install(name, restrict=restrict)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual((calls, os.path.exists(rule)), ([], False))
                self.assertNotIn("AppArmor", r.stdout + r.stderr)

    def test_a_refused_sudo_fails_the_install_and_leaves_no_rule(self):
        r, rule, _ = self.install("refused", sudo_fails=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("By hand:", r.stderr)
        self.assertFalse(os.path.exists(rule), "a rule that was not loaded must not look installed")


class InstallCommand(unittest.TestCase):
    def test_install_output_lists_the_apt_packages_and_never_calls_sudo(self):
        self.assertIn("playwright-core 1.", INSTALL_OUT)
        have_view = all(shutil.which(t) for t in ("Xvfb", "xauth", "x11vnc", "websockify")) and os.path.isdir("/usr/share/novnc")
        self.assertIn("present" if have_view else "sudo apt install", INSTALL_OUT)
        self.assertIn("sudo", INSTALL_OUT, "the install-deps hint is printed for the owner to run")
        self.assertFalse(os.path.exists(os.path.join(TMP, "sudo.log")), "install must print the apt line, never run sudo itself")
        lock = json.loads(rd(os.path.join(SRC, "package-lock.json")))["packages"]["node_modules/playwright-core"]["version"]
        installed = json.loads(rd(os.path.join(ENV["AGENT_BROWSER_HOME"], "node_modules", "playwright-core", "package.json")))["version"]
        self.assertEqual(installed, lock, "npm ci must install exactly the locked playwright-core")


if __name__ == "__main__":
    problem = prereq_problem()
    if problem:
        print(f"agent-browser-test: did not run: {problem}")
        sys.exit(77)
    unittest.main(verbosity=1)
