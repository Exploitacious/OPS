#!/usr/bin/env python3
"""memory-settle-test.py - the nightly memory mover (memory-index --settle and
--restore) in local mode, its status file, --health and memory-backfill-modified.

Why pin it (a test of a move tool cannot reach real files): the settle moves
files in the git checkout the owner's sessions write all day, and its digest
code runs at every boot. A mover that reached outside its store, followed a
link out of it, lost a concurrent edit or swept the owner's staged work into
its commit would cost real work silently. Every case builds throwaway
repositories inside the sandbox; nothing names the real checkout, and an
outside sentinel tree must survive every case.

The template runs the settle in local mode only, so every World writes a
local-mode env file naming its own throwaway checkout. Selection is checked
through --dry-run (the planner with no mover) and the eligibility functions
(memory_settle.py, through memory-index); the write path through real runs,
with a git wrapper at the process boundary that stops the mover at chosen
points.

Run: .claude-config/bin/sandbox-run --no-net --ro-bind <checkout> -- python3 <this file>
"""
import os, runpy; runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "sandbox_guard.py"))["require"]()
import fcntl
import hashlib
import json
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from unittest.mock import patch

sys.dont_write_bytecode = True
BIN = os.path.realpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), ".."))
IDX = os.path.join(BIN, "memory-index")
BACKFILL = os.path.join(BIN, "memory-backfill-modified")
MI = SourceFileLoader("memory_index_under_test", IDX).load_module()
MS = MI.settle_module()  # the mover's code, memory_settle.py, as memory-index loads it
REAL_GIT = shutil.which("git")
HOST = "hk"
NOW = "2026-11-20T03:10:00Z"
STATUS_KEYS = {"schema", "box", "last_attempt_at", "last_attempt_result", "last_success_at",
               "commit", "pending_delivery", "error", "pools"}

FAKE_GIT = r"""#!/usr/bin/env bash
# A git at the process boundary. FAKE_GIT holds the modes; REAL_GIT the real one.
args=("$@"); i=0; sub=""
while [ $i -lt ${#args[@]} ]; do
  a="${args[$i]}"
  if [ "$a" = "-C" ] || [ "$a" = "-c" ]; then i=$((i+2)); continue; fi
  case "$a" in -*) i=$((i+1)); continue ;; esac
  sub="$a"; break
done
case ",${FAKE_GIT:-}," in
  *,push-reject,*) [ "$sub" = push ] && { echo " ! [rejected]        HEAD -> master (fetch first)" >&2; exit 1; } ;;
esac
case ",${FAKE_GIT:-}," in
  *,push-lost,*) if [ "$sub" = push ]; then "$REAL_GIT" "$@" >/dev/null 2>&1; echo "fatal: the remote end hung up unexpectedly" >&2; exit 128; fi ;;
esac
case ",${FAKE_GIT:-}," in
  *,commit-fail,*) [ "$sub" = commit ] && { echo "fatal: simulated commit failure" >&2; exit 1; } ;;
esac
case ",${FAKE_GIT:-}," in
  *,push-hook-once,*) if [ "$sub" = push ] && [ ! -e "$FAKE_GIT_MARK" ]; then : > "$FAKE_GIT_MARK"; bash "$FAKE_GIT_HOOK" || exit 97; fi ;;
esac
exec "$REAL_GIT" "$@"
"""


def slurp(path, mode="r"):
    with open(path, mode) as fh:
        return fh.read()


def key(path):
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def entry_text(stem, desc, typ="reference", modified=None, pinned=False, body="body text\n"):
    lines = ["---", f"name: {stem}", f'description: "{desc}"', "metadata:", f"  type: {typ}"]
    if modified:
        lines.append(f"  modified: {modified}")
    if pinned:
        lines.append("  pinned: true")
    return "\n".join(lines) + "\n---\n" + body


def long_desc(i):
    return (f"Lesson number {i:03d} about a gotcha seen on a client box, written down with the fix, "
            f"the date it was found and enough words to fill the line cap {i:03d}")


class World:
    """A bare remote, the shared checkout's stand-in, and helpers."""

    def __init__(self, tc):
        self.tc = tc
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="settle-"))
        self.home = os.path.join(self.tmp, "home")
        self.state = os.path.join(self.tmp, "state")
        self.remote = os.path.join(self.tmp, "remote.git")
        self.shared = os.path.join(self.tmp, "shared")
        self.outside = os.path.join(self.tmp, "outside")
        self.fakebin = os.path.join(self.tmp, "fakebin")
        for d in (self.home, self.outside, self.fakebin):
            os.makedirs(d)
        self.gitcfg = os.path.join(self.tmp, "gitconfig")
        with open(self.gitcfg, "w") as fh:
            fh.write("[user]\n\tname = Settle Test\n\temail = settle@example.invalid\n"
                     "[init]\n\tdefaultBranch = master\n[advice]\n\tdetachedHead = false\n")
        # The sentinel tree: files beside the store that no run may touch.
        self.sentinel = os.path.join(self.outside, "sentinel.md")
        with open(self.sentinel, "w") as fh:
            fh.write(entry_text("sentinel", "outside the store; must survive", modified="2020-01-01T00:00:00Z"))
        self.sentinel_sha = sha(self.sentinel)
        with open(os.path.join(self.fakebin, "git"), "w") as fh:
            fh.write(FAKE_GIT)
        os.chmod(os.path.join(self.fakebin, "git"), 0o755)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("GIT_", "MEMORY_", "OPS_", "CLAUDE_"))}
        self.env.update(HOME=self.home, OPS_STATE_DIR=self.state, OPS_DIR=self.shared,
                        MEMORY_DIGEST_HOST=HOST, MEMORY_SETTLE_NOW=NOW, GIT_CONFIG_GLOBAL=self.gitcfg,
                        GIT_CONFIG_NOSYSTEM="1", CLAUDE_CONFIG_DIR=os.path.join(self.home, ".claude"),
                        REAL_GIT=REAL_GIT, PYTHONDONTWRITEBYTECODE="1", TZ="UTC")
        self.clone = os.path.join(self.home, ".local", "share", "ops", "memory-settle", "OPS")
        self.git(self.tmp, "init", "--quiet", "--bare", self.remote)
        self.git(self.tmp, "clone", "--quiet", self.remote, self.shared)
        self.git(self.shared, "commit", "--quiet", "--allow-empty", "-m", "init", date="2026-09-01T00:00:00Z")
        self.git(self.shared, "push", "--quiet", "origin", "HEAD:master")
        self.store = os.path.join(self.shared, ".claude-memory")
        self.root = os.path.join(self.store, HOST + key(self.shared))
        # The template ships local mode only (memory_settle.py settle_target).
        self.write(os.path.join(self.home, ".config", "ops", "memory-settle.env"),
                   f"MEMORY_SETTLE_OWNER=1\nMEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT={self.shared}\n")

    def git(self, repo, *args, date=None, check=True, env=None):
        e = dict(self.env)
        e.pop("PATH", None)
        e["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
        if date:
            e.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        if env:
            e.update(env)
        r = subprocess.run([REAL_GIT, "-C", repo] + list(args), env=e, capture_output=True, text=True,
                           timeout=60)
        if check and r.returncode != 0:
            raise AssertionError(f"git {args} failed: {r.stderr}")
        return r.stdout

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def entry(self, pool, stem, desc, **kw):
        p = os.path.join(pool, stem + ".md")
        self.write(p, entry_text(stem, desc, **kw))
        return p

    def commit_push(self, repo, msg, date="2026-10-01T00:00:00Z", paths=(".",)):
        self.git(repo, "add", "-A", "--", *paths)
        self.git(repo, "commit", "--quiet", "-m", msg, date=date)
        self.git(repo, "push", "--quiet", "origin", "HEAD:master")

    def overflow_root(self, n=72, start=0, typ="reference", prefix="reference-r"):
        """n old entries in the root pool, entry i dated day i from 2026-09-01."""
        for i in range(start, start + n):
            day = 1 + i
            month, d = (9, day) if day <= 30 else ((10, day - 30) if day <= 61 else (11, day - 61))
            self.entry(self.root, f"{prefix}{i:03d}", long_desc(i), typ=typ,
                       modified=f"2026-{month:02d}-{d:02d}T12:00:00Z")
        MI_index(self.root)

    def other_clone(self, name="other"):
        path = os.path.join(self.tmp, name)
        self.git(self.tmp, "clone", "--quiet", self.remote, path)
        return path

    def run(self, *args, fake=None, extra=None, timeout=300):
        e = dict(self.env)
        if fake:
            e["PATH"] = self.fakebin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin")
            e["FAKE_GIT"] = fake
            e["FAKE_GIT_MARK"] = os.path.join(self.tmp, "fake-mark")
        if extra:
            e.update(extra)
        return subprocess.run([sys.executable, "-I", "-B", IDX] + list(args), env=e, capture_output=True,
                              text=True, timeout=timeout, cwd=self.tmp)

    def status(self):
        with open(os.path.join(self.state, "memory-settle-status.json")) as fh:
            return json.load(fh)

    def remote_ls(self, rel_dir):
        out = self.git(self.remote, "ls-tree", "--name-only", "master", rel_dir + "/")
        return sorted(os.path.basename(x) for x in out.split("\n") if x)

    def remote_show(self, rel):
        return self.git(self.remote, "show", f"master:{rel}")

    def rel(self, path):
        return os.path.relpath(path, self.shared)

    def snapshot(self, top):
        out = []
        for r, ds, fs in os.walk(top):
            ds.sort()
            for f in sorted(fs) + ds:
                p = os.path.join(r, f)
                st = os.lstat(p)
                data = ""
                if stat.S_ISREG(st.st_mode):
                    data = sha(p)
                elif stat.S_ISLNK(st.st_mode):
                    data = os.readlink(p)
                out.append((os.path.relpath(p, top), st.st_mode, st.st_mtime_ns, data))
        return out


def MI_index(pool):
    MI.write_index(pool)


def dry_moves(out):
    return [m.group(1) for m in re.finditer(r"^  move  (\S+)", out, re.M)]


def dry_keeps(out):
    return {m.group(1): m.group(2) for m in re.finditer(r"^  keep  (\S+): (.*)$", out, re.M)}


class Base(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def tearDown(self):
        # C1 oracle: the outside sentinel is byte-identical after every case.
        try:
            self.assertEqual(sha(self.w.sentinel), self.w.sentinel_sha, "the outside sentinel changed")
        finally:
            for r, ds, fs in os.walk(self.w.tmp):
                for d in ds:
                    try:
                        os.chmod(os.path.join(r, d), 0o755)
                    except OSError:
                        pass
            shutil.rmtree(self.w.tmp, ignore_errors=True)

    def seed_root(self, n=72):
        self.w.overflow_root(n)
        self.w.commit_push(self.w.shared, "seed root pool")


class Eligibility(unittest.TestCase):
    """The never-moved classes and the 48-hour floor, on the functions the
    settle uses (no repository, no moves)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="elig-")
        self.store = os.path.join(self.tmp, "store")
        self.pool = os.path.join(self.store, "hk-pool")
        os.makedirs(os.path.join(self.pool, "_archive"))
        self.now = MS.stamp_latest(NOW)[0]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ctx(self, dirty=None, changes=None):
        c = MS.Ctx.__new__(MS.Ctx)
        c.now, c.work_top, c.work_store = self.now, self.tmp, self.store
        c.dirty, c.changes = dirty or {}, changes or {}
        return c

    def ent(self, fn="e.md", typ="reference", pinned=False, modified="2026-10-01T00:00:00Z"):
        p = os.path.join(self.pool, fn)
        with open(p, "w") as fh:
            fh.write("x")
        return {"path": p, "fn": fn, "type": typ, "pinned": pinned, "modified": modified}

    def rel(self, e):
        return os.path.relpath(e["path"], self.tmp)

    def test_every_never_moved_class(self):
        old = MS.stamp_latest("2026-10-01T00:00:00Z")[0]
        e = self.ent()
        ok = {self.rel(e): old}
        self.assertIsNone(self.ctx(changes=ok).protect_reason(e, self.pool), "an old, clean, stamped entry may move")
        self.assertEqual(self.ctx(changes=ok).protect_reason(self.ent(pinned=True), self.pool), "pinned")
        self.assertEqual(self.ctx(changes=ok).protect_reason(self.ent(typ="user"), self.pool), "type user")
        for code in ("??", " M", "M ", "A ", " D"):
            why = self.ctx(dirty={self.rel(e): code}, changes=ok).protect_reason(e, self.pool)
            self.assertTrue(why and why.startswith("uncommitted change"), (code, why))
        self.assertEqual(self.ctx(changes=ok).protect_reason(self.ent(modified=None), self.pool),
                         "no metadata.modified stamp")
        why = self.ctx(changes=ok).protect_reason(self.ent(modified="last tuesday"), self.pool)
        self.assertIn("is not an ISO date or time", why)
        why = self.ctx(changes=ok).protect_reason(self.ent(modified="2026-02-30T00:00:00Z"), self.pool)
        self.assertIn("is not a real date", why)
        why = self.ctx(changes=ok).protect_reason(self.ent(modified="2026-11-21T00:00:00Z"), self.pool)
        self.assertTrue(why.startswith("future stamp"), why)
        self.assertEqual(self.ctx(changes={}).protect_reason(e, self.pool), "no commit found for it")
        # a fresh committed edit under a stale stamp
        why = self.ctx(changes={self.rel(e): self.now - 3600}).protect_reason(e, self.pool)
        self.assertTrue(why.startswith("changed within 48 h"), why)
        # an occupied archive path
        with open(os.path.join(self.pool, "_archive", "e.md"), "w") as fh:
            fh.write("other")
        self.assertEqual(self.ctx(changes=ok).protect_reason(e, self.pool), "archive destination occupied")

    def test_floor_and_zone_boundaries(self):
        cases = [
            ("2026-11-18T03:10:01Z", True), ("2026-11-18T03:10:00Z", False), ("2026-11-18T03:09:59Z", False),
            ("2026-11-17T22:10:01-05:00", True), ("2026-11-17T22:09:59-05:00", False),
            ("2026-11-18T17:10:01+14:00", True), ("2026-11-18T17:09:59+14:00", False),
            ("2026-11-17T15:10:01", True), ("2026-11-17T15:09:59", False),   # no zone: read as UTC-12
            ("2026-11-17", True), ("2026-11-16", False),                     # a date: its last instant at UTC-12
            ("2026-11-18T03:10:01.5Z", True), ("2026-11-18 03:10:01Z", True),
        ]
        for stamp, protected in cases:
            e = self.ent(modified=stamp)
            why = self.ctx(changes={self.rel(e): 0}).protect_reason(e, self.pool)
            if protected:
                self.assertTrue(why and why.startswith("changed within 48 h"), (stamp, why))
            else:
                self.assertIsNone(why, (stamp, why))
        self.assertIsNone(MS.stamp_latest("2026-11-18T03:10:01+15:00")[0], "an impossible zone is invalid")

    def test_move_guard_refuses_escapes(self):
        e = self.ent()
        outside = os.path.join(self.tmp, "outside.md")
        with open(outside, "w") as fh:
            fh.write("outside")
        link = os.path.join(self.pool, "link.md")
        os.symlink(outside, link)
        self.assertEqual(MS.move_refusal(link, self.pool, self.store), "a symlink or not a regular file")
        self.assertEqual(MS.move_refusal(outside, self.pool, self.store), "not an entry file directly in the pool")
        other = os.path.join(self.tmp, "elsewhere")
        os.makedirs(other)
        shutil.copy(e["path"], os.path.join(other, "e.md"))
        self.assertEqual(MS.move_refusal(os.path.join(other, "e.md"), other, self.store),
                         "the pool is not a real directory directly in the store")
        os.rmdir(os.path.join(self.pool, "_archive"))
        os.symlink(other, os.path.join(self.pool, "_archive"))
        self.assertEqual(MS.move_refusal(e["path"], self.pool, self.store),
                         "the archive path is a symlink or not a directory")


class Selection(Base):
    """What moves, from the dry run (the planner with no mover)."""

    def test_lowest_ranked_first_by_tier_then_age(self):
        # 20 feedback entries (tier 1) dated after 52 reference entries (tier 2):
        # the references go first, oldest first, and no feedback entry moves.
        self.w.overflow_root(52)
        self.w.overflow_root(20, start=52, typ="feedback", prefix="feedback-f")
        self.w.commit_push(self.w.shared, "seed root pool")
        r = self.w.run("--settle", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        moves = dry_moves(r.stdout)
        self.assertTrue(moves, r.stdout)
        self.assertEqual(moves, [f"reference-r{i:03d}.md" for i in range(len(moves))])

    def test_protected_overflow_never_moves_a_described_entry(self):
        self.seed_root()
        # Make every entry below the budget line (the oldest, all one tier)
        # uncommitted in the shared checkout; the described ones stay eligible.
        fit = subprocess.run([sys.executable, "-I", "-B", IDX, "--digest-fit", self.w.root],
                             env=self.w.env, capture_output=True, text=True, timeout=60).stdout.split("\t")
        described = int(fit[2])
        over = [f"reference-r{i:03d}.md" for i in range(72 - described)]
        for fn in over:
            with open(os.path.join(self.w.root, fn), "a") as fh:
                fh.write("local edit, not committed\n")
        r = self.w.run("--settle", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(dry_moves(r.stdout), [], "nothing below the line may move, and nothing above it")
        keeps = dry_keeps(r.stdout)
        self.assertTrue(set(over) <= set(keeps), keeps)
        self.assertTrue(all(v.startswith("uncommitted change") for v in keeps.values()), keeps)
        r = self.w.run("--settle")
        self.assertEqual(r.returncode, 0, r.stderr)
        st = self.w.status()
        self.assertEqual(st["last_attempt_result"], "noop")
        pool = st["pools"][os.path.basename(self.w.root)]
        self.assertEqual(pool["moved"], 0)
        self.assertGreaterEqual(pool["protected_overflow"], len(over))
        self.assertFalse(pool["fits"])
        self.assertEqual(self.w.remote_ls(self.w.rel(self.w.root) + "/_archive"), [])

    def test_project_pool_settles_to_its_own_fit_whatever_the_root_holds(self):
        """The setpoint is each pool's own fit (what --digest-fit <pool>
        measures), so a project's moves do not depend on the root pool: 30
        root feedback entries, which outrank a project's own references in
        its session digest, change nothing."""
        proj = os.path.join(self.w.shared, "PROJECTS", "Org", "proj")
        os.makedirs(proj)
        self.w.git(proj, "init", "--quiet")
        ppool = os.path.join(self.w.store, HOST + key(proj))
        for i in range(70):
            self.w.entry(ppool, f"reference-p{i:03d}", long_desc(500 + i),
                         modified=f"2026-{9 + i // 28:02d}-{1 + i % 28:02d}T08:00:00Z")
        self.w.entry(self.w.root, "reference-small-root", "one root entry", modified="2026-09-01T00:00:00Z")
        self.w.commit_push(self.w.shared, "seed pools", paths=(".claude-memory",))
        alone = self.w.run("--settle", "--dry-run", ppool)
        self.assertEqual(alone.returncode, 0, alone.stderr + alone.stdout)
        small_root = dry_moves(alone.stdout)
        self.assertTrue(small_root, alone.stdout)
        self.w.overflow_root(30, start=40, typ="feedback", prefix="feedback-f")
        self.w.commit_push(self.w.shared, "a busy root", paths=(".claude-memory",))
        busy = self.w.run("--settle", "--dry-run", ppool)
        self.assertEqual(dry_moves(busy.stdout), small_root, "the root pool's volume never sizes a project pool")
        self.assertTrue(all(m.startswith("reference-p") for m in small_root))
        # Applied: --digest-fit <pool> (the gate's own measure) reports the pool fits,
        # and with the last-moved entry back it would not.
        r = self.w.run("--settle")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.w.git(self.w.shared, "pull", "-q", "--ff-only")

        def fit():
            out = subprocess.run([sys.executable, "-I", "-B", IDX, "--digest-fit", ppool],
                                 env=self.w.env, capture_output=True, text=True, timeout=60).stdout
            return out.strip().split("\t")[3:]
        self.assertEqual(fit(), ["0", "0"])
        os.rename(os.path.join(ppool, "_archive", small_root[-1]), os.path.join(ppool, small_root[-1]))
        self.assertNotEqual(fit(), ["0", "0"], "one move fewer would not fit")
        os.rename(os.path.join(ppool, small_root[-1]), os.path.join(ppool, "_archive", small_root[-1]))

    def test_fresh_committed_edit_and_missing_stamp_protect(self):
        self.seed_root()
        r = self.w.run("--settle", "--dry-run")
        low = dry_moves(r.stdout)
        a, b = low[0], low[1]
        with open(os.path.join(self.w.root, a), "a") as fh:
            fh.write("a committed correction yesterday\n")
        p = os.path.join(self.w.root, b)
        text = slurp(p)
        with open(p, "w") as fh:
            fh.write(re.sub(r"  modified: .*\n", "", text))
        self.w.commit_push(self.w.shared, "edit two old entries", date="2026-11-19T03:00:00Z")
        r = self.w.run("--settle", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        moves = dry_moves(r.stdout)
        # a keeps its old stamp (so it still ranks lowest) but its last commit
        # is a day old; b lost its stamp. Neither moves; the next ones do.
        self.assertNotIn(a, moves)
        self.assertNotIn(b, moves)
        self.assertEqual(moves[0], low[2], r.stdout)
        # Seen from the planner: a was weighed and kept for its commit time.
        self.assertIn(f"  keep  {a}: changed within 48 h (2026-11-19T03:00:00Z)", r.stdout + self.keep_trace(a))

    def keep_trace(self, fn):
        """The planner's reason for fn, read from the module (the dry run lists
        only what is still over the budget at the end)."""
        ctx = MS.Ctx.__new__(MS.Ctx)
        ctx.now = MS.stamp_latest(NOW)[0]
        ctx.work_top = self.w.shared
        ctx.work_store = self.w.store
        old = dict(os.environ)
        try:
            os.environ.update(self.w.env)
            ctx.dirty = MS.dirty_paths(self.w.shared)
            ctx.changes = MS.last_changes(self.w.shared, [os.path.basename(self.w.root)])
            e = [x for x in MI.load_pool(self.w.root, "this")[0] if x["fn"] == fn][0]
            return f"  keep  {fn}: {ctx.protect_reason(e, self.w.root)}"
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_pool_arguments_outside_the_store_are_refused(self):
        self.seed_root()
        for bad in (self.w.outside, os.path.join(self.w.shared, ".claude-memory"), self.w.tmp):
            r = self.w.run("--settle", "--dry-run", bad)
            self.assertEqual(r.returncode, 1, (bad, r.stdout))
            self.assertIn("not a pool directory directly in", r.stderr)
        link = os.path.join(self.w.store, HOST + "-linked")
        os.symlink(self.w.outside, link)
        r = self.w.run("--settle", "--dry-run", link)
        self.assertEqual(r.returncode, 1, r.stdout)
        r = self.w.run("--settle", "--dry-run")
        self.assertNotIn("-linked", r.stdout, "a symlinked pool is never listed")

    def test_a_pool_no_directory_maps_to_is_still_settled(self):
        """Own fit needs no session directory: a pool named for a directory
        that exists nowhere settles like any other."""
        ghost = os.path.join(self.w.store, HOST + key("/nowhere/at/all"))
        for i in range(70):
            self.w.entry(ghost, f"g{i:03d}", long_desc(i), modified=f"2026-09-{1 + i % 28:02d}T00:00:00Z")
        self.w.commit_push(self.w.shared, "ghost pool")
        r = self.w.run("--settle", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(dry_moves(r.stdout))
        r = self.w.run("--settle")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.w.status()["last_attempt_result"], "ok")
        self.assertTrue(self.w.status()["pools"][os.path.basename(ghost)]["moved"])


class DryRun(Base):
    def test_dry_run_writes_nothing(self):
        self.seed_root()
        before = self.w.snapshot(self.w.tmp)
        refs = self.w.git(self.w.remote, "for-each-ref")
        r = self.w.run("--settle", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(dry_moves(r.stdout))
        self.assertEqual(self.w.snapshot(self.w.tmp), before, "the dry run changed a file")
        self.assertEqual(self.w.git(self.w.remote, "for-each-ref"), refs)
        self.assertFalse(os.path.exists(self.w.state))
        self.assertFalse(os.path.exists(self.w.clone))


class Controls(Base):
    def test_disabled(self):
        self.seed_root()
        r = self.w.run("--settle", extra={"MEMORY_SETTLE": "0"})
        self.assertEqual(r.returncode, 0, r.stderr)
        st = self.w.status()
        self.assertEqual(set(st), STATUS_KEYS)
        self.assertEqual(st["last_attempt_result"], "disabled")
        self.assertFalse(os.path.exists(self.w.clone))

    def test_manual_settle_honors_the_env_file_off_switch(self):
        self.seed_root()
        env_file = os.path.join(self.w.home, ".config", "ops", "memory-settle.env")
        with open(env_file, "a", encoding="utf-8") as fh:
            fh.write('MEMORY_SETTLE=1\nMEMORY_SETTLE="0"\n')
        head = self.w.git(self.w.shared, "rev-parse", "HEAD")
        before = self.w.snapshot(self.w.store)
        dry = self.w.run("--settle", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("MEMORY_SETTLE=0 (an apply run would do nothing)", dry.stdout)
        self.assertTrue(dry_moves(dry.stdout), "the fixture must contain entries eligible to move")
        for extra in (None, {"MEMORY_SETTLE": "1"}):
            with self.subTest(extra=extra):
                run = self.w.run("--settle", extra=extra)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(self.w.status()["last_attempt_result"], "disabled")
                self.assertEqual(self.w.git(self.w.shared, "rev-parse", "HEAD"), head)
                self.assertEqual(self.w.snapshot(self.w.store), before)
        # A padded pause must never start moving entries, in the file or exported by hand: systemd
        # keeps the blanks inside quotes, so the two readers could disagree on whether it is a pause.
        base = f"MEMORY_SETTLE_OWNER=1\nMEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT={self.w.shared}\n"
        for line, extra in [('MEMORY_SETTLE=" 0 "', None), ("MEMORY_SETTLE=1", {"MEMORY_SETTLE": " 0 "})]:
            with self.subTest(line=line, extra=extra):
                self.w.write(env_file, f"{base}{line}\n")
                dry = self.w.run("--settle", "--dry-run", extra=extra)
                self.assertEqual(dry.returncode, 1, dry.stdout + dry.stderr)
                self.assertIn("blank", dry.stderr)
                run = self.w.run("--settle", extra=extra)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("blank", self.w.status()["error"])
                self.assertEqual(self.w.git(self.w.shared, "rev-parse", "HEAD"), head)
                self.assertEqual(self.w.snapshot(self.w.store), before)

    def test_lock_held_by_another_mover(self):
        self.seed_root()
        os.makedirs(self.w.state)
        with open(os.path.join(self.w.state, "memory-settle.lock"), "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            r = self.w.run("--settle", extra={"MEMORY_SETTLE_LOCK_WAIT": "0"})
            r2 = self.w.run("--restore", "x", extra={"MEMORY_SETTLE_LOCK_WAIT": "0"})
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertEqual(r2.returncode, 75, r2.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.w.state, "memory-settle-status.json")))
        self.assertFalse(os.path.exists(self.w.clone))

class Status(Base):
    """The status file as the gate reads it (Lane B's check): schema 1,
    last_attempt_at on every run, last_success_at refreshed by ok, noop and
    protected-only runs, ISO 8601 with Z, and the per-pool counts."""

    ISO = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(Z|[+-]\d\d:\d\d)$"

    def test_success_refreshes_on_ok_noop_and_protected_only(self):
        self.seed_root()
        for when, extra in (("2026-11-20T03:10:00Z", None), ("2026-11-21T03:10:00Z", None)):
            r = self.w.run("--settle", extra=dict({"MEMORY_SETTLE_NOW": when}, **(extra or {})))
            self.assertEqual(r.returncode, 0, r.stderr)
            st = self.w.status()
            self.assertIs(type(st["schema"]), int)
            self.assertEqual(st["schema"], 1)
            self.assertEqual((st["last_attempt_at"], st["last_success_at"]), (when, when), st["last_attempt_result"])
            self.assertRegex(st["last_attempt_at"], self.ISO)
        self.assertEqual(st["last_attempt_result"], "noop")
        pool = st["pools"][os.path.basename(self.w.root)]
        self.assertTrue({"total", "described", "moved", "protected_overflow", "protected_reasons"} <= set(pool), pool)
        # Protected-only: a new overflow whose only movable candidates are uncommitted.
        self.w.git(self.w.shared, "pull", "-q", "--ff-only")
        for i in range(20):
            self.w.entry(self.w.root, f"reference-a{i:03d}", long_desc(900 + i), modified="2026-08-01T00:00:00Z")
        self.w.commit_push(self.w.shared, "more")
        # Every live entry gets an uncommitted edit, so no overflow entry may move.
        for fn in os.listdir(self.w.root):
            if fn.endswith(".md") and fn != "MEMORY.md":
                with open(os.path.join(self.w.root, fn), "a") as fh:
                    fh.write("uncommitted\n")
        r = self.w.run("--settle", extra={"MEMORY_SETTLE_NOW": "2026-11-22T03:10:00Z"})
        self.assertEqual(r.returncode, 0, r.stderr)
        st = self.w.status()
        pool = st["pools"][os.path.basename(self.w.root)]
        self.assertEqual((st["last_attempt_result"], pool["moved"]), ("noop", 0))
        self.assertGreater(pool["protected_overflow"], 0)
        self.assertEqual(pool["protected_reasons"], {"uncommitted change in the shared checkout": pool["protected_overflow"]})
        self.assertEqual(st["last_success_at"], "2026-11-22T03:10:00Z", "a protected-only run is a success")

    def test_disabled_writes_the_attempt_and_keeps_the_last_success(self):
        self.seed_root()
        self.assertEqual(self.w.run("--settle").returncode, 0)
        r = self.w.run("--settle", extra={"MEMORY_SETTLE": "0", "MEMORY_SETTLE_NOW": "2026-11-21T03:10:00Z"})
        self.assertEqual(r.returncode, 0)
        st = self.w.status()
        self.assertEqual((st["last_attempt_result"], st["last_attempt_at"], st["last_success_at"]),
                         ("disabled", "2026-11-21T03:10:00Z", "2026-11-20T03:10:00Z"))


class Health(Base):
    def rows(self):
        with open(os.path.join(self.w.state, "memory-health.tsv")) as fh:
            lines = fh.read().splitlines()
        head = lines[0].split("\t")
        return [dict(zip(head, l.split("\t"))) for l in lines[1:]]

    def test_each_run_appends_one_row_with_the_nights_duplicates(self):
        self.seed_root()
        # A lessons paragraph in the shared checkout, and two entries added in
        # the last 24 hours: one repeats the paragraph, one is new.
        les = os.path.join(self.w.shared, "CONTEXT", "projects", "zoo-lessons.md")
        self.w.write(les, "## Walrus gateway\n\nWalrus gateway firmware rollback: hold the walrus reset button "
                          "for ten seconds, then reflash the walrus gateway firmware.\n")
        self.w.entry(self.w.root, "feedback-walrus-gateway-firmware-rollback",
                     "Walrus gateway firmware rollback needs the walrus reset button held ten seconds",
                     typ="feedback", modified="2026-11-19T12:00:00Z")
        self.w.entry(self.w.root, "feedback-quokka-badge-printer", "Quokka badge printer jams on glossy stock",
                     typ="feedback", modified="2026-11-19T12:00:00Z")
        self.w.commit_push(self.w.shared, "two new entries", date="2026-11-19T12:00:00Z",
                           paths=(".claude-memory",))
        r = self.w.run("--settle")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        rows = self.rows()
        self.assertEqual(len(rows), 1, "the settle appends its own row")
        row, st = rows[0], self.w.status()
        self.assertEqual((row["v"], row["run_id"], row["outcome"], row["commit"]),
                         ("1", st["last_attempt_at"], "ok", st["commit"]))
        moved = st["pools"][os.path.basename(self.w.root)]["moved"]
        self.assertEqual(row["moved"], str(moved))
        self.assertEqual(json.loads(row["pools"])[os.path.basename(self.w.root)], [74 - moved, moved])
        self.assertEqual((row["dupes_scored"], row["dupes"]), ("2", "1"))
        with open(os.path.join(self.w.state, "memory-dupes.jsonl")) as fh:
            dl = [json.loads(l) for l in fh]
        self.assertEqual(len(dl), 2)
        hit = [d for d in dl if d["duplicate"]][0]
        self.assertTrue(hit["entry"].endswith("/feedback-walrus-gateway-firmware-rollback.md"))
        self.assertEqual(hit["best_ref"], os.path.realpath(les) + ":3")
        self.assertEqual(hit["best_source"], "lessons")
        self.assertGreaterEqual(hit["score"], 4.0)
        self.assertGreaterEqual(len(hit["matched_words"]), 2)
        for d in dl:
            self.assertEqual(set(d), {"v", "run_id", "time", "entry", "added_at", "best_ref", "best_source",
                                      "score", "matched_words", "duplicate"}, "refs and scores, never bodies")
        # The entries added more than 24 hours before the next run are not scored again.
        r = self.w.run("--settle", extra={"MEMORY_SETTLE_NOW": "2026-11-21T03:10:00Z"})
        row = self.rows()[-1]
        self.assertEqual((row["outcome"], row["dupes_scored"], row["dupes"]), ("noop", "0", "0"))
        r = self.w.run("--health", extra={"MEMORY_SETTLE_NOW": "2026-11-21T03:10:00Z"})
        self.assertIn("already recorded", r.stdout)
        self.assertEqual(len(self.rows()), 2, "one row per attempt")

    def test_unmeasured_never_zero(self):
        r = self.w.run("--health")
        self.assertEqual(r.returncode, 0, r.stderr)
        row = self.rows()[0]
        for col in ("outcome", "moved", "dupes_scored", "dupes", "pools"):
            self.assertEqual(row[col], "unmeasured", col)
        self.seed_root()
        r = self.w.run("--settle", extra={"MEMORY_SETTLE": "0"})
        row = self.rows()[-1]
        self.assertEqual((row["outcome"], row["dupes_scored"], row["dupes"]), ("disabled", "unmeasured", "unmeasured"))


class Backfill(Base):
    def test_backfill_preserves_a_metadata_block_with_comments(self):
        originals = (
            "---\nname: commented\nmetadata: # provenance\n  type: feedback\n---\nbody\n",
            "---\nname: indented-comment\nmetadata:\n    # provenance\n  type: feedback\n---\nbody\n",
        )
        for i, original in enumerate(originals):
            self.w.write(os.path.join(self.w.root, f"comment-{i}.md"), original)
        self.w.commit_push(self.w.shared, "commented metadata", date="2026-10-05T10:20:30-04:00")
        r = subprocess.run([sys.executable, "-I", "-B", BACKFILL, "--apply", self.w.root], env=self.w.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        for i, original in enumerate(originals):
            path = os.path.join(self.w.root, f"comment-{i}.md")
            self.assertEqual(slurp(path), original.replace(
                "  type: feedback\n", "  type: feedback\n  modified: 2026-10-05T10:20:30-04:00\n"),
                "add one child to the existing map, retaining its indentation and comments")
            self.assertEqual(MI.parse_frontmatter(path)["type"], "feedback")

    def test_backfill_dry_run_apply_and_idempotence(self):
        pool = self.w.root
        stamped = self.w.entry(pool, "has-stamp", "stamped", modified="2026-10-01T00:00:00Z")
        bare = self.w.entry(pool, "no-stamp", "unstamped")
        nometa = os.path.join(pool, "no-meta.md")
        self.w.write(nometa, '---\nname: no-meta\ndescription: "no metadata block"\n---\nbody\n')
        crlf = os.path.join(pool, "crlf.md")
        with open(crlf, "wb") as fh:
            fh.write(b'---\r\nname: crlf\r\ndescription: "windows endings"\r\nmetadata:\r\n  type: feedback\r\n---\r\nbody\r\n')
        invalid = self.w.entry(pool, "bad-stamp", "bad", modified="soon")
        self.w.commit_push(self.w.shared, "entries", date="2026-10-05T10:20:30-04:00")
        untracked = self.w.entry(pool, "untracked", "never committed")
        os.makedirs(os.path.join(pool, "_archive"))
        archived = self.w.entry(os.path.join(pool, "_archive"), "archived", "not live")
        snap = self.w.snapshot(self.w.shared)
        r = subprocess.run([sys.executable, "-I", "-B", BACKFILL, pool], env=self.w.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.w.snapshot(self.w.shared), snap, "the dry run writes nothing")
        self.assertIn(f"would-stamp\t{bare}\t2026-10-05T10:20:30-04:00", r.stdout)
        self.assertIn("left alone", r.stdout)
        self.assertIn(f"skip\t{untracked}\tno commit changes it", r.stdout)
        self.assertNotIn("archived", r.stdout)
        old = {p: slurp(p, "rb") for p in (stamped, bare, nometa, crlf, invalid)}
        r = subprocess.run([sys.executable, "-I", "-B", BACKFILL, "--apply", pool], env=self.w.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(slurp(stamped, "rb"), old[stamped])
        self.assertEqual(slurp(invalid, "rb"), old[invalid])
        new = slurp(bare, "rb")
        self.assertEqual(new, old[bare].replace(b"  type: reference\n",
                                                b"  type: reference\n  modified: 2026-10-05T10:20:30-04:00\n"))
        self.assertEqual(slurp(nometa, "rb"), old[nometa].replace(
            b'"no metadata block"\n---', b'"no metadata block"\nmetadata:\n  modified: 2026-10-05T10:20:30-04:00\n---'))
        self.assertEqual(slurp(crlf, "rb"), old[crlf].replace(
            b"  type: feedback\r\n", b"  type: feedback\r\n  modified: 2026-10-05T10:20:30-04:00\r\n"))
        self.assertEqual(MI.parse_frontmatter(bare)["modified"], "2026-10-05T10:20:30-04:00")
        self.assertNotIn(b"modified", slurp(archived, "rb"))
        snap = self.w.snapshot(self.w.shared)
        r = subprocess.run([sys.executable, "-I", "-B", BACKFILL, "--apply", pool], env=self.w.env,
                           capture_output=True, text=True)
        self.assertEqual(self.w.snapshot(self.w.shared), snap, "a second apply changes nothing")


# --- local mode (2026-12-04) --------------------------------------------------------------
#
# Why pin it: on a team box the settle commits in the checkout the owner's own sessions work
# in, on whatever branch is checked out, with or without a remote. What would go wrong
# without these cases, and not be seen until an owner lost work: an unrelated staged or dirty
# file swept into the settle's commit or changed on disk; a dirty MEMORY.md or entry
# overwritten; a write during a merge or rebase; a first archive path that a path-limited
# commit silently leaves out; a killed run that leaves index.lock behind or half-moved files;
# a fetch, a push or a new remote (one owner's own backup remote must never receive a push);
# restore or health reading the wrong tree. Every case runs in throwaway repositories under
# the sandbox, with the outside sentinel checked after each (Base.tearDown).

LOCAL_GIT = r"""#!/usr/bin/env bash
# A git at the process boundary for local mode: logs each subcommand to GIT_LOG, and in
# FAKE_LOCAL's modes stops the mover (kill -9 of the python that ran git) or runs a hook.
args=("$@"); i=0; sub=""
while [ $i -lt ${#args[@]} ]; do
  a="${args[$i]}"
  if [ "$a" = "-C" ] || [ "$a" = "-c" ]; then i=$((i+2)); continue; fi
  case "$a" in -*) i=$((i+1)); continue ;; esac
  sub="$a"; break
done
[ -n "${GIT_LOG:-}" ] && printf '%s\n' "$sub" >> "$GIT_LOG"
case ",${FAKE_LOCAL:-}," in
  *,kill-at-update-ref,*) [ "$sub" = update-ref ] && { kill -9 "$PPID"; exit 1; } ;;
esac
case ",${FAKE_LOCAL:-}," in
  *,ref-updated-but-failed,*)
    if [ "$sub" = update-ref ]; then "$REAL_GIT" "$@" || exit $?; exit 128; fi ;;
esac
case ",${FAKE_LOCAL:-}," in
  *,kill-after-update-ref,*)
    if [ "$sub" = update-ref ]; then "$REAL_GIT" "$@" || exit $?; : > "$FAKE_MARK"; exit 0; fi
    if [ "$sub" = update-index ] && [ -e "$FAKE_MARK" ]; then kill -9 "$PPID"; exit 1; fi ;;
esac
case ",${FAKE_LOCAL:-}," in
  *,hook-at-update-ref,*) [ "$sub" = update-ref ] && { bash "$FAKE_HOOK" || exit 97; } ;;
esac
case ",${FAKE_LOCAL:-}," in
  *,hook-at-commit-tree,*) [ "$sub" = commit-tree ] && { bash "$FAKE_HOOK" || exit 97; } ;;
esac
exec "$REAL_GIT" "$@"
"""


class LocalBase(Base):
    """The owner's checkout (the World's shared repo) as the configured harness root."""

    def setUp(self):
        super().setUp()
        self.top = self.w.shared
        self.envf = os.path.join(self.w.home, ".config", "ops", "memory-settle.env")
        self.rel_pool = self.w.rel(self.w.root)
        self.configure()
        self.lgit = os.path.join(self.w.tmp, "lbin")
        os.makedirs(self.lgit)
        self.w.write(os.path.join(self.lgit, "git"), LOCAL_GIT)
        os.chmod(os.path.join(self.lgit, "git"), 0o755)
        self.gitlog = os.path.join(self.w.tmp, "git-log")

    def configure(self, body=None):
        self.w.write(self.envf, body if body is not None else
                     f"MEMORY_SETTLE_OWNER=1\nMEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT={self.top}\n")

    def on_main(self, origin=False):
        self.w.git(self.top, "checkout", "-q", "-b", "main")
        if not origin:
            self.w.git(self.top, "remote", "remove", "origin")

    def commit(self, msg, date="2026-10-01T00:00:00Z", paths=(".",)):
        self.w.git(self.top, "add", "-A", "--", *paths)
        self.w.git(self.top, "commit", "--quiet", "-m", msg, date=date)

    def seed(self, n=72):
        self.w.overflow_root(n)
        self.commit("seed root pool")

    def mi(self, *args, fake=None, extra=None):
        e = {"PATH": self.lgit + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"), "GIT_LOG": self.gitlog,
             "FAKE_MARK": os.path.join(self.w.tmp, "fake-mark")}
        if fake:
            e["FAKE_LOCAL"] = fake
        e.update(extra or {})
        return self.w.run(*args, extra=e)

    def head(self, rev="HEAD"):
        return self.w.git(self.top, "rev-parse", rev).strip()

    def porcelain(self):
        return self.w.git(self.top, "status", "--porcelain=v1", "--untracked-files=all")

    def changed(self, rev="HEAD"):
        return set(self.w.git(self.top, "show", "--name-only", "--no-renames", "--format=", rev).split())

    def tree(self, rev, rel_dir):
        out = self.w.git(self.top, "ls-tree", "--name-only", rev, rel_dir + "/")
        return sorted(os.path.basename(x) for x in out.split("\n") if x)

    def journal(self):
        return os.path.join(self.w.state, "memory-settle-journal.json")

    def index_lock(self):
        return os.path.join(self.top, ".git", "index.lock")

    def plan(self):
        r = self.mi("--settle", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        moves = dry_moves(r.stdout)
        self.assertTrue(moves, r.stdout)
        return moves

    def committed_check(self, rev="HEAD"):
        """memory-index --check of the pool exactly as rev holds it."""
        dest = tempfile.mkdtemp(dir=self.w.tmp, prefix="export-")
        arch = subprocess.run([REAL_GIT, "-C", self.top, "archive", "--format=tar", rev, self.rel_pool],
                              capture_output=True, check=True)
        subprocess.run(["tar", "-x", "-C", dest], input=arch.stdout, check=True)
        r = subprocess.run([sys.executable, "-I", "-B", IDX, "--check", os.path.join(dest, self.rel_pool)],
                           capture_output=True, text=True)
        return r.stdout, slurp(os.path.join(dest, self.rel_pool, "MEMORY.md"))

    def owner_snapshot(self):
        """The checkout as the owner sees it: everything but .git/objects, where a refused run
        may leave unreachable objects (never a ref, the index or a file)."""
        return [r for r in self.w.snapshot(self.top) if not r[0].startswith(os.path.join(".git", "objects"))]

    def assert_untouched(self, before_head, snap, why):
        self.assertEqual(self.head(), before_head, why + ": HEAD moved")
        self.assertEqual(self.w.snapshot(self.top), snap, why + ": the checkout changed")
        self.assertFalse(os.path.exists(self.journal()), why + ": a journal was left")


class LocalMode(LocalBase):
    def test_without_origin_on_main_commits_only_its_paths(self):
        self.on_main(origin=False)
        self.seed()
        self.assertFalse(os.path.exists(os.path.join(self.w.root, "_archive")), "the archive is new")
        plan = self.plan()
        before = {fn: sha(os.path.join(self.w.root, fn)) for fn in plan}
        old = self.head()
        master = self.head("master")
        idx, gidx = os.path.join(self.w.root, "MEMORY.md"), os.path.join(self.top, ".git", "index")
        os.chmod(idx, 0o644)
        modes = (stat.S_IMODE(os.stat(idx).st_mode), stat.S_IMODE(os.stat(gidx).st_mode))
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("memory settle (local mode): ok", r.stdout)
        st = self.w.status()
        self.assertEqual(set(st), STATUS_KEYS)
        self.assertEqual(st["last_attempt_result"], "ok")
        self.assertEqual(st["commit"], self.head())
        self.assertFalse(st["pending_delivery"])
        self.assertEqual(self.head("HEAD^"), old, "one commit, on top of the owner's HEAD")
        self.assertEqual(self.w.git(self.top, "symbolic-ref", "--short", "HEAD").strip(), "main")
        self.assertEqual(self.w.git(self.top, "for-each-ref", "--format=%(refname)", "refs/heads"),
                         "refs/heads/main\nrefs/heads/master\n", "no other branch was made")
        self.assertEqual(self.head("master"), master, "the branch not checked out is not moved")
        self.assertEqual(self.changed(), {f"{self.rel_pool}/{fn}" for fn in plan}
                         | {f"{self.rel_pool}/_archive/{fn}" for fn in plan} | {f"{self.rel_pool}/MEMORY.md"})
        self.assertEqual(self.w.git(self.top, "log", "-1", "--format=%s").strip(),
                         f"chore(memory): archive {len(plan)} entries past the digest fit")
        # The new archive path is committed and staged as HEAD has it: the tree is clean.
        self.assertEqual(self.tree("HEAD", self.rel_pool + "/_archive"), sorted(plan))
        self.assertEqual(self.porcelain(), "", "index and worktree agree with the new HEAD")
        for fn, h in before.items():
            self.assertFalse(os.path.lexists(os.path.join(self.w.root, fn)))
            self.assertEqual(sha(os.path.join(self.w.root, "_archive", fn)), h, "byte-identical move")
        check, committed = self.committed_check()
        self.assertEqual(committed, check, "the committed index is the generated one")
        self.assertEqual(slurp(os.path.join(self.w.root, "MEMORY.md")), committed)
        self.assertEqual((stat.S_IMODE(os.stat(idx).st_mode), stat.S_IMODE(os.stat(gidx).st_mode)), modes,
                         "the rewritten MEMORY.md and index keep their permission bits")
        self.assertEqual(self.w.git(self.top, "remote"), "", "no remote was added")
        self.assertFalse(os.path.exists(self.w.clone), "local mode makes no clone")
        self.assertFalse(os.path.exists(self.index_lock()))
        self.assertFalse(os.path.exists(self.journal()))
        r = self.mi("--settle", extra={"MEMORY_SETTLE_NOW": "2026-11-21T03:10:00Z"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.w.status()["last_attempt_result"], "noop")

    def test_with_origin_never_fetches_adds_a_remote_or_pushes(self):
        self.on_main(origin=True)
        self.seed()
        remote_refs = self.w.git(self.w.remote, "for-each-ref")
        remotes = self.w.git(self.top, "remote", "-v")
        r = self.mi("--settle", "--dry-run")
        self.assertIn("(local mode)", r.stdout)
        self.assertIn("on main", r.stdout)
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.w.status()["last_attempt_result"], "ok")
        self.assertEqual(self.w.git(self.w.remote, "for-each-ref"), remote_refs, "the remote is untouched")
        self.assertEqual(self.w.git(self.top, "remote", "-v"), remotes)
        self.assertFalse(os.path.exists(os.path.join(self.top, ".git", "FETCH_HEAD")))
        self.assertFalse(os.path.exists(self.w.clone))
        used = set(slurp(self.gitlog).split())
        self.assertFalse(used & {"fetch", "push", "pull", "clone", "remote", "ls-remote", "merge", "rebase"}, used)
        self.assertEqual(self.w.git(self.top, "rev-parse", "origin/master").strip(),
                         self.w.git(self.w.remote, "rev-parse", "master").strip())

    def test_unrelated_staged_and_dirty_work_survives_byte_for_byte(self):
        self.on_main()
        self.seed()
        t = self.top
        for name in ("notes.txt", "both.txt"):
            self.w.write(os.path.join(t, name), "committed\n")
        self.commit("owner files")
        self.w.write(os.path.join(t, "notes.txt"), "edited, not staged\n")
        self.w.write(os.path.join(t, "staged.txt"), "a new file, staged\n")
        self.w.git(t, "add", "staged.txt")
        self.w.write(os.path.join(t, "both.txt"), "staged version\n")
        self.w.git(t, "add", "both.txt")
        self.w.write(os.path.join(t, "both.txt"), "worktree version on top\n")
        self.w.write(os.path.join(t, "untracked.txt"), "untracked\n")
        # In the pool: a committed entry with an unstaged edit, a new untracked entry, and the
        # MEMORY.md a session start regenerated from both (an unstaged change).
        edited = os.path.join(self.w.root, "reference-r071.md")
        with open(edited, "a") as fh:
            fh.write("an owner's edit in progress\n")
        newe = self.w.entry(self.w.root, "reference-zz-owner-new", "an entry the owner has not committed",
                            modified="2026-11-19T00:00:00Z")
        MI_index(self.w.root)
        plan = self.plan()
        mine = ["notes.txt", "both.txt", "staged.txt", "untracked.txt", self.w.rel(edited), self.w.rel(newe)]
        bytes_before = {p: slurp(os.path.join(t, p), "rb") for p in mine}
        cached = self.w.git(t, "diff", "--cached", "--name-status")
        stages = self.w.git(t, "ls-files", "-s", "--", "notes.txt", "both.txt", "staged.txt")
        unstaged = self.w.git(t, "diff", "--name-status")
        old = self.head()
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head("HEAD^"), old)
        moved = {f"{self.rel_pool}/{fn}" for fn in plan if fn != "reference-r071.md"}
        self.assertTrue(moved)
        changed = self.changed()
        self.assertEqual(changed - {f"{self.rel_pool}/MEMORY.md"},
                         moved | {p.replace(self.rel_pool + "/", self.rel_pool + "/_archive/") for p in moved},
                         "the commit holds the moves and the index, nothing of the owner's")
        for p in mine:
            self.assertEqual(slurp(os.path.join(t, p), "rb"), bytes_before[p], f"{p} changed on disk")
        self.assertEqual(self.w.git(t, "diff", "--cached", "--name-status"), cached, "the staged set changed")
        self.assertEqual(self.w.git(t, "ls-files", "-s", "--", "notes.txt", "both.txt", "staged.txt"), stages)
        self.assertEqual(self.w.git(t, "diff", "--name-status", "--", "notes.txt", "both.txt", self.w.rel(edited)),
                         "\n".join(l for l in unstaged.splitlines() if not l.endswith("MEMORY.md")) + "\n")
        committed = self.w.git(t, "show", f"HEAD:{self.rel_pool}/MEMORY.md")
        self.assertNotIn("reference-zz-owner-new", committed, "an uncommitted entry never gets a committed line")
        self.assertNotIn("owner's edit", self.w.git(t, "show", f"HEAD:{self.w.rel(edited)}"))
        check, _c = self.committed_check()
        self.assertEqual(committed, check)
        # The worktree index is what memory-index generates from the worktree as it now stands
        # (the owner's uncommitted entry keeps its line; the moved entries have none), while the
        # committed one holds committed entries only (from the settle's review).
        idx = os.path.join(self.w.root, "MEMORY.md")
        wt_check = subprocess.run([sys.executable, "-I", "-B", IDX, "--check", self.w.root],
                                  capture_output=True, text=True).stdout
        self.assertEqual(slurp(idx), wt_check)
        self.assertIn("reference-zz-owner-new", slurp(idx))
        self.assertIn(f" M {self.rel_pool}/MEMORY.md", self.porcelain())

    def test_a_staged_index_refuses_its_pool_and_changes_nothing(self):
        self.on_main()
        self.seed()
        idx = os.path.join(self.w.root, "MEMORY.md")
        with open(idx, "a") as fh:
            fh.write("an owner's staged line\n")
        self.w.git(self.top, "add", self.w.rel(idx))
        cached = self.w.git(self.top, "diff", "--cached")
        r = self.mi("--settle", "--dry-run")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(f"an apply run would refuse: pool {os.path.basename(self.w.root)} not settled", r.stdout)
        snap, old = self.w.snapshot(self.top), self.head()
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        st = self.w.status()
        self.assertEqual(st["last_attempt_result"], "failed")
        self.assertIn("MEMORY.md: it has a staged change", st["error"])
        self.assertEqual(st["pools"][os.path.basename(self.w.root)]["moved"], 0)
        self.assert_untouched(old, snap, "a staged index")
        self.assertEqual(self.w.git(self.top, "diff", "--cached"), cached)

    def test_moved_counts_only_what_a_landed_commit_carries(self):
        """Status honesty (the review, 2026-12-04): planned and moved are separate counts. A run
        rolled back before its commit landed reports zero moved; a run that failed after its commit
        landed (another pool refused) reports the landed moves as moved, since they are."""
        self.on_main()
        self.seed()
        plan = self.plan()
        pool = os.path.basename(self.w.root)
        hook = os.path.join(self.w.tmp, "hook.sh")
        self.w.write(hook, f'cd "{self.top}"\nc=$("$REAL_GIT" commit-tree "HEAD^{{tree}}" -p HEAD -m concurrent)\n'
                           f'"$REAL_GIT" update-ref refs/heads/main "$c"\n')
        r = self.mi("--settle", fake="hook-at-update-ref", extra={"FAKE_HOOK": hook})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        st = self.w.status()
        self.assertEqual(st["last_attempt_result"], "failed")
        self.assertEqual((st["pools"][pool]["planned"], st["pools"][pool]["moved"]), (len(plan), 0))
        # A second pool settles while the root pool is refused (its MEMORY.md is staged).
        ghost = os.path.join(self.w.store, HOST + key("/nowhere/at/all"))
        for i in range(70):
            self.w.entry(ghost, f"g{i:03d}", long_desc(i), modified=f"2026-09-{1 + i % 28:02d}T00:00:00Z")
        MI_index(ghost)
        self.commit("a second pool")
        idx = os.path.join(self.w.root, "MEMORY.md")
        with open(idx, "a") as fh:
            fh.write("an owner's staged line\n")
        self.w.git(self.top, "add", self.w.rel(idx))
        old = self.head()
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        st = self.w.status()
        self.assertEqual(st["last_attempt_result"], "failed")
        self.assertNotEqual(self.head(), old, "the second pool's commit landed")
        self.assertEqual(st["commit"], self.head())
        landed = self.tree("HEAD", self.w.rel(ghost) + "/_archive")
        g = st["pools"][os.path.basename(ghost)]
        self.assertTrue(landed)
        self.assertEqual((g["planned"], g["moved"]), (len(landed), len(landed)))
        self.assertEqual((st["pools"][pool]["planned"], st["pools"][pool]["moved"]), (0, 0))
        # A clean run: planned and moved agree.
        self.w.git(self.top, "reset", "-q", "--", self.w.rel(idx))
        self.w.git(self.top, "checkout", "-q", "--", self.w.rel(idx))
        r = self.mi("--settle", extra={"MEMORY_SETTLE_NOW": "2026-11-21T03:10:00Z"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        p = self.w.status()["pools"][pool]
        self.assertEqual((p["planned"], p["moved"]), (len(plan), len(plan)))

    def test_a_worktree_index_symlink_is_left_in_place(self):
        self.on_main()
        self.seed()
        idx = os.path.join(self.w.root, "MEMORY.md")
        target = os.path.join(self.w.outside, "owner-index.md")
        self.w.write(target, "owner's index\n")
        os.unlink(idx)
        os.symlink(target, idx)
        old, snap = self.head(), self.owner_snapshot()
        for args in (("--settle", "--dry-run"), ("--settle",)):
            with self.subTest(args=args):
                r = self.mi(*args)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("MEMORY.md: the worktree copy is not a regular file", r.stdout + r.stderr)
                self.assertEqual(os.readlink(idx), target)
                self.assertEqual((self.head(), self.owner_snapshot()), (old, snap))
                self.assertEqual(slurp(target), "owner's index\n")

    def test_a_hidden_worktree_change_does_not_get_overwritten(self):
        self.on_main()
        self.seed()
        idx = os.path.join(self.w.root, "MEMORY.md")
        path = self.w.rel(idx)
        old = self.head()
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                self.w.git(self.top, "update-index", "--" + flag, path)
                with open(idx, "ab") as fh:
                    fh.write(b"the owner's local text\n")
                before = slurp(idx, "rb")
                self.assertEqual(self.porcelain(), "")
                r = self.mi("--settle")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(slurp(idx, "rb"), before)
                self.assertEqual(self.head(), old)
                self.assertIn("skip-worktree or assume-unchanged", r.stderr)
                self.w.git(self.top, "update-index", "--no-" + flag, path)

    def test_a_git_operation_in_progress_or_a_detached_head_refuses(self):
        self.on_main()
        self.seed()
        gd = os.path.join(self.top, ".git")
        head = self.head()
        cases = {
            "MERGE_HEAD": lambda: self.w.write(os.path.join(gd, "MERGE_HEAD"), head + "\n"),
            "rebase-merge": lambda: os.makedirs(os.path.join(gd, "rebase-merge")),
            "CHERRY_PICK_HEAD": lambda: self.w.write(os.path.join(gd, "CHERRY_PICK_HEAD"), head + "\n"),
            "BISECT_LOG": lambda: self.w.write(os.path.join(gd, "BISECT_LOG"), "git bisect start\n"),
            "index.lock": lambda: self.w.write(os.path.join(gd, "index.lock"), "another git\n"),
            "detached HEAD": lambda: self.w.git(self.top, "checkout", "-q", "--detach"),
        }
        undo = {
            "MERGE_HEAD": lambda: os.unlink(os.path.join(gd, "MERGE_HEAD")),
            "rebase-merge": lambda: os.rmdir(os.path.join(gd, "rebase-merge")),
            "CHERRY_PICK_HEAD": lambda: os.unlink(os.path.join(gd, "CHERRY_PICK_HEAD")),
            "BISECT_LOG": lambda: os.unlink(os.path.join(gd, "BISECT_LOG")),
            "index.lock": lambda: os.unlink(os.path.join(gd, "index.lock")),
            "detached HEAD": lambda: self.w.git(self.top, "checkout", "-q", "main"),
        }
        for name, make in cases.items():
            with self.subTest(name):
                make()
                snap = self.owner_snapshot()
                r = self.mi("--settle", extra={"MEMORY_SETTLE_INDEX_WAIT": "0"})
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(self.w.status()["last_attempt_result"], "failed")
                self.assertIn("detached HEAD" if name == "detached HEAD" else name, self.w.status()["error"])
                self.assertEqual(self.head(), head)
                self.assertEqual(self.owner_snapshot(), snap, f"{name}: the checkout changed")
                self.assertFalse(os.path.exists(self.journal()), f"{name}: a journal was left")
                if name == "index.lock":
                    self.assertEqual(slurp(os.path.join(gd, "index.lock")), "another git\n",
                                     "another command's lock is never removed")
                undo[name]()
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_session_lock_held_for_a_moment_is_waited_out(self):
        self.on_main()
        self.seed()
        lock = self.index_lock()
        self.w.write(lock, "a session's git\n")
        hook = os.path.join(self.w.tmp, "hook.sh")
        # The lock is there through the preflight and the plan, and goes a second after the
        # run starts waiting for it, as a session's commit would.
        self.w.write(hook, f'( sleep 1; rm -f "{lock}" ) >/dev/null 2>&1 &\n')
        r = self.mi("--settle", fake="hook-at-commit-tree",
                    extra={"FAKE_HOOK": hook, "MEMORY_SETTLE_INDEX_WAIT": "30"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.w.status()["last_attempt_result"], "ok")
        self.assertEqual(self.porcelain(), "")
        self.assertFalse(os.path.exists(lock))

    def test_a_change_while_preparing_refuses_and_keeps_the_owner_edit(self):
        self.on_main()
        self.seed()
        plan = self.plan()
        victim = os.path.join(self.w.root, plan[0])
        hook = os.path.join(self.w.tmp, "hook.sh")
        self.w.write(hook, f'printf "an edit while the settle prepared\\n" >> "{victim}"\n')
        old = self.head()
        r = self.mi("--settle", fake="hook-at-commit-tree", extra={"FAKE_HOOK": hook})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("changed while it prepared", self.w.status()["error"])
        self.assertEqual(self.head(), old)
        self.assertTrue(slurp(victim).endswith("an edit while the settle prepared\n"))
        self.assertEqual(self.porcelain(), f" M {self.w.rel(victim)}\n", "only the owner's edit is left")
        self.assertFalse(os.path.exists(os.path.join(self.w.root, "_archive")))
        self.assertFalse(os.path.exists(self.journal()))
        self.assertFalse(os.path.exists(self.index_lock()))

    def test_an_entry_pinned_and_committed_after_selection_stays_live(self):
        self.on_main()
        self.seed()
        first = self.plan()[0]
        path = os.path.join(self.w.root, first)
        plan_settle = MS.plan_settle

        def plan_before_owner_commits(ctx, pools):
            reports = plan_settle(ctx, pools)
            self.w.write(path, slurp(path).replace("metadata:\n", "metadata:\n  pinned: true\n"))
            self.commit("owner pins an entry", paths=(self.w.rel(path),))
            return reports

        with patch.dict(os.environ, self.w.env, clear=True), patch.object(
                MS, "plan_settle", side_effect=plan_before_owner_commits):
            self.assertEqual(MS.local_settle_apply(self.top, []), 1)
        self.assertIn("moved while the run planned", self.w.status()["error"])
        self.assertEqual(self.w.git(self.top, "log", "-1", "--format=%s").strip(), "owner pins an entry")
        self.assertIn("pinned: true", slurp(path))
        self.assertEqual(self.porcelain(), "")

    def test_a_branch_that_moved_before_the_swap_rolls_back(self):
        self.on_main()
        self.seed()
        plan = self.plan()
        before = {fn: sha(os.path.join(self.w.root, fn)) for fn in plan}
        hook = os.path.join(self.w.tmp, "hook.sh")
        # Another writer moves the branch without the index (which the settle holds locked).
        self.w.write(hook, f'cd "{self.top}"\nc=$("$REAL_GIT" commit-tree "HEAD^{{tree}}" -p HEAD -m concurrent)\n'
                           f'"$REAL_GIT" update-ref refs/heads/main "$c"\n')
        porcelain = self.porcelain()
        r = self.mi("--settle", fake="hook-at-update-ref", extra={"FAKE_HOOK": hook})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("update-ref", self.w.status()["error"])
        self.assertEqual(self.w.git(self.top, "log", "-1", "--format=%s").strip(), "concurrent",
                         "the other writer's commit stands")
        for fn, h in before.items():
            self.assertEqual(sha(os.path.join(self.w.root, fn)), h, f"{fn} is back, byte-identical")
        self.assertFalse(os.path.exists(os.path.join(self.w.root, "_archive")), "the archive the run made is gone")
        self.assertEqual(self.porcelain(), porcelain)
        self.assertFalse(os.path.exists(self.journal()))
        self.assertFalse(os.path.exists(self.index_lock()))

    def test_a_run_killed_before_its_commit_is_undone_next_time(self):
        self.on_main()
        self.seed()
        plan = self.plan()
        before = {fn: sha(os.path.join(self.w.root, fn)) for fn in plan}
        old = self.head()
        r = self.mi("--settle", fake="kill-at-update-ref")
        self.assertEqual(r.returncode, -9, r.stdout + r.stderr)
        self.assertTrue(os.path.exists(self.journal()))
        self.assertTrue(os.path.exists(self.index_lock()), "the stopped run's index.lock is left")
        self.assertTrue(os.path.exists(os.path.join(self.w.root, "_archive", plan[0])), "moves were made")
        self.assertEqual(self.head(), old)
        # The owner keeps working meanwhile: an unrelated edit and a new entry.
        self.w.write(os.path.join(self.top, "owner.txt"), "written after the stop\n")
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"undid {len(plan)} uncommitted move(s)", r.stdout)
        self.assertEqual(self.head("HEAD^"), old, "one settle commit after the recovery")
        for fn, h in before.items():
            self.assertEqual(sha(os.path.join(self.w.root, "_archive", fn)), h)
        self.assertEqual(slurp(os.path.join(self.top, "owner.txt")), "written after the stop\n")
        self.assertEqual(self.porcelain(), "?? owner.txt\n")
        self.assertFalse(os.path.exists(self.journal()))
        self.assertFalse(os.path.exists(self.index_lock()))

    def test_recovery_refuses_an_archive_redirected_after_the_stop(self):
        self.on_main()
        self.seed()
        name = self.plan()[0]
        r = self.mi("--settle", fake="kill-at-update-ref")
        self.assertEqual(r.returncode, -9, r.stdout + r.stderr)
        archive = os.path.join(self.w.root, "_archive")
        external_dir = os.path.join(self.w.outside, "relocated-archive")
        os.rename(archive, external_dir)
        os.symlink(external_dir, archive)
        external_entry = os.path.join(external_dir, name)
        before = sha(external_entry)
        old = self.head()
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("is no longer a directory inside the memory store", r.stderr)
        self.assertEqual(sha(external_entry), before)
        self.assertFalse(os.path.lexists(os.path.join(self.w.root, name)))
        self.assertEqual(self.head(), old)
        self.assertTrue(os.path.exists(self.journal()))

    def test_a_run_killed_after_its_commit_has_its_index_finished(self):
        self.on_main()
        self.seed()
        plan = self.plan()
        old = self.head()
        r = self.mi("--settle", fake="kill-after-update-ref")
        self.assertEqual(r.returncode, -9, r.stdout + r.stderr)
        new = self.head()
        self.assertNotEqual(new, old, "the commit landed")
        self.assertTrue(os.path.exists(self.journal()))
        r = self.mi("--settle", extra={"MEMORY_SETTLE_NOW": "2026-11-21T03:10:00Z"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"finished the index of commit {new[:12]}", r.stdout)
        self.assertEqual(self.head(), new, "nothing more to move")
        self.assertEqual(self.w.status()["last_attempt_result"], "noop")
        self.assertEqual(self.porcelain(), "", "the index agrees with HEAD again")
        self.assertEqual(self.w.git(self.top, "ls-files", f"{self.rel_pool}/_archive").split(),
                         [f"{self.rel_pool}/_archive/{fn}" for fn in sorted(plan)])
        self.assertFalse(os.path.exists(self.index_lock()))

    def test_a_failure_after_the_commit_landed_records_it_and_its_moves(self):
        """Status honesty: when git reports a failure after the compare-and-swap moved the branch, the
        run still fails (the next run finishes its index), but the status names the landed commit and
        counts its moves as moved, since they are on the branch."""
        self.on_main()
        self.seed()
        plan = self.plan()
        r = self.mi("--settle", fake="ref-updated-but-failed")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        st = self.w.status()
        self.assertEqual(st["last_attempt_result"], "failed")
        self.assertEqual(st["commit"], self.head(), "the landed commit is recorded")
        p = st["pools"][os.path.basename(self.w.root)]
        self.assertEqual((p["planned"], p["moved"]), (len(plan), len(plan)))

    def test_a_ref_update_reported_as_failed_after_landing_is_recovered(self):
        self.on_main()
        self.seed()
        plan = self.plan()
        old = self.head()
        r = self.mi("--settle", fake="ref-updated-but-failed")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        new = self.head()
        self.assertNotEqual(new, old, "the ref moved despite the reported failure")
        self.assertTrue(os.path.isfile(os.path.join(self.w.root, "_archive", plan[0])))
        self.assertTrue(os.path.exists(self.journal()))
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.porcelain(), "")
        self.assertFalse(os.path.exists(self.journal()))

    def test_recovery_preserves_work_staged_while_waiting_for_the_index(self):
        self.on_main()
        self.seed()
        plan = self.plan()
        r = self.mi("--settle", fake="kill-after-update-ref")
        self.assertEqual(r.returncode, -9, r.stdout + r.stderr)
        # Simulate a session that can stage while recovering from a failure
        # that left the journal but released index.lock.
        os.unlink(self.index_lock())
        entry = os.path.join(self.w.root, "_archive", plan[0])
        path = self.w.rel(entry)
        real_take = MS.take_index_lock

        def take_after_owner_stages(top, nonce):
            with open(entry, "ab") as fh:
                fh.write(b"the owner's follow-up\n")
            self.w.git(top, "add", path)
            return real_take(top, nonce)

        with patch.dict(os.environ, self.w.env, clear=True), patch.object(
                MS, "take_index_lock", side_effect=take_after_owner_stages):
            MS.local_recover(self.top)
        self.assertTrue(self.w.git(self.top, "show", ":" + path).endswith("the owner's follow-up\n"))
        self.assertEqual(self.porcelain(), f"M  {path}\n")

    def test_recovery_can_release_a_lock_after_interrupted_cleanup(self):
        self.on_main()
        self.seed()
        old = self.head()
        with patch.dict(os.environ, self.w.env, clear=True), patch.object(
                MS, "release_index_lock", side_effect=OSError("interrupted during lock cleanup")):
            self.assertEqual(MS.local_settle_apply(self.top, []), 1)
        new = self.head()
        self.assertNotEqual(new, old)
        self.assertTrue(os.path.exists(self.index_lock()))
        r = self.mi("--settle", extra={"MEMORY_SETTLE_INDEX_WAIT": "0"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.porcelain(), "")
        self.assertFalse(os.path.exists(self.index_lock()))
        self.assertFalse(os.path.exists(self.journal()))

    def test_restore_in_local_mode_and_an_occupied_live_path(self):
        self.on_main()
        self.seed()
        plan = self.plan()
        self.assertEqual(self.mi("--settle").returncode, 0)
        self.w.write(os.path.join(self.top, "staged.txt"), "staged across the restore\n")
        self.w.git(self.top, "add", "staged.txt")
        arch = os.path.join(self.w.root, "_archive", plan[0])
        h = sha(arch)
        r = self.mi("--restore", plan[0][:-3], "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would move", r.stdout)
        settled = self.head()
        r = self.mi("--restore", plan[0][:-3])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head("HEAD^"), settled)
        self.assertEqual(self.w.git(self.top, "log", "-1", "--format=%s").strip(), "chore(memory): restore 1 archived entry")
        self.assertEqual(self.changed(), {f"{self.rel_pool}/_archive/{plan[0]}", f"{self.rel_pool}/{plan[0]}",
                                          f"{self.rel_pool}/MEMORY.md"})
        self.assertEqual(sha(os.path.join(self.w.root, plan[0])), h)
        self.assertEqual(self.porcelain(), "A  staged.txt\n", "the owner's staged file is still staged, alone")
        # An occupied live path is refused and both files keep their bytes.
        live = os.path.join(self.w.root, plan[1])
        self.w.write(live, "the owner wrote this name again\n")
        h1 = sha(os.path.join(self.w.root, "_archive", plan[1]))
        r = self.mi("--restore", plan[1][:-3])
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("the live path is occupied", r.stderr)
        self.assertEqual(slurp(live), "the owner wrote this name again\n")
        self.assertEqual(sha(os.path.join(self.w.root, "_archive", plan[1])), h1)
        self.assertEqual(self.head("HEAD^"), settled)

    def test_restore_does_not_replace_a_live_path_created_after_the_guard(self):
        self.on_main()
        self.seed()
        name = self.plan()[0]
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 0, r.stderr)
        settled = self.head()
        live = os.path.join(self.w.root, name)
        archived = os.path.join(self.w.root, "_archive", name)
        archive_sha = sha(archived)
        makedirs = os.makedirs

        def owner_creates_live_path(path, *args, **kwargs):
            makedirs(path, *args, **kwargs)
            if path == self.w.root:
                with open(live, "x") as fh:
                    fh.write("the owner recreated this memory\n")

        with patch.dict(os.environ, self.w.env, clear=True), patch.object(
                MS.os, "makedirs", side_effect=owner_creates_live_path):
            self.assertEqual(MS.restore_main([name], self.top), 1)
        self.assertEqual(slurp(live), "the owner recreated this memory\n")
        self.assertEqual(sha(archived), archive_sha)
        self.assertEqual(self.head(), settled)

    def test_a_session_index_write_during_the_settle_is_not_overwritten(self):
        """A review finding: a session's index writer rewrote MEMORY.md after the settle's
        last check, and the settle then overwrote it, dropping the line of an entry the owner
        had not committed. The writer now waits on the settle's lock and skips; the settle
        leaves the worktree index as memory-index generates it from the worktree."""
        self.on_main()
        self.seed()
        self.w.entry(self.w.root, "reference-zz-owner-new", "an entry the owner has not committed",
                     modified="2026-11-19T00:00:00Z")
        idx = os.path.join(self.w.root, "MEMORY.md")
        real_write = MS.write_bytes_atomic
        session = {}

        def a_session_starts_first(path, data):
            if path == idx and not session:
                # A session start regenerates this pool's index right after the settle's
                # final check of the file, through the same CLI the SessionStart hook runs.
                session["r"] = subprocess.run([sys.executable, "-I", "-B", IDX, self.w.root],
                                              env=dict(self.w.env, MEMORY_INDEX_SETTLE_WAIT="1"),
                                              capture_output=True, text=True, timeout=60)
            return real_write(path, data)

        with patch.dict(os.environ, self.w.env, clear=True), patch.object(
                MS, "write_bytes_atomic", side_effect=a_session_starts_first):
            self.assertEqual(MS.settle_main([], None), 0)
        self.assertTrue(session, "the settle wrote the index")
        self.assertEqual(session["r"].returncode, 0, session["r"].stderr)
        self.assertIn("skipped", session["r"].stderr, "the session's writer waited on the settle's lock, then skipped")
        check = subprocess.run([sys.executable, "-I", "-B", IDX, "--check", self.w.root],
                               capture_output=True, text=True).stdout
        self.assertEqual(slurp(idx), check, "the worktree index is what memory-index generates from the worktree")
        self.assertIn("reference-zz-owner-new", slurp(idx), "an uncommitted entry keeps its line")
        self.assertNotIn("reference-zz-owner-new", self.w.git(self.top, "show", f"HEAD:{self.rel_pool}/MEMORY.md"))

    def test_health_reads_the_owner_checkout(self):
        self.on_main()
        self.seed()
        self.w.entry(self.w.root, "feedback-quokka-badge-printer", "Quokka badge printer jams on glossy stock",
                     typ="feedback", modified="2026-11-19T12:00:00Z")
        self.commit("a new entry", date="2026-11-19T12:00:00Z")
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.w.state, "memory-health.tsv")) as fh:
            lines = fh.read().splitlines()
        row = dict(zip(lines[0].split("\t"), lines[1].split("\t")))
        st = self.w.status()
        self.assertEqual((row["outcome"], row["commit"], row["run_id"]), ("ok", st["commit"], st["last_attempt_at"]))
        moved = st["pools"][os.path.basename(self.w.root)]["moved"]
        self.assertEqual(json.loads(row["pools"])[os.path.basename(self.w.root)], [73 - moved, moved])
        self.assertEqual(row["dupes_scored"], "1", "the night's new entry is scored from the owner's history")
        r = self.mi("--health")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already recorded", r.stdout)


class LocalConfig(LocalBase):
    def test_bad_configuration_is_refused_never_guessed(self):
        # The template has no other mode to fall back to: a missing, empty or other mode is refused.
        self.on_main(origin=True)
        self.seed()
        sub = os.path.join(self.top, "sub")
        os.makedirs(sub)
        cases = [
            ("", "this template runs the settle in local mode only"),
            ("MEMORY_SETTLE_MODE=clone\n", "this template runs the settle in local mode only"),
            ("MEMORY_SETTLE_MODE=bogus\n", "this template runs the settle in local mode only"),
            ("MEMORY_SETTLE_MODE=\n", "this template runs the settle in local mode only"),
            ("MEMORY_SETTLE_MODE=local\n", "local mode needs MEMORY_SETTLE_ROOT"),
            ("MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT=relative/path\n", "local mode needs MEMORY_SETTLE_ROOT"),
            (f"MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT={sub}\n", "is not the top of a git checkout"),
        ]
        snap, old = self.w.snapshot(self.top), self.head()
        for body, want in cases:
            with self.subTest(body):
                self.configure("MEMORY_SETTLE_OWNER=1\n" + body)
                r = self.mi("--settle", "--dry-run")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(want, r.stderr)
                r = self.mi("--settle")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertEqual(self.w.status()["last_attempt_result"], "failed")
                self.assertIn(want, self.w.status()["error"])
                r = self.mi("--restore", "anything")
                self.assertEqual(r.returncode, 1)
                self.assertIn(want, r.stderr)
                self.assertFalse(os.path.exists(self.w.clone), "never fell back to the clone and its push")
                self.assertEqual((self.head(), self.w.snapshot(self.top)), (old, snap))
        self.configure()
        r = self.mi("--settle", "--ops", self.w.outside)
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not MEMORY_SETTLE_ROOT", self.w.status()["error"])

    def test_the_environment_selects_local_mode_as_systemd_passes_it(self):
        self.on_main()
        self.seed()
        # systemd passes the file's lines as the environment: the two agree, and the run goes.
        r = self.mi("--settle", extra={"MEMORY_SETTLE_MODE": "local", "MEMORY_SETTLE_ROOT": self.top})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("(local mode)", r.stdout)
        self.assertFalse(os.path.exists(self.w.clone))

    def test_an_environment_the_file_does_not_match_is_refused(self):
        """Each session's index writer reads the file, not systemd's environment, to decide
        whether to take the settle's lock; a local run the file does not describe could race
        it unlocked."""
        self.on_main()
        self.seed()
        snap, old = self.owner_snapshot(), self.head()
        for body in ("MEMORY_SETTLE_OWNER=1\n", f"MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT={self.w.outside}\n"):
            with self.subTest(body):
                self.configure(body)
                r = self.mi("--settle", extra={"MEMORY_SETTLE_MODE": "local", "MEMORY_SETTLE_ROOT": self.top})
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("differs from", self.w.status()["error"])
                self.assertEqual((self.head(), self.owner_snapshot()), (old, snap))

    def test_env_forms_systemd_reads_differently_are_refused(self):
        """Fail closed (a review finding): a hand run must never read the settle's settings
        differently from systemd, so any escaped, expanded, partly quoted or continued form
        of them is refused; plain lines, whole-value quotes included, still work."""
        self.on_main()
        self.seed()
        t = self.top
        bad = [
            f"MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT={t}\\ \n",
            f"MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT=\\{t}\n",
            f"MEMORY_SETTLE_MODE=lo\\\ncal\nMEMORY_SETTLE_ROOT={t}\n",
            f'MEMORY_SETTLE_MODE="local\nMEMORY_SETTLE_ROOT={t}\n',
            f"MEMORY_SETTLE_MODE='lo'cal\nMEMORY_SETTLE_ROOT={t}\n",
            "MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT=$HOME/OPS\n",
            f"MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT=`echo {t}`\n",
            f'OTHER="a\nMEMORY_SETTLE_MODE=local\n"\nMEMORY_SETTLE_ROOT={t}\n',
            f"OTHER=a\\\nMEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT={t}\n",
            f"export MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT={t}\n",
        ]
        snap, old = self.owner_snapshot(), self.head()
        for body in bad:
            with self.subTest(body):
                self.configure("MEMORY_SETTLE_OWNER=1\n" + body)
                r = self.mi("--settle", "--dry-run")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("systemd", r.stderr)
                r = self.mi("--settle")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("systemd", self.w.status()["error"])
                self.assertFalse(os.path.exists(self.w.clone), "never read as clone mode")
                self.assertEqual((self.head(), self.owner_snapshot()), (old, snap))
        for body in (f'MEMORY_SETTLE_MODE="local"\nMEMORY_SETTLE_ROOT=\'{t}\'\n',
                     f"# a comment with a \\ and a ' quote\nMEMORY_SETTLE_MODE = local\nMEMORY_SETTLE_ROOT={t}  \n"):
            with self.subTest(body):
                self.configure("MEMORY_SETTLE_OWNER=1\n" + body)
                r = self.mi("--settle", "--dry-run")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("(local mode)", r.stdout)

    def test_a_padded_value_is_refused_as_the_timer_skips_it(self):
        """One reader for the hand run and the timer (the second review, 2026-12-04): systemd keeps
        the spaces inside quotes, so MEMORY_SETTLE_MODE=" local " is not local to the drop-in's
        condition and the timer skips. A hand run must not read it as local either: a quoted value
        with a leading or trailing blank is refused, in the file and in the environment."""
        self.on_main()
        self.seed()
        t = self.top
        snap, old = self.owner_snapshot(), self.head()
        cases = [(f'MEMORY_SETTLE_MODE=" local "\nMEMORY_SETTLE_ROOT={t}\n', None),
                 (f"MEMORY_SETTLE_MODE=' local'\nMEMORY_SETTLE_ROOT={t}\n", None),
                 (f'MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT=" {t}"\n', None),
                 (f"MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT='{t}\t'\n", None),
                 (f"MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT={t}\n",
                  {"MEMORY_SETTLE_MODE": " local ", "MEMORY_SETTLE_ROOT": t}),
                 (f"MEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT={t}\n",
                  {"MEMORY_SETTLE_MODE": "local", "MEMORY_SETTLE_ROOT": t + " "})]
        for body, env in cases:
            with self.subTest(body=body, env=env):
                self.configure("MEMORY_SETTLE_OWNER=1\n" + body)
                r = self.mi("--settle", "--dry-run", extra=env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("blank", r.stderr)
                r = self.mi("--settle", extra=env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("blank", self.w.status()["error"])
                self.assertFalse(os.path.exists(self.w.clone), "never read as another mode")
                self.assertEqual((self.head(), self.owner_snapshot()), (old, snap))

    def test_an_executable_commit_hook_is_refused_not_skipped(self):
        """Our rule is never to bypass hooks, and local mode commits with plumbing, which runs
        none: a checkout with a commit hook is refused, in the dry run and the apply run."""
        self.on_main()
        self.seed()
        hooks = os.path.join(self.top, ".git", "hooks")
        os.makedirs(hooks, exist_ok=True)
        self.w.write(os.path.join(hooks, "pre-commit.sample"), "#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(hooks, "pre-commit.sample"), 0o755)
        self.w.write(os.path.join(hooks, "commit-msg"), "#!/bin/sh\nexit 0\n")   # present, not executable
        alt = os.path.join(self.w.tmp, "hookdir")
        cases = [("pre-commit", hooks, None), ("commit-msg", hooks, None), ("pre-merge-commit", hooks, None),
                 ("prepare-commit-msg", hooks, None), ("post-commit", hooks, None),
                 ("pre-commit", alt, alt)]
        for name, d, hooks_path in cases:
            with self.subTest(f"{name} in {d}"):
                os.makedirs(d, exist_ok=True)
                h = os.path.join(d, name)
                self.w.write(h, "#!/bin/sh\nexit 0\n")
                os.chmod(h, 0o755)
                if hooks_path:
                    self.w.git(self.top, "config", "core.hooksPath", hooks_path)
                snap, old = self.owner_snapshot(), self.head()
                r = self.mi("--settle", "--dry-run")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"an apply run would refuse: {self.top}: an executable {name} hook", r.stdout)
                r = self.mi("--settle")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"executable {name} hook", self.w.status()["error"])
                self.assertEqual((self.head(), self.owner_snapshot()), (old, snap))
                os.chmod(h, 0o644)
                if hooks_path:
                    self.w.git(self.top, "config", "--unset", "core.hooksPath")
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_spaces_before_env_assignments_match_systemd(self):
        self.on_main(origin=True)
        self.seed()
        self.configure(f"MEMORY_SETTLE_OWNER=1\nMEMORY_SETTLE_MODE = local\nMEMORY_SETTLE_ROOT = {self.top}\n")
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("(local mode)", r.stdout)
        self.assertFalse(os.path.exists(self.w.clone))
        self.assertNotIn("fetch", slurp(self.gitlog).splitlines())

    def test_a_journal_from_the_other_mode_is_refused(self):
        self.on_main()
        self.seed()
        self.w.write(self.journal(), json.dumps({"v": 1, "clone": self.w.clone, "head": self.head(), "moves": []}))
        snap, old = self.w.snapshot(self.top), self.head()
        r = self.mi("--settle")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not this checkout's local run", self.w.status()["error"])
        self.assertEqual((self.head(), self.w.snapshot(self.top)), (old, snap))

    def test_the_index_writer_waits_then_skips_while_the_settle_holds_its_lock(self):
        self.on_main()
        self.seed(5)
        idx = os.path.join(self.w.root, "MEMORY.md")
        os.makedirs(self.w.state, exist_ok=True)
        outside_pool = os.path.join(self.w.outside, "pool")
        self.w.entry(outside_pool, "o1", "a pool outside the configured checkout", modified="2026-09-01T00:00:00Z")

        def write(directory, wait="1", **extra):
            return subprocess.run([sys.executable, "-I", "-B", IDX, directory],
                                  env=dict(self.w.env, MEMORY_INDEX_SETTLE_WAIT=wait, **extra),
                                  capture_output=True, text=True, timeout=60)

        fd = os.open(os.path.join(self.w.state, "memory-settle.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.w.write(idx, "stale\n")
            t0 = time.monotonic()
            r = write(self.w.root)
            took = time.monotonic() - t0
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("skipped", r.stderr)
            self.assertEqual(slurp(idx), "stale\n", "nothing written while the settle holds its lock")
            self.assertGreaterEqual(took, 0.9, "it waited for the lock first")
            self.assertLess(took, 30)
            # A session can inherit overrides from its shell. The timer still
            # runs with the settings in the file, and the session must serialize with it.
            for extra in ({"MEMORY_SETTLE_MODE": "clone"}, {"MEMORY_SETTLE_ROOT": self.w.outside}):
                with self.subTest(extra=extra):
                    r = write(self.w.root, wait="0", **extra)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertIn("skipped", r.stderr)
                    self.assertEqual(slurp(idx), "stale\n")
            r = write(outside_pool)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("o1", slurp(os.path.join(outside_pool, "MEMORY.md")), "no lock outside the checkout")
            # A box with no local mode configured has no settle, so the writer takes no lock.
            self.configure("MEMORY_SETTLE_OWNER=1\n")
            r = write(self.w.root, wait="0")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotEqual(slurp(idx), "stale\n", "no settle configured: writes as before")
            self.configure()
        finally:
            os.close(fd)
        self.w.write(idx, "stale\n")
        r = write(self.w.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("skipped", r.stderr)
        self.assertNotEqual(slurp(idx), "stale\n", "the lock free, it writes")

    def test_a_held_checkout_lock_waits_then_does_not_run(self):
        self.on_main()
        self.seed()
        fd = os.open(self.top, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            r = self.mi("--settle", extra={"MEMORY_SETTLE_LOCK_WAIT": "0"})
            r2 = self.mi("--restore", "x", extra={"MEMORY_SETTLE_LOCK_WAIT": "0"})
        finally:
            os.close(fd)
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertIn("holds", r.stderr)
        self.assertEqual(r2.returncode, 75, r2.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
