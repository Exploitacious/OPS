"""Status lights for the view page: slow, read-only looks at the browser that save the owner a round trip.

Each probe takes the daemon's `state` and a `daemon(cmd, *args)` caller and returns {key: {"level", "text"}} for
what it found, or nothing. `view_api.py` runs them in the background every few seconds. They read only the page
on top and pages a thread has asked the owner about, because reading a page's whole tree is not cheap.

What they are built on (measured 2026-12-04 with one password manager extension): such an extension can draw its
passkey dialog inside a closed shadow root that selectors cannot reach but the daemon's `peek` reads ("Create a
Passkey", "Use Different Passkey"); when it is locked it can open its own page at
chrome-extension://<id>/...#/...master-password...; and a Microsoft sign-in page names the accounts it offers in
plain text. Which password manager a box runs is its owner's choice, so the patterns below are wording, not one
product's page names.
"""

import json
import re

PASSKEY = re.compile(r"Create a Passkey|Log in with (a )?passkey|Use Different Passkey|Choose a passkey", re.I)
MASTER = re.compile(r"master password", re.I)
LOCK_PAGE = re.compile(r"^chrome-extension://[a-p]{32}/.*(master-password|unlock|locked|sign-?in|login)", re.I)
MICROSOFT = re.compile(r"^https://login\.(microsoftonline\.com|microsoft\.com|live\.com|windows\.net)/", re.I)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def name(page):
    return page.get("tab") or ("the shared tab" if page.get("tab") == "" else "an unowned tab")


def watched(state):
    asking = {ask["tab"] for ask in state.get("asks", [])}
    return [p for p in state.get("pages", []) if p.get("front") or p.get("tab") in asking]


def password_manager_locked(state, daemon):
    for page in state.get("pages", []):
        if LOCK_PAGE.search(page.get("url", "")):
            return {"password_manager": {"level": "warn", "text": "The password manager is locked: it wants your master password"}}
    return {}


def page_prompts(state, daemon):
    found = {}
    for page in watched(state):
        if not page.get("url", "").startswith("http"):
            continue
        try:
            seen = json.loads(daemon("peek", page["id"]))
        except RuntimeError as exc:
            found["page_prompts"] = {"level": "off", "text": f"Could not read {name(page)} ({str(exc)[:80]})"}
            continue  # An agent closing or navigating one tab must not hide other prompts.
        if seen.get("url", "")[:300] != page["url"]:  # state shortens the URL for display
            continue  # the page moved on between the two reads
        deep = seen.get("deep", "")
        if MASTER.search(deep):
            found["password_manager"] = {"level": "warn", "text": f"The password manager wants your master password on {name(page)}"}
        elif PASSKEY.search(deep):
            found["passkey"] = {"level": "warn", "text": f"Passkey prompt waiting on {name(page)}"}
        if MICROSOFT.search(page["url"]):
            emails = list(dict.fromkeys(EMAIL.findall(seen.get("text", ""))))[:3]
            if emails:
                found["microsoft"] = {"level": "warn" if len(emails) > 1 else "ok",
                                      "text": f"Microsoft sign-in on {name(page)} shows: {', '.join(emails)}"}
    return found


PROBES = [password_manager_locked, page_prompts]
