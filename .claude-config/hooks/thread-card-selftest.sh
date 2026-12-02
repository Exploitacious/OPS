#!/usr/bin/env bash
# thread-card-selftest.sh: prove thread-card.sh prints the thread card after a
# compaction and nowhere else, never more than 8,000 characters, and always exits 0.
# The cases are the ones a wrong print would cost: a lane or a non-compact start
# that gets the foreman's card, an off switch that does not switch off, a print
# over the hook cap, and a hook that fails the session start on a corrupt card,
# an unreadable asks register, a T3 read failure or a missing Python. Every path
# the hook and bin/card touch (HOME, the state dir, the run dir)
# is under a temp dir, and T3 is a fixture file (CARD_T3_FIXTURE) with
# CARD_T3_API pointed at a path that does not exist. Exit 0 = every case passes;
# 1 = a case fails; 77 = could not run (no python3 or jq).
# shellcheck disable=SC2015
set -uo pipefail
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/../bin/sandbox-guard.sh" && sandbox_guard || exit 97

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOOK="$DIR/thread-card.sh"
CARD="$DIR/../bin/card"
fails=0
pass() { printf '  PASS  %s\n' "$1"; }
fail() { printf '  FAIL  %s\n' "$1"; [ $# -gt 1 ] && printf '        %s\n' "$2"; fails=$((fails + 1)); }

echo "thread-card-selftest:"
command -v python3 >/dev/null 2>&1 || { echo "thread-card-selftest: did not run: no python3"; exit 77; }
command -v jq >/dev/null 2>&1 || { echo "thread-card-selftest: did not run: no jq"; exit 77; }

T="$(mktemp -d)"
# shellcheck disable=SC2329 # Invoked by the EXIT trap below.
cleanup() { rm -rf "$T"; }
trap cleanup EXIT

TID="aaaaaaaa-1111-4111-8111-111111111111"
CASE=""
fixture() { # [hasMoreHistory]
  cat > "$CASE/t3.json" <<JSON
{"thread":{"id":"$TID","messages":[
 {"id":"m1","role":"user","createdBy":"user","creationSource":"web","createdAt":"2026-12-01T10:00:00.000Z","text":"Build the thread card. Done when both suites pass."},
 {"id":"s1","role":"user","createdBy":"user","creationSource":"server","createdAt":"2026-12-01T10:02:00.000Z","text":"/compact"}
]},"page":{"hasMoreHistory":${1:-false},"historyCursor":null}}
JSON
}
newcase() { # a fresh state and run dir for one case
  CASE="$(mktemp -d "$T/case.XXXXXX")"
  mkdir -p "$CASE/home" "$CASE/run"
  fixture
}
ENVV=()
setenv() {
  ENVV=(HOME="$CASE/home" OPS_STATE_DIR="$CASE/state" CC_CYCLE_RUNDIR="$CASE/run"
        CLAUDE_CONFIG_DIR="$CASE/home/.claude"
        CARD_T3_FIXTURE="$CASE/t3.json" CARD_T3_API="$CASE/no-such-t3-api.sh"
        OPS_LANE_CLASS=foreman LANE_CLASS_NO_DB=1 CARD_THREAD="$TID" PYTHONDONTWRITEBYTECODE=1)
}
card() { setenv; env -u T3CODE_THREAD_ID -u CC_THREAD_CARD "${ENVV[@]}" python3 "$CARD" "$@"; }
run() { # <payload> [NAME=VALUE ...]: stdout in $OUT, exit in $RC
  local p="$1"; shift
  setenv
  OUT="$(printf '%s' "$p" | env -u T3CODE_THREAD_ID -u CC_THREAD_CARD "${ENVV[@]}" "$@" bash "${HOOKSH:-$HOOK}" 2>"$CASE/err")"
  RC=$?
}
payload() { jq -nc --arg s "$1" '{session_id:"sess-1",transcript_path:"/nonexistent",cwd:"/tmp",hook_event_name:"SessionStart",source:$s,model:"claude-opus-5-5"}'; }
seen() { jq -r .compactions_seen "$CASE/state/cards/$TID.json" 2>/dev/null; }
silent() { if [ "$RC" -eq 0 ] && [ -z "$OUT" ]; then pass "$1"; else fail "$1" "rc=$RC out='${OUT:0:160}'"; fi; }
nlines() { if [ -z "$1" ]; then echo 0; else printf '%s\n' "$1" | wc -l | tr -d ' '; fi; }
chars() { printf '%s' "$1" | python3 -c 'import sys; print(len(sys.stdin.read()))'; }
CLOSING="If the only next step is a wait, take the next unblocked item."

# --- silence ------------------------------------------------------------------------
newcase; card init >/dev/null
for src in startup resume clear; do
  run "$(payload "$src")"; silent "source $src prints nothing"
done
[ "$(seen)" = 0 ] && pass "a non-compact start does not count a compaction" || fail "a non-compact start counted a compaction" "seen=$(seen)"
run ""; silent "no payload prints nothing"
run "$(payload compact)" CC_THREAD_CARD=0; silent "CC_THREAD_CARD=0 prints nothing"
[ "$(seen)" = 0 ] && pass "CC_THREAD_CARD=0 counts nothing" || fail "CC_THREAD_CARD=0 counted a compaction"
if card add "still editable" >/dev/null 2>&1 && setenv && env "${ENVV[@]}" CC_THREAD_CARD=0 python3 "$CARD" show --line | grep -q "Open: 1"; then
  pass "CC_THREAD_CARD=0 leaves card working"
else fail "CC_THREAD_CARD=0 stopped card"; fi
run "$(jq -nc '{session_id:"sess-1",source:"compact",agent_id:"agent-7",agent_type:"Explore",model:"claude-haiku-5-5"}')"
silent "a subagent's compaction (agent_id) prints nothing"
run "$(payload compact)" OPS_LANE_CLASS=t3-lane; silent "a T3 lane's compaction prints nothing"
run "$(payload compact)" OPS_LANE_CLASS=agent-lane; silent "an agent lane's compaction prints nothing"
run "$(payload compact)" CARD_THREAD=; silent "no thread key prints nothing"
[ "$(seen)" = 0 ] && pass "no silent case counted a compaction" || fail "a silent case counted a compaction" "seen=$(seen)"

# --- the print ----------------------------------------------------------------------
run "$(payload compact)"
first="$(printf '%s\n' "$OUT" | head -1)"; last="$(printf '%s\n' "$OUT" | tail -1)"
if [ "$RC" -eq 0 ] && [[ "$first" == "THREAD CARD: $CASE/state/cards/$TID.json"* ]] \
   && printf '%s\n' "$OUT" | grep -q '^Last substantive change: .*1 compaction(s)' \
   && printf '%s\n' "$OUT" | grep -q '^MISSION: ' && [ "$last" = "$CLOSING" ]; then
  pass "compact prints the card: header, staleness, mission, closing line"
else fail "compact did not print the card" "rc=$RC out='${OUT:0:300}'"; fi
[ "$(seen)" = 1 ] && pass "the compaction is counted on the card" || fail "compactions_seen is $(seen), not 1"

newcase
run "$(payload compact)"
if [ "$RC" -eq 0 ] && [ "$(nlines "$OUT")" = 1 ] && [[ "$OUT" == *"card init"* ]] && [ ! -e "$CASE/state/cards/$TID.json" ]; then
  pass "no card: one line naming card init, and no card made"
else fail "no-card case" "rc=$RC out='$OUT'"; fi
printf 'MISSION x\n' > "$CASE/run/resume-$TID.txt"
run "$(payload compact)"
if [ "$RC" -eq 0 ] && [ "$(nlines "$OUT")" = 2 ] && printf '%s\n' "$OUT" | grep -qF "$CASE/run/resume-$TID.txt"; then
  pass "a fresh baton on disk: one line with its path"
else fail "fresh baton line" "rc=$RC out='$OUT'"; fi
touch -d '-31 minutes' "$CASE/run/resume-$TID.txt"
run "$(payload compact)"
if [ "$(nlines "$OUT")" = 1 ]; then pass "a stale baton is not mentioned"; else fail "stale baton was mentioned" "out='$OUT'"; fi

# --- the cap ------------------------------------------------------------------------
newcase; card init >/dev/null
words="$(printf 'w%.0s' $(seq 1 590))"
for i in $(seq -w 1 12); do
  card hold add "hold $i $(printf 't%.0s' $(seq 1 150))" --by Operator --words "$words $i" --source "ref $i" \
    --lifts "$(printf 'l%.0s' $(seq 1 150))" >/dev/null || fail "setup: hold $i"
done
for i in $(seq -w 1 15); do card how add "how $i $(printf 'h%.0s' $(seq 1 180))" >/dev/null || fail "setup: how $i"; done
for i in $(seq -w 1 30); do card add "item $i $(printf 'b%.0s' $(seq 1 140))" >/dev/null || fail "setup: item $i"; done
run "$(payload compact)"
n="$(chars "$OUT")"
if [ "$RC" -eq 0 ] && [ "$n" -le 8000 ] && printf '%s\n' "$OUT" | grep -qE '\+[0-9]+ more: card show --full' \
   && [ "$(printf '%s\n' "$OUT" | tail -1)" = "$CLOSING" ]; then
  pass "a full card prints at most 8,000 characters ($n) and counts what it cut"
else fail "cap" "rc=$RC chars=$n tail='$(printf '%s\n' "$OUT" | tail -2)'"; fi

# The hook's own guard, with a card stand-in that ignores its cap.
mkdir -p "$T/fake/hooks" "$T/fake/bin"
cp "$DIR/thread-card.sh" "$DIR/hooklib.sh" "$T/fake/hooks/"
cat > "$T/fake/bin/card" <<'PY'
import sys
if sys.argv[1:2] == ["show"]:
    print("x" * 9500)
PY
HOOKSH="$T/fake/hooks/thread-card.sh" run "$(payload compact)"
n="$(chars "$OUT")"
if [ "$RC" -eq 0 ] && [ "$n" -le 8000 ] && printf '%s\n' "$OUT" | grep -qE '^\+[0-9]+ characters cut: '; then
  pass "the hook's own guard holds 8,000 characters ($n) and counts the cut"
else fail "hook guard" "rc=$RC chars=$n tail='$(printf '%s\n' "$OUT" | tail -1)'"; fi

# --- failures cost one line, never the session --------------------------------------
newcase; mkdir -p "$CASE/state/cards"; printf '{broken' > "$CASE/state/cards/$TID.json"
run "$(payload compact)"
if [ "$RC" -eq 0 ] && [ "$(nlines "$OUT")" = 1 ] && [[ "$OUT" == *"not valid JSON"* ]] \
   && [ "$(cat "$CASE/state/cards/$TID.json")" = "{broken" ]; then
  pass "a corrupt card: exit 0, one line, the file left as it is"
else fail "corrupt card" "rc=$RC out='$OUT'"; fi

newcase; card init >/dev/null
mkdir -p "$CASE/state/asks"; printf '{broken' > "$CASE/state/asks/$TID.json"
run "$(payload compact)"
if [ "$RC" -eq 0 ] && printf '%s\n' "$OUT" | grep -q 'asks register could not be read' \
   && [ "$(printf '%s\n' "$OUT" | tail -1)" = "$CLOSING" ]; then
  pass "an unreadable asks register: exit 0, the card printed, one line about the register"
else fail "unreadable asks" "rc=$RC out='${OUT:0:300}'"; fi

rm -f "$CASE/t3.json"
run "$(payload compact)"
if [ "$RC" -eq 0 ] && printf '%s\n' "$OUT" | grep -q 'unknown number of messages from the Operator'; then
  pass "a T3 read failure: exit 0, the staleness line says the count is unknown"
else fail "t3 failure" "rc=$RC out='${OUT:0:300}'"; fi

# No Python on PATH: jq still parses the payload, hook_python finds nothing.
mkdir -p "$T/nopy"
for tool in bash cat dirname jq tr sed cut date head tail env mkdir mv rm ls stat wc grep; do
  p="$(command -v "$tool")" && ln -sf "$p" "$T/nopy/$tool"
done
setenv
OUT="$(payload compact | env -u T3CODE_THREAD_ID "${ENVV[@]}" PATH="$T/nopy" "$T/nopy/bash" "$HOOK" 2>"$CASE/err")"; RC=$?
if [ "$RC" -eq 0 ] && [ "$(nlines "$OUT")" = 1 ] && [[ "$OUT" == *"no Python 3"* ]]; then
  pass "no Python: exit 0 and one line saying so"
else fail "no python" "rc=$RC out='$OUT'"; fi

echo
if [ "$fails" -eq 0 ]; then echo "thread-card-selftest: all cases pass"; exit 0; fi
echo "thread-card-selftest: $fails case(s) failed"; exit 1
