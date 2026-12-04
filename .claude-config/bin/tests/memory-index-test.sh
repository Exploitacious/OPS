#!/usr/bin/env bash
# memory-index-test.sh: runnable test suite for .claude-config/bin/memory-index.
#
# Builds a self-contained scratch fixture of fake memory files in a mktemp
# dir (NEVER touches any live memory directory), then asserts the generator:
#   - emits the expected index with correct type-precedence ordering
#   - parses quoted/escaped scalar values losslessly
#   - is idempotent across re-runs
#   - never indexes MEMORY.md itself
#   - handles a missing-frontmatter file (exit 2, flagged, good lines kept,
#     kebab fallback title)
#   - keys the link target on FILENAME, not the frontmatter `name:` field
#   - labels a title-less entry by its `name:` (the pool entry format has no
#     `title:`, so a large pool used to fail --check) and flags only a file
#     with neither
#   - has no pool cap (2026-12-04, with the nightly settle): a large pool
#     exits 0, and one with a broken file still exits 2 and names it
#   - warns, without failing, on more than 20 pinned entries
#   - --find ranks the entry a query is about first, refs it by path
#   - the archive: <pool>/_archive/ never reaches the live index or a count,
#     and gets no index of its own
#   - --find reads this pool, the root pool, both archives and the lessons
#     paragraphs (sources, refs, --json shape and precision, --exclude by
#     path, no match, failures)
#   - --pool-for prints the pool --digest uses (worktree, host-key file,
#     profile dir) and exits 4 without creating one where there is none
#
# Run:  bash ~/OPS/.claude-config/bin/tests/memory-index-test.sh
# Exit: 0 = all pass; non-zero on first failure.
set -uo pipefail

GEN="$(cd "$(dirname "$0")/.." && pwd)/memory-index"
[ -x "$GEN" ] || { echo "FAIL: generator not executable at $GEN" >&2; exit 1; }

TDIR="$(mktemp -d "${TMPDIR:-/tmp}/memory-index-test.XXXXXX")"
ERRFILE="$TDIR/.stderr"
trap 'rm -rf "$TDIR"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { echo "PASS: $*"; }

# --- Fixture: one file per type, including a colon+quotes description. -------
cat > "$TDIR/alpha-thing.md" <<'EOF'
---
name: alpha-thing
title: Alpha Thing
description: First alphabetical project note
metadata:
  node_type: memory
  type: project
---
body text, ignored by the indexer
EOF

cat > "$TDIR/zeta-feedback.md" <<'EOF'
---
name: zeta-feedback
title: Zeta Feedback
description: "A feedback note with: a colon and quotes"
metadata:
  node_type: memory
  type: feedback
---
body
EOF

cat > "$TDIR/ref-card.md" <<'EOF'
---
name: ref-card
title: Reference Card
description: A reference entry
metadata:
  node_type: memory
  type: reference
---
body
EOF

# A description carrying escaped double quotes: it must round-trip exactly.
cat > "$TDIR/quoted-desc.md" <<'EOF'
---
name: quoted-desc
title: Quoted Desc
description: "old \"dead end\" verdicts are priors not laws"
metadata:
  type: feedback
---
body
EOF

# --- Test 1: expected output + ordering + quote/escape handling. -------------
GOT="$("$GEN" --check "$TDIR")"; rc=$?
[ "$rc" -eq 0 ] || fail "expected exit 0 on clean fixture, got $rc"

# The index separator is a space, an em dash, and a space (memory-index
# INDEX_SEP). Built from its UTF-8 bytes so this file carries no em dash.
SEP=" $(printf '\342\200\224') "
EXPECTED="- [Alpha Thing](alpha-thing.md)${SEP}First alphabetical project note
- [Quoted Desc](quoted-desc.md)${SEP}old \"dead end\" verdicts are priors not laws
- [Zeta Feedback](zeta-feedback.md)${SEP}A feedback note with: a colon and quotes
- [Reference Card](ref-card.md)${SEP}A reference entry"

[ "$GOT" = "$EXPECTED" ] || fail "output mismatch:
--- got ---
$GOT
--- expected ---
$EXPECTED"
pass "expected output + type precedence + quoted/escaped value round-trip"

# --- Test 2: --check writes nothing. ----------------------------------------
[ ! -f "$TDIR/MEMORY.md" ] || fail "--check must not write MEMORY.md"
pass "--check writes nothing"

# --- Test 3: write mode equals --check output. ------------------------------
"$GEN" "$TDIR" 2>/dev/null
[ -f "$TDIR/MEMORY.md" ] || fail "write mode did not create MEMORY.md"
[ "$(cat "$TDIR/MEMORY.md")" = "$EXPECTED" ] || fail "written file != --check output"
pass "write mode == --check output"

# --- Test 4: idempotent. ----------------------------------------------------
SUM1="$(md5sum < "$TDIR/MEMORY.md")"
"$GEN" "$TDIR" 2>/dev/null
SUM2="$(md5sum < "$TDIR/MEMORY.md")"
[ "$SUM1" = "$SUM2" ] || fail "not idempotent: index changed on re-run"
pass "idempotent across re-runs"

# --- Test 5: MEMORY.md never self-references. -------------------------------
grep -q "MEMORY.md)" "$TDIR/MEMORY.md" && fail "MEMORY.md indexed itself"
pass "MEMORY.md excluded from its own index"

# --- Test 6: missing-frontmatter -> exit 2, flagged, good lines kept. -------
cat > "$TDIR/broken-note.md" <<'EOF'
this file has no frontmatter at all
just a body
EOF
OUT="$("$GEN" --check "$TDIR" 2>"$ERRFILE")"; rc=$?
ERR="$(cat "$ERRFILE")"
[ "$rc" -eq 2 ] || fail "expected exit 2 with a broken file, got $rc"
echo "$ERR" | grep -q "broken-note.md" || fail "broken file not flagged on stderr"
echo "$OUT" | grep -q "Alpha Thing" || fail "good line dropped when broken file present"
echo "$OUT" | grep -q "\[Broken Note\](broken-note.md)" || fail "kebab fallback title missing"
pass "missing-frontmatter: exit 2 + flagged + good lines kept + kebab fallback"

# --- Test 7: link target is the FILENAME, not the name: field. --------------
cat > "$TDIR/odd-filename.md" <<'EOF'
---
name: some-internal-name
title: Odd Filename Note
description: name field differs from filename
metadata:
  type: feedback
---
EOF
OUT="$("$GEN" --check "$TDIR" 2>/dev/null)"
echo "$OUT" | grep -q "(odd-filename.md)" || fail "link target should be the filename"
pass "link target uses filename, not the name: field"

# --- Test 8: a title-less entry is labelled by its name:, not flagged. --------
# The harness's pool entry format (the digest's "Write:" line) is name,
# description, metadata.type: no title:. The label is the name, Title Cased the
# way the kebab fallback of the file name was, so an index regenerated after the
# fix is byte-identical to the old one and tracked MEMORY.md files do not churn.
N="$(mktemp -d "${TMPDIR:-/tmp}/memory-index-names.XXXXXX")"
cat > "$N/billing-writes-pass-author.md" <<'EOF'
---
name: billing-writes-pass-author
description: "Billing writes need the author set to the driving engineer"
metadata:
  type: feedback
---
body
EOF
OUT="$("$GEN" --check "$N" 2>"$ERRFILE")"; rc=$?
[ "$rc" -eq 0 ] || fail "a name:-only entry must pass --check (exit 0), got $rc: $(cat "$ERRFILE")"
[ "$OUT" = "- [Billing Writes Pass Author](billing-writes-pass-author.md)${SEP}Billing writes need the author set to the driving engineer" ] \
  || fail "name: label wrong: $OUT"
[ ! -s "$ERRFILE" ] || fail "a name:-only entry printed a problem: $(cat "$ERRFILE")"
# title: still wins over name:.
cat > "$N/titled.md" <<'EOF'
---
name: some-name
title: The Real Title
description: titled
metadata:
  type: feedback
---
EOF
OUT="$("$GEN" --check "$N" 2>/dev/null)"
grep -q '^- \[The Real Title\](titled.md)' <<< "$OUT" || fail "title: should beat name:"
# A file with neither title: nor name: is the only one flagged.
printf -- '---\ndescription: nameless\nmetadata:\n  type: feedback\n---\n' > "$N/nameless-thing.md"
OUT="$("$GEN" --check "$N" 2>"$ERRFILE")"; rc=$?
[ "$rc" -eq 2 ] && grep -q 'nameless-thing.md: missing title: and name:' "$ERRFILE" \
  && ! grep -q 'billing-writes-pass-author.md' "$ERRFILE" || fail "only the file with neither key should be flagged (rc=$rc): $(cat "$ERRFILE")"
echo "$OUT" | grep -q '\[Nameless Thing\](nameless-thing.md)' || fail "kebab fallback missing for the nameless file"
pass "name: labels a title-less entry; only a file with neither title: nor name: is flagged (exit 2)"
rm -rf "$N"

# --- Test 9: 139 name:-only entries are not flagged. -----------------------------
N="$(mktemp -d "${TMPDIR:-/tmp}/memory-index-139.XXXXXX")"
python3 - "$N" <<'PY'
import sys
for i in range(139):
    stem = f"reference-thing-{i:03d}"
    open(f"{sys.argv[1]}/{stem}.md", "w").write(
        f"---\nname: {stem}\ndescription: entry {i}\nmetadata:\n  type: reference\n---\nbody\n")
PY
# The point here is that not one of the 139 is flagged as missing a title (and,
# with the cap gone, that 139 entries exit 0).
OUT="$("$GEN" --check "$N" 2>"$ERRFILE")"; rc=$?
[ "$rc" -eq 0 ] || fail "139 entries: expected exit 0 (no pool cap), got $rc"
! grep -q 'need backfill\|missing title' "$ERRFILE" || fail "a name:-only entry was flagged as missing a title: $(head -3 "$ERRFILE")"
[ "$(printf '%s\n' "$OUT" | wc -l)" -eq 139 ] || fail "expected 139 index lines"
rm -rf "$N"
pass "139 name:-only entries: none flagged as missing a title"

# --- Test 10: no pool cap; a large pool still reports malformed entries. ----------
mkpool() {  # mkpool <dir> <count> [pinned count]
  python3 - "$1" "$2" "${3:-0}" <<'PY'
import os, sys
d, n, pins = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
os.makedirs(d, exist_ok=True)
for i in range(n):
    stem = f"entry-{i:03d}"
    pin = "  pinned: true\n" if i < pins else ""
    open(f"{d}/{stem}.md", "w").write(
        f"---\nname: {stem}\ndescription: entry number {i}\nmetadata:\n  type: feedback\n{pin}---\nbody\n")
PY
}
C="$(mktemp -d "${TMPDIR:-/tmp}/memory-index-cap.XXXXXX")"
mkpool "$C/ok" 60
"$GEN" --check "$C/ok" >/dev/null 2>"$ERRFILE"; rc=$?
[ "$rc" -eq 0 ] && [ ! -s "$ERRFILE" ] || fail "60 entries is at the cap and must be silent (rc=$rc): $(cat "$ERRFILE")"
mkpool "$C/over" 61
OUT="$("$GEN" --check "$C/over" 2>"$ERRFILE")"; rc=$?
[ "$rc" -eq 0 ] && [ ! -s "$ERRFILE" ] || fail "61 entries: no cap any more, expected a silent exit 0, got $rc: $(cat "$ERRFILE")"
[ "$(printf '%s\n' "$OUT" | wc -l)" -eq 61 ] || fail "--check prints the whole index"
"$GEN" "$C/over" 2>"$ERRFILE"; rc=$?
[ "$rc" -eq 0 ] && [ -f "$C/over/MEMORY.md" ] && [ "$(wc -l < "$C/over/MEMORY.md")" -eq 61 ] \
  || fail "write mode on 61 entries writes the index and exits 0 (rc=$rc)"
# A malformed entry in a large pool is still reported (exit 2, named), not hidden.
printf 'no frontmatter\n' > "$C/over/bare.md"
"$GEN" --check "$C/over" >/dev/null 2>"$ERRFILE"; rc=$?
[ "$rc" -eq 2 ] && grep -q 'bare.md: missing title: and name:' "$ERRFILE" \
  || fail "a large pool with a broken file must exit 2 and name it, got $rc: $(cat "$ERRFILE")"
! grep -q 'cap' "$ERRFILE" || fail "no cap message any more: $(cat "$ERRFILE")"
pass "no pool cap: 60 and 61 entries exit 0; a broken file in a large pool still exits 2 and is named"

# --- Test 11: more than 20 pinned entries warn, never fail. -------------------------
mkpool "$C/pins" 30 21
"$GEN" --check "$C/pins" >/dev/null 2>"$ERRFILE"; rc=$?
[ "$rc" -eq 0 ] && grep -q 'WARN: 21 pinned entries' "$ERRFILE" || fail "21 pinned must warn and pass (rc=$rc): $(cat "$ERRFILE")"
mkpool "$C/pins20" 30 20
"$GEN" --check "$C/pins20" >/dev/null 2>"$ERRFILE"
[ ! -s "$ERRFILE" ] || fail "20 pinned must be silent: $(cat "$ERRFILE")"
pass "pinned cap: 21 pinned warn on stderr and exit 0; 20 are silent"

# --- Test 12: --find ranks the entry the words are about first. ---------------------
F="$C/find-cwd"; mkdir -p "$F"
cat > "$F/reference-vpn-gateway-restart.md" <<'EOF'
---
name: reference-vpn-gateway-restart
description: The VPN gateway restarts its agent after a 3017 event
metadata:
  type: reference
---
EOF
cat > "$F/feedback-invoice-rounding-let-it-be.md" <<'EOF'
---
name: feedback-invoice-rounding-let-it-be
description: Do not chase rounding on invoice time entries; send hours once
metadata:
  type: feedback
---
EOF
for i in 1 2 3 4 5 6 7 8 9 10; do
  printf -- '---\nname: filler-%s\ndescription: unrelated filler entry %s about something else\nmetadata:\n  type: reference\n---\n' "$i" "$i" > "$F/filler-$i.md"
done
OUT="$(MEMORY_INDEX_DIR="$F" MEMORY_DIGEST_ROOT_DIR="$C/none" MEMORY_DIGEST_HOST=t "$GEN" --find --ops "$C" --cwd "$C" rounding on invoice billing 2>&1)"
first="$(printf '%s\n' "$OUT" | head -1 | cut -f3)"
[ "$first" = "$(cd "$F" && pwd -P)/feedback-invoice-rounding-let-it-be.md" ] || fail "--find ranked the wrong entry first (ref is the entry's path): $OUT"
printf '%s\n' "$OUT" | head -1 | grep -qP '^\d+\.\d\tthis\t/' || fail "--find line shape is score, source, ref, text: $OUT"
"$GEN" --find >/dev/null 2>&1 && fail "--find with no words must fail"
pass "--find: the entry the words are about ranks first; no words is an error"

# --- Test 13: the source carries no literal em dash character. -----------------------
if grep -q -e "$(printf '\342\200\224')" -e "$(printf '\342\200\223')" "$GEN"; then fail "memory-index carries an em or en dash character (spell it as an escape)"; fi
pass "memory-index has no em or en dash character"
rm -rf "$C"

# --- Test 13: the archive is not a live entry anywhere. ---------------------------
A="$(mktemp -d "${TMPDIR:-/tmp}/memory-index-arch.XXXXXX")"
mkpool "$A/pool" 3
mkpool "$A/pool/_archive" 2
OUT="$("$GEN" --check "$A/pool" 2>"$ERRFILE")"; rc=$?
[ "$rc" -eq 0 ] && [ "$(printf '%s\n' "$OUT" | wc -l)" -eq 3 ] && ! grep -q '_archive' <<< "$OUT" \
  || fail "the live index must hold the 3 live entries only (rc=$rc): $OUT"
"$GEN" "$A/pool" 2>/dev/null
[ "$(wc -l < "$A/pool/MEMORY.md")" -eq 3 ] && [ ! -e "$A/pool/_archive/MEMORY.md" ] \
  || fail "the live index holds the live entries; the archive gets no index"
python3 -I -c 'import sys; from importlib.machinery import SourceFileLoader as L
sys.dont_write_bytecode = True
m = L("mi", sys.argv[1]).load_module()
assert m.count_md(sys.argv[2]) == 3, m.count_md(sys.argv[2])
assert len(m.load_pool(sys.argv[2], "this")[0]) == 3
assert m.count_pinned(sys.argv[2]) == 0' "$GEN" "$A/pool" || fail "counts must leave the archive out"
pass "archive: <pool>/_archive/ stays out of the live index and the counts, and has no index"

# --- Test 14: one search over pools, archives and lessons. ------------------------
# An OPS tree with a root pool, a project pool, an archive in each holding the
# same name, and a lessons file. Every ref is a path; an archived name names its pool.
W="$A/cw"; mkdir -p "$W/CONTEXT/projects" "$W/proj"
RP="$W/rootpool"; PP="$W/projpool"; mkdir -p "$RP/_archive" "$PP/_archive"
entry() {  # entry <file> <stem> <type> <description>
  printf -- '---\nname: %s\ndescription: "%s"\nmetadata:\n  type: %s\n  modified: 2026-10-01T00:00:00Z\n---\nbody\n' "$2" "$4" "$3" > "$1"
}
entry "$PP/live-zebra.md" live-zebra reference "zebra crossings near the depot need a permit"
entry "$RP/root-zebra.md" root-zebra feedback "zebra paint dries slowly in winter"
entry "$PP/_archive/same-zebra.md" same-zebra reference "archived zebra fact from the project"
entry "$RP/_archive/same-zebra.md" same-zebra feedback "archived zebra fact from the root"
entry "$RP/_archive/root-project-zebra.md" root-project-zebra project "root workstream zebra state"
for i in 1 2 3 4 5 6; do entry "$PP/filler-$i.md" "filler-$i" reference "unrelated filler $i about printers"; done
cat > "$W/CONTEXT/projects/zoo-lessons.md" <<'EOF'
# Zoo lessons

## Zebra handling

First paragraph mentions nothing relevant.

A zebra crossing permit is filed with the depot office,
and the permit number goes on the gate.

```bash
# zebra comment inside a fence, not a heading

echo zebra permit depot
```

## Other

Unrelated words only.
EOF
fx() { MEMORY_INDEX_DIR="$PP" MEMORY_DIGEST_ROOT_DIR="$RP" MEMORY_DIGEST_HOST=t OPS_STATE_DIR="$A/state" \
  "$GEN" --find --ops "$W" --cwd "$W/proj" "$@"; }
OUT="$(fx --limit 20 zebra permit depot crossing)"; rc=$?
[ "$rc" -eq 0 ] || fail "--find failed: $OUT"
cut -f2 <<< "$OUT" | sort -u | tr '\n' ' ' | grep -qx 'archive lessons root this ' || fail "every source must appear: $OUT"
grep -qP "^\d+\.\d\tthis\t$(cd "$PP" && pwd -P)/live-zebra\.md\tzebra crossings" <<< "$OUT" || fail "this-pool row: $OUT"
grep -qP "\tarchive\t$(cd "$PP" && pwd -P)/_archive/same-zebra\.md\t" <<< "$OUT" \
  && grep -qP "\tarchive\t$(cd "$RP" && pwd -P)/_archive/same-zebra\.md\t" <<< "$OUT" \
  || fail "two archives holding one name: each ref names its pool: $OUT"
! grep -q 'root-project-zebra' <<< "$OUT" || fail "the root archive keeps the root pool's project exclusion: $OUT"
LF="$(cd "$W/CONTEXT/projects" && pwd -P)/zoo-lessons.md"
grep -qP "\tlessons\t$LF:7\tZebra handling: A zebra crossing permit" <<< "$OUT" \
  || fail "a lessons paragraph: path:line of its first line, its heading's words carried: $OUT"
grep -qP "\tlessons\t$LF:10\tZebra handling: \x60\x60\x60bash # zebra comment" <<< "$OUT" \
  || fail "a fenced block is one paragraph under the heading above it (its # line is no heading): $OUT"
grep -q "$LF:5	" <<< "$OUT" || fail "a paragraph carries its heading's words (zebra): $OUT"
! grep -q "$LF:18" <<< "$OUT" || fail "a paragraph under another heading without the words does not match: $OUT"
pass "--find: this, root, archive and lessons rows; refs are paths, archive refs name their pool, paragraphs carry path:line"

# JSON: one object per row, the frozen keys, unrounded score, line null for an entry.
J="$(fx --json --limit 20 zebra permit depot crossing)"
python3 -I -c '
import json, sys
rows = [json.loads(l) for l in sys.stdin.read().splitlines()]
tsv = sys.argv[1].splitlines()
assert len(rows) == len(tsv), (len(rows), len(tsv))
for r, t in zip(rows, tsv):
    assert set(r) == {"score", "source", "ref", "path", "line", "text", "matched_words"}, r
    assert isinstance(r["score"], float) and "%.1f" % r["score"] == t.split("	")[0], (r["score"], t)
    assert r["path"].startswith("/") and r["ref"].startswith(r["path"]), r
    if r["source"] == "lessons":
        assert isinstance(r["line"], int) and r["ref"] == "%s:%d" % (r["path"], r["line"]), r
    else:
        assert r["line"] is None and r["ref"] == r["path"], r
    assert r["matched_words"] == sorted(set(r["matched_words"])) and r["matched_words"], r
assert any(r["score"] != round(r["score"], 1) for r in rows), "scores are unrounded"
assert "crossing" in rows[0]["matched_words"] or "permit" in rows[0]["matched_words"], rows[0]
' "$(fx --limit 20 zebra permit depot crossing)" <<< "$J" || fail "--json shape: $J"
pass "--find --json: one object per row; score unrounded; path, line (null for an entry), matched_words"

# --exclude drops that file (by path, before the word counts), never a same-named entry elsewhere.
X="$(fx --json --limit 20 --exclude "$PP/_archive/same-zebra.md" zebra archived fact)"
! grep -q "$(cd "$PP" && pwd -P)/_archive/same-zebra.md" <<< "$X" && grep -q "$(cd "$RP" && pwd -P)/_archive/same-zebra.md" <<< "$X" \
  || fail "--exclude must drop exactly the named file: $X"
s1="$(fx --json zebra archived fact | python3 -I -c 'import json,sys; print([json.loads(l) for l in sys.stdin if json.loads(l)["path"].endswith("rootpool/_archive/same-zebra.md")][0]["score"])')"
s2="$(python3 -I -c 'import json,sys; print([json.loads(l) for l in sys.stdin if json.loads(l)["path"].endswith("rootpool/_archive/same-zebra.md")][0]["score"])' <<< "$X")"
[ "$s1" != "$s2" ] || fail "--exclude must act before the word counts (scores unchanged: $s1)"
pass "--exclude: drops the file by path before scoring; the same name in another pool stays"

# No match is empty and exits 0; a search that cannot read a source exits 1.
OUT="$(fx quokka marsupial 2>&1)"; rc=$?
[ "$rc" -eq 0 ] && [ -z "$OUT" ] || fail "no match: empty output, exit 0 (rc=$rc): $OUT"
if [ "$(id -u)" != 0 ]; then
  chmod 000 "$RP/_archive"; OUT="$(fx zebra permit 2>&1)"; rc=$?; chmod 755 "$RP/_archive"
  [ "$rc" -eq 1 ] && grep -q 'find failed' <<< "$OUT" || fail "an unreadable archive must fail the search (rc=$rc): $OUT"
  chmod 000 "$W/CONTEXT/projects"; OUT="$(fx zebra permit 2>&1)"; rc=$?; chmod 755 "$W/CONTEXT/projects"
  [ "$rc" -eq 1 ] || fail "an unreadable lessons dir must fail the search (rc=$rc): $OUT"
  pass "--find: no match is empty with exit 0; an unreadable archive or lessons dir exits 1"
else
  echo "SKIP: unreadable-source cases (running as root reads mode 000 dirs)"
fi

# Display fields escape tab and newline: a lessons file whose name holds a tab.
printf '## Tab\n\nzebra permit depot tabbed\n' > "$W/CONTEXT/projects/tab$(printf '\t')name.md"
OUT="$(fx --limit 30 zebra permit depot tabbed)"
grep -q 'tab\\tname.md:3' <<< "$OUT" && ! grep -qP "tab\tname" <<< "$OUT" || fail "a tab in a ref must be escaped: $OUT"
[ "$(cut -f1-4 <<< "$OUT" | awk -F'\t' 'NF != 4' | wc -l)" = 0 ] || fail "every row has exactly four fields: $OUT"
pass "--find: a tab in a path is escaped, every row keeps four fields"

# The lessons cache is a speed-up only: a corrupt cache gives the same result.
before="$(fx --json --limit 5 zebra permit depot crossing)"
for c in "$A/state/memory-lessons-index/"*.json; do printf 'garbage' > "$c"; done
after="$(fx --json --limit 5 zebra permit depot crossing)"
[ -n "$before" ] && [ "$before" = "$after" ] || fail "a corrupt lessons cache must not change the result"
pass "--find: the lessons cache is rebuilt when corrupt; the result does not depend on it"
rm -rf "$A"

# --- Test 15: --pool-for prints the pool the digest uses and creates nothing. -----------
# session-end rebuilds this directory's index through it (2026-11-17), so it must
# agree with --digest for a linked worktree, the host-key file and a profile's
# projects/<key>/memory, and must never create a pool for a directory without one.
P="$(mktemp -d "${TMPDIR:-/tmp}/memory-index-poolfor.XXXXXX")"; P="$(cd "$P" && pwd -P)"
PH="$P/home"; mkdir -p "$PH/.config/ops" "$P/cw/.claude-memory" "$P/elsewhere"
gx() { git -c init.defaultBranch=main -c user.name=t -c user.email=t@example.invalid "$@"; }
gx init -q "$P/proj" && gx -C "$P/proj" commit -q --allow-empty -m base \
  && gx -C "$P/proj" worktree add -q -b lane "$P/proj-wt" 2>/dev/null || fail "--pool-for: cannot build the fixture repo"
printf 'fixhost\n' > "$PH/.config/ops/memory-host"
PKEY="$(printf '%s' "$P/proj" | sed 's/[^A-Za-z0-9]/-/g')"
PPOOL="$P/cw/.claude-memory/fixhost$PKEY"; mkdir -p "$PPOOL"
printf -- '---\nname: pool-entry\ndescription: an entry\nmetadata:\n  type: project\n---\nbody\n' > "$PPOOL/pool-entry.md"
PCFG=""  # a profile dir for one case; empty means none
pf() { env -u MEMORY_DIGEST_HOST -u MEMORY_INDEX_DIR -u MEMORY_DIGEST_ROOT_DIR -u CLAUDE_CONFIG_DIR \
  -u CLAUDE_PROJECT_DIR -u OPS_DIR HOME="$PH" ${PCFG:+CLAUDE_CONFIG_DIR="$PCFG"} "$GEN" "$@"; }
OUT="$(pf --pool-for --cwd "$P/proj-wt" --ops "$P/cw")"; rc=$?
[ "$rc" = 0 ] && [ "$OUT" = "$PPOOL" ] || fail "--pool-for from a worktree with the host-key file: rc=$rc out=$OUT, want $PPOOL"
pf --digest --cwd "$P/proj-wt" --ops "$P/cw" | grep -qF "$PPOOL" \
  || fail "--digest does not name the pool --pool-for printed ($PPOOL)"
mkdir -p "$P/cfg/projects/$PKEY/memory"
cp "$PPOOL/pool-entry.md" "$P/cfg/projects/$PKEY/memory/profile-entry.md"
PCFG="$P/cfg"
OUT="$(pf --pool-for --cwd "$P/proj-wt" --ops "$P/cw")"
[ "$OUT" = "$P/cfg/projects/$PKEY/memory" ] || fail "--pool-for with a profile's projects/<key>/memory: got $OUT"
pf --digest --cwd "$P/proj-wt" --ops "$P/cw" | grep -qF "$OUT" \
  || fail "--digest does not name the profile pool --pool-for printed ($OUT)"
PCFG=""
before="$(find "$P" | sort)"
OUT="$(pf --pool-for --cwd "$P/elsewhere" --ops "$P/cw" 2>"$ERRFILE")"; rc=$?
[ "$rc" = 4 ] && [ -z "$OUT" ] || fail "--pool-for without a pool must exit 4 and print nothing: rc=$rc out=$OUT"
[ "$before" = "$(find "$P" | sort)" ] || fail "--pool-for created something for a directory without a pool"
pf --pool-for --bogus x >/dev/null 2>&1; rc=$?
[ "$rc" = 1 ] || fail "--pool-for with an unknown argument must exit 1, got $rc"
rm -rf "$P"
pass "--pool-for: the digest's pool for a worktree, host-key file and profile dir; exit 4 and nothing created without one"

echo
echo "ALL TESTS PASSED"
