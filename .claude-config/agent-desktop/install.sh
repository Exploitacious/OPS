#!/usr/bin/env bash
# `adesk install`: put the shared desktop on this box, or bring it up to date. Safe to run again. Asks for sudo.
set -euo pipefail
SRC="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}"
RUNTIME="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export XDG_RUNTIME_DIR="$RUNTIME"
UNITS="$CONFIG/systemd/user"
say() { printf 'adesk install: %s\n' "$1"; }
fill() { sed -e "s|@SRC@|$SRC|g" -e "s|@CONFIG@|$CONFIG/agent-desktop|g" -e "s|@USER@|$(id -un)|g" -e "s|@HOME@|$HOME|g" "$1"; }
[ "$(uname -m)" = x86_64 ] || { say "the package is built for x86_64 only"; exit 1; }
[ "$SRC" = "${SRC#*/worktrees/}" ] || [ "${ADESK_FROM_WORKTREE:-0}" = 1 ] || { say "run it from the main checkout, not a worktree: the services keep this path"; exit 1; }

# 1. Packages. TailRemote is ours (tailremote/build.sh), held so apt never swaps in another.
need=()
for p in sway swaybg foot grim wtype wf-recorder thunar wl-clipboard xwayland ffmpeg curl dbus-daemon fonts-dejavu-core iproute2; do
  dpkg-query -W -f '${Status}' "$p" 2>/dev/null | grep -q 'ok installed' || need+=("$p")
done
x264=1; ! dpkg-query -W -f '${Status}\n' 'libx264-16[45]' 2>/dev/null | grep -q 'ok installed' || x264=0
if [ ${#need[@]} -gt 0 ] || [ $x264 = 1 ]; then
  sudo apt-get update -qq || say "apt-get update failed; going on with the package lists it has"
  if [ $x264 = 1 ]; then  # 165 on Ubuntu 26.04, 164 on Debian 13; known only once the lists are there
    p="$(apt-cache search --names-only '^libx264-16[45]$' | sort -r | awk 'NR == 1 {print $1}')"
    [ -n "$p" ] || { say "no libx264-164 or libx264-165 in this system's packages"; exit 1; }
    need+=("$p")
  fi
  say "apt: ${need[*]}"
  sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y -qq --no-install-recommends "${need[@]}" >/dev/null
fi
(cd "$SRC/tailremote" && sha256sum --quiet -c package.sha256)
deb="$(echo "$SRC"/tailremote/tailremote_*.deb)"
want="$(dpkg-deb -f "$deb" Version)"
renew=0  # TailRemote must start again, which ends a viewer's session, so only when its program or its settings changed
if [ "$(dpkg-query -W -f '${Version}' tailremote 2>/dev/null || true)" != "$want" ]; then
  say "tailremote $want"
  sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y -qq --no-install-recommends --allow-downgrades --allow-change-held-packages "$deb" >/dev/null
  renew=1
fi
sudo apt-mark hold tailremote >/dev/null

# 2. This box's size: a quarter of the cores (2 to 8), a quarter of the memory (3 to 16 GB), 30 Hz on a small box.
cores="$(nproc)"; quota=$((cores / 4)); [ $quota -ge 2 ] || quota=2; [ $quota -le 8 ] || quota=8
mem=$(($(awk '/^MemTotal/{print $2}' /proc/meminfo) / 1048576 / 4)); [ $mem -ge 3 ] || mem=3; [ $mem -le 16 ] || mem=16
rate=60; [ "$cores" -gt 8 ] || rate=30
mkdir -p "$CONFIG/agent-desktop" "$UNITS/tailremote-host.service.d"
echo "output HEADLESS-1 mode 1600x1000@${rate}Hz scale 1" > "$CONFIG/agent-desktop/box.conf"
# The swap limit too: without it a browser at MemoryMax carries on in swap and slows the whole box instead of ending.
printf '# Written by adesk install: the most the desktop and every program on it may use together.\n[Slice]\nCPUQuota=%d00%%\nMemoryMax=%dG\nMemorySwapMax=2G\n' "$quota" "$mem" > "$UNITS/agent-desktop.slice"
fill "$SRC/sway.conf" > "$CONFIG/agent-desktop/sway.conf"
for u in agent-desktop.service adesk-gate.service; do fill "$SRC/../systemd/$u" > "$UNITS/$u"; done
dropin="$UNITS/tailremote-host.service.d/agent-desktop.conf"
fill "$SRC/../systemd/tailremote-host-agent-desktop.conf" | cmp -s - "$dropin" || renew=1
fill "$SRC/../systemd/tailremote-host-agent-desktop.conf" > "$dropin"

# 3. The root side: a relay with no powers, and Chrome's sandbox rule.
root() { local t; t="$(mktemp)"; fill "$1" > "$t"; sudo cmp -s "$t" "$2" || { sudo install -m 644 "$t" "$2"; changed=1; }; rm -f "$t"; }
if [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)" = 1 ]; then  # Ubuntu
  changed=0; root "$SRC/system/agent-desktop-chrome" /etc/apparmor.d/agent-desktop-chrome
  [ $changed = 0 ] || sudo apparmor_parser -r /etc/apparmor.d/agent-desktop-chrome
fi
changed=0
for u in adesk-relay.socket adesk-relay.service; do root "$SRC/system/$u" "/etc/systemd/system/$u"; done
[ $changed = 0 ] || { sudo systemctl daemon-reload; sudo systemctl stop adesk-relay.service adesk-relay.socket 2>/dev/null || true; }
sudo systemctl enable -q --now adesk-relay.socket

# 4. Start what is down. A running desktop is left alone: a restart closes every program on it.
systemctl --user daemon-reload
systemctl --user enable -q agent-desktop.service
was_up=0; ! systemctl --user is-active -q agent-desktop.service || was_up=1
systemctl --user start agent-desktop.service
# A reload brings in a new bar and Sway config and keeps every window.
[ $was_up = 0 ] || swaymsg -q -s "$RUNTIME/adesk/sway.sock" reload || say "Sway did not reload; the new bar shows after its next start"
systemctl --user restart adesk-gate.service
systemctl --user unmask -q --runtime tailremote-host.service
# Only here, after daemon-reload: agent-desktop.service starts a stopped TailRemote again at once, with the settings it knows.
if [ $renew = 1 ]; then systemctl --user restart tailremote-host.service; else systemctl --user start tailremote-host.service; fi
for _ in 1 2 3 4 5 6 7 8 9 10; do "$SRC/../bin/adesk" running >/dev/null 2>&1 && break; sleep 0.5; done

# 5. Nothing of it may listen beyond this box itself. TailRemote's own defaults would (tailremote/build.sh): a port on every
# interface, and mDNS. Other UDP sockets are a watching owner's video, which TailRemote keeps to the tailnet.
sleep 1  # it opens its sockets one after another
pid="$(systemctl --user show tailremote-host.service -p MainPID --value)"
sockets="$(ss -H -lntup)"  # on its own, so a failed look ends the install instead of passing as "nothing found"
wide="$(grep "pid=$pid," <<< "$sockets" | awk '{print $1 "/" $5}' | grep -v '/127\.0\.0\.1:' | grep -E '^tcp|:5353$' || true)"
[ -z "$wide" ] || { systemctl --user mask -q --runtime --now tailremote-host.service; say "TailRemote listened on $wide, so it is switched off (until the next install)"; exit 1; }
"$SRC/../bin/adesk" status || true  # not published is a fine state: that is the owner's choice (adesk publish)
"$SRC/../bin/adesk" running
