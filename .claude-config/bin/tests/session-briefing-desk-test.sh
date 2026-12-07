#!/usr/bin/env bash
# session-briefing-desk-test.sh - behavior tests for desk_line in hooks/session-briefing.sh, the
# briefing line that shows what `desk` (bin/desk) last proved wrong with the AI context on this box.
#
# Why: the line reaches every teammate's session start. A false alarm teaches people to skip the
# briefing, a stale one keeps alarming after the check stopped running, a memory finding in it puts
# memory size or duplicates in the briefing, which it never carries, and a scan at session start would make every session wait on git history. So the line reads the
# cache only.
#
# Pinned:
#   a fresh cache with a line: one ` Desk:` line, exactly as cached (end to end from a real desk run);
#   no cache, a cache older than 8 days, a cache written for another checkout, an empty line, a
#     schema the hook does not know: no Desk line at all;
#   a cache that exists but cannot be parsed: one line naming the file and `desk`, never silence;
#   the line never carries memory findings, even when the cache record holds them;
#   the hook never runs desk: a stub desk that would write a sentinel is left alone;
#   a lane session prints no Desk line (the lane gate exits first); a resumed session prints the
#     full briefing (this hook has no resume short form) with the line once;
#   unread coverage reaches the line and is never worded as clean;
#   the lapse notice (desk lapse's receipt, end to end from a real lapse): shown once, then recorded as
#     shown; a fresh scan does not revive it; another checkout's receipt is quiet; a broken one says so;
#     an unwritable shown list repeats it rather than hiding it; a lane neither shows nor uses it up.
#
# Every path is under a temp dir. The suite refuses to run outside the sandbox because
# session-briefing.sh deletes and moves state files (the sandbox guard below).
#
# Usage: session-briefing-desk-test.sh    (exit 0 all pass, 1 otherwise)
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/../sandbox-guard.sh" && sandbox_guard || exit 97
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
BRIEF_HOOK="$HERE/../../hooks/session-briefing.sh"
DESK="$HERE/../desk"
[ -f "$BRIEF_HOOK" ] && [ -f "$DESK" ] || { echo "FAIL: the hook or desk is missing"; exit 1; }
command -v jq >/dev/null || { echo "FAIL: jq required (the hooks' own parser)"; exit 1; }

T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "PASS: $1"; }
bad() { fail=$((fail+1)); echo "FAIL: $1"; [ $# -gt 1 ] && printf '    %s\n' "$2"; }

echo "session-briefing-desk-test:"
mkdir -p "$T/home" "$T/run" "$T/cycle" "$T/state" "$T/work" "$T/cfg/projects"
CW="$T/ops"; mkdir -p "$CW/NOTES/MASTER/AI" "$CW/PROJECTS" "$CW/CONTEXT" "$CW/.claude-config/bin"
CWR="$(cd "$CW" && pwd -P)"
# the owner's box marker, so desk judges this fixture as the owner's tree (no stale-core check)
printf 'ops_commit=x\n' > "$CW/.claude-config/ops-port-ref"
# a stub desk the hook must never run
SENT="$T/desk-ran"
printf '#!/bin/sh\ntouch %s\n' "$SENT" > "$CW/.claude-config/bin/desk"; chmod +x "$CW/.claude-config/bin/desk"
CACHE="$T/state/desk-last.json"

# run <payload> [VAR=value ...]: stdout in $out, exit code in $rc.
run() {
  local payload="$1"; shift
  out="$(cd "$T/work" && printf '%s' "$payload" | env -u OPS_CYCLE_RUNDIR -u CC_CYCLE_RUNDIR -u OPS_STATE_DIR -u TMUX -u HERDR_SESSION \
      -u T3CODE_THREAD_ID -u CLAUDE_CODE_SESSION_ID -u OPS_LANE_CLASS -u CODEX_USAGE \
      HOME="$T/home" OPS_DIR="$CW" CLAUDE_CONFIG_DIR="$T/cfg" LANE_CLASS_NO_DB=1 \
      CC_CYCLE_RUNDIR="$T/run" OPS_CYCLE_RUNDIR="$T/cycle" OPS_STATE_DIR="$T/state" "$@" bash "$BRIEF_HOOK" 2>"$T/err")"
  rc=$?
}
has() { case "$out" in *"$1"*) return 0 ;; esac; return 1; }
desk_lines() { printf '%s\n' "$out" | grep -c '^ Desk:' || true; }
PAYLOAD='{"hook_event_name":"SessionStart","source":"startup","session_id":"sess-desk-test"}'
now="$(date +%s)"

# write_cache <root> <epoch> <line> [extra jq object merged into the record]
write_cache() {
  jq -n --arg root "$1" --argjson epoch "$2" --arg line "$3" --argjson extra "${4:-{\}}" \
    '{schema: 1, root: $root, scanned_epoch: $epoch, line: $line} + $extra' > "$CACHE"
}

# --- no cache: no line -------------------------------------------------------------
rm -f "$CACHE"
run "$PAYLOAD"
{ has 'SESSION BRIEFING' && [ "$(desk_lines)" -eq 0 ] && [ "$rc" -eq 0 ]; } && ok "no cache: the briefing has no Desk line" || bad "no cache printed a Desk line" "$out"

# --- end to end from a real scan --------------------------------------------------------
printf 'Read `CONTEXT/does-not-exist.md` before starting.\n' > "$CW/CONTEXT/core.md"
HOME="$T/home" python3 -I "$DESK" --root "$CW" --state-dir "$T/state" >/dev/null 2>"$T/err" || bad "the real desk scan failed" "$(cat "$T/err")"
cached="$(jq -r .line "$CACHE")"
run "$PAYLOAD"
{ [ -n "$cached" ] && has " Desk:    $cached" && [ "$(desk_lines)" -eq 1 ]; } && ok "a real scan's cached line is shown once, exactly as cached" || bad "end-to-end line" "cached=[$cached] out=$out"
has '1 dead reference' && ok "the shown line names the finding" || bad "line lost the finding" "$out"

# --- stale, foreign, empty and unknown caches stay quiet --------------------------------
write_cache "$CWR" "$((now - 8*86400 - 120))" "3 dead references in always-loaded files. Run desk for the list."
run "$PAYLOAD"
[ "$(desk_lines)" -eq 0 ] && ok "a cache older than 8 days is not shown" || bad "stale cache shown" "$out"
write_cache "$CWR" "$((now - 7*86400))" "3 dead references in always-loaded files. Run desk for the list."
run "$PAYLOAD"
[ "$(desk_lines)" -eq 1 ] && ok "a 7-day-old cache is still shown" || bad "7-day cache hidden" "$out"
write_cache "$T/some-other-checkout" "$now" "3 dead references in always-loaded files. Run desk for the list."
run "$PAYLOAD"
[ "$(desk_lines)" -eq 0 ] && ok "a cache written for another checkout is not shown" || bad "foreign cache shown" "$out"
write_cache "$CWR" "$now" ""
run "$PAYLOAD"
[ "$(desk_lines)" -eq 0 ] && ok "an empty line (nothing to show) prints nothing" || bad "empty line printed" "$out"
write_cache "$CWR" "$((now + 3600))" "a line from the future"
run "$PAYLOAD"
[ "$(desk_lines)" -eq 0 ] && ok "a cache dated in the future is not shown" || bad "future cache shown" "$out"
jq -n --arg root "$CWR" --argjson epoch "$now" '{schema: 99, root: $root, scanned_epoch: $epoch, line: "unknown schema"}' > "$CACHE"
run "$PAYLOAD"
[ "$(desk_lines)" -eq 0 ] && ok "a schema this hook does not know prints nothing" || bad "unknown schema shown" "$out"

# --- a broken cache is never silence -------------------------------------------------
printf '{not json' > "$CACHE"
run "$PAYLOAD"
{ has ' Desk:    cache unreadable' && has 'run desk' && [ "$rc" -eq 0 ]; } && ok "an unparseable cache says so, and the hook still exits 0" || bad "broken cache" "$out"

# --- memory never reaches the briefing ---------------------------------------------------
write_cache "$CWR" "$now" "1 core file behind the template with no local edit. Run desk for the list." \
  '{"findings": {"duplicate_pools": [{"pools": ["pool-alpha", "pool-beta"], "entries": 125}]}, "counts": {"duplicate_pools": 1}}'
run "$PAYLOAD"
{ has ' Desk:    1 core file behind' && ! has 'pool-alpha' && ! has '125' && ! has 'duplicate'; } \
  && ok "memory findings in the record never reach the briefing" || bad "memory leaked into the briefing" "$out"

# --- unread coverage reaches the line and is not worded as clean --------------------------
write_cache "$CWR" "$now" "2 areas not checked, so this is not a clean result. Run desk for details."
run "$PAYLOAD"
{ has 'not a clean result' && ! has 'nothing wrong' && ! has 'all clear'; } && ok "unread coverage is shown as not checked, never as clean" || bad "unread wording" "$out"

# --- the hook never scans ----------------------------------------------------------------
rm -f "$SENT"
run "$PAYLOAD"
[ ! -e "$SENT" ] && ok "the hook never runs desk at session start" || bad "the hook ran desk"
rm -f "$CACHE"; run "$PAYLOAD"
[ ! -e "$SENT" ] && [ ! -e "$CACHE" ] && ok "with no cache the hook still does not scan or create one" || bad "the hook scanned or wrote a cache"

# --- lane and resume ------------------------------------------------------------------------
write_cache "$CWR" "$now" "3 dead references in always-loaded files. Run desk for the list."
run "$PAYLOAD" T3CODE_THREAD_ID='thread:delegated-task:command%3Amcp%3Aabc%3Adelegate-task%3Ax'
[ "$(desk_lines)" -eq 0 ] && ok "a lane session prints no Desk line" || bad "lane printed Desk" "$out"
run '{"hook_event_name":"SessionStart","source":"startup","session_id":"sess-resume"}'
run '{"hook_event_name":"SessionStart","source":"resume","session_id":"sess-resume"}'
# This template's hook has no resume short form: a resumed session gets the full briefing, Desk line once.
[ "$(desk_lines)" -eq 1 ] && ok "a resumed session gets the full briefing with one Desk line" || bad "resume Desk line count" "$out"

# --- the lapse notice: shown once, end to end from a real desk lapse -------------------------------
# A team box (no owner marker) with a migrated table and one setup row past its review date.
BOX="$T/box"; mkdir -p "$BOX/CONTEXT" "$BOX/NOTES/MASTER/AI" "$BOX/PROJECTS"
BOXR="$(cd "$BOX" && pwd -P)"
printf '[user]\n\tname = t\n\temail = t@example.invalid\n' > "$T/gitconfig"
printf 'core\n' > "$BOX/CONTEXT/core.md"
printf '# Standing orders\n\n| Ruling date | Area | Ruling and why | Kind |\n|---|---|---|---|\n| 2026-11-20 | Autonomy | Pause at each step. | setup, review by 2026-12-04 |\n| 2026-11-01 | Backups | Nightly. | preference |\n' \
  > "$BOX/CONTEXT/standing-orders.md"
gitb() { env HOME="$T/home" GIT_CONFIG_GLOBAL="$T/gitconfig" GIT_CONFIG_NOSYSTEM=1 git -C "$BOX" "$@"; }
gitb init -q -b main && gitb add -A && gitb commit -q -m box || bad "the fixture box could not be committed"
LSTATE="$T/lapse-state"
env HOME="$T/home" GIT_CONFIG_GLOBAL="$T/gitconfig" GIT_CONFIG_NOSYSTEM=1 DESK_TODAY=2026-12-05 \
  python3 -I "$DESK" lapse --root "$BOX" --state-dir "$LSTATE" >"$T/lapse-out" 2>&1 \
  || bad "desk lapse failed on the fixture box" "$(cat "$T/lapse-out")"
[ -f "$LSTATE/desk-lapse-notice.json" ] && ok "desk lapse wrote a pending notice" || bad "no notice receipt" "$(cat "$T/lapse-out")"
notice_lines() { printf '%s\n' "$out" | grep -c 'lapsed on' || true; }
run "$PAYLOAD" OPS_DIR="$BOX" OPS_STATE_DIR="$LSTATE"
{ has ' Desk:    1 setup ruling lapsed on 2026-12-05; say keep to restore' && [ "$(notice_lines)" -eq 1 ] && [ "$rc" -eq 0 ]; } \
  && ok "the next briefing shows the lapse notice once" || bad "lapse notice missing" "$out"
grep -Fxq "$(jq -r '.events[0].id' "$LSTATE/desk-lapse-notice.json")" "$LSTATE/desk-lapse-shown" 2>/dev/null \
  && ok "the shown event is recorded in desk-lapse-shown" || bad "shown list not written"
run "$PAYLOAD" OPS_DIR="$BOX" OPS_STATE_DIR="$LSTATE"
[ "$(notice_lines)" -eq 0 ] && ok "the briefing after that does not repeat it" || bad "notice repeated" "$out"
# a fresh scan rewrites desk-last.json and must not bring the notice back or erase a new one
env HOME="$T/home" DESK_TODAY=2026-12-05 python3 -I "$DESK" --root "$BOX" --state-dir "$LSTATE" >/dev/null 2>&1
run "$PAYLOAD" OPS_DIR="$BOX" OPS_STATE_DIR="$LSTATE"
[ "$(notice_lines)" -eq 0 ] && ok "a fresh scan does not bring a shown notice back" || bad "scan revived the notice" "$out"
# a receipt for another checkout, or a broken one
jq --arg r "$T/elsewhere" '.root = $r | .events[0].id = "lapse-other"' "$LSTATE/desk-lapse-notice.json" > "$T/other.json"
cp "$T/other.json" "$LSTATE/desk-lapse-notice.json"
run "$PAYLOAD" OPS_DIR="$BOX" OPS_STATE_DIR="$LSTATE"
[ "$(notice_lines)" -eq 0 ] && ok "a receipt written for another checkout is not shown" || bad "foreign receipt shown" "$out"
printf '{broken' > "$LSTATE/desk-lapse-notice.json"
run "$PAYLOAD" OPS_DIR="$BOX" OPS_STATE_DIR="$LSTATE"
{ has 'lapse notice unreadable' && [ "$rc" -eq 0 ]; } && ok "an unreadable receipt says so, never silence" || bad "broken receipt" "$out"
# the shown list cannot be written: the notice repeats rather than vanishing
jq -n --arg r "$BOXR" '{schema: 1, root: $r, events: [{id: "lapse-two", moved: "2026-12-06", commit: null,
  rows: [{date: "a", area: "b"}, {date: "c", area: "d"}]}]}' > "$LSTATE/desk-lapse-notice.json"
rm -f "$LSTATE/desk-lapse-shown"; mkdir "$LSTATE/desk-lapse-shown"
run "$PAYLOAD" OPS_DIR="$BOX" OPS_STATE_DIR="$LSTATE"
run "$PAYLOAD" OPS_DIR="$BOX" OPS_STATE_DIR="$LSTATE"
{ has '2 setup rulings lapsed on 2026-12-06' && [ "$rc" -eq 0 ]; } && ok "an unwritable shown list repeats the notice, never hides it" || bad "unwritable shown list" "$out"
rmdir "$LSTATE/desk-lapse-shown"
run "$PAYLOAD" OPS_DIR="$BOX" OPS_STATE_DIR="$LSTATE" T3CODE_THREAD_ID='thread:delegated-task:command%3Amcp%3Aabc%3Adelegate-task%3Ax'
[ "$(notice_lines)" -eq 0 ] && [ ! -e "$LSTATE/desk-lapse-shown" ] && ok "a lane session neither shows nor uses up the notice" || bad "lane consumed the notice" "$out"

# --- a ruling restored before the notice was shown (a team box rehearsal follow-up, 2026-12-04) -----
# Only the rows still lapsed are counted; an event whose every row is back prints nothing and is marked
# shown. End to end: a real lapse, then a real desk keep, then the first briefing.
jq -n --arg r "$BOXR" '{schema: 1, root: $r, events: [{id: "lapse-part", moved: "2026-12-07", commit: null,
  rows: [{date: "a", area: "b", restored: "2026-12-07"}, {date: "c", area: "d"}]}]}' > "$LSTATE/desk-lapse-notice.json"
rm -f "$LSTATE/desk-lapse-shown"
run "$PAYLOAD" OPS_DIR="$BOX" OPS_STATE_DIR="$LSTATE"
{ has ' Desk:    1 setup ruling lapsed on 2026-12-07; say keep to restore' && [ "$(notice_lines)" -eq 1 ]; } \
  && ok "a restored row is not counted in the notice" || bad "a restored row was counted" "$out"
BOX2="$T/box2"; mkdir -p "$BOX2/CONTEXT"
BOX2R="$(cd "$BOX2" && pwd -P)"
printf 'core\n' > "$BOX2/CONTEXT/core.md"
printf '# Standing orders\n\n| Ruling date | Area | Ruling and why | Kind |\n|---|---|---|---|\n| 2026-11-20 | Autonomy | Pause at each step. | setup, review by 2026-12-04 |\n| 2026-11-01 | Backups | Nightly. | preference |\n' \
  > "$BOX2/CONTEXT/standing-orders.md"
gitb2() { env HOME="$T/home" GIT_CONFIG_GLOBAL="$T/gitconfig" GIT_CONFIG_NOSYSTEM=1 git -C "$BOX2" "$@"; }
gitb2 init -q -b main && gitb2 add -A && gitb2 commit -q -m box || bad "the second fixture box could not be committed"
KSTATE="$T/keep-state"
deskb2() { env HOME="$T/home" GIT_CONFIG_GLOBAL="$T/gitconfig" GIT_CONFIG_NOSYSTEM=1 DESK_TODAY="$1" python3 -I "$DESK" "${@:2}" --root "$BOX2" --state-dir "$KSTATE"; }
deskb2 2026-12-05 lapse >"$T/lapse2-out" 2>&1 || bad "desk lapse failed on the second box" "$(cat "$T/lapse2-out")"
deskb2 2026-12-06 keep 2026-11-20 Autonomy >"$T/keep-out" 2>&1 || bad "desk keep failed on the second box" "$(cat "$T/keep-out")"
run "$PAYLOAD" OPS_DIR="$BOX2R" OPS_STATE_DIR="$KSTATE"
{ [ "$(notice_lines)" -eq 0 ] && [ "$rc" -eq 0 ] \
  && grep -Fxq "$(jq -r '.events[0].id' "$KSTATE/desk-lapse-notice.json")" "$KSTATE/desk-lapse-shown" 2>/dev/null; } \
  && ok "a ruling kept before the first briefing is never offered for keep, and its event is marked shown" \
  || bad "the notice offered a ruling already kept" "$out :: $(cat "$KSTATE/desk-lapse-notice.json" 2>&1)"

echo
echo "session-briefing-desk-test: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
