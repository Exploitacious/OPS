#!/usr/bin/env bash
# browser-guard.sh - PreToolUse guard that sends sign-in and portal work to the Chrome
# agent browser instead of T3's built-in browser. A thin wrapper: the decision is made
# by browser-guard.py (the rules, the box checks); this file owns the failure mode and
# the exit contract.
#
# Registered (settings.json, PreToolUse; Stage 1 in linuxploitacious) with the matcher on
# the next line, for the main thread and for lanes alike. Exit 0 allows. Exit 2 blocks with
# the reason on stderr, which names the command to run instead.
# SETTINGS_MATCHER: mcp__t3-code__preview_open|mcp__t3-code__preview_navigate
#
# WHY IT EXISTS (2026-12-09). The Chrome agent browser (`pkc`; bin/README.md, section
# agent-browser) holds the owner's saved sign-ins and lets them step in through a shared
# view. T3's built-in browser is headless-ish, has no saved sessions and no extensions, so a
# sign-in there stalls on a person who cannot reach it. In the private harness this template
# is ported from, a written rule to use Chrome first failed at least six times in two weeks,
# so this one blocks.
#
# WHEN IT BLOCKS. All three must hold: the URL matches browser-guard.conf (sign-in or portal
# work; a URL that matches nothing, a local address or a dev server never blocks), the
# Chrome agent browser's `ext` instance answers on its socket, and the owner's view is
# published (`agent-browser-view published` exits 0). With the instance live but no view the
# call is allowed and a note says so (the built-in browser is then the only way a person can
# step in). With no live instance it is allowed silently.
#
# OVERRIDE. The owner asks for the built-in browser in their own words, and the agent runs
# `browser-default builtin --words "<their exact words>"`: a marker for this T3 thread
# (T3CODE_THREAD_ID, else CLAUDE_CODE_SESSION_ID), good for 12 hours. `browser-default chrome`
# removes it. A marker never carries to another thread.
#
# THIS IS A DEFAULT, NOT A SECURITY BOUNDARY. It stops an agent that forgot the ruling; it
# does not stop one that is set on getting round it, and it must never get in the way of
# real work. So it FAILS OPEN: bad JSON, no Python, an unreadable conf, a helper crash or an
# unexpected exit status allows the call and writes one line to stderr. Removing it brings
# the six-times failure back: sign-ins opened in the built-in browser, where a person has
# no way to help.
#
# TURNING IT OFF. Remove its PreToolUse entry from settings.json, or empty browser-guard.conf
# (no pattern, nothing matches), or set BROWSER_GUARD=off in the session's environment.
set -uo pipefail
# Drain stdin on every early exit: a writer that finds the pipe closed gets SIGPIPE, and the
# harness would see that as a hook failure.
if [ "${BROWSER_GUARD:-on}" = "off" ]; then cat >/dev/null 2>&1; exit 0; fi

case "${BASH_SOURCE[0]}" in */*) HOOK_DIR="${BASH_SOURCE[0]%/*}" ;; *) HOOK_DIR=. ;; esac
HELPER="${BROWSER_GUARD_HELPER:-$HOOK_DIR/browser-guard.py}"

if [ ! -f "$HELPER" ]; then
  cat >/dev/null 2>&1
  echo "browser-guard: $HELPER is missing; allowing (fail open)." >&2
  exit 0
fi
# shellcheck source=hooklib.sh
. "$HOOK_DIR/hooklib.sh" 2>/dev/null || { cat >/dev/null 2>&1; echo "browser-guard: cannot load hooklib.sh; allowing (fail open)." >&2; exit 0; }
PY="$(hook_python 2>/dev/null)" || PY=""
if [ -z "$PY" ]; then
  cat >/dev/null 2>&1
  echo "browser-guard: no Python 3 on PATH; allowing (fail open)." >&2
  exit 0
fi

# stdout (the additionalContext envelope) passes through; stderr is the block reason or a
# fault line. The status decides which: 0 allow, 2 block, anything else is a fault.
{ ERR="$("$PY" -I "$HELPER" 2>&1 1>&3 3>&-)"; rc=$?; } 3>&1
case "$rc" in
  0) [ -z "$ERR" ] || printf '%s\n' "$ERR" >&2; exit 0 ;;
  2) printf '%s\n' "$ERR" >&2; exit 2 ;;
  *) echo "browser-guard: helper failed (status $rc); allowing (fail open)." >&2
     [ -z "$ERR" ] || printf '%s\n' "$ERR" | head -n 3 >&2
     exit 0 ;;
esac
