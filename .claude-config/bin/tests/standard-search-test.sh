#!/usr/bin/env bash
# standard-search-test.sh: behavior tests for hooks/standard-search.sh, the SessionStart hook
# that gives every Bash call the machine's own grep and find. Offline, no session is started:
# the test plays Claude Code, a shell with functions named grep and find that runs the lines
# of $CLAUDE_ENV_FILE before the command.
#
#   1. The line is written once, also when the hook runs again, and leaves the rest alone.
#   2. After it, grep and find are the programs: a wide window finds its text, and a
#      git-ignored file is read. In a shell without the functions it changes nothing.
#   3. No variable: nothing to do. In every case exit 0 and no output.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOOK="$HERE/../../hooks/standard-search.sh"
TMP="$(mktemp -d)" || exit 1
trap 'rm -rf "$TMP"' EXIT
n=0; fails=0
check() { n=$((n + 1)); if [ "$2" = "$3" ]; then echo "PASS: $1"; else echo "FAIL: $1 (got '$2', want '$3')"; fails=$((fails + 1)); fi; }
hook() { env "$@" bash "$HOOK" </dev/null 2>&1; echo "exit $?"; }

E="$TMP/env.sh"
check "a first run is silent and exits 0" "$(hook CLAUDE_ENV_FILE="$E")" "exit 0"
check "it writes one line" "$(wc -l < "$E" 2>/dev/null)" 1
hook CLAUDE_ENV_FILE="$E" >/dev/null
check "a second run adds nothing" "$(wc -l < "$E" 2>/dev/null)" 1
echo 'export OTHER=1' > "$TMP/other.sh"
hook CLAUDE_ENV_FILE="$TMP/other.sh" >/dev/null
check "a line already in the file stays" "$(head -1 "$TMP/other.sh") / $(wc -l < "$TMP/other.sh")" "export OTHER=1 / 2"

mkdir -p "$TMP/repo"; git -C "$TMP/repo" init -q; echo ignored.txt > "$TMP/repo/.gitignore"
echo HIDDEN > "$TMP/repo/ignored.txt"
printf '%0300d NEEDLE %0300d\n' 0 0 > "$TMP/repo/long.txt"
bash_call() { (cd "$TMP/repo" && bash -c 'grep() { return 2; }; find() { return 2; }; . "$1"; eval "$2"' _ "$E" "$1" 2>&1); }
check "grep and find are programs again" "$(bash_call 'type -t grep find | xargs')" "file file"
check "a wide window returns its text" "$(bash_call "grep -oE '.{0,200}NEEDLE.{0,200}' long.txt | wc -c")" 407
check "a git-ignored file is searched" "$(bash_call 'grep -rl HIDDEN .')" "./ignored.txt"
check "a shell without the functions goes on, also under set -e" "$(bash -ec '. "$1"; echo went on' _ "$E" 2>&1)" "went on"

check "no variable: silent, exit 0" "$(hook -u CLAUDE_ENV_FILE)" "exit 0"
check "an empty variable: silent, exit 0" "$(hook CLAUDE_ENV_FILE=)" "exit 0"
echo "standard-search: $((n - fails)) passed, $fails failed"
[ "$fails" = 0 ]
