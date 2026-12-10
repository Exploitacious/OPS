#!/usr/bin/env python3
"""browser-guard-test.py - drives hooks/browser-guard.sh (the PreToolUse guard that sends
sign-in and portal work to the Chrome agent browser) and bin/browser-default (the override)
with fixture payloads, and asserts allow or block for each.

Hermetic: the agent browser's ext socket is a listening unix socket in a temp
XDG_RUNTIME_DIR (never a real browser), `agent-browser-view` is a stub script chosen with
BROWSER_GUARD_VIEW, `logger` is a stub first on PATH, and HOME, OPS_STATE_DIR and the
thread variables all point into a temp tree. The real browser, its sockets, the real view and
the real syslog are never touched.

Run: python3 browser-guard-test.py   (unittest; pytest collects it too)
"""
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD = os.path.join(HERE, "browser-guard.sh")
CONF = os.path.join(HERE, "browser-guard.conf")
DEFAULT = os.path.join(HERE, "..", "bin", "browser-default")

PORTAL = "https://login.microsoftonline.com/common/oauth2/authorize"
PUBLIC = "https://example.com/docs/page"


def tmp_root():
    # A unix socket path must stay under 108 bytes; the scratch dir under $TMPDIR can be long.
    base = os.environ.get("TMPDIR") or "/tmp"
    d = tempfile.mkdtemp(prefix="bg-", dir=base)
    if len(os.path.join(d, "run", "agent-browser-ext.sock")) >= 100:
        shutil.rmtree(d)
        d = tempfile.mkdtemp(prefix="bg-", dir="/tmp")
    return os.path.realpath(d)


class Box:
    """A temp box: a runtime dir, a state dir, view stubs, a logger stub."""

    def __init__(self):
        self.t = tmp_root()
        self.run = os.path.join(self.t, "run")
        self.state = os.path.join(self.t, "state")
        self.stubs = os.path.join(self.t, "stubs")
        self.home = os.path.join(self.t, "home")
        for d in (self.run, self.state, self.stubs, self.home):
            os.makedirs(d)
        os.chmod(self.run, 0o700)
        self.logfile = os.path.join(self.t, "logger.log")
        self.listener = None
        self.write_stub("logger", '#!/bin/sh\necho "$*" >> "%s"\n' % self.logfile)
        self.view_yes = self.write_stub("view-yes", '#!/bin/sh\ncase "$1" in published) exit 0;; url) echo https://box.example.ts.net/; exit 0;; esac\nexit 1\n')
        self.view_no = self.write_stub("view-no", '#!/bin/sh\necho "unknown command" >&2\nexit 1\n')
        self.view_hang = self.write_stub("view-hang", "#!/bin/sh\nexec sleep 30\n")

    def write_stub(self, name, text):
        p = os.path.join(self.stubs, name)
        with open(p, "w") as fh:
            fh.write(text)
        os.chmod(p, 0o755)
        return p

    def ext_up(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(os.path.join(self.run, "agent-browser-ext.sock"))
        os.chmod(os.path.join(self.run, "agent-browser-ext.sock"), 0o600)
        s.listen(64)
        self.listener = s
        # Accept and drop each connection, as a daemon whose client sent nothing would see it; without
        # this the backlog fills after a few calls and connect() stops answering.
        threading.Thread(target=self._accept, args=(s,), daemon=True).start()

    @staticmethod
    def _accept(s):
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            c.close()

    def ext_stale(self):
        # A socket file with nobody listening: the state a crashed daemon leaves behind.
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(os.path.join(self.run, "agent-browser-ext.sock"))
        os.chmod(os.path.join(self.run, "agent-browser-ext.sock"), 0o600)
        s.close()  # bound, never listening: connect() is refused

    def env(self, view=None, **extra):
        e = {k: v for k, v in os.environ.items()
             if not k.startswith(("T3CODE_", "CLAUDE_CODE_", "BROWSER_GUARD", "AGENT_BROWSER")) and k != "OPS_STATE_DIR"}
        e.update(HOME=self.home, OPS_STATE_DIR=self.state, XDG_RUNTIME_DIR=self.run,
                 PATH=self.stubs + os.pathsep + os.environ.get("PATH", ""), T3CODE_THREAD_ID="thread-one",
                 BROWSER_GUARD_VIEW=view or self.view_no, BROWSER_GUARD_CONF=CONF)
        e.update(extra)
        return {k: v for k, v in e.items() if v is not None}

    def close(self):
        if self.listener:
            self.listener.close()
        shutil.rmtree(self.t, ignore_errors=True)


def guard(box, payload, raw=None, **kw):
    data = raw if raw is not None else json.dumps(payload)
    return subprocess.run(["bash", GUARD], input=data, capture_output=True, text=True, timeout=30, env=box.env(**kw))


def open_call(url=None, target=None, tool="mcp__t3-code__preview_open", **extra):
    ti = dict(extra)
    if url is not None:
        ti["url"] = url
    if target is not None:
        ti["target"] = target
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": ti, "session_id": "sess-x"}


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.box = Box()
        self.addCleanup(self.box.close)

    def assertAllowed(self, r, why=""):
        self.assertEqual(r.returncode, 0, "%s: rc=%s stderr=%r" % (why, r.returncode, r.stderr))

    def assertSilent(self, r, why=""):
        self.assertAllowed(r, why)
        self.assertEqual((r.stdout, r.stderr), ("", ""), why)

    def assertBlocked(self, r, why=""):
        self.assertEqual(r.returncode, 2, "%s: rc=%s stdout=%r stderr=%r" % (why, r.returncode, r.stdout, r.stderr))

    def live(self, view=None):
        self.box.ext_up()
        return view or self.box.view_yes

    # ---- never blocks ------------------------------------------------------------------------------------

    def test_no_url_blank_tab_is_allowed(self):
        v = self.live()
        self.assertSilent(guard(self.box, open_call(), view=v), "blank tab")
        self.assertSilent(guard(self.box, open_call(url=""), view=v), "empty url")

    def test_environment_port_target_is_allowed(self):
        v = self.live()
        t = {"kind": "environment-port", "port": 3000, "path": "/login"}
        self.assertSilent(guard(self.box, open_call(target=t), view=v), "dev server")
        self.assertSilent(guard(self.box, open_call(target=t, tool="mcp__t3-code__preview_navigate"), view=v), "navigate")
        # A call that names both is a dev server: the target decides, as the tool schema says exactly one applies.
        self.assertSilent(guard(self.box, open_call(url=PORTAL, target=t), view=v), "target wins over a stray url")

    def test_local_and_private_addresses_are_allowed(self):
        # The tailnet case uses Tailscale's public MagicDNS address (inside 100.64.0.0/10): any other
        # address in that range, written whole, reads as a real device's to a public-repo leak scan.
        v = self.live()
        for url in ("http://localhost:3000/login", "http://127.0.0.1/login", "http://[::1]:8080/sso",
                    "http://172.16.1.1/login", "https://10.0.0.5/auth", "http://169.254.1.1/login",
                    "http://100.100.100.100/login", "https://box.tailnet.ts.net/login", "http://router/login",
                    "localhost:5173/login", "about:blank", "file:///tmp/x/login.html"):
            with self.subTest(url=url):
                self.assertSilent(guard(self.box, open_call(url=url), view=v))

    def test_public_non_portal_url_is_allowed(self):
        v = self.live()
        for url in (PUBLIC, "https://en.wikipedia.org/wiki/OAuth", "https://learn.microsoft.com/en-us/entra/",
                    "https://help.okta.com/en-us/content/topics/x.htm", "https://support.office.com/en-us/article/1"):
            with self.subTest(url=url):
                self.assertSilent(guard(self.box, open_call(url=url), view=v))

    def test_ext_not_live_is_allowed_silently(self):
        self.assertSilent(guard(self.box, open_call(url=PORTAL), view=self.box.view_yes), "no socket at all")
        self.box.ext_stale()
        self.assertSilent(guard(self.box, open_call(url=PORTAL), view=self.box.view_yes), "socket file, nobody listening")

    # ---- blocks ------------------------------------------------------------------------------------------

    def test_portal_with_live_ext_and_published_view_is_blocked(self):
        v = self.live()
        r = guard(self.box, open_call(url=PORTAL), view=v)
        self.assertBlocked(r)
        for needle in ("pkc goto", "pkc text", "pkc ask", "agent-browser-view url",
                       "browser-default builtin --words", "host login.microsoftonline.com"):
            self.assertIn(needle, r.stderr)
        self.assertEqual(r.stdout, "")

    def test_reason_stays_under_600_characters_even_for_a_huge_url(self):
        v = self.live()
        r = guard(self.box, open_call(url="https://login.microsoftonline.com/" + "a" * 1900), view=v)
        self.assertBlocked(r)
        # The override command is named by path; ~/OPS/.claude-config/bin/browser-default is 40 characters
        # on a real box, and this checkout's path is longer, so count it as 46 to leave room.
        body = r.stderr.strip()
        path = os.path.normpath(os.path.join(HERE, "..", "bin", "browser-default"))
        self.assertIn(path, body)
        self.assertLess(len(body) - len(path) + 46, 600, body)

    def test_navigate_shapes_are_blocked(self):
        v = self.live()
        self.assertBlocked(guard(self.box, open_call(url="https://admin.microsoft.com/", tool="mcp__t3-code__preview_navigate"), view=v))
        self.assertBlocked(guard(self.box, open_call(target={"kind": "url", "url": "https://example.okta.com/app"},
                                                     tool="mcp__t3-code__preview_navigate"), view=v))
        self.assertBlocked(guard(self.box, open_call(url="login.microsoftonline.com"), view=v), "bare host, no scheme")

    def test_each_seed_kind_blocks(self):
        v = self.live()
        for url in ("https://dev-1.okta.com/", "https://sso.example.org/", "https://example.org/login?next=/",
                    "https://example.org/oauth2/authorize", "https://github.com/login/device", "https://example.sharepoint.com/",
                    "https://api-example.duosecurity.com/", "https://www.office.com/", "https://id.example.org/"):
            with self.subTest(url=url):
                self.assertBlocked(guard(self.box, open_call(url=url), view=v))

    def test_allow_line_cancels_a_host_rule_but_not_a_sign_in_path(self):
        v = self.live()
        self.assertSilent(guard(self.box, open_call(url="https://help.okta.com/"), view=v))
        self.assertBlocked(guard(self.box, open_call(url="https://help.okta.com/login"), view=v))

    # ---- allowed with a note ----------------------------------------------------------------------------

    def test_portal_with_live_ext_but_no_published_view_is_allowed_with_context(self):
        self.box.ext_up()
        for view in (self.box.view_no, self.box.view_hang, os.path.join(self.box.t, "no-such-command")):
            with self.subTest(view=os.path.basename(view)):
                started = time.time()
                r = guard(self.box, open_call(url=PORTAL), view=view)
                self.assertAllowed(r)
                self.assertEqual(r.stderr, "")
                out = json.loads(r.stdout)["hookSpecificOutput"]
                self.assertEqual(out["hookEventName"], "PreToolUse")
                self.assertIn("pkc goto", out["additionalContext"])
                self.assertIn("Tailscale is their opt-in", out["additionalContext"])
                self.assertLess(time.time() - started, 12, "a hung view must be cut at its 3 s limit")

    # ---- override ----------------------------------------------------------------------------------------

    def run_default(self, *args, **kw):
        return subprocess.run(["python3", DEFAULT, *args], capture_output=True, text=True, timeout=30, env=self.box.env(**kw))

    def marker(self, key="thread-one"):
        return os.path.join(self.box.state, "browser-guard", key)

    def test_override_marker_allows_and_is_written_with_the_owners_words(self):
        v = self.live()
        self.assertBlocked(guard(self.box, open_call(url=PORTAL), view=v), "before")
        r = self.run_default("builtin", "--words", "use the built-in browser, I'll sign in myself")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.stat(self.marker()).st_mode & 0o777, 0o600)
        with open(self.marker()) as fh:
            body = json.load(fh)
        self.assertEqual(body["words"], "use the built-in browser, I'll sign in myself")
        self.assertIn("at", body)
        with open(self.box.logfile) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("browser-guard", lines[0])
        self.assertSilent(guard(self.box, open_call(url=PORTAL), view=v), "marker present")
        self.assertIn("builtin:", self.run_default("status").stdout)
        # lanes of the same thread share the env, so the same marker applies; another thread has none
        self.assertBlocked(guard(self.box, open_call(url=PORTAL), view=v, T3CODE_THREAD_ID="thread-two"), "other thread")

    def test_command_and_guard_agree_on_the_key_without_a_t3_thread(self):
        v = self.live()
        env = dict(T3CODE_THREAD_ID=None, CLAUDE_CODE_SESSION_ID="sess/with odd:chars")
        self.assertEqual(self.run_default("builtin", "--words", "built-in please", **env).returncode, 0)
        self.assertSilent(guard(self.box, open_call(url=PORTAL), view=v, **env))

    def test_stale_marker_blocks(self):
        v = self.live()
        self.assertEqual(self.run_default("builtin", "--words", "built-in please").returncode, 0)
        old = time.time() - 13 * 3600
        os.utime(self.marker(), (old, old))
        self.assertBlocked(guard(self.box, open_call(url=PORTAL), view=v), "13 hours old")
        self.assertIn("chrome:", self.run_default("status").stdout)
        fresh = time.time() - 11 * 3600
        os.utime(self.marker(), (fresh, fresh))
        self.assertSilent(guard(self.box, open_call(url=PORTAL), view=v), "11 hours old")

    def test_chrome_removes_the_marker(self):
        v = self.live()
        self.run_default("builtin", "--words", "built-in please")
        r = self.run_default("chrome")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.marker()))
        self.assertBlocked(guard(self.box, open_call(url=PORTAL), view=v))
        self.assertEqual(self.run_default("chrome").returncode, 0, "removing nothing is not an error")

    def test_builtin_needs_words_and_a_key(self):
        self.assertEqual(self.run_default("builtin").returncode, 2)
        self.assertEqual(self.run_default("builtin", "--words", "  ").returncode, 2)
        self.assertEqual(self.run_default("builtin", "--words", "x", T3CODE_THREAD_ID=None).returncode, 2)
        self.assertFalse(os.path.exists(os.path.join(self.box.state, "browser-guard")))

    # ---- fails open --------------------------------------------------------------------------------------

    def test_malformed_json_and_empty_input_fail_open_with_one_line(self):
        v = self.live()
        for raw in ("{not json", "", "[1,2]", "null"):
            with self.subTest(raw=raw):
                r = guard(self.box, None, raw=raw, view=v)
                self.assertAllowed(r)
                self.assertEqual(r.stdout, "")
                self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
                self.assertIn("browser-guard", r.stderr)

    def test_unreadable_conf_fails_open_and_an_empty_conf_is_off(self):
        v = self.live()
        r = guard(self.box, open_call(url=PORTAL), view=v, BROWSER_GUARD_CONF=os.path.join(self.box.t, "missing.conf"))
        self.assertAllowed(r)
        self.assertIn("cannot read", r.stderr)
        empty = os.path.join(self.box.t, "empty.conf")
        with open(empty, "w") as fh:
            fh.write("# nothing\n")
        self.assertSilent(guard(self.box, open_call(url=PORTAL), view=v, BROWSER_GUARD_CONF=empty))

    def test_a_bad_conf_line_is_reported_and_the_rest_still_applies(self):
        v = self.live()
        c = os.path.join(self.box.t, "bad.conf")
        with open(c, "w") as fh:
            fh.write("hots typo.example.com\nhost *.example.org   # trailing comment\n")
        r = guard(self.box, open_call(url="https://a.example.org/"), view=v, BROWSER_GUARD_CONF=c)
        self.assertBlocked(r)
        self.assertIn("skipped", r.stderr)

    def test_a_crashing_helper_and_a_missing_helper_fail_open(self):
        v = self.live()
        crash = self.box.write_stub("crash.py", "import sys\nsys.stderr.write('boom\\n')\nsys.exit(1)\n")
        r = guard(self.box, open_call(url=PORTAL), view=v, BROWSER_GUARD_HELPER=crash)
        self.assertAllowed(r)
        self.assertIn("fail open", r.stderr)
        r = guard(self.box, open_call(url=PORTAL), view=v, BROWSER_GUARD_HELPER=os.path.join(self.box.t, "gone.py"))
        self.assertAllowed(r)
        self.assertIn("fail open", r.stderr)

    def test_off_switch(self):
        v = self.live()
        self.assertSilent(guard(self.box, open_call(url=PORTAL), view=v, BROWSER_GUARD="off"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
