"""The desktop's bar, run by swaybar: who has the turn, what an agent needs, and the owner's "I'm driving" button.

swaybar shows each thread's workspace as a tab beside this. Speaks the i3bar protocol: JSON blocks out, clicks in.
Prints only on a change, because every print redraws the screen and a redraw costs an encoded frame.
"""

import importlib.machinery
import importlib.util
import json
import select
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
_path = str(Path(__file__).resolve().parent.parent / "bin/adesk")
_spec = importlib.util.spec_from_loader("adesk", importlib.machinery.SourceFileLoader("adesk", _path))
adesk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(adesk)


def escaped(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


GREY, BLUE, RED, GREEN, YELLOW = "#3a4150", "#3a6ea5", "#d9534f", "#3d8b5f", "#f2c14e"
MENU = (("terminal", "Terminal"), ("files", "Files"), ("browser", "Browser"), ("close", "Close window"))


def button(name, text, colour, instance=""):
    return {"name": name, "instance": instance, "full_text": f"   {escaped(text)}   ", "background": colour, "color": "#ffffff"}


def blocks(menu=False):
    out, held = [], adesk.load("turn")
    asks = sorted((a["at"], who, a) for who, a in adesk.load("asks").items() if not a["done"])
    for _, who, ask in asks[:2]:  # the oldest first; two fit beside the tabs
        text = ask["text"] if len(asks) == 1 else ask["text"][:45].rstrip() + ("..." if len(ask["text"]) > 45 else "")
        out.append({"name": "ask", "instance": who, "full_text": f"  {escaped(ask['tab'])} needs you: {escaped(text)}  ",
                    "background": YELLOW, "color": "#1b1e24"})
        out.append(button("done", "Done", GREEN, who))
    if len(asks) > 2:
        out.append({"name": "more", "full_text": f"  and {len(asks) - 2} more  ", "color": YELLOW})
    try:
        watching, ago = adesk.viewer()
        with adesk.lock():
            driving = bool(adesk.hold(ago))
    except Exception as exc:  # noqa: BLE001 - the bar must outlive anything it reports on, so it shows the reason
        watching, driving = True, bool(adesk.load("hold"))
        out.append({"name": "error", "full_text": f"  agents are held off: {escaped(str(exc)[:70])}  ", "color": "#f28b82"})
    if held and held["until"] > time.time() and not driving and not asks:
        out.append({"name": "turn", "full_text": f"  {escaped(adesk.title(held['thread']))} is working  ", "color": "#8ab4f8"})
    if menu:
        out += [button("open", label, BLUE, kind) for kind, label in MENU]
    out.append(button("menu", "Less" if menu else "Menu", GREY))
    out.append(button("drive", "Hand back" if driving else "I'm driving", RED if driving else GREY))
    for block in out:
        block.update(markup="pango", separator=False, separator_block_width=8)
    return out, watching


def clicked(event, menu):
    """Act on a tap; returns whether the menu is open after it."""
    name, instance = event.get("name"), event.get("instance") or ""
    if name == "menu":
        return not menu
    if name == "drive":
        adesk.cmd_hold(["off" if adesk.load("hold") else "on"])
    elif name == "ask" and (ask := adesk.load("asks").get(instance)):
        adesk.sway("workspace", adesk.quoted(ask["tab"]))
    elif name == "done":
        adesk.cmd_answered([instance])
    elif name == "open":
        adesk.cmd_open([instance])
        return False
    return menu


def main():
    print('{"version":1,"click_events":true}\n[', flush=True)
    shown, menu = None, False
    while True:
        now, watching = blocks(menu)
        if now != shown:
            print(json.dumps(now) + ",", flush=True)
            shown = now
        if select.select([sys.stdin], [], [], 1 if watching else 3)[0]:
            line = sys.stdin.readline()
            if not line:
                return
            line = line.strip().lstrip(",")
            if line.startswith("{"):
                try:
                    menu = clicked(json.loads(line), menu)
                except (OSError, ValueError, KeyError, RuntimeError, adesk.subprocess.SubprocessError) as exc:
                    print(f"bar: {exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
