#!/usr/bin/env bash
# deploy-bin-links-test.sh: runnable test suite for link_bin_command in
# .claude-config/deploy.sh (step 12: the agent browser's commands in ~/.local/bin).
#
# The function is extracted from the REAL deploy.sh and eval'd here with a
# throwaway HOME and a fixture checkout; the test never runs deploy.sh.
#
#   - links a missing command to the checkout's script; a rerun reports
#     "Already linked" and changes nothing (idempotent)
#   - leaves an owner's regular file, an owner's link to another script and a
#     dangling link at the path alone, with a warning (the template adds and
#     never takes away)
#   - a missing or non-executable script is a recorded deploy failure
#     (bin-links), never a silent skip
#   - warns when ~/.local/bin is not on PATH
#   - deploy.sh links exactly agent-browser, pkc, agent-browser-view and adesk, on Linux
#
# Run:  bash ~/OPS/.claude-config/bin/tests/deploy-bin-links-test.sh (inside sandbox-run)
# Exit: 0 = all pass; non-zero on first failure.
set -uo pipefail

. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/../sandbox-guard.sh" && sandbox_guard || exit 97
DEPLOY="$(cd "$(dirname "$0")/../.." && pwd)/deploy.sh"
[ -f "$DEPLOY" ] || { echo "FAIL: deploy.sh missing at $DEPLOY" >&2; exit 1; }

TDIR="$(mktemp -d "${TMPDIR:-/tmp}/deploy-bin-links-test.XXXXXX")"
trap 'rm -rf "$TDIR"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { echo "PASS: $*"; }

# extract_fn <name>: the function from its `name() {` line through the first
# column-0 `}`. Fails loudly if absent, so a rename breaks this test instead of
# testing nothing.
extract_fn() {
  local body
  body="$(awk -v start="$1() {" '$0 == start { p = 1 } p { print } p && $0 == "}" { exit }' "$DEPLOY")"
  [ -n "$body" ] || fail "function $1 not found in $DEPLOY"
  printf '%s\n' "$body"
}

LOG="$TDIR/log"
msg_ok()     { echo "OK $*"   >> "$LOG"; }
msg_action() { echo "ACT $*"  >> "$LOG"; }
msg_warn()   { echo "WARN $*" >> "$LOG"; }
msg_bad()    { echo "BAD $*"  >> "$LOG"; }
code="$(extract_fn link_bin_command)" || exit 1
eval "$code"

CONFIG_DIR="$TDIR/checkout/.claude-config"
mkdir -p "$CONFIG_DIR/bin" "$TDIR/elsewhere"
for n in agent-browser pkc agent-browser-view other; do
  printf '#!/bin/sh\necho %s\n' "$n" > "$CONFIG_DIR/bin/$n"; chmod 755 "$CONFIG_DIR/bin/$n"
done
printf '#!/bin/sh\necho mine\n' > "$TDIR/elsewhere/pkc"; chmod 755 "$TDIR/elsewhere/pkc"
HOME="$TDIR/home"; mkdir -p "$HOME"
BIN="$HOME/.local/bin"
PATH="$BIN:$PATH"

# run <name>: one call with a fresh log and failure list.
run() { : > "$LOG"; DEPLOY_FAILED=""; link_bin_command "$1"; }

# --- a missing link is created, and a rerun is a no-op ---
run agent-browser
[ -L "$BIN/agent-browser" ] && [ "$(readlink "$BIN/agent-browser")" = "$CONFIG_DIR/bin/agent-browser" ] \
  || fail "agent-browser was not linked to the checkout's script"
grep -q '^OK Linked ~/.local/bin/agent-browser' "$LOG" || fail "no Linked line: $(cat "$LOG")"
[ -z "$DEPLOY_FAILED" ] || fail "a clean link recorded a failure: $DEPLOY_FAILED"
pass "a missing link is created"
before="$(stat -c '%i %Y' "$BIN/agent-browser")"
run agent-browser
grep -q '^OK Already linked: ~/.local/bin/agent-browser' "$LOG" || fail "rerun did not say Already linked: $(cat "$LOG")"
[ "$(stat -c '%i %Y' "$BIN/agent-browser")" = "$before" ] || fail "rerun replaced the link"
pass "a rerun changes nothing"

# --- what the owner put there stays ---
printf 'owner file\n' > "$BIN/pkc"
run pkc
[ ! -L "$BIN/pkc" ] && [ "$(cat "$BIN/pkc")" = "owner file" ] || fail "the owner's regular file was replaced"
grep -q '^WARN ~/.local/bin/pkc is already there' "$LOG" || fail "no warning for the owner's file: $(cat "$LOG")"
[ -z "$DEPLOY_FAILED" ] || fail "an owner's file recorded a failure"
pass "an owner's regular file is left alone, with a warning"
rm -f "$BIN/pkc"; ln -s "$TDIR/elsewhere/pkc" "$BIN/pkc"
run pkc
[ "$(readlink "$BIN/pkc")" = "$TDIR/elsewhere/pkc" ] || fail "the owner's link was repointed"
grep -q '^WARN ~/.local/bin/pkc is already there' "$LOG" || fail "no warning for the owner's link: $(cat "$LOG")"
pass "an owner's link to another script is left alone, with a warning"
rm -f "$BIN/pkc"; ln -s "$TDIR/gone/pkc" "$BIN/pkc"
run pkc
[ "$(readlink "$BIN/pkc")" = "$TDIR/gone/pkc" ] || fail "a dangling link was repointed"
grep -q '^WARN' "$LOG" || fail "no warning for a dangling link: $(cat "$LOG")"
pass "a dangling link is left alone, with a warning"

# --- a missing or non-executable script is a recorded failure ---
run no-such-command
[ ! -e "$BIN/no-such-command" ] && [ ! -L "$BIN/no-such-command" ] || fail "a link was made to a missing script"
grep -q '^BAD .*no-such-command is missing or not executable' "$LOG" || fail "no BAD line for a missing script: $(cat "$LOG")"
[ "$DEPLOY_FAILED" = " bin-links" ] || fail "a missing script did not record bin-links: '$DEPLOY_FAILED'"
chmod 644 "$CONFIG_DIR/bin/other"
run other
[ "$DEPLOY_FAILED" = " bin-links" ] || fail "a non-executable script did not record bin-links: '$DEPLOY_FAILED'"
pass "a missing or non-executable script is a recorded failure"

# --- PATH ---
PATH="/usr/bin:/bin" run agent-browser-view
grep -q "^WARN $BIN is not on this shell's PATH" "$LOG" || fail "no PATH warning: $(cat "$LOG")"
pass "warns when ~/.local/bin is not on PATH"

# --- what deploy.sh links ---
calls="$(grep -E '^[[:space:]]+link_bin_command [a-z-]+$' "$DEPLOY" | awk '{print $2}' | tr '\n' ' ')"
[ "$calls" = "agent-browser pkc agent-browser-view adesk " ] || fail "deploy.sh links '$calls', not the agent browser's three commands and adesk"
grep -q '^if \[\[ "$(uname -s)" == Linux \]\]; then$' "$DEPLOY" || fail "the link step is not gated on Linux"
pass "deploy.sh links the agent browser's three commands and adesk, on Linux"

echo "deploy-bin-links-test: all passed"
