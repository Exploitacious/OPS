#!/usr/bin/env bash
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/../sandbox-guard.sh" && sandbox_guard || exit 97
# approval-wake-test.sh: the relay URL store and the ref register of bin/approval-wake.
#
# approval-wake prunes refs older than a day with `find -delete`, so the suite starts with the
# sandbox guard (the rule is in sandbox-guard.sh) and points OPS_STATE_DIR at a scratch tree.
# The webhook URLs below are made-up values in the documented shape, not real tasks. Asserts:
#   - status on an empty box: no URL, no refs, nothing created
#   - new with no stored URL exits 3 (the caller falls back to a bound task)
#   - set-url refuses anything but a T3 webhook URL (exit 2, nothing stored) and never echoes it
#   - a stored URL is mode 0600 in a 0700 directory, without a trailing newline
#   - new outside a T3 thread exits 3; a bad label exits 2; neither writes a ref
#   - new prints the stored URL and a ref, and the ref file maps to the calling thread
#   - new prunes refs older than a day and keeps newer ones
set -uo pipefail

AW="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)/approval-wake"
T="$(mktemp -d)"
trap 'rm -rf -- "$T"' EXIT
export OPS_STATE_DIR="$T/state"
D="$OPS_STATE_DIR/approval-wake"
URL='https://relay.t3.codes/v1/hooks/examplekey/exampletask/exampletoken'
pass=0; fail=0
ok() { pass=$((pass + 1)); }
no() { fail=$((fail + 1)); printf 'FAIL: %s\n' "$1"; }
check() { if eval "$2"; then ok; else no "$1"; fi; }

out="$(env -u T3CODE_THREAD_ID bash "$AW" status 2>&1)"; rc=$?
check "status exits 0" '[ "$rc" -eq 0 ]'
check "status says no URL" '[[ "$out" == *"relay URL: none"* ]]'
check "status counts no refs" '[[ "$out" == *"live refs: 0"* ]]'
check "status creates nothing" '[ ! -e "$D" ]'

out="$(T3CODE_THREAD_ID=thread-a bash "$AW" new 2>&1)"; rc=$?
check "new with no URL exits 3" '[ "$rc" -eq 3 ]'
check "new with no URL says so" '[[ "$out" == *"no relay on this box"* ]]'

for bad in 'http://relay.t3.codes/v1/hooks/a/b/c' 'https://relay.t3.codes/v1/hooks/a/b' \
           'https://example.invalid/v1/hooks/a/b/c' 'https://relay.t3.codes/v1/hooks/a/b/c d' ''; do
  out="$(printf '%s\n' "$bad" | bash "$AW" set-url 2>&1)"; rc=$?
  check "set-url refuses [$bad]" '[ "$rc" -eq 2 ] && [ ! -e "$D/relay-url" ]'
done

out="$(printf '%s\n' "$URL" | bash "$AW" set-url 2>&1)"; rc=$?
check "set-url stores a T3 webhook URL" '[ "$rc" -eq 0 ] && [ "$(cat "$D/relay-url")" = "$URL" ]'
check "set-url never echoes the URL" '[[ "$out" != *exampletoken* ]]'
check "URL file is 0600" '[ "$(stat -c %a "$D/relay-url")" = 600 ]'
check "state dirs are 0700" '[ "$(stat -c %a "$D")" = 700 ] && [ "$(stat -c %a "$D/refs")" = 700 ]'
check "no leftover temp file" '[ ! -e "$D/relay-url.tmp" ]'
out="$(bash "$AW" status 2>&1)"
check "status says stored, not the URL" '[[ "$out" == *"relay URL: stored"* && "$out" != *exampletoken* ]]'

out="$(env -u T3CODE_THREAD_ID bash "$AW" new 2>&1)"; rc=$?
check "new outside a thread exits 3" '[ "$rc" -eq 3 ] && [[ "$out" == *T3CODE_THREAD_ID* ]]'
out="$(T3CODE_THREAD_ID=thread-a bash "$AW" new 'bad label' 2>&1)"; rc=$?
check "new with a bad label exits 2" '[ "$rc" -eq 2 ]'
check "refused calls write no ref" '[ -z "$(ls -A "$D/refs")" ]'

touch -d '2 days ago' "$D/refs/old-ref.json"
touch -d '1 hour ago' "$D/refs/recent-ref.json"
out="$(T3CODE_THREAD_ID=thread-a bash "$AW" new selftest 2>&1)"; rc=$?
check "new exits 0" '[ "$rc" -eq 0 ]'
read -r got_url got_ref < <(printf '%s' "$out" | python3 -I -c \
  'import json,sys; d=json.load(sys.stdin); print(d["callback_url"], d["callback_ref"])') || true
check "new prints the stored URL" '[ "${got_url:-}" = "$URL" ]'
check "the ref has the label and the documented shape" \
  '[[ "${got_ref:-}" =~ ^selftest-[0-9]{8}T[0-9]{6}-[0-9a-f]{8}$ ]]'
check "the ref maps to the calling thread" \
  '[ "$(python3 -I -c "import json,sys; print(json.load(open(sys.argv[1]))[\"threadId\"])" "$D/refs/${got_ref:-none}.json" 2>/dev/null)" = thread-a ]'
check "the ref file is 0600" '[ "$(stat -c %a "$D/refs/${got_ref:-none}.json" 2>/dev/null)" = 600 ]'
check "a ref older than a day is pruned" '[ ! -e "$D/refs/old-ref.json" ]'
check "a newer ref is kept" '[ -e "$D/refs/recent-ref.json" ]'
out="$(bash "$AW" status 2>&1)"
check "status counts the live refs" '[[ "$out" == *"live refs: 2"* ]]'

out="$(bash "$AW" 2>&1)"; rc=$?
check "no command prints usage and exits 2" '[ "$rc" -eq 2 ] && [[ "$out" == *"approval-wake new [label]"* ]]'

printf 'approval-wake-test: %d passed, %d failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
