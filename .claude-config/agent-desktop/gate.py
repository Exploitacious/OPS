"""The door of the shared desktop: which devices may open it, and which of TailRemote's addresses they may use.

`tailscale serve` hands every request to this process on a private unix socket. An admitted request goes on to
TailRemote through /run/adesk-relay.sock. TailRemote trusts only a loopback caller owned by root (it expects
tailscaled), so a stock `systemd-socket-proxyd` running as root without capabilities carries the bytes; nothing we
wrote runs as root. The two ways not taken: TailRemote's local key with --allow-local switches off its tailnet-only
video filter and puts its direct-mode token in the page, and a root gate without capabilities cannot read the device
list in the owner's home.

Devices: the shared browser's list and check (agent-browser/view_auth.py), so one `allow` or `deny` covers both.

What the person does over HTTP (a file drop, a paste, a screen change) never reaches TailRemote's input timer, and a
drop ends with TailRemote moving the pointer and pressing Ctrl+V. So the gate stamps PERSON for as long as such a
request is open, stalled or not, and once more when it ends. `adesk` holds agents off while that stamp is fresh.
"""

import http.client
import os
import re
import socket
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE.parent / "agent-browser"))
import view_auth  # noqa: E402

RELAY = os.environ.get("ADESK_RELAY", "/run/adesk-relay.sock")
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
DEVICES = os.environ.get("AGENT_BROWSER_VIEW_DEVICES") or str(CONFIG / "agent-browser/view-devices")
TIMEOUT = float(os.environ.get("ADESK_GATE_TIMEOUT", "60"))
BLOCK = 1 << 16
CACHE_SECONDS = 10

# Everything the viewer page needs. Not here, so refused: update/install (runs sudo on this box), wake, direct (opens a
# port on every interface), peers, unlock, auth, and whatever a later version adds.
ROUTES = [(methods.split(), re.compile(pattern)) for methods, pattern in (
    ("GET", r"/"),
    ("GET", r"/index\.html"),
    ("GET", r"/display/[^/]+"),
    ("GET", r"/[A-Za-z0-9_-]+\.(js|css|svg|png|ico|webmanifest)"),
    ("GET", r"/api/(device|status)"),
    ("GET POST", r"/api/control-state"),
    ("POST", r"/api/offer"),
    ("GET POST DELETE", r"/api/sessions/[^/]+(/(stats|audio|stream|display))?"),
    ("GET POST", r"/api/displays"),
    ("GET POST DELETE", r"/api/displays/[^/]+(/modes?)?"),
    ("GET POST", r"/api/clipboard"),
    ("GET POST DELETE", r"/api/drop-target"),
    ("POST", r"/api/files/upload"),
    ("GET", r"/api/files/download"),
)]
# Requests that act on the desktop by themselves.
ACTS = re.compile(r"/api/(clipboard|drop-target|files/upload|displays(/.*)?)")
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"}


def routed(method, path):
    return any(method in methods and pattern.fullmatch(path) for methods, pattern in ROUTES)


class Person:
    """Keeps PERSON fresh while any acting request is open, so a stalled upload still counts as them."""

    def __init__(self, stamp):
        self.stamp, self.open, self.lock = Path(stamp), 0, threading.Lock()
        threading.Thread(target=self.beat, daemon=True).start()

    def touch(self):
        self.stamp.touch(mode=0o600)

    def beat(self):
        while True:
            time.sleep(1)
            with self.lock:
                if self.open:
                    self.touch()

    def __enter__(self):
        with self.lock:
            self.open += 1
            self.touch()

    def __exit__(self, *_):
        with self.lock:
            self.open -= 1
            self.touch()


class Relay(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(RELAY)


class Gate(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = TIMEOUT  # an abandoned transfer gives its worker back
    check = None
    person = None
    seen = {}

    def log_message(self, fmt, *args):
        pass

    def address_string(self):
        return "gate"

    def refuse(self, code, why):
        body = why.encode()
        self.close_connection = True  # the request may carry a body nobody will read
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def admitted(self):
        if view_auth.cross_site(self.headers):
            return False, "cross-site request"
        forwarded = self.headers.get_all("X-Forwarded-For") or [""]
        key, now = ",".join(forwarded), time.monotonic()
        hit = self.seen.get(key)
        if hit and hit[1][0] and now - hit[0] < CACHE_SECONDS:  # a refusal is not kept, so `allow` works at once
            return hit[1]
        verdict = self.check.decide(key)
        if len(self.seen) > 256:
            self.seen.clear()
        if not hit or hit[1] != verdict:
            print(f"desktop: {'admitted' if verdict[0] else 'refused'} {verdict[1]}", file=sys.stderr, flush=True)
        self.seen[key] = (now, verdict)
        return verdict

    def body_length(self):
        lengths = self.headers.get_all("Content-Length") or ["0"]
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,15}", lengths[0]) or self.headers.get("Transfer-Encoding"):
            raise ValueError("expected one Content-Length")
        return int(lengths[0])

    def handle_request(self):
        ok, why = self.admitted()
        if not ok:
            return self.refuse(403, f"Not allowed: {why}")
        path = self.path.split("?", 1)[0]
        if not routed(self.command, path):
            print(f"desktop: blocked {self.command} {path[:80]!r}", file=sys.stderr, flush=True)
            return self.refuse(403, "Not available through the shared desktop.")
        try:
            length = self.body_length()
        except ValueError as exc:
            return self.refuse(400, str(exc))
        if self.command != "GET" and ACTS.fullmatch(path):
            with self.person:
                return self.relay(length)
        return self.relay(length)

    do_GET = do_POST = do_DELETE = handle_request

    def relay(self, length):
        upstream, started = Relay("desktop", timeout=TIMEOUT), False
        try:
            upstream.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            # For a unix-socket target Serve puts the address the viewer opened in X-Forwarded-Host and something else in
            # Host. TailRemote compares Host and Origin with its own tailnet address, so give it the real one.
            upstream.putheader("Host", self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "")
            for name, value in self.headers.items():
                if name.lower() not in HOP and name.lower() not in ("content-length", "host"):
                    upstream.putheader(name, value)
            if length or self.command != "GET":
                upstream.putheader("Content-Length", str(length))
            upstream.endheaders()
            while length:
                chunk = self.rfile.read1(min(length, BLOCK))
                if not chunk:
                    raise OSError("the viewer went away during an upload")
                upstream.send(chunk)
                length -= len(chunk)
            reply = upstream.getresponse()
            started = True
            self.send_response_only(reply.status, reply.reason)
            for name, value in reply.getheaders():
                if name.lower() not in HOP and name.lower() != "content-length":
                    self.send_header(name, value)
            sized = reply.length is not None
            if sized:
                self.send_header("Content-Length", str(reply.length))
            else:
                self.close_connection = True
                self.send_header("Connection", "close")
            self.end_headers()
            while chunk := reply.read1(BLOCK):
                self.wfile.write(chunk)
        except (OSError, http.client.HTTPException) as exc:
            self.close_connection = True
            print(f"desktop: {self.command} {self.path.split('?', 1)[0][:80]}: {str(exc)[:120]}", file=sys.stderr, flush=True)
            if not started:
                self.refuse(502, "The desktop is not answering. It restarts by itself; try again in a few seconds.")
        finally:
            upstream.close()


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 64

    def get_request(self):
        request, _ = super().get_request()
        return request, ("gate", 0)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if not isinstance(exc, (ConnectionError, TimeoutError)):  # a viewer that closed its tab is not news
            print(f"desktop: {type(exc).__name__}: {str(exc)[:160]}", file=sys.stderr, flush=True)


def serve(sock, person):
    os.umask(0o077)
    Path(sock).unlink(missing_ok=True)
    Gate.check = view_auth.TailnetDevice(DEVICES)
    Gate.person = Person(person)
    return Server(sock, Gate)


if __name__ == "__main__":
    with serve(sys.argv[1], sys.argv[2]) as server:
        server.serve_forever()
