"""Who may open the agent browser view: named tailnet devices, nothing else.

websockify loads `TailnetDevice` as its auth plugin (`agent-browser-view run web`). The view sits behind
`tailscale serve`, which replaces any client-sent X-Forwarded-For with the caller's tailnet address (measured
2026-12-04 with a forged header from this box and from another one). The plugin asks the local tailscaled who owns
that address and admits the request only when the device's stable node ID is in the allow file.

Why a device list and not the Tailscale login: every box the owner signed in to carries his login, including
boxes that run agents, so the login alone would admit any process on those. Why the stable ID and not the name:
a device can be renamed into a name that was freed.

The view's socket is mode 600 under a private directory, so the only peers are tailscaled and this user's own
processes. A process of this user can forge the header, and that is not a boundary: it can already drive the
browser through the daemon's socket.
"""

import ipaddress
import json
import subprocess
import sys
import time

TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
CACHE_SECONDS = 30


def read_allowed(path):
    """Allow file: one device per line, `<stable node id> <name>`; # starts a comment. Missing file admits nobody."""
    allowed = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                fields = line.split("#", 1)[0].split()
                if fields:
                    allowed[fields[0]] = fields[1] if len(fields) > 1 else fields[0]
    except FileNotFoundError:
        pass
    return allowed


def whois(address):
    """The tailnet node behind an address, or None when tailscaled does not know it. A failed lookup raises."""
    result = subprocess.run(["tailscale", "whois", "--json", address], capture_output=True, text=True, timeout=5)
    if result.returncode:
        if "peer not found" in result.stderr:
            return None
        raise RuntimeError(f"tailscale whois failed: {result.stderr.strip()[:200]}")
    return json.loads(result.stdout)["Node"]


def cross_site(headers):
    """True when a browser sent this request from a page of another site.

    The device check alone is not enough: any site open in the owner's own browser rides on that device, and a
    WebSocket has no same-origin rule, so such a page could otherwise open the stream and drive the browser.
    Browsers put the page's origin on every WebSocket and cross-site request; it must be the address the view was
    opened at. A request with no Origin is not from another site's page (a plain navigation, curl).
    """
    origin = headers.get("Origin")
    if not origin:
        return False
    host = (headers.get("X-Forwarded-Host") or headers.get("Host") or "").lower()
    return not host or origin.lower().split("://", 1)[-1] != host


class TailnetDevice:
    def __init__(self, src=None):
        if not src:
            raise ValueError("TailnetDevice needs the allow file as --auth-source")
        self.path = src
        self.cache = {}

    def decide(self, forwarded):
        """(admitted, device name or reason) for one X-Forwarded-For value."""
        if not forwarded or "," in forwarded:
            return False, "no single forwarded address (the view is reached through tailscale serve only)"
        try:
            address = ipaddress.ip_address(forwarded.strip())
        except ValueError:
            return False, "forwarded address is not an IP address"
        if not any(address in net for net in TAILNET):
            return False, f"{address} is not a tailnet address"
        try:
            node = whois(str(address))
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
            return False, f"could not identify {address}: {exc}"
        if node is None:
            return False, f"{address} is not a device on this tailnet"
        name = (node.get("ComputedName") or node.get("Name") or "?").split(".")[0]
        if node.get("Tags"):
            return False, f"{name} is a tagged device"
        if node.get("StableID") not in read_allowed(self.path):
            return False, f"{name} is not in the allow list (agent-browser-view allow {name})"
        return True, name

    def authenticate(self, headers, target_host, target_port):
        if cross_site(headers):
            print(f"view: refused a request from another site ({str(headers.get('Origin'))[:80]})", file=sys.stderr, flush=True)
            from websockify.auth_plugins import AuthenticationError
            raise AuthenticationError(response_code=403, response_msg="Not allowed: cross-site request")
        forwarded = headers.get("X-Forwarded-For")
        now = time.monotonic()
        hit = self.cache.get(forwarded)
        if hit and now - hit[0] < CACHE_SECONDS:
            admitted, detail = hit[1], hit[2]
        else:
            admitted, detail = self.decide(forwarded)
            if len(self.cache) > 256:
                self.cache.clear()
            self.cache[forwarded] = (now, admitted, detail)
            # One line per decision, not per file: this is the record of who opened the view.
            print(f"view: {'admitted' if admitted else 'refused'} {detail}", file=sys.stderr, flush=True)
        if not admitted:
            # Imported here so the view command can read the allow file on a Python without websockify.
            from websockify.auth_plugins import AuthenticationError
            raise AuthenticationError(response_code=403, response_msg=f"Not allowed: {detail}")
