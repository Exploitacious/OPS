#!/usr/bin/env bash
# session-briefing-browser-test.sh - behavior tests for the "Browser:" line in the boot
# briefing (session-briefing.sh browser_line, built by hooks/browser-guard.py briefing).
#
# Why pin it: the line is how a thread learns, before it is blocked, that sign-in and portal
# work goes to the Chrome agent browser, and which of four states the box is in. It must say
# the right one, print on a startup and on a resume (this hook has no resume short form, so a
# resume prints the full briefing), stay one line, stay fast, and never change the briefing's
# exit code.
#
# Cases: instance live with the owner's view published (address shown); live with no view;
# installed but not running; not installed; a resumed session; a view command that hangs
# (cut at 2 s, "no owner view"); a lane session (no line: the lane gate exits first); one line
# only; the helper's own time on the common case.
#
# Hermetic: HOME, OPS_DIR, CLAUDE_CONFIG_DIR, both cycle rundirs, OPS_STATE_DIR and
# AGENT_BROWSER_HOME are temp dirs, the ext socket is a throwaway listener in a temp
# XDG_RUNTIME_DIR, and the view command is a stub (BROWSER_GUARD_VIEW). No real browser,
# socket or view is touched.
#
# Carries the sandbox guard because session-briefing.sh writes and removes state files, as the
# other briefing suites do.
#
# Usage: session-briefing-browser-test.sh    (exit 0 all pass, 1 otherwise, 77 did not run)
# shellcheck disable=SC2016
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/../sandbox-guard.sh" && sandbox_guard || exit 97
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
REPO="$(cd "$HERE/../../.." && pwd -P)"
HOOK="$REPO/.claude-config/hooks/session-briefing.sh"
GUARD_PY="$REPO/.claude-config/hooks/browser-guard.py"
[ -f "$HOOK" ] || { echo "FAIL: $HOOK missing"; exit 1; }
[ -f "$GUARD_PY" ] || { echo "FAIL: $GUARD_PY missing"; exit 1; }
command -v jq >/dev/null || { echo "FAIL: jq required (the hook's own parser)"; exit 1; }
[ -x /usr/bin/python3 ] || { echo "session-briefing-browser-test: did not run: /usr/bin/python3 missing"; exit 77; }

T="$(mktemp -d)"
LISTENER=""
cleanup() { [ -z "$LISTENER" ] || kill "$LISTENER" 2>/dev/null; rm -rf "$T"; }
trap cleanup EXIT
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "PASS: $1"; }
bad() { fail=$((fail+1)); echo "FAIL: $1"; [ $# -gt 1 ] && printf '    %s\n' "$2"; }

mkdir -p "$T/home" "$T/ops" "$T/cfg" "$T/run" "$T/cycle" "$T/state" "$T/work" "$T/xdg" "$T/abhome" "$T/stubs"
chmod 700 "$T/xdg"
SOCK="$T/xdg/agent-browser-ext.sock"
[ "${#SOCK}" -lt 100 ] || { echo "session-briefing-browser-test: did not run: socket path too long ($SOCK)"; exit 77; }

cat > "$T/stubs/view-yes" <<'EOF'
#!/bin/sh
case "$1" in published) exit 0 ;; url) echo https://box.example.ts.net/; exit 0 ;; esac
exit 1
EOF
cat > "$T/stubs/view-no" <<'EOF'
#!/bin/sh
echo "unknown command" >&2
exit 1
EOF
cat > "$T/stubs/view-hang" <<'EOF'
#!/bin/sh
exec sleep 30
EOF
chmod +x "$T/stubs/"*

# A throwaway daemon: listens on the ext socket and drops every connection.
cat > "$T/listener.py" <<'EOF'
import os, socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.bind(sys.argv[1]); os.chmod(sys.argv[1], 0o600); s.listen(16)
sys.stdout.write("ready\n"); sys.stdout.flush()
while True:
    c, _ = s.accept(); c.close()
EOF
ext_up() {
  /usr/bin/python3 "$T/listener.py" "$SOCK" > "$T/listener.out" 2>&1 &
  LISTENER=$!
  local i
  for i in $(seq 1 50); do grep -q ready "$T/listener.out" 2>/dev/null && return 0; sleep 0.1; done
  echo "FAIL: the listener did not start"; exit 1
}
ext_down() { [ -z "$LISTENER" ] || kill "$LISTENER" 2>/dev/null; LISTENER=""; rm -f "$SOCK"; }

# brief [stdin payload] [VAR=value ...]: run the hook hermetically; output in $T/out, exit in $rc.
brief() {
  local payload="${1:-}"; [ $# -gt 0 ] && shift
  (cd "$T/work" && printf '%s' "$payload" | env -u OPS_CYCLE_RUNDIR -u CC_CYCLE_RUNDIR -u OPS_STATE_DIR -u TMUX -u HERDR_SESSION \
    -u T3CODE_THREAD_ID -u CLAUDE_CODE_SESSION_ID -u OPS_LANE_CLASS -u CODEX_USAGE \
    HOME="$T/home" OPS_DIR="$T/ops" CLAUDE_CONFIG_DIR="$T/cfg" LANE_CLASS_NO_DB=1 \
    CC_CYCLE_RUNDIR="$T/run" OPS_CYCLE_RUNDIR="$T/cycle" OPS_STATE_DIR="$T/state" \
    XDG_RUNTIME_DIR="$T/xdg" AGENT_BROWSER_HOME="$T/abhome" BROWSER_GUARD_VIEW="${VIEW:-$T/stubs/view-no}" \
    "$@" bash "$HOOK" >"$T/out" 2>"$T/err")
  rc=$?
}
line() { grep '^ Browser:' "$T/out"; }
nline() { grep -c '^ Browser:' "$T/out"; }
says() { # <label> <exact line>
  if [ "$rc" -eq 0 ] && [ "$(nline)" = 1 ] && [ "$(line)" = "$2" ]; then ok "$1"
  else bad "$1 (rc=$rc)" "got:  $(line || echo '<no Browser line>')"$'\n'"    want: $2"; fi
}
STARTUP='{"hook_event_name":"SessionStart","source":"startup","session_id":"sess-browser"}'

echo "session-briefing-browser-test:"

# not installed: no playwright-core under AGENT_BROWSER_HOME, no socket
brief "$STARTUP"
says "not installed: says how to install" " Browser: Chrome agent browser not installed (agent-browser install); built-in browser only"

mkdir -p "$T/abhome/node_modules/playwright-core"
brief "$STARTUP"
says "installed, not running: says how to start" " Browser: Chrome agent browser installed, not running (agent-browser start)"

ext_up
VIEW="$T/stubs/view-no" brief "$STARTUP"
says "live, no owner view: Tailscale opt-in" " Browser: Chrome agent browser live · sign-ins go there (pkc) · no owner view (Tailscale opt-in)"

VIEW="$T/stubs/view-yes" brief "$STARTUP"
says "live, view published: shows the address" " Browser: Chrome agent browser live · sign-ins go there (pkc) · view https://box.example.ts.net/"

start=$SECONDS
VIEW="$T/stubs/view-hang" brief "$STARTUP"
says "live, view command hangs: cut off, no owner view" " Browser: Chrome agent browser live · sign-ins go there (pkc) · no owner view (Tailscale opt-in)"
if [ $((SECONDS - start)) -lt 30 ]; then ok "a hung view command does not hold the briefing"; else bad "a hung view command held the briefing $((SECONDS - start)) s"; fi

# a resumed session prints the full briefing, with the line once
VIEW="$T/stubs/view-yes" brief '{"hook_event_name":"SessionStart","source":"resume","session_id":"sess-browser"}'
says "resume: the line is there, once" " Browser: Chrome agent browser live · sign-ins go there (pkc) · view https://box.example.ts.net/"

# a lane gets one line from the lane gate and nothing else, so no Browser line
VIEW="$T/stubs/view-yes" brief "$STARTUP" OPS_LANE_CLASS=t3-lane
if [ "$rc" -eq 0 ] && [ "$(nline)" = 0 ] && grep -q '^ Briefing: t3-lane session' "$T/out"; then ok "a lane session prints no Browser line"
else bad "a lane session printed a Browser line or no lane line (rc=$rc)" "$(head -3 "$T/out")"; fi

# the helper alone is fast on the common case (1 s)
t0=$(date +%s%N)
env XDG_RUNTIME_DIR="$T/xdg" AGENT_BROWSER_HOME="$T/abhome" BROWSER_GUARD_VIEW="$T/stubs/view-yes" /usr/bin/python3 -I "$GUARD_PY" briefing >/dev/null 2>&1
ms=$(( ($(date +%s%N) - t0) / 1000000 ))
if [ "$ms" -lt 1000 ]; then ok "the helper takes ${ms} ms on the common case"; else bad "the helper took ${ms} ms (budget 1000)"; fi

ext_down
echo "session-briefing-browser-test: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
