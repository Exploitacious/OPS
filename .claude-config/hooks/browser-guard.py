#!/usr/bin/env python3
"""browser-guard.py: the decision behind browser-guard.sh (header there: what the
guard is, why it exists, how to turn it off) and the state line the session
briefing prints.

  browser-guard.py            PreToolUse payload on stdin. Exit 0 allows (stdout may
                              carry a hookSpecificOutput.additionalContext envelope);
                              exit 2 blocks with the reason on stderr.
  browser-guard.py briefing   one line for the session briefing, or nothing.

Stdlib only. Environment (all optional; the tests set them):
  BROWSER_GUARD_CONF   the pattern file (default browser-guard.conf beside this file)
  BROWSER_GUARD_VIEW   the agent-browser-view command (default ../bin/agent-browser-view)
  OPS_STATE_DIR        where the override markers live (default ~/.local/state/ops)
  XDG_RUNTIME_DIR      where the agent browser's sockets live (the rule in
                       agent-browser/sock.js runtimeDir)
  AGENT_BROWSER_HOME   the agent browser's state (default ~/.local/share/agent-browser)
  T3CODE_THREAD_ID, CLAUDE_CODE_SESSION_ID   the thread key for the override marker
"""
import fnmatch
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
import time
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
TTL_SECONDS = 12 * 3600
CONF_KINDS = ("host", "allow", "label", "path", "url")

# The reason must name a way out that exists, so keep this text in step with bin/browser-default and
# the README section. bin/ is not on PATH, so the override is named by its full path. Under 600
# characters including the URL (cut to 60), the rule and that path, which is about 40 characters on a
# real box (~/OPS/.claude-config/bin/browser-default). The selftest asserts it.
DENY = (
    "browser-guard: BLOCKED ({rule}). Sign-in and portal work goes in the Chrome agent browser, which holds the "
    "owner's saved sessions: pkc goto {url} then pkc text or "
    'pkc ui. If a person must step in: pkc ask "what you need"; the owner uses the view (agent-browser-view url). '
    "Built-in browser only if the owner asks for it in their own words: "
    '{cmd} builtin --words "<their words>" (this thread, 12 h).'
)
CONTEXT = (
    "Chrome agent browser is the default for sign-in work on this box and already holds saved sessions "
    "(pkc goto <url>; it opens your thread's own tab). Use the built-in browser only "
    "when the owner must step in; they have no view on this box (Tailscale is their opt-in)."
)


def warn(msg):
    sys.stderr.write("browser-guard: %s\n" % msg)


# ---- the pattern file ---------------------------------------------------------------------------------------

def load_conf(path):
    """Returns {kind: [pattern, ...]}. Raises OSError when the file cannot be read; a bad line is reported
    on stderr and skipped, so one typo does not switch the rest off silently."""
    rules = {k: [] for k in CONF_KINDS}
    with open(path, encoding="utf-8") as fh:
        for n, raw in enumerate(fh, 1):
            line = re.sub(r"(^|\s)#.*$", "", raw).strip()
            if not line:
                continue
            parts = line.split(None, 1)
            if len(parts) != 2 or parts[0] not in CONF_KINDS:
                warn("%s line %d is not '<%s> <pattern>': skipped" % (os.path.basename(path), n, "|".join(CONF_KINDS)))
                continue
            rules[parts[0]].append(parts[1].strip().lower())
    return rules


def host_glob(host, pat):
    # `*.example.com` also names example.com itself: the apex is the same site.
    return fnmatch.fnmatchcase(host, pat) or (pat.startswith("*.") and host == pat[2:])


def portal_rule(rules, host, path):
    """The conf line that makes this URL sign-in or portal work, as 'kind pattern', else None.
    `allow` lines cancel only a `host` line (a vendor's public docs host); a sign-in label or path on that
    same host still counts."""
    allowed = any(host_glob(host, p) for p in rules["allow"])
    if not allowed:
        for p in rules["host"]:
            if host_glob(host, p):
                return "host " + p
    first_label = host.split(".", 1)[0]
    for p in rules["label"]:
        if fnmatch.fnmatchcase(first_label, p):
            return "label " + p
    segments = [s for s in path.split("/") if s]
    first = segments[0].lower() if segments else ""
    for p in rules["path"]:
        if first and fnmatch.fnmatchcase(first, p):
            return "path " + p
    hp = host + path.lower()
    for p in rules["url"]:
        if fnmatch.fnmatchcase(hp, p):
            return "url " + p
    return None


# ---- the URL ------------------------------------------------------------------------------------------------

def target_url(payload):
    """The URL the call opens, or '' for a blank tab or a local dev server (an environment-port target)."""
    ti = payload.get("tool_input")
    if not isinstance(ti, dict):
        return ""
    tgt = ti.get("target")
    if isinstance(tgt, dict):
        kind = tgt.get("kind")
        if kind == "environment-port":
            return ""
        if kind == "url" and isinstance(tgt.get("url"), str) and tgt["url"].strip():
            return tgt["url"].strip()
    url = ti.get("url")
    return url.strip() if isinstance(url, str) else ""


LOCAL_SUFFIXES = (".ts.net", ".local", ".lan", ".home.arpa", ".internal", ".localhost")
CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale addresses


def split_url(url):
    """(host, path) for an http(s) URL, a bare host included; None for a scheme this guard ignores."""
    low = url.lower()
    if re.match(r"^[a-z][a-z0-9+.-]*://", low):
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https", "ws", "wss"):
            return None
    elif re.match(r"^(about|file|data|javascript|chrome|blob|view-source):", low):
        return None
    else:
        parts = urlsplit("https://" + url)
    try:
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return None
    return host, parts.path or "/"


def is_local(host):
    if not host or host == "localhost" or "." not in host and ":" not in host:
        return True
    if host.endswith(LOCAL_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified or (ip.version == 4 and ip in CGNAT)


# ---- the box -----------------------------------------------------------------------------------------------

def runtime_dir():
    # The rule of agent-browser/sock.js runtimeDir(), without creating anything.
    return os.environ.get("XDG_RUNTIME_DIR") or "/tmp/agent-browser-%d" % os.getuid()


def ext_live():
    """True when something answers on the ext instance's socket. Connects and closes; sends nothing."""
    sock = os.path.join(runtime_dir(), "agent-browser-ext.sock")
    try:
        st = os.lstat(sock)
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
            return False
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(1)
            s.connect(sock)
        finally:
            s.close()
        return True
    except (OSError, ValueError):
        return False


def view_command():
    return os.environ.get("BROWSER_GUARD_VIEW") or os.path.join(HERE, "..", "bin", "agent-browser-view")


def view_run(arg, timeout):
    """(exit code, stdout) of `agent-browser-view <arg>`; (None, '') when it cannot run or times out."""
    try:
        r = subprocess.run([view_command(), arg], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, ""


def view_published():
    # Anything but a clean exit 0 is "not published": an older agent-browser-view answers "unknown command".
    return view_run("published", 3)[0] == 0


def state_dir():
    base = os.environ.get("OPS_STATE_DIR") or os.path.join(os.path.expanduser("~"), ".local", "state", "ops")
    return os.path.join(base, "browser-guard")


def thread_key(payload=None):
    """The key bin/browser-default writes its marker under: the T3 thread, else the Claude session."""
    key = os.environ.get("T3CODE_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    if not key and isinstance(payload, dict) and isinstance(payload.get("session_id"), str):
        key = payload["session_id"]
    return re.sub(r"[^A-Za-z0-9._-]", "_", key.strip())[:128]


def override_active(payload):
    key = thread_key(payload)
    if not key:
        return False
    try:
        age = time.time() - os.stat(os.path.join(state_dir(), key)).st_mtime
    except OSError:
        return False
    return age < TTL_SECONDS


# ---- the two entry points -----------------------------------------------------------------------------------

def override_command():
    path = os.path.normpath(os.path.join(HERE, "..", "bin", "browser-default"))
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if home != "/" and path.startswith(home + os.sep) else path


def decide(payload, conf_path):
    """0 allow (silent or with context on stdout), 2 block."""
    url = target_url(payload)
    if not url:
        return 0
    parsed = split_url(url)
    if parsed is None or is_local(parsed[0]):
        return 0
    host, path = parsed
    try:
        rules = load_conf(conf_path)
    except OSError as e:
        warn("cannot read %s (%s); allowing" % (conf_path, e.strerror or e))
        return 0
    rule = portal_rule(rules, host, path)
    if rule is None or override_active(payload) or not ext_live():
        return 0
    if view_published():
        short = url if len(url) <= 60 else url[:60] + "..."
        sys.stderr.write(DENY.format(rule=rule, url=short, cmd=override_command()) + "\n")
        return 2
    sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": CONTEXT}}) + "\n")
    return 0


def briefing_line():
    home = os.environ.get("AGENT_BROWSER_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share", "agent-browser")
    if not os.path.exists(view_command()) and not os.path.exists(os.path.join(HERE, "..", "bin", "agent-browser")):
        return ""  # this box has no agent browser tooling at all: nothing to say
    if ext_live():
        if view_run("published", 2)[0] == 0:
            rc, out = view_run("url", 1)
            addr = out.strip().splitlines()[0] if rc == 0 and out.strip() else "address unavailable, run agent-browser-view status"
            return "Chrome agent browser live · sign-ins go there (pkc) · view %s" % addr
        return "Chrome agent browser live · sign-ins go there (pkc) · no owner view (Tailscale opt-in)"
    if os.path.isdir(os.path.join(home, "node_modules", "playwright-core")):
        return "Chrome agent browser installed, not running (agent-browser start)"
    return "Chrome agent browser not installed (agent-browser install); built-in browser only"


def main(argv):
    if len(argv) > 1 and argv[1] == "briefing":
        line = briefing_line()
        if line:
            sys.stdout.write(" Browser: %s\n" % line)
        return 0
    conf = os.environ.get("BROWSER_GUARD_CONF") or os.path.join(HERE, "browser-guard.conf")
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
    except ValueError as e:
        warn("payload is not JSON (%s); allowing" % e)
        return 0
    if not isinstance(payload, dict):
        warn("payload is not a JSON object; allowing")
        return 0
    return decide(payload, conf)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
