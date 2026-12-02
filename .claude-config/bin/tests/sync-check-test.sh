#!/usr/bin/env bash
# sync-check-test.sh: PROJECTS/sync-check.sh leaves linked worktrees alone and
# still fast-forwards main checkouts.
#
# Why this exists: daily-sync.sh runs sync-check.sh --auto, and its repo walk
# (find -name .git) also matches a linked worktree, whose .git is a file. For a
# clean worktree whose branch tracks origin/main it ran `git rebase`, so in one
# measured run it rewrote several lane branches and started then aborted more. The
# rewritten commit ids broke branch-gc's reflog-coverage proof, and the daily
# mtime and committer-date refresh made landed worktrees look active.
#
# Fixture (all under a temp dir, never the real PROJECTS): a bare origin, a main
# checkout, three linked worktrees on branches that track origin/main (one with a
# local commit ahead, one only behind, one dirty), then origin/main moves. After
# `sync-check.sh --auto`: every worktree HEAD is byte-identical, the dirty file is
# untouched, no worktree gets a [name] block, the summary counts three, and the
# main checkout fast-forwarded to the new origin/main.
#
# SYNC_CHECK_UNDER_TEST overrides the script (used to show the old script fails).
#
# Usage: sync-check-test.sh    (exit 0 all pass, 1 otherwise)
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SCRIPT="${SYNC_CHECK_UNDER_TEST:-$HERE/../../../PROJECTS/sync-check.sh}"
[ -f "$SCRIPT" ] || { echo "FAIL: $SCRIPT missing"; exit 1; }

T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
# Run from the temp dir: git reads the caller's cwd first, and a linked worktree whose main
# repository is not visible (a sandbox that binds only the worktree) makes every git call fail.
cd "$T" || exit 1
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "PASS: $1"; }
bad() { fail=$((fail+1)); echo "FAIL: $1"; [ $# -gt 1 ] && printf '    %s\n' "$2"; }

export GIT_CONFIG_GLOBAL="$T/gitconfig" GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid
export GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
git config --global init.defaultBranch main
git config --global advice.detachedHead false

P="$T/PROJECTS"; ORG="$P/org"; mkdir -p "$ORG"
cp "$SCRIPT" "$P/sync-check.sh"   # the script derives PROJECTS_ROOT from its own dir

git init -q --bare "$T/origin.git"
git clone -q "$T/origin.git" "$T/seed" 2>/dev/null
echo one > "$T/seed/a.txt"; git -C "$T/seed" add a.txt; git -C "$T/seed" commit -qm one
git -C "$T/seed" push -q origin main 2>/dev/null

git clone -q "$T/origin.git" "$ORG/main-repo" 2>/dev/null
M="$ORG/main-repo"
for w in lane-ahead lane-behind lane-dirty; do
  git -C "$M" worktree add -q -b "$w" "$ORG/$w" origin/main 2>/dev/null
done
echo local > "$ORG/lane-ahead/local.txt"
git -C "$ORG/lane-ahead" add local.txt; git -C "$ORG/lane-ahead" commit -qm "lane work"
echo scratch > "$ORG/lane-dirty/scratch.txt"

# Guard the fixture itself: the worktrees must be linked and track origin/main.
for w in lane-ahead lane-behind lane-dirty; do
  up=$(git -C "$ORG/$w" rev-parse --abbrev-ref "@{upstream}" 2>/dev/null)
  [ "$up" = "origin/main" ] && [ -f "$ORG/$w/.git" ] \
    && ok "fixture: $w is a linked worktree tracking origin/main" \
    || bad "fixture: $w is a linked worktree tracking origin/main" "upstream=$up"
done

# origin/main moves.
echo two > "$T/seed/b.txt"; git -C "$T/seed" add b.txt; git -C "$T/seed" commit -qm two
git -C "$T/seed" push -q origin main 2>/dev/null
NEW=$(git -C "$T/seed" rev-parse HEAD)

declare -A before
for w in lane-ahead lane-behind lane-dirty; do before[$w]=$(git -C "$ORG/$w" rev-parse HEAD); done

out="$(bash "$P/sync-check.sh" --auto 2>&1)"; rc=$?
[ $rc -eq 0 ] && ok "sync-check --auto exits 0" || bad "sync-check --auto exits 0" "rc=$rc"

for w in lane-ahead lane-behind lane-dirty; do
  after=$(git -C "$ORG/$w" rev-parse HEAD)
  [ "$after" = "${before[$w]}" ] \
    && ok "$w HEAD unchanged (not rebased, not fast-forwarded)" \
    || bad "$w HEAD unchanged (not rebased, not fast-forwarded)" "before=${before[$w]} after=$after"
  case "$out" in
    *"[org/$w]"*) bad "$w gets no sync block" "output has a [org/$w] block" ;;
    *) ok "$w gets no sync block" ;;
  esac
done
[ -f "$ORG/lane-dirty/scratch.txt" ] && [ "$(cat "$ORG/lane-dirty/scratch.txt")" = scratch ] \
  && ok "dirty worktree file untouched" || bad "dirty worktree file untouched"
[ -z "$(git -C "$M" stash list)" ] && ok "no stash created anywhere" || bad "no stash created anywhere"
case "$out" in
  *"Linked worktrees left alone (3)"*) ok "summary counts 3 skipped worktrees" ;;
  *) bad "summary counts 3 skipped worktrees" "$(printf '%s' "$out" | tail -8)" ;;
esac

# The main checkout still syncs.
[ "$(git -C "$M" rev-parse HEAD)" = "$NEW" ] \
  && ok "main checkout fast-forwarded to origin/main" \
  || bad "main checkout fast-forwarded to origin/main" "HEAD=$(git -C "$M" rev-parse HEAD) want=$NEW"
case "$out" in
  *"[org/main-repo]"*) ok "main checkout gets a sync block" ;;
  *) bad "main checkout gets a sync block" ;;
esac

echo "---"; echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
