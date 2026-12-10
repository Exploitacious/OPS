"""The view page's API: what `agent-browser/view.html` reads and the few things the owner can do from it.

Run by `agent-browser-view run api` on a private unix socket that `tailscale serve` publishes under `api/` beside
the view. Every request passes the same device check as the view itself (view_auth.TailnetDevice). A request that
changes anything must also carry the header `X-View: 1`: a page on another site cannot send that header across
origins without a preflight this server never answers, so a link the owner clicks elsewhere cannot flip a switch.

  GET  state            pages with owners, asks, the driving switch, the view size, status lights, files waiting
  POST front   {id}     put the selected page on top
  POST hold    {on, minutes}
  POST dismiss {id}     clear an ask
  POST size    {w, h}   resize every page and the window, then restart the picture so it is cropped to match
  POST upload?name=     body = the file; saved under <files>/in for `pkc upload` or the browser's own file dialog
  GET  files/<name>     a file the browser downloaded (<files>/out)
"""

import json
import os
import re
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from uuid import UUID

import view_auth
import view_lights

DAEMON = os.environ["VIEW_DAEMON_SOCK"]
FILES = Path(os.environ.get("AGENT_BROWSER_FILES") or Path.home() / "agent-browser-files")
VNC_UNIT = os.environ.get("VIEW_VNC_UNIT", "agent-browser-vnc.service")
MAX_UPLOAD = 500 * 1024 * 1024
BLOCK_SIZE = 1 << 20
CHECK = view_auth.TailnetDevice(os.environ["VIEW_DEVICES"])


def daemon(cmd, *args, timeout=8):
    """One command to the browser daemon, in its own wire format. Returns its result string or raises."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        s.connect(DAEMON)
        s.sendall(json.dumps({"cmd": cmd, "args": [str(a) for a in args]}).encode())
        s.shutdown(socket.SHUT_WR)
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    reply = json.loads(data)
    if not reply.get("ok"):
        raise RuntimeError(reply.get("error") or "browser error")
    return reply["result"]


def safe_name(raw):
    name = os.path.basename(raw.replace("\\", "/")).strip()
    name = re.sub(r"[\x00-\x1f/]", "_", name).lstrip(".").encode()[:240].decode(errors="ignore")
    if not name:
        raise ValueError("bad file name")
    return name


def listing(folder):
    entries = []
    try:
        with os.scandir(FILES / folder) as directory:
            for entry in directory:
                if entry.name.startswith(".upload-") and folder == "in":
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue  # An upload finished or a download was moved during the listing.
                if stat.S_ISREG(info.st_mode):
                    entries.append((info.st_mtime, entry.name, info.st_size))
    except FileNotFoundError:
        return []
    return [{"name": n, "size": z, "at": int(t * 1000)} for t, n, z in sorted(entries, reverse=True)[:20]]


# ---- status lights: slow reads, refreshed in the background so a poll never waits on them ---------------------

LIGHTS = {}
def lights_loop():
    global LIGHTS
    while True:
        try:
            state = json.loads(daemon("state"))
            found = {}
            for probe in view_lights.PROBES:
                try:
                    found.update(probe(state, daemon) or {})
                except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                    found[probe.__name__] = {"level": "off", "text": f"{probe.__name__}: not readable ({str(exc)[:80]})"}
            LIGHTS = found
        except (OSError, ValueError, RuntimeError) as exc:
            LIGHTS = {"status": {"level": "off", "text": f"Status lights unavailable ({str(exc)[:80]})"}}
        time.sleep(6)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def address_string(self):
        return "view"

    def reply_headers(self, code, length, kind, extra=()):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            self.send_header("Connection", "close")
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()

    def reply(self, code, body):
        body = json.dumps(body).encode()
        self.reply_headers(code, len(body), "application/json")
        self.wfile.write(body)

    def download(self, name):
        if not name or name in (".", "..") or "/" in name or "\x00" in name:
            raise FileNotFoundError(name)
        # Browser filenames are already basenames. Open the listed name exactly and never follow a symlink.
        fd = os.open(FILES / "out" / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise FileNotFoundError(name)
            left = info.st_size
            try:
                self.reply_headers(200, left, "application/octet-stream",
                                   [("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(name))])
                while left:
                    chunk = handle.read(min(left, BLOCK_SIZE))
                    if not chunk:
                        raise OSError("download changed while it was being sent")
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except OSError as exc:
                # Headers are already committed. A short response must fail at the client.
                self.close_connection = True
                print(f"view download: {exc}", file=sys.stderr, flush=True)

    def upload(self, name, length):
        folder = FILES / "in"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Publish the completed file once, without replacing a file completed by another request.
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".upload-") as pending:
            left = length
            while left:
                chunk = self.rfile.read(min(left, BLOCK_SIZE))
                if not chunk:
                    raise ValueError("upload ended early")
                pending.write(chunk)
                left -= len(chunk)
            pending.flush()
            target, n = folder / name, 0
            while True:
                try:
                    os.link(pending.name, target)
                    return target
                except FileExistsError:
                    n += 1
                    stem, dot, ext = name.rpartition(".")
                    target = folder / (f"{stem}-{n}.{ext}" if dot else f"{name}-{n}")

    def admitted(self, write):
        if view_auth.cross_site(self.headers):
            self.reply(403, {"error": "Not allowed: cross-site request"})
            return False
        ok, detail = CHECK.decide(self.headers.get("X-Forwarded-For"))
        if not ok:
            self.reply(403, {"error": f"Not allowed: {detail}"})
            return False
        if write and self.headers.get("X-View") != "1":
            self.reply(403, {"error": "missing X-View header"})
            return False
        return True

    def route(self):
        parsed = urllib.parse.urlsplit(self.path)
        return parsed.path.strip("/").removeprefix("api/"), urllib.parse.parse_qs(parsed.query)

    def do_GET(self):
        if not self.admitted(False):
            return
        try:
            path, _ = self.route()
            if path == "state":
                state = json.loads(daemon("state"))
                state.update(lights=LIGHTS, files={"in": listing("in"), "out": listing("out"), "folder": str(FILES)}, now=int(time.time() * 1000))
                return self.reply(200, state)
            if path.startswith("files/"):
                return self.download(urllib.parse.unquote(path[6:]))
            self.reply(404, {"error": "not found"})
        except FileNotFoundError:
            self.reply(404, {"error": "no such file"})
        except (OSError, ValueError, RuntimeError) as exc:
            self.reply(502, {"error": str(exc)[:200]})

    def do_POST(self):
        # A rejected POST can leave an unread body. Do not reuse its connection for another request.
        self.close_connection = True
        if not self.admitted(True):
            return
        try:
            path, query = self.route()
            lengths = self.headers.get_all("Content-Length") or []
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]) or self.headers.get("Transfer-Encoding"):
                return self.reply(400, {"error": "expected one Content-Length"})
            length = int(lengths[0])
            if path == "upload":
                if not 0 < length <= MAX_UPLOAD:
                    return self.reply(413, {"error": "a file must be between 1 byte and 500 MB"})
                name = safe_name((query.get("name") or [""])[0])
                target = self.upload(name, length)
                return self.reply(200, {"saved": str(target), "name": target.name})
            if length > 4096:
                return self.reply(413, {"error": "control requests must be at most 4096 bytes"})
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError("request ended early")
            body = json.loads(data)
            if not isinstance(body, dict):
                raise TypeError("expected a JSON object")
            if path == "front":
                return self.reply(200, {"url": daemon("front", UUID(str(body["id"])))})
            if path == "hold":
                if not isinstance(body["on"], bool):
                    raise ValueError("on must be true or false")
                args = ("on", int(body.get("minutes") or 10)) if body["on"] else ("off",)
                return self.reply(200, json.loads(daemon("hold", *args)))
            if path == "dismiss":
                daemon("dismiss", int(body["id"]))
                return self.reply(200, {"ok": True})
            if path == "size":
                result = json.loads(daemon("viewsize", int(body["w"]), int(body["h"]), timeout=20))
                # The VNC part crops the picture to the browser window when it starts; the page reconnects by itself.
                subprocess.run(["systemctl", "--user", "--no-block", "restart", VNC_UNIT], check=True, capture_output=True, timeout=15)
                return self.reply(200, result)
            self.reply(404, {"error": "not found"})
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            self.reply(400, {"error": f"bad request: {str(exc)[:120]}"})
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self.reply(502, {"error": str(exc)[:200]})


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        request, _ = super().get_request()
        request.settimeout(30)  # An abandoned file transfer must give back its worker and partial upload.
        return request, ("view", 0)


def main():
    path = sys.argv[1]
    os.umask(0o077)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    threading.Thread(target=lights_loop, daemon=True).start()
    with Server(path, Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
