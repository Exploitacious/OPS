# memory_settle.py - the nightly memory mover (memory-index --settle), its way
# back (--restore) and its nightly row (--health). Not run on its own:
# bin/memory-index loads it for those three modes, with memory-index's own
# names (load_pool, digest_core, canonical_root, write_index, ...) already in
# this module's namespace; see "the settle, restore and health commands" in
# memory-index for why the code lives apart. Tests and
# memory-backfill-modified reach it through memory-index's settle_module().

import base64
import collections
import datetime
import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time


# --- settle: the nightly mover (2026-11-15) ----------------------------------
#
# Why: a memory pool fills faster than anyone prunes it, and a prune that
# needs the owner's sign-off reaches the owner as work. The settle drains a
# pool by level, not by age: each night it moves out of a pool the
# lowest-ranked entries the pool's real digest cannot describe, until the
# pool's own entries fit or every entry left over the budget is protected. A
# move is byte-for-byte into <pool>/_archive/, git-tracked and found by --find
# and --hint, so it is not a delete.
#
# Selection: each pool's own fit, exactly what `--digest-fit <pool>` measures
# (the pool digested alone, no root section). While any own entry is listed
# by name only or not shown, the lowest-ranked one that is not protected is
# taken out and the pool measured again; a described entry is never moved,
# even when every entry below it is protected. Why own fit and not the
# combined digest a project session sees: in a project digest the root
# pool's feedback entries rank above the project's own, so a combined
# setpoint lets the root's volume decide each project pool's size (on its
# first dry run that rule archived 32 of one project pool's 51 entries and
# the pool's described count did not change). Pools are independent, so no
# session directory is needed.
#
# Never moved: a pinned entry; a type user entry; a file with any uncommitted
# change (untracked, staged or not) in the checkout on this box; an
# entry changed in the last SETTLE_FLOOR seconds, by the later of its
# metadata.modified stamp and the last commit that touched it (an old entry
# can carry a recent committed correction); an entry with no valid stamp
# (file times differ between checkouts, so they cannot date a move; the
# memory-backfill-modified script stamps the old ones once); a future stamp or
# commit time; a symlink, a non-regular file or an occupied archive path.
#
# Git. The template runs the settle in local mode only (the "local mode"
# section below): it commits in the owner's checkout through a checked write
# path and never fetches, adds a remote or pushes. Moves are journaled
# ($STATE/memory-settle-journal.json) before they happen, so a failed or
# killed run is finished or put back at the next start, and only paths the
# journal names are touched. One lock ($STATE/memory-settle.lock, a bounded
# wait) keeps two movers (settle, restore) apart, and each session's index
# writer takes it too (memory-index, "the index writer").
#
# Outcome: $STATE/memory-settle-status.json, written atomically after every
# apply run, schema STATUS_SCHEMA (the gate check and the health reader read
# it): ok (entries moved and committed), noop (nothing to move), failed, or
# disabled (MEMORY_SETTLE=0). Only a landed commit or a valid no-op advances
# last_success_at. pending_delivery is always false here (local mode pushes
# nothing); the field stays so the status schema matches every reader.
SETTLE_FLOOR = 48 * 3600
SETTLE_LOCK_WAIT = 60.0
SETTLE_GIT_TIMEOUT = 60
STATUS_SCHEMA = 1
STATUS_NAME = "memory-settle-status.json"
JOURNAL_NAME = "memory-settle-journal.json"
LOCK_NAME = "memory-settle.lock"
HEALTH_NAME = "memory-health.tsv"
STORE_NAME = ".claude-memory"


class SettleError(Exception):
    """A settle or restore that cannot go on; the message is the reason."""


class LandedError(SettleError):
    """A write that failed after its commit landed on the local branch. It
    carries the commit, so the status counts its moves as moved."""

    def __init__(self, message, commit):
        super().__init__(message)
        self.commit = commit


def state_dir():
    return settle_state_dir()  # memory-index's, so its index writer finds the same lock


_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d{1,9}))?)?"
                  r"\s*(Z|z|[+-]\d{2}(?::?\d{2})?)?)?$")
_UTC = datetime.timezone.utc


def stamp_latest(raw):
    """(epoch seconds, note) for a metadata.modified stamp: the LATEST instant
    it can mean, so the 48-hour floor errs toward keeping an entry. A stamp
    with a zone is exact (note None). Without a zone it is read as local time
    in the westernmost zone (UTC-12), and a bare date as the end of that day
    there; the note says so. (None, reason) when there is no stamp or it is not
    an ISO date or time."""
    s = (raw or "").strip()
    if not s:
        return None, "no metadata.modified stamp"
    m = _ISO.match(s)
    if not m:
        return None, f"metadata.modified {clean(s)[:40]!r} is not an ISO date or time"
    y, mo, d, hh, mi, ss, frac, zone = m.groups()
    try:
        if hh is None:
            t = datetime.datetime(int(y), int(mo), int(d), 23, 59, 59, tzinfo=_UTC)
            return (t + datetime.timedelta(hours=12)).timestamp(), "date only, read as its latest instant"
        micro = int((frac or "0")[:6].ljust(6, "0"))
        t = datetime.datetime(int(y), int(mo), int(d), int(hh), int(mi), int(ss or 0), micro, tzinfo=_UTC)
    except ValueError:
        return None, f"metadata.modified {clean(s)[:40]!r} is not a real date or time"
    if not zone:
        return (t + datetime.timedelta(hours=12)).timestamp(), "no zone, read as its latest instant"
    if zone in ("Z", "z"):
        return t.timestamp(), None
    sign = 1 if zone[0] == "+" else -1
    digits = zone[1:].replace(":", "")
    oh, om = int(digits[:2]), int(digits[2:4] or 0)
    if oh > 14 or om > 59:
        return None, f"metadata.modified {clean(s)[:40]!r} has an impossible zone"
    return (t - sign * datetime.timedelta(hours=oh, minutes=om)).timestamp(), None


def settle_now():
    """The settle's clock: MEMORY_SETTLE_NOW (an ISO time with a zone; the
    tests' fixed clock) or the real time."""
    raw = os.environ.get("MEMORY_SETTLE_NOW")
    if not raw:
        return time.time()
    t, note = stamp_latest(raw)
    if t is None or note:
        raise SettleError("MEMORY_SETTLE_NOW is not an ISO time with a zone")
    return t


def iso(t):
    return datetime.datetime.fromtimestamp(t, _UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_env(read_only=False):
    """The environment for every git the settle runs: no inherited repository
    pointers (a hook's GIT_DIR must not redirect a command), no prompt that
    could wait forever, C locale for parsing. read_only adds
    GIT_OPTIONAL_LOCKS=0, so status on the shared checkout never takes its
    index lock or rewrites its index."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                        "GIT_NAMESPACE", "GIT_PREFIX")}
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C", LANGUAGE="C",
               GIT_HTTP_LOW_SPEED_LIMIT="1000", GIT_HTTP_LOW_SPEED_TIME="30")
    if read_only:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def run_git(repo, args, timeout=SETTLE_GIT_TIMEOUT, read_only=False, check=True,
            input=None, env_extra=None, raw=False):
    """git -C repo <args> with a bounded wait; (returncode, stdout, stderr).
    git runs in a session of its own, so a timeout kills git and anything it
    started (ssh) by that process group, which this function created and
    whose id it holds; a plain kill of git alone can leave ssh holding the
    pipes. check raises SettleError on a non-zero exit or a timeout. input
    (bytes) is git's stdin, env_extra is added after git_env() strips the
    inherited repository pointers (local mode passes its own GIT_INDEX_FILE),
    and raw returns stdout as bytes."""
    cmd = ["git", "-C", repo] + list(args)
    env = git_env(read_only)
    if env_extra:
        env.update(env_extra)
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                             start_new_session=True)
    except OSError as e:
        raise SettleError(f"cannot run git: {e.strerror or e}") from None
    try:
        out, err = p.communicate(input=input, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            if os.getpgid(p.pid) == p.pid:  # the group start_new_session made, never ours
                os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.kill()
        out, err = p.communicate()
        raise SettleError(f"git {args[0]} timed out after {timeout} s") from None
    if not raw:
        out = out.decode("utf-8", "surrogateescape")
    err = err.decode("utf-8", "surrogateescape")
    if check and p.returncode != 0:
        raise SettleError(f"git {' '.join(args[:2])} failed ({p.returncode}): {clean(err)[:300]}")
    return p.returncode, out, err


def git_top(repo):
    rc, out, _e = run_git(repo, ["rev-parse", "--show-toplevel"], read_only=True, check=False)
    return os.path.realpath(out.strip()) if rc == 0 and out.strip() else None


def inside(path, parent):
    """True when realpath(path) is parent or below it (both resolved)."""
    p, q = os.path.realpath(path), os.path.realpath(parent)
    return p == q or p.startswith(q.rstrip(os.sep) + os.sep)


def file_sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def dirty_paths(top):
    """{repo-relative path: two-letter status} of every untracked, staged or
    unstaged path under the store in the checkout at top. Read-only: no
    index lock, no index refresh written."""
    _rc, out, _e = run_git(top, ["status", "--porcelain=v1", "-z", "--untracked-files=all",
                                 "--no-renames", "--ignored=no", "--", STORE_NAME], read_only=True)
    found = {}
    for rec in out.split("\0"):
        if len(rec) > 3:
            found[rec[3:]] = rec[:2]
    return found


def last_changes(top, pools):
    """{repo-relative path: latest commit time} of every path under the given
    pools in the history at top, from the full log (a --since cut can skip a
    commit whose date is skewed). Renames count as changes on both paths."""
    if not pools:
        return {}
    specs = [f"{STORE_NAME}/{name}/" for name in pools]
    _rc, out, _e = run_git(top, ["log", "--format=format:%x01%ct", "--name-only", "--no-renames",
                                 "-z", "--"] + specs, read_only=True, timeout=120)
    seen, t = {}, None
    for tok in out.split("\0"):
        for piece in tok.split("\n"):
            if not piece:
                continue
            if piece.startswith("\x01"):
                t = int(piece[1:])
            elif t is not None and piece not in seen:
                seen[piece] = t
    return seen


class Ctx:
    """One settle or restore: the shared checkout (authoritative for what a
    session sees and for uncommitted work), the tree the pools are read from
    (the same checkout in local mode; work_top None means that) and the clock."""

    def __init__(self, ops, work_top, dry):
        self.ops = ops
        self.shared_top = git_top(ops)
        if not self.shared_top:
            raise SettleError(f"{ops} is not a git checkout")
        self.work_top = work_top or self.shared_top
        self.dry = dry
        self.now = settle_now()
        self.host = host_key()
        if not self.host:
            raise SettleError("no memory host key on this machine")
        self.shared_store = os.path.join(self.shared_top, STORE_NAME)
        self.work_store = os.path.join(self.work_top, STORE_NAME)
        self.dirty = {}
        self.changes = {}

    def rel(self, path):
        return os.path.relpath(os.path.realpath(path), os.path.realpath(self.work_top))

    def protect_reason(self, e, pool_dir):
        """None when e may move, else why it may not (the never-moved list)."""
        if e["pinned"]:
            return "pinned"
        if e["type"] == "user":
            return "type user"
        rel = self.rel(e["path"])
        if rel in self.dirty:
            return f"uncommitted change in the shared checkout ({self.dirty[rel].strip() or '?'})"
        stamp, note = stamp_latest(e["modified"])
        if stamp is None:
            return note
        commit = self.changes.get(rel)
        if commit is None:
            return "no commit found for it"
        latest = max(stamp, commit)
        if latest > self.now:
            return f"future stamp or commit time ({iso(latest)})"
        if self.now - latest < SETTLE_FLOOR:
            return f"changed within {SETTLE_FLOOR // 3600} h ({iso(latest)})"
        why = move_refusal(e["path"], pool_dir, self.work_store)
        if why:
            return why
        return None


def move_refusal(src, pool_dir, store):
    """Why src may not be moved to pool_dir/_archive/, or None. The guard every
    move passes at selection and again just before it happens: the pool is a
    real directory directly in the store, the entry a regular file (not a
    link) directly in the pool, the archive a real directory or absent, and
    the destination free."""
    if not os.path.isdir(store) or os.path.islink(store):
        return "the store is not a real directory"
    if os.path.islink(pool_dir) or not os.path.isdir(pool_dir) \
            or os.path.dirname(os.path.realpath(pool_dir)) != os.path.realpath(store):
        return "the pool is not a real directory directly in the store"
    fn = os.path.basename(src)
    if os.path.dirname(os.path.abspath(src)) != os.path.abspath(pool_dir) \
            or not fn.endswith(".md") or fn == "MEMORY.md" or fn.startswith(".") or "\0" in fn:
        return "not an entry file directly in the pool"
    try:
        st = os.lstat(src)
    except OSError:
        return "the entry is gone"
    if not stat.S_ISREG(st.st_mode):
        return "a symlink or not a regular file"
    adir = os.path.join(pool_dir, ARCHIVE_DIR)
    if os.path.lexists(adir) and (os.path.islink(adir) or not os.path.isdir(adir)):
        return "the archive path is a symlink or not a directory"
    if os.path.lexists(os.path.join(adir, fn)):
        return "archive destination occupied"
    if not inside(src, store):
        return "outside the store"
    return None


def select_pools(ctx, args):
    """[(name, work dir, shown dir)] in name order. args name pool
    directories, each of which must be directly in the shared checkout's
    store (a path anywhere else is refused, never followed); none means every
    live pool of this machine's host key. Retired-host pools are left alone."""
    store = ctx.shared_store
    if args:
        names = []
        for a in args:
            r = os.path.realpath(a)
            if os.path.dirname(r) != os.path.realpath(store) or not os.path.isdir(r) or os.path.islink(a):
                raise SettleError(f"{a} is not a pool directory directly in {store}; refusing")
            names.append(os.path.basename(r))
        names = sorted(set(names))
    else:
        try:
            names = sorted(d for d in os.listdir(store)
                           if d.startswith(ctx.host + "-") and not os.path.islink(os.path.join(store, d))
                           and os.path.isdir(os.path.join(store, d)))
        except OSError as e:
            raise SettleError(f"cannot list {store}: {e.strerror or e}") from None
    out = []
    for n in names:
        work = os.path.join(ctx.work_store, n)
        if not os.path.isdir(work) or os.path.islink(work):
            continue  # not on the remote yet (never committed): nothing of it can move
        out.append((n, work, os.path.join(os.path.realpath(ctx.shared_store), n)))
    return out


def plan_settle(ctx, pools):
    """The moves, without making any: {pool name: report}, each report with
    "moves" (entries, lowest-ranked first) and the counts the status records.
    Each pool is measured alone, as `--digest-fit <pool>` measures it."""
    names = [n for n, _w, _s in pools]
    ctx.dirty = dirty_paths(ctx.shared_top)
    changes = last_changes(ctx.work_top, names)
    if ctx.work_top != ctx.shared_top:
        # A commit in the shared checkout that the work tree lacks is a change too.
        for k, v in last_changes(ctx.shared_top, names).items():
            changes[k] = max(v, changes.get(k, 0))
    ctx.changes = changes
    reports = {}
    for name, work, shown in pools:
        rep = {"moves": [], "protected_overflow": {}, "error": None}
        reports[name] = rep
        try:
            own, over = load_pool(work, "this", mtime_from=shown if work != shown else None)
        except DigestError as e:
            rep.update(status="error", error=str(e), entries=None)
            continue
        rep["entries"] = len(own) + over
        if over:
            rep.update(status="error", error=f"more than {DIGEST_MAX_FILES} entries; not measured")
            continue
        try:
            while True:
                # As digest_fit_main does: the pool is its own directory and its
                # own root, so no root section is loaded or shown.
                _t, fit, order, k, _j, srcs = digest_core(
                    work, ctx.ops, work, work, loaded=(own, 0, [], 0), show=(shown, shown))
                outside = [e for e in order[k:] if e["src"] == "this"]
                pick = None
                for e in reversed(outside):
                    why = ctx.protect_reason(e, work)
                    if why:
                        rep["protected_overflow"][e["fn"]] = why
                        continue
                    pick = e
                    break
                if pick is None:
                    break
                own = [e for e in own if e is not pick]
                rep["moves"].append(pick)
                rep["protected_overflow"].pop(pick["fn"], None)
        except DigestError as e:
            rep.update(status="error", error=str(e))
            continue
        still = {e["fn"] for e in outside}
        rep["protected_overflow"] = {fn: why for fn, why in rep["protected_overflow"].items() if fn in still}
        row = dict(zip(srcs, fit)).get("this") or (shown, 0, 0, 0, 0)
        _p, total, described, named, gone = row
        rep.update(after=total, described=described, named=named, not_shown=gone,
                   fits=not named and not gone,
                   status="fits" if not rep["moves"] and not named and not gone else
                   ("settled" if not named and not gone else "protected overflow"))
    return reports


def reason_class(why):
    """A protection reason without its detail (the time in parentheses, a
    quoted stamp), for the status counts."""
    return re.sub(r"'[^']*'", "'...'", re.sub(r"\s*\(.*$", "", why))


def status_pools(reports, work_store, landed):
    """The status file's per-pool counts. landed says whether this run's moves
    reached the branch (the compare-and-swap moved the ref). Status honesty
    (the review, 2026-12-04): "planned" is what the run selected, "moved" only
    what a landed commit carries, so a run that failed before its commit
    landed reports zero moved and never its plan."""
    out = {}
    for name, r in reports.items():
        classes = collections.Counter(reason_class(w) for w in r["protected_overflow"].values())
        # The per-pool keys (total, described, moved,
        # protected_overflow, protected_reasons), then detail: total and
        # described are the pool's own fit after this run's moves.
        planned = len(r["moves"])
        out[name] = {
            "total": r.get("after"), "described": r.get("described"),
            "planned": planned, "moved": planned if landed else 0,
            "protected_overflow": len(r["protected_overflow"]),
            "protected_reasons": dict(sorted(classes.items())),
            "named": r.get("named"), "not_shown": r.get("not_shown"), "fits": r.get("fits"),
            "entries_before": r.get("entries"), "archived": count_md(os.path.join(work_store, name, ARCHIVE_DIR)),
            "status": r.get("status"), "error": r.get("error"),
        }
    return out


def print_plan(ctx, reports, out=sys.stdout):
    w = out.write
    for name, r in reports.items():
        st = r.get("status")
        if st == "error":
            w(f"pool {name}: {st}: {r['error']}; {r.get('entries')} entries, nothing moves\n")
            continue
        n = len(r["moves"])
        w(f"pool {name}: {r['entries']} entries; {n} to archive; after: {r['after']} entries, "
          f"{r['described']} described, {r['named']} by name only, {r['not_shown']} not shown"
          f"{'' if r['fits'] else ' (still over: protected)'}\n")
        for e in r["moves"]:
            w(f"  move  {e['fn']}  ({e['type'] or 'no type'}, modified {e['modified'] or 'none'})\n")
        for fn, why in sorted(r["protected_overflow"].items()):
            w(f"  keep  {fn}: {why}\n")


def settle_result_error(reports):
    bad = [f"{n} ({r['status']}: {r['error']})" for n, r in reports.items()
           if r.get("status") == "error"]
    return ("pools not settled: " + "; ".join(bad)) if bad else None


# --- the journal and the status ------------------------------------------------


def journal_path():
    return os.path.join(state_dir(), JOURNAL_NAME)


def write_json_atomic(path, obj):
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=1, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def touched_pools(rels):
    """The pool directories (repo-relative) a set of moved paths sits in."""
    out = set()
    for r in rels:
        parts = r.split("/")
        if len(parts) >= 3 and parts[0] == STORE_NAME:
            out.add(f"{STORE_NAME}/{parts[1]}")
    return sorted(out)


def restore_refusal(src, dst, store):
    """The restore's guard: src a regular file in <pool>/_archive/ of a pool
    directly in the store, dst that pool's free live path."""
    # As on the archive path, a store symlink could lead outside the
    # checkout. Check it before following pools.
    if not os.path.isdir(store) or os.path.islink(store):
        return "the store is not a real directory"
    adir = os.path.dirname(src)
    pool_dir = os.path.dirname(adir)
    if os.path.basename(adir) != ARCHIVE_DIR or os.path.islink(adir) or os.path.islink(pool_dir) \
            or os.path.dirname(os.path.realpath(pool_dir)) != os.path.realpath(store):
        return "not an archived entry of a pool in the store"
    try:
        st = os.lstat(src)
    except OSError:
        return "the archived entry is gone"
    if not stat.S_ISREG(st.st_mode):
        return "a symlink or not a regular file"
    if os.path.dirname(dst) != pool_dir or os.path.lexists(dst):
        return "the live path is occupied"
    return None


# --- locking, status ------------------------------------------------------------


def take_lock():
    """An open, flock-ed lock file, or None when another mover still holds it
    after MEMORY_SETTLE_LOCK_WAIT seconds (default SETTLE_LOCK_WAIT)."""
    try:
        wait = float(os.environ.get("MEMORY_SETTLE_LOCK_WAIT", SETTLE_LOCK_WAIT))
    except ValueError:
        wait = SETTLE_LOCK_WAIT
    d = state_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    fh = open(os.path.join(d, LOCK_NAME), "a+")
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EACCES):
                fh.close()
                raise
        if time.monotonic() >= deadline:
            fh.close()
            return None
        time.sleep(0.2)


def read_status():
    try:
        with open(os.path.join(state_dir(), STATUS_NAME), "r", encoding="utf-8") as fh:
            s = json.load(fh)
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(now, result, error=None, commit=None, pending=False, pools=None):
    prev = read_status()
    st = {
        "schema": STATUS_SCHEMA,
        "box": (socket.gethostname() or "").strip().lower() or None,
        "last_attempt_at": iso(now),
        "last_attempt_result": result,
        "last_success_at": iso(now) if result in ("ok", "noop") else prev.get("last_success_at"),
        "commit": commit,
        "pending_delivery": bool(pending),
        "error": error,
        "pools": pools or {},
    }
    write_json_atomic(os.path.join(state_dir(), STATUS_NAME), st)
    return st


# --- local mode: the owner's own checkout (team boxes, 2026-12-04) -------------------
#
# Why: a box owns its pools alone and often has no remote to push to, and an
# owner may keep a backup remote of their own that the settle must never push
# to. So the settle commits in the checkout itself, and the mode is
# configuration, never inferred from the remotes: MEMORY_SETTLE_MODE=local
# and MEMORY_SETTLE_ROOT=<the box's harness checkout>, from the process
# environment when the name is set there (systemd loads them from the env
# file) and from the env file otherwise, so a hand run of --settle,
# --dry-run, --restore or --health on the box picks the same mode as the
# timer. No MEMORY_SETTLE_MODE line, or any other value, is refused, never
# guessed. The environment must match the file (each session's index writer
# reads only the file), and a form systemd could read differently is refused
# (memory-index settle_env_values).
#
# Local mode writes the checkout the owner's sessions work in, so its write
# path is checked: the
# settle lock, then an flock on the checkout directory itself (the lock the
# template's box sync takes, so the two never interleave); recovery of a
# journal a stopped run left; a refusal on a detached or unborn HEAD, a git
# operation in progress, unmerged entries or an index format it does not
# write; plan_settle unchanged; then for every path the run can touch (each
# entry, its destination, each regenerated MEMORY.md) the HEAD entry, the
# index entry, the worktree bytes and the status are captured, and a dirty or
# colliding path is refused. The commit is built off to the side: its tree
# is HEAD's tree plus exactly the run's paths (a temporary index file), so
# the owner's staged work can never ride along and a destination new to the
# index needs no `git add` first; the index text is generated from the
# committed entries, so an uncommitted entry's line never lands in a commit.
# Then, with git's own index.lock held (no other git can stage, commit or
# switch branches meanwhile) and SIGTERM, SIGINT and SIGHUP deferred: every
# capture is read again and must be unchanged, the files move, the branch
# ref moves by compare-and-swap from the captured HEAD (a commit that landed
# in between makes the swap fail and the run roll back), and the real index
# is updated for the run's paths only, through a copy renamed into place.
# Each touched pool's worktree MEMORY.md is then what memory-index generates
# from the worktree as the moves left it (an entry the owner has not
# committed keeps its line); the committed one lists committed entries only.
# A session's own index writer takes the settle lock this run holds (see
# memory-index, "the index writer"), so it cannot rewrite the file between
# the last check and the write. A staged or untracked MEMORY.md makes that
# pool's moves refused. The journal names the run's commit before any file
# moves: a stopped run whose commit landed has its index entries finished,
# one that did not has its moves put back, and in both only bytes the run
# itself wrote are changed. The commit is made with plumbing, which runs no
# commit hook; our rule is never to bypass hooks, so a checkout with an
# executable commit hook (COMMIT_HOOKS) is refused
# (local_hook_refusal). Lock order: settle lock, checkout flock, index.lock.
SETTLE_MODES = ("local",)
LOCAL_BUSY = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD",
              "BISECT_LOG", "sequencer")
INDEX_LOCK_WAIT = 10.0
REGULAR_MODES = ("100644", "100755")
LITERAL = {"GIT_LITERAL_PATHSPECS": "1"}
def settle_env_path():
    return settle_env_file()


def read_settle_env(path=None):
    """{name: value} of the local-mode settings and off switch, through
    memory-index's settle_env_values (one reader for the settle and the index
    writer's lock); raises when the file uses a form systemd could read
    differently (fail closed)."""
    try:
        return settle_env_values(path or settle_env_path())
    except (OSError, ValueError) as e:
        raise SettleError(f"cannot use {path or settle_env_path()}: {e}") from None


def settle_target(ops_arg, filed=None):
    """("local", MEMORY_SETTLE_ROOT) for this run. The template ships local
    mode only: no MEMORY_SETTLE_MODE, or any value but local, is refused
    (never guessed), as are a local mode with no absolute root and an --ops
    that names another checkout than the root, or either name in the
    environment with a blank at either end. filed is the env file as
    read_settle_env read it (read here when not given)."""
    if filed is None:
        filed = read_settle_env()

    def pick(name):
        return os.environ[name] if name in os.environ else filed.get(name)

    names = ("MEMORY_SETTLE_MODE", "MEMORY_SETTLE_ROOT")
    # One rule for the file and the environment (the second review, 2026-12-04): the reader
    # refuses a padded quoted value in the file, and a padded value exported by hand is refused
    # too, since the timer's condition compares the exact value and would skip it.
    padded = [n for n in names if n in os.environ and os.environ[n] != os.environ[n].strip()]
    if padded:
        raise SettleError(f"{', '.join(padded)} in the environment has a blank at the start or end; the "
                          "timer reads the exact value, so write it without the blank")
    # The index writer in every session decides whether to take the settle's
    # lock from the env file (sessions do not carry systemd's environment), so
    # a run is refused unless the file says the same thing the environment
    # does; otherwise the two writers could race unlocked.
    differ = [n for n in names if n in os.environ and os.environ[n].strip() != (filed.get(n) or "").strip()]
    if differ:
        raise SettleError(f"{', '.join(differ)} in the environment differs from {settle_env_path()}; local "
                          "mode needs them in the file, where each session's index writer reads them")
    mode = (pick("MEMORY_SETTLE_MODE") or "").strip()
    if mode not in SETTLE_MODES:
        raise SettleError(f"MEMORY_SETTLE_MODE is {mode or 'not set'}; this template runs the settle in local "
                          f"mode only: set MEMORY_SETTLE_MODE=local and MEMORY_SETTLE_ROOT in {settle_env_path()}")
    root = (pick("MEMORY_SETTLE_ROOT") or "").strip()
    if not root or not os.path.isabs(root):
        raise SettleError(f"local mode needs MEMORY_SETTLE_ROOT, the absolute path of this box's harness "
                          f"checkout (got {root!r}; set it in {settle_env_path()})")
    if ops_arg and os.path.realpath(ops_arg) != os.path.realpath(root):
        raise SettleError(f"--ops {ops_arg} is not MEMORY_SETTLE_ROOT {root}; local mode writes only "
                          "the configured checkout")
    return "local", root


def local_top(root):
    """The configured root, which must be the top of its own git checkout
    (a subdirectory would make the run write the repository around it)."""
    top = git_top(root)
    if not top or top != os.path.realpath(root):
        raise SettleError(f"MEMORY_SETTLE_ROOT {root} is not the top of a git checkout; refusing")
    return top


def git_paths(top, names):
    """{name: absolute path} of each name in the git directory (per worktree
    where git keeps it there)."""
    args = ["rev-parse"]
    for n in names:
        args += ["--git-path", n]
    _rc, out, _e = run_git(top, args, read_only=True)
    got = out.split("\n")[:len(names)]
    if len(got) != len(names):
        raise SettleError(f"cannot read the git directory of {top}")
    return {n: (p if os.path.isabs(p) else os.path.join(top, p)) for n, p in zip(names, got)}


def local_head(top):
    """(branch ref, commit) HEAD stands on; raises on a detached or unborn
    HEAD, since a commit there would belong to no branch."""
    rc, out, _e = run_git(top, ["symbolic-ref", "-q", "HEAD"], read_only=True, check=False)
    ref = out.strip()
    if rc != 0 or not ref.startswith("refs/heads/"):
        raise SettleError(f"{top} has a detached HEAD; local mode commits only onto a checked-out branch")
    rc, out, _e = run_git(top, ["rev-parse", "-q", "--verify", ref + "^{commit}"], read_only=True, check=False)
    if rc != 0 or not out.strip():
        raise SettleError(f"{ref} in {top} has no commit yet; nothing to settle against")
    return ref, out.strip()


def read_small(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(4096)
    except FileNotFoundError:
        return None


def local_busy(top, nonce=None, check_lock=True):
    """Why the checkout is not ours to write now, or None: a git operation in
    progress, unmerged entries, an index format this path does not write, or
    an index.lock that is not this run's (nonce). check_lock=False leaves
    index.lock to take_index_lock, which waits for a session's git to finish
    rather than failing the night on a lock held for a moment."""
    paths = git_paths(top, ["index.lock"] + list(LOCAL_BUSY))
    lock = paths.pop("index.lock")
    if check_lock and os.path.lexists(lock) and not (nonce and read_small(lock) == nonce):
        return "another git command holds the index (index.lock exists)"
    for n, p in paths.items():
        if os.path.lexists(p):
            return f"a git operation is in progress ({n})"
    _rc, out, _e = run_git(top, ["ls-files", "-u", "-z"], read_only=True)
    if out:
        return "the index has unmerged entries"
    for key in ("core.splitIndex", "index.sparse"):
        _rc, out, _e = run_git(top, ["config", "--bool", "--get", key], read_only=True, check=False)
        if out.strip() == "true":
            return f"{key} is on, an index format local mode does not write"
    return None


# Every hook `git commit` would run: the three that can reject before the message, the one that can
# reject while it is prepared, and post-commit, whose side effect (a notifier, a mirror) would be
# skipped without a word (reviewer, 2026-12-04).
COMMIT_HOOKS = ("pre-commit", "prepare-commit-msg", "commit-msg", "pre-merge-commit", "post-commit")


def local_hook_refusal(top):
    """Why local mode will not commit in top because of a git hook, or None.
    Its plumbing commit (commit-tree, update-ref) runs no commit hook, and our
    rule is never to bypass hooks, so an executable hook named in COMMIT_HOOKS
    in the effective hooks directory (core.hooksPath
    when set, relative to the checkout's top as git reads it) is refused
    rather than skipped. Remove or disable the hook, or leave this box on
    hand moves."""
    rc, out, _e = run_git(top, ["config", "--path", "--get", "core.hooksPath"], read_only=True, check=False)
    hooks = out.strip() if rc == 0 and out.strip() else None
    if hooks:
        hooks = hooks if os.path.isabs(hooks) else os.path.join(top, hooks)
    else:
        hooks = git_paths(top, ["hooks"])["hooks"]
    for name in COMMIT_HOOKS:
        h = os.path.join(hooks, name)
        if os.path.isfile(h) and os.access(h, os.X_OK):
            return (f"an executable {name} hook ({h}) would not run for the settle's plumbing commit, "
                    "and hooks are never bypassed; disable it to settle this checkout")
    return None


def take_root_lock(top):
    """An flock on the checkout directory itself, the lock the template's
    box sync takes, so a settle never interleaves with
    a sync or another local writer; the open descriptor, or None after the
    bounded wait (MEMORY_SETTLE_LOCK_WAIT)."""
    try:
        wait = float(os.environ.get("MEMORY_SETTLE_LOCK_WAIT", SETTLE_LOCK_WAIT))
    except ValueError:
        wait = SETTLE_LOCK_WAIT
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EACCES):
                os.close(fd)
                raise
        if time.monotonic() >= deadline:
            os.close(fd)
            return None
        time.sleep(0.2)


def _records(out, fields):
    """Parse -z output of ls-tree or ls-files into [(field tuple, path)]."""
    recs = []
    for rec in out.split("\0"):
        if not rec:
            continue
        meta, path = rec.split("\t", 1)
        parts = tuple(meta.split())
        if len(parts) != fields:
            raise SettleError(f"unexpected git output: {clean(rec)[:120]}")
        recs.append((parts, path))
    return recs


def tree_entries(top, commit, paths):
    """{path: (mode, type, object)} of each path the commit holds."""
    if not paths:
        return {}
    _rc, out, _e = run_git(top, ["ls-tree", "-z", commit, "--"] + list(paths), read_only=True, env_extra=LITERAL)
    want = set(paths)
    return {p: parts for parts, p in _records(out, 3) if p in want}


def index_entries(top, paths):
    """Return the real index's entries and the paths whose flags hide edits."""
    if not paths:
        return {}, set()
    _rc, out, _e = run_git(top, ["ls-files", "-v", "-s", "-z", "--"] + list(paths),
                           read_only=True, env_extra=LITERAL)
    found, hidden = {}, set()
    for parts, p in _records(out, 4):
        flag = parts[0]
        found.setdefault(p, []).append(parts[1:])
        if flag == "S" or flag.islower():
            hidden.add(p)
    return {p: tuple(sorted(v)) for p, v in found.items()}, hidden


def wt_state(path):
    """What the worktree holds at path: None, ("file", sha256), ("link",
    target) or ("other", file type bits)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISREG(st.st_mode):
        return ("file", file_sha(path))
    if stat.S_ISLNK(st.st_mode):
        return ("link", os.readlink(path))
    return ("other", stat.S_IFMT(st.st_mode))


def capture(top, head, paths):
    """{path: {tree, index, wt, status}}: the state of every path the run can
    touch, compared again under the index lock before anything changes."""
    paths = sorted(set(paths))
    tree = tree_entries(top, head, paths)
    idx, hidden = index_entries(top, paths)
    _rc, out, _e = run_git(top, ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames",
                                 "--ignored=no", "--"] + paths, read_only=True, env_extra=LITERAL)
    st = {rec[3:]: rec[:2] for rec in out.split("\0") if len(rec) > 3}
    return {p: {"tree": tree.get(p), "index": idx.get(p, ()), "wt": wt_state(os.path.join(top, p)),
                "status": st.get(p, ""), "hidden": p in hidden} for p in paths}


def src_refusal(c, sha):
    """Why an entry with capture c may not move in local mode, or None."""
    t = c["tree"]
    if t is None:
        return "it is not in the last commit"
    if t[1] != "blob" or t[0] not in REGULAR_MODES:
        return "it is not a regular file in the last commit"
    if c["index"] != ((t[0], t[2], "0"),):
        return "it has a staged change"
    if c["hidden"]:
        return "its index entry has skip-worktree or assume-unchanged set"
    if c["status"]:
        return f"it has an uncommitted change ({c['status'].strip()})"
    if c["wt"] != ("file", sha):
        return "it changed after it was selected"
    return None


def dst_refusal(c):
    if c["tree"] or c["index"] or c["wt"] is not None or c["status"]:
        return "its destination exists in the last commit, the index or the worktree"
    return None


def index_refusal(c):
    """Why a pool's generated MEMORY.md cannot be rewritten, or None."""
    if c["wt"] is not None and c["wt"][0] != "file":
        return "the worktree copy is not a regular file"
    t = c["tree"]
    if t is None:
        if not c["index"] and c["wt"] is None and not c["status"]:
            return None
        return "it is untracked or staged but not committed"
    if t[1] != "blob" or t[0] not in REGULAR_MODES:
        return "it is not a regular file in the last commit"
    if c["index"] != ((t[0], t[2], "0"),):
        return "it has a staged change"
    if c["hidden"]:
        return "its index entry has skip-worktree or assume-unchanged set"
    if not c["status"]:
        return None if c["wt"] else "the worktree copy is missing"
    if c["status"] in (" M", " D"):
        return None
    return f"it has an uncommitted change ({c['status'].strip()})"


def cat_blobs(top, shas):
    """{object: bytes} for blob objects, through one git cat-file --batch."""
    want = sorted(set(shas))
    if not want:
        return {}
    _rc, out, _e = run_git(top, ["cat-file", "--batch"], read_only=True, raw=True,
                           input=("\n".join(want) + "\n").encode())
    blobs, i = {}, 0
    for sha in want:
        nl = out.index(b"\n", i)
        head = out[i:nl].decode("ascii", "replace").split()
        if len(head) != 3 or head[0] != sha or head[1] != "blob":
            raise SettleError(f"cannot read object {sha[:12]} ({' '.join(head)[:80]})")
        size = int(head[2])
        blobs[sha] = out[nl + 1:nl + 1 + size]
        i = nl + 1 + size + 1
    return blobs


def committed_index(top, commit, pool_rel, drop=(), add=None):
    """The MEMORY.md text write_index gives for pool_rel as commit holds it,
    without the entry names in drop and with add ({name: (mode, object)}):
    the run's index from committed entries only, so an entry the owner has
    not committed never gets a line in the run's commit."""
    _rc, out, _e = run_git(top, ["ls-tree", "-z", commit, "--", pool_rel + "/"], read_only=True, env_extra=LITERAL)
    ents = {}
    for (mode, typ, sha), path in _records(out, 3):
        name = path.rsplit("/", 1)[-1]
        if name.endswith(".md") and name != "MEMORY.md":
            ents[name] = (mode, typ, sha)
    for n in drop:
        ents.pop(n, None)
    for n, (mode, sha) in (add or {}).items():
        ents[n] = (mode, "blob", sha)
    bad = sorted(n for n, (m, t, _s) in ents.items() if t != "blob" or m not in REGULAR_MODES)
    if bad:
        raise SettleError(f"{pool_rel}/{bad[0]} is not a regular file in the last commit; "
                          "local mode does not regenerate that pool's index")
    blobs = cat_blobs(top, [s for _m, _t, s in ents.values()])
    with tempfile.TemporaryDirectory(prefix="memory-settle-index-") as d:
        for n, (_m, _t, s) in ents.items():
            with open(os.path.join(d, n), "wb") as fh:
                fh.write(blobs[s])
        lines, _problems = build_lines(d)
    return "\n".join(lines) + ("\n" if lines else "")


def index_info(changes):
    """`git update-index -z --index-info` input: (mode, object, path), mode
    "0" removing the path."""
    return b"".join(f"{m} {s}\t{p}".encode("utf-8", "surrogateescape") + b"\0" for m, s, p in changes)


def build_commit(top, old, changes, subject, body):
    """The run's commit: old's tree with exactly the changes, built in a
    temporary index file (the real index is not read or written), parented on
    old. Nothing visible changes: the objects are unreachable until the ref
    moves."""
    with tempfile.TemporaryDirectory(prefix="memory-settle-tree-") as d:
        env = dict(LITERAL, GIT_INDEX_FILE=os.path.join(d, "index"))
        run_git(top, ["read-tree", old], env_extra=env)
        run_git(top, ["update-index", "-z", "--index-info"], input=index_info(changes), env_extra=env)
        tree = run_git(top, ["write-tree"], env_extra=env)[1].strip()
    return run_git(top, ["commit-tree", tree, "-p", old, "-m", subject, "-m", body])[1].strip()


def update_real_index(top, changes):
    """Set the real index's entries for exactly these paths, leaving every
    other entry (the owner's staged work) as it is: a copy of the index is
    updated and renamed into place. The caller holds index.lock."""
    ipath = git_paths(top, ["index"])["index"]
    fd, tmp = tempfile.mkstemp(prefix=".memory-settle-index.", dir=os.path.dirname(ipath))
    try:
        keep_mode(fd, ipath)
    finally:
        os.close(fd)
    try:
        with open(ipath, "rb") as src, open(tmp, "wb") as dst:
            dst.write(src.read())
        run_git(top, ["update-index", "-z", "--index-info"], input=index_info(changes),
                env_extra=dict(LITERAL, GIT_INDEX_FILE=tmp))
        os.replace(tmp, ipath)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def take_index_lock(top, nonce):
    """Create git's index.lock for the run (the lock every git command that
    writes the index takes), holding the run's nonce so a recovery can tell a
    lock a stopped run left from another command's. Waits up to
    MEMORY_SETTLE_INDEX_WAIT seconds (INDEX_LOCK_WAIT) for a session's git to
    finish; raises after."""
    try:
        wait = float(os.environ.get("MEMORY_SETTLE_INDEX_WAIT", INDEX_LOCK_WAIT))
    except ValueError:
        wait = INDEX_LOCK_WAIT
    path = git_paths(top, ["index.lock"])["index.lock"]
    deadline = time.monotonic() + max(0.0, wait)
    tmp = None
    try:
        while True:
            if not os.path.lexists(path):
                if tmp is None:
                    fd, tmp = tempfile.mkstemp(prefix=".memory-settle-index.", dir=os.path.dirname(path))
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(nonce.encode("utf-8"))
                        fh.flush()
                        os.fsync(fh.fileno())
                # Publish a complete lock in one operation. Creating the lock
                # first would leave an unidentifiable file after a kill.
                try:
                    os.link(tmp, path)
                    return path
                except FileExistsError:
                    pass
            if time.monotonic() >= deadline:
                raise SettleError("another git command holds the index (index.lock); not written")
            time.sleep(0.1)
    finally:
        if tmp is not None:
            os.unlink(tmp)


def release_index_lock(path, nonce):
    """Remove index.lock only when it is the run's own (it holds nonce)."""
    if nonce and read_small(path) == nonce:
        os.unlink(path)


class deferred_signals:
    """SIGTERM, SIGINT and SIGHUP held while the run moves files, moves the
    ref and holds index.lock, then delivered: a stop mid-section would leave
    the owner's checkout locked or half moved. SIGKILL and power loss cannot
    be held; the journal covers them."""
    SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

    def __enter__(self):
        self.got = None
        self.old = {s: signal.signal(s, self._held) for s in self.SIGNALS}
        return self

    def _held(self, signum, _frame):
        self.got = self.got or signum

    def __exit__(self, *_exc):
        for s, h in self.old.items():
            signal.signal(s, h)
        if self.got:
            signal.raise_signal(self.got)
        return False


def keep_mode(fd, path, default=0o644):
    """Give the temp file at fd the permission bits of the file it replaces
    (mkstemp makes 0600), or default less the umask for a new file."""
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        mask = os.umask(0)
        os.umask(mask)
        mode = default & ~mask
    os.fchmod(fd, mode)


def write_bytes_atomic(path, data):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", dir=d)
    try:
        keep_mode(fd, path)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def local_rename(src, dst):
    """Rename an entry without overwriting a path created after the guard."""
    import ctypes

    # Local mode runs on Linux. os.rename would replace an owner's new file,
    # and a link/unlink pair would leave two names for an interrupted move.
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if renameat2 is None:
        raise SettleError("local mode requires Linux renameat2 to move entries without replacing files")
    at_fdcwd, rename_noreplace = -100, 1
    if renameat2(at_fdcwd, os.fsencode(src), at_fdcwd, os.fsencode(dst), rename_noreplace) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), src, None, dst)


def local_undo(top, moves, indexes, dirs):
    """Put back what a run that did not commit changed in the worktree,
    newest first, never deleting a byte: a destination goes back to its
    entry path only when that path is free; an index file goes back to its
    old text only while it still holds the run's text (a session that
    regenerated it since owns it now); an archive directory the run made
    goes only when empty. What cannot be put back is named and raises."""
    store = os.path.join(top, STORE_NAME)
    parents = set(dirs)
    parents.update(os.path.dirname(m[key]) for m in moves for key in ("src", "dst"))
    parents.update(os.path.dirname(ip["path"]) for ip in indexes)
    for rel in sorted(parents):
        parent = os.path.join(top, rel)
        # An owner can move a directory while a stopped run waits for
        # recovery. Never follow its replacement while undoing old paths.
        if os.path.commonpath((store, parent)) != store or os.path.realpath(parent) != parent \
                or (os.path.lexists(parent) and not os.path.isdir(parent)):
            raise SettleError(f"{rel} is no longer a directory inside the memory store")
    problems = []
    for m in reversed(moves):
        s, d = os.path.join(top, m["src"]), os.path.join(top, m["dst"])
        if os.path.lexists(d) and not os.path.lexists(s):
            local_rename(d, s)
        elif os.path.lexists(s) and not os.path.lexists(d):
            continue  # never moved
        elif os.path.lexists(s):
            problems.append(f"{m['src']} and {m['dst']} both exist")
        else:
            problems.append(f"{m['src']} and {m['dst']} are both gone")
    for ip in indexes:
        p = os.path.join(top, ip["path"])
        if ip.get("action") == "keep":
            continue  # an older journal recorded this index but never wrote it
        if not ip.get("new_sha256") or wt_state(p) != ("file", ip["new_sha256"]):
            continue  # never written, or rewritten since by a session (its own now)
        if ip.get("old_b64") is None:
            os.unlink(p)
        else:
            write_bytes_atomic(p, base64.b64decode(ip["old_b64"]))
    for rel in sorted(dirs, reverse=True):
        d = os.path.join(top, rel)
        if os.path.isdir(d) and not os.path.islink(d) and not os.listdir(d):
            os.rmdir(d)
    if problems:
        raise SettleError("cannot put back: " + "; ".join(problems))


def local_finish_index(top, j, head):
    """A stopped run whose commit landed: set the index entries of its paths
    that still hold the state before the run to the commit's, so the index
    agrees with HEAD. The caller holds index.lock across the read and write."""
    paths = sorted({m["src"] for m in j["moves"]} | {m["dst"] for m in j["moves"]}
                   | {ip["path"] for ip in j["indexes"]})
    old_t, new_t = tree_entries(top, j["old"], paths), tree_entries(top, j["new"], paths)
    head_t = new_t if head == j["new"] else tree_entries(top, head, paths)
    cur, hidden = index_entries(top, paths)
    zero = "0" * len(j["old"])
    changes = []
    for p in paths:
        o, n = old_t.get(p), new_t.get(p)
        if p in hidden or n != head_t.get(p):
            continue
        if cur.get(p, ()) != (((o[0], o[2], "0"),) if o else ()):
            continue
        changes.append((n[0], n[2], p) if n else ("0", zero, p))
    if changes:
        update_real_index(top, changes)


def local_commit_landed(top, new, tip):
    if tip == new:
        return True
    rc, _out, err = run_git(top, ["merge-base", "--is-ancestor", new, tip], read_only=True, check=False)
    if rc not in (0, 1):
        raise SettleError(f"cannot verify whether commit {new[:12]} landed: {clean(err)[:300]}")
    return rc == 0


def local_journal_phase(path, journal, phase):
    write_json_atomic(path, dict(journal, phase=phase))
    journal["phase"] = phase


def local_recover(top):
    """Finish what a stopped local run left, from its journal: an index.lock
    holding the run's nonce is removed; a commit that reached the branch has
    its index entries finished; one that did not has its worktree changes put
    back. A journal of another checkout or of another mode is refused."""
    jp = journal_path()
    try:
        with open(jp, "r", encoding="utf-8") as fh:
            j = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise SettleError(f"cannot read the journal {jp}: {e}") from None
    if not isinstance(j, dict) or j.get("mode") != "local" or j.get("top") != os.path.realpath(top) \
            or not isinstance(j.get("moves"), list) or not isinstance(j.get("indexes"), list) \
            or not isinstance(j.get("nonce"), str) or not j["nonce"]:
        raise SettleError(f"the journal {jp} is not this checkout's local run; inspect it by hand")
    lock_path = git_paths(top, ["index.lock"])["index.lock"]
    # A stopped run may leave a candidate lock or a copy of the index. The
    # prefix is this tool's own and the checkout flock excludes another run.
    idir = os.path.dirname(lock_path)
    for fn in os.listdir(idir):
        if fn.startswith(".memory-settle-index."):
            os.unlink(os.path.join(idir, fn))
    nonce = j["nonce"]
    with deferred_signals():
        if j.get("phase") in ("prepared", "complete"):
            release_index_lock(lock_path, nonce)
            os.unlink(jp)
            return "cleared the journal of a stopped run with no work left to recover"
        # Reuse the journal's lock if the stopped run left it. If Git can
        # stage meanwhile, take its lock before reading either HEAD or the
        # staged paths. A second interruption uses the same recorded nonce.
        lock = lock_path if read_small(lock_path) == nonce else take_index_lock(top, nonce)
        try:
            busy = local_busy(top, nonce)
            if busy:
                raise SettleError(f"refusing to recover {jp}: {busy}")
            ref, head = local_head(top)
            if ref != j["ref"]:
                raise SettleError(f"refusing to recover {jp} on {ref}; it belongs to {j['ref']}")
            if local_commit_landed(top, j["new"], head):
                local_finish_index(top, j, head)
                note = f"finished the index of commit {j['new'][:12]}, which a stopped run had made"
            else:
                if head != j["old"]:
                    raise SettleError(f"refusing to undo {jp}: {ref} moved after the run stopped")
                local_undo(top, j["moves"], j["indexes"], j.get("dirs", []))
                note = f"undid {len(j['moves'])} uncommitted move(s) a stopped run left"
            local_journal_phase(jp, j, "complete")
        finally:
            release_index_lock(lock, nonce)
        os.unlink(jp)
    return note


def local_index_plan(top, head, cap, pool_rels, recs):
    """[index record] for each touched pool: its committed MEMORY.md (blob, or
    None when the committed text already says this) from committed entries
    only, and the worktree bytes before the run (old_b64, None when absent)
    for a rollback. The worktree text is generated later, under the locks,
    from the worktree as the moves leave it. Raises when a pool's MEMORY.md
    cannot be written."""
    out = []
    for pr in pool_rels:
        idx = f"{pr}/MEMORY.md"
        why = index_refusal(cap[idx])
        if why:
            raise SettleError(f"refusing to write {idx}: {why}")
        drop = [os.path.basename(r["src"]) for r in recs if os.path.dirname(r["src"]) == pr]
        add = {os.path.basename(r["dst"]): (cap[r["src"]]["tree"][0], cap[r["src"]]["tree"][2])
               for r in recs if os.path.dirname(r["dst"]) == pr}
        data = committed_index(top, head, pr, drop, add).encode("utf-8")
        t = cap[idx]["tree"]
        blob = run_git(top, ["hash-object", "-w", "--stdin", "--path", idx], input=data)[1].strip()
        old = None
        if cap[idx]["wt"] is not None:
            with open(os.path.join(top, idx), "rb") as fh:
                old = base64.b64encode(fh.read()).decode("ascii")
        out.append({"path": idx, "mode": t[0] if t else "100644",
                    "blob": None if t and t[2] == blob else blob, "new_sha256": None, "old_b64": old})
    return out


def worktree_index_text(pool_dir):
    """What `memory-index <pool>` writes for pool_dir as it now stands (the
    settle holds the lock that writer would take, so it is called unlocked)."""
    lines, _problems = build_lines(pool_dir)
    return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")


def local_write(ctx, planned_head, pairs, subject, body, restore=False):
    """Move each (src, dst) pair (absolute, in the owner's checkout) byte-
    identically, regenerate the touched pools' MEMORY.md and commit exactly
    those paths onto the checked-out branch, through the checked write path
    in this section's header. The caller holds the settle lock and the
    checkout lock. Returns the commit id; raises with nothing changed, or
    with the journal naming what the next run finishes."""
    top = ctx.shared_top
    ref, old = planned_head
    # The owner's commit can change whether a selected entry still qualifies
    # even when it has no uncommitted edits by the time we capture it.
    if local_head(top) != planned_head:
        raise SettleError(f"{ref} or HEAD moved while the run planned; nothing written")
    busy = local_busy(top, check_lock=False) or local_hook_refusal(top)
    if busy:
        raise SettleError(f"refusing to write {top}: {busy}")
    recs = [{"src": os.path.relpath(s, top), "dst": os.path.relpath(d, top), "sha256": file_sha(s)}
            for s, d in pairs]
    pools = touched_pools([r["src"] for r in recs] + [r["dst"] for r in recs])
    paths = [r["src"] for r in recs] + [r["dst"] for r in recs] + [f"{p}/MEMORY.md" for p in pools]
    cap = capture(top, old, paths)
    for (s, d), r in zip(pairs, recs):
        why = guard_pair(s, d, ctx.work_store, restore) or src_refusal(cap[r["src"]], r["sha256"]) \
            or dst_refusal(cap[r["dst"]])
        if why:
            raise SettleError(f"refusing to move {r['src']}: {why}")
    idx_plan = local_index_plan(top, old, cap, pools, recs)
    zero = "0" * len(old)
    changes = []
    for r in recs:
        mode, _t, sha = cap[r["src"]]["tree"]
        changes += [("0", zero, r["src"]), (mode, sha, r["dst"])]
    changes += [(ip["mode"], ip["blob"], ip["path"]) for ip in idx_plan if ip["blob"]]
    new = build_commit(top, old, changes, subject, body)
    dirs = sorted({os.path.dirname(r["dst"]) for r in recs
                   if not os.path.lexists(os.path.join(top, os.path.dirname(r["dst"])))})
    nonce = f"memory-settle {os.getpid()} {os.urandom(8).hex()}\n"
    jp = journal_path()
    journal = {"v": 1, "mode": "local", "top": os.path.realpath(top), "ref": ref, "old": old,
               "new": new, "nonce": nonce, "moves": recs, "dirs": dirs,
               "indexes": idx_plan}
    local_journal_phase(jp, journal, "prepared")
    done, wrote = [], []
    tried_ref = landed = False
    with deferred_signals():
        try:
            lock = take_index_lock(top, nonce)
        except BaseException:
            release_index_lock(git_paths(top, ["index.lock"])["index.lock"], nonce)
            os.unlink(jp)
            raise
        failed = False
        try:
            try:
                # Everything again, under the lock: nothing may have changed since the capture.
                if local_head(top) != (ref, old):
                    raise SettleError(f"{ref} or HEAD moved while the run prepared; nothing written")
                busy = local_busy(top, nonce)
                if busy:
                    raise SettleError(f"refusing to write {top}: {busy}")
                if capture(top, old, paths) != cap:
                    raise SettleError("a path the run would touch changed while it prepared; nothing written")
                # A run stopped while waiting for a Git writer never moved
                # any paths. Recovery consults the moves only after this.
                local_journal_phase(jp, journal, "moving")
                for (s, d), r in zip(pairs, recs):
                    why = guard_pair(s, d, ctx.work_store, restore)
                    if why or file_sha(s) != r["sha256"] or os.path.lexists(d):
                        raise SettleError(f"refusing to move {r['src']}: {why or 'it changed just before the move'}")
                    os.makedirs(os.path.dirname(d), exist_ok=True)
                    local_rename(s, d)
                    done.append(r)
                    if file_sha(d) != r["sha256"]:
                        raise SettleError(f"{r['dst']} does not hold the moved bytes")
                # The worktree index: what memory-index generates from the worktree
                # as the moves left it, so an entry the owner has not committed keeps
                # its line (the commit's index has committed entries only). A
                # session's own index writer waits on the settle lock this run
                # holds, so it cannot land between this check and this write.
                for ip in idx_plan:
                    p = os.path.join(top, ip["path"])
                    if wt_state(p) != cap[ip["path"]]["wt"]:
                        raise SettleError(f"{ip['path']} changed just before it was written")
                    data = worktree_index_text(os.path.dirname(p))
                    ip["new_sha256"] = hashlib.sha256(data).hexdigest()
                    if wt_state(p) == ("file", ip["new_sha256"]):
                        continue
                    local_journal_phase(jp, journal, "moving")  # the journal knows the bytes first
                    write_bytes_atomic(p, data)
                    wrote.append(ip)
                if local_head(top) != (ref, old):
                    raise SettleError(f"{ref} or HEAD moved while the run wrote; nothing committed")
                tried_ref = True
                run_git(top, ["update-ref", "-m", subject, ref, new, old])
                landed = True
            except BaseException as failure:
                if tried_ref:
                    # A timeout in a post-update hook can surface as a Git
                    # failure after the compare-and-swap wrote the ref.
                    tip = run_git(top, ["rev-parse", "--verify", ref + "^{commit}"], read_only=True)[1].strip()
                    if local_commit_landed(top, new, tip):
                        landed = True
                        raise LandedError(f"{failure}; commit {new[:12]} landed on {ref}, "
                                          f"the next run finishes its index from {jp}", new) from None
                if journal["phase"] == "moving":
                    try:
                        local_undo(top, done, wrote, dirs)
                    except (OSError, SettleError) as e:
                        raise SettleError(f"the run failed and putting its changes back failed too ({e}); "
                                          f"the journal {jp} names them") from None
                    local_journal_phase(jp, journal, "complete")
                raise
            try:
                update_real_index(top, changes)
            except (OSError, SettleError) as e:
                raise LandedError(f"commit {new[:12]} is on {ref}, but the index update for its paths failed "
                                  f"({e}); the next run finishes it from the journal {jp}", new) from None
            try:
                local_journal_phase(jp, journal, "complete")
            except OSError as e:
                raise LandedError(f"commit {new[:12]} is on {ref}, but completing the journal {jp} failed ({e})",
                                  new) from None
        except BaseException:
            failed = True
            raise
        finally:
            # Recovery needs the nonce until Git's lock has been released.
            try:
                release_index_lock(lock, nonce)
                if journal["phase"] in ("prepared", "complete"):
                    os.unlink(jp)
            except OSError as e:
                cleanup = f"cleanup failed ({e}); the next run cleans up from {jp}"
                if failed:
                    # Keep the original failure for status and report the cleanup error separately.
                    sys.stderr.write(f"memory-index: {cleanup}\n")
                elif landed:
                    raise LandedError(f"commit {new[:12]} is on {ref}, but {cleanup}", new) from None
                else:
                    raise
    return new


def guard_pair(src, dst, store, restore):
    """The file guards a pair passes at selection and just before the move."""
    if restore:
        return restore_refusal(src, dst, store)
    if dst != os.path.join(os.path.dirname(src), ARCHIVE_DIR, os.path.basename(src)):
        return "the destination is not the entry's own archive path"
    return move_refusal(src, os.path.dirname(src), store)


def local_pool_refusals(top, head, reports):
    """{pool name: why} for pools with moves whose MEMORY.md the run cannot
    write (staged, untracked, not a regular file). Those pools move nothing
    this run; the rest settle."""
    out = {}
    names = [n for n, r in reports.items() if r.get("moves")]
    if not names:
        return out
    idx = {n: f"{STORE_NAME}/{n}/MEMORY.md" for n in names}
    cap = capture(top, head, list(idx.values()))
    for n, p in idx.items():
        why = index_refusal(cap[p])
        if why:
            out[n] = f"{p}: {why}"
    return out


def refuse_pools(reports, refusals):
    for n, why in refusals.items():
        reports[n].update(moves=[], status="error", error=f"not settled: {why}",
                          after=None, described=None, named=None, not_shown=None, fits=None)


def local_settle_apply(root, pool_args):
    """The settle in local mode: the run's moves committed onto the
    checked-out branch of the owner's checkout; never a fetch, a remote or a
    push."""
    notes, reports, commit, now, rlock = [], {}, None, None, None
    store = os.path.join(root, STORE_NAME)
    try:
        now = settle_now()
        top = local_top(root)
        store = os.path.join(top, STORE_NAME)
        rlock = take_root_lock(top)
        if rlock is None:
            sys.stderr.write(f"memory-index: --settle: another writer (a team sync, settle or restore) holds "
                             f"{top}; not run\n")
            return 75
        note = local_recover(top)
        if note:
            notes.append(note)
        planned_head = local_head(top)
        _, head = planned_head
        busy = local_busy(top, check_lock=False) or local_hook_refusal(top)
        if busy:
            raise SettleError(f"refusing to write {top}: {busy}")
        ctx = Ctx(top, None, False)
        pools = select_pools(ctx, pool_args)
        reports = plan_settle(ctx, pools)
        refuse_pools(reports, local_pool_refusals(top, head, reports))
        moves = [(e["path"], os.path.join(os.path.dirname(e["path"]), ARCHIVE_DIR, e["fn"]))
                 for r in reports.values() for e in r["moves"]]
        if moves:
            n = len(moves)
            subject = f"chore(memory): archive {n} {'entry' if n == 1 else 'entries'} past the digest fit"
            body = ("The nightly settle (local mode) moved these entries byte-identically into their "
                    "pool's _archive/, lowest-ranked first, until each pool's own entries fit its digest "
                    "or the rest were protected (memory-index --settle).\n\n"
                    + "\n".join(f"- {os.path.relpath(s, top)}" for s, _d in moves))
            commit = local_write(ctx, planned_head, moves, subject, body)
        err = settle_result_error(reports)
        if err:
            raise SettleError(err)
        st = write_status(now, "ok" if moves else "noop", commit=commit, pending=False,
                          pools=status_pools(reports, ctx.work_store, landed=True))
    except (SettleError, DigestError, OSError, UnicodeError) as e:
        # The moves landed only when the branch carries the run's commit: local_write
        # returned it, or failed after the compare-and-swap (LandedError).
        commit = getattr(e, "commit", None) or commit
        return finish_failed(now, str(e), commit, False, reports, notes, store=store,
                             landed=commit is not None)
    finally:
        if rlock is not None:
            os.close(rlock)
    for n in notes:
        sys.stdout.write(f"memory settle: {n}\n")
    moved = sum(p["moved"] for p in st["pools"].values())
    sys.stdout.write(f"memory settle (local mode): {st['last_attempt_result']}; {moved} archived"
                     f"{', commit ' + commit[:12] if commit else ''}\n")
    return 0


def local_preflight(ctx, reports):
    """What an apply run in local mode would refuse, read-only: [reason]."""
    top = ctx.shared_top
    out = []
    try:
        _ref, head = local_head(top)
    except SettleError as e:
        return [str(e)]
    for busy in (local_busy(top), local_hook_refusal(top)):
        if busy:
            out.append(f"{top}: {busy}")
    for n, why in sorted(local_pool_refusals(top, head, reports).items()):
        out.append(f"pool {n} not settled: {why}")
    return out


def usable_local(root):
    """The owner's checkout when the health row may read it (local mode):
    the configured root, the top of its own checkout; else None."""
    try:
        return local_top(root)
    except SettleError:
        return None


# --- the settle and restore commands --------------------------------------------


def settle_main(args, ops):
    dry = "--dry-run" in args
    pool_args = [a for a in args if a != "--dry-run"]
    bad = [a for a in pool_args if a.startswith("-")]
    if bad:
        sys.stderr.write(f"memory-index: unexpected settle arg: {bad[0]}\n{USAGE}\n")
        return 2
    filed = {}
    pause = os.environ.get("MEMORY_SETTLE", "")
    try:
        if pause != pause.strip():
            # Refuse the same malformed off switch in the shell as in the env file.
            raise SettleError("MEMORY_SETTLE in the environment has a blank at the start or end")
        filed = read_settle_env()
        mode, ops = settle_target(ops, filed)
        config_error = None
    except SettleError as e:
        mode, config_error, ops = None, str(e), resolve_ops(ops)
    del mode  # local is the only mode
    # Hand runs do not inherit systemd's EnvironmentFile. Honor a pause from
    # the file even if the invoking shell still has an older setting.
    disabled = filed.get("MEMORY_SETTLE") == "0" or pause == "0"
    if dry:
        if config_error:
            sys.stderr.write(f"memory-index: --settle --dry-run failed: {config_error}\n")
            return 1
        return settle_dry(ops, pool_args, disabled)
    if disabled:
        try:
            write_status(settle_now(), "disabled")
        except (OSError, SettleError) as e:
            sys.stderr.write(f"memory-index: --settle disabled, and the status could not be written: {e}\n")
            return 1
        sys.stdout.write("memory settle: disabled (MEMORY_SETTLE=0); nothing read or moved\n")
        record_health(ops, use_root=False)
        return 0
    try:
        lock = take_lock()
    except OSError as e:
        sys.stderr.write(f"memory-index: --settle cannot open its lock in {state_dir()}: {e}\n")
        return 1
    if lock is None:
        # The holder writes the status when it ends; a run that never started
        # leaves it alone rather than racing the holder's write.
        sys.stderr.write("memory-index: --settle: another settle or restore holds the lock; not run\n")
        return 75
    try:
        if config_error:
            rc = finish_failed(None, config_error, None, False, {}, [])
            record_health(ops, use_root=False)
        else:
            rc = local_settle_apply(ops, pool_args)
            record_health(ops)
        return rc
    finally:
        lock.close()


def record_health(ops, use_root=True):
    """The run's health row. Its failure is reported on stderr and never
    changes the settle's exit status (the gate reads the status file). The
    owner's checkout is the source: its history and pools are the ones the run
    committed to."""
    try:
        source = usable_local(ops) if use_root else None
        note = append_health(ops, read_status(), source)
        sys.stdout.write(f"memory health: {note}\n")
    except (OSError, SettleError, DigestError) as e:
        sys.stderr.write(f"memory-index: --settle: the health row could not be written: {e}\n")


def settle_dry(ops, pool_args, disabled):
    """Print the plan from the configured checkout as it stands: no index,
    journal, status or cache is written or read for writing, and what an
    apply run would refuse there is printed too."""
    refusals = []
    try:
        local_top(ops)
        ctx = Ctx(ops, None, True)
        pools = select_pools(ctx, pool_args)
        reports = plan_settle(ctx, pools)
        refusals = local_preflight(ctx, reports)
    except (SettleError, DigestError) as e:
        sys.stderr.write(f"memory-index: --settle --dry-run failed: {e}\n")
        return 1
    w = sys.stdout.write
    rc, out, _e = run_git(ctx.shared_top, ["symbolic-ref", "-q", "--short", "HEAD"], read_only=True, check=False)
    w(f"memory settle, dry run (local mode): read {ctx.shared_top} on "
      f"{out.strip() if rc == 0 else 'a detached HEAD'} as it stands; nothing written. "
      "Local mode never fetches, adds a remote or pushes\n")
    w(f"box {socket.gethostname()}, host key {ctx.host}, now {iso(ctx.now)}, floor {SETTLE_FLOOR // 3600} h"
      f"{', MEMORY_SETTLE=0 (an apply run would do nothing)' if disabled else ''}\n")
    print_plan(ctx, reports)
    moves = sum(len(r["moves"]) for r in reports.values())
    kept = sum(len(r["protected_overflow"]) for r in reports.values())
    w(f"total: {moves} to archive in {sum(1 for r in reports.values() if r['moves'])} pool(s); "
      f"{kept} over the budget and protected\n")
    if os.path.lexists(journal_path()):
        w(f"a journal from a stopped run is waiting ({journal_path()}); an apply run recovers it first\n")
    for why in refusals:
        w(f"an apply run would refuse: {why}\n")
    err = settle_result_error(reports)
    if err:
        w(f"an apply run would fail: {err}\n")
        return 1
    return 1 if refusals else 0


def finish_failed(now, error, commit, pending, reports, notes, store=None, landed=False):
    """The failed status. landed: this run's moves reached their branch before
    the failure (status_pools); without it every pool reports zero moved."""
    for n in notes:
        sys.stdout.write(f"memory settle: {n}\n")
    try:
        store = store or os.path.join(os.devnull, STORE_NAME)
        pools = status_pools(reports, store, landed) if reports else {}
        write_status(now if now is not None else time.time(), "failed", error=clean(error)[:1000],
                     commit=commit, pending=pending, pools=pools)
    except (OSError, SettleError) as e:
        sys.stderr.write(f"memory-index: --settle failed and its status could not be written: {e}\n")
    sys.stderr.write(f"memory-index: --settle failed: {clean(error)[:1000]}\n")
    return 1


def restore_main(args, ops):
    """--restore <name> [--pool <pool>] [--dry-run]: move an archived entry
    back to its live pool byte-identically, through the lock and the checked
    write path the settle uses. The pool is required when two pools' archives
    hold the name; an occupied live path is refused. Pin the entry
    (metadata.pinned: true) afterwards if it must stay live: an entry the
    digest still cannot describe is a candidate again on a later night."""
    dry, pool_arg, name, rest = False, None, None, list(args)
    while rest:
        a = rest.pop(0)
        if a == "--dry-run":
            dry = True
        elif a == "--pool" and rest:
            pool_arg = rest.pop(0)
        elif not a.startswith("-") and name is None:
            name = a
        else:
            sys.stderr.write(f"memory-index: unexpected restore arg: {a}\n{USAGE}\n")
            return 2
    if not name:
        sys.stderr.write(f"memory-index: --restore needs an entry name\n{USAGE}\n")
        return 2
    fn = name if name.endswith(".md") else name + ".md"
    if "/" in fn or "\0" in fn or fn.startswith(".") or fn == "MEMORY.md":
        sys.stderr.write(f"memory-index: --restore: {name!r} is not an entry name\n")
        return 2
    lock = rlock = None
    try:
        mode, ops = settle_target(ops)
        del mode  # local is the only mode
        if dry:
            local_top(ops)
            ctx = Ctx(ops, None, True)
        else:
            lock = take_lock()
            if lock is None:
                sys.stderr.write("memory-index: --restore: another settle or restore holds the lock; not run\n")
                return 75
            top = local_top(ops)
            rlock = take_root_lock(top)
            if rlock is None:
                sys.stderr.write(f"memory-index: --restore: another writer (a team sync, settle or restore) holds "
                                 f"{top}; not run\n")
                return 75
            note = local_recover(top)
            if note:
                sys.stdout.write(f"memory restore: {note}\n")
            planned_head = local_head(top)
            ctx = Ctx(top, None, False)
        if pool_arg:
            pname = os.path.basename(os.path.realpath(pool_arg)) if "/" in pool_arg else pool_arg
            sel = select_pools(ctx, [os.path.join(ctx.shared_store, pname)])
        else:
            sel = select_pools(ctx, [])
        pools = [n for n, _w, _s in sel]
        hits = [p for p in pools if os.path.lexists(os.path.join(ctx.work_store, p, ARCHIVE_DIR, fn))]
        if not hits:
            raise SettleError(f"no archived entry {fn} in {'pool ' + pools[0] if pool_arg else 'any live pool'}")
        if len(hits) > 1:
            raise SettleError(f"{fn} is archived in {len(hits)} pools ({', '.join(hits)}); pass --pool")
        pool = os.path.join(ctx.work_store, hits[0])
        src, dst = os.path.join(pool, ARCHIVE_DIR, fn), os.path.join(pool, fn)
        why = restore_refusal(src, dst, ctx.work_store)
        if why:
            raise SettleError(f"refusing to restore {hits[0]}/{ARCHIVE_DIR}/{fn}: {why}")
        if dry:
            sys.stdout.write(f"memory restore, dry run: would move {src} back to {dst}\n")
            return 0
        top = ctx.shared_top
        commit = local_write(ctx, planned_head, [(src, dst)], "chore(memory): restore 1 archived entry",
                             f"memory-index --restore (local mode) moved {os.path.relpath(src, top)} back to "
                             f"{os.path.relpath(dst, top)} byte-identically.", restore=True)
        sys.stdout.write(f"memory restore: {hits[0]}/{fn} is live again (commit {commit[:12]}); "
                         "pin it if it must stay live\n")
        return 0
    except (SettleError, DigestError, OSError, UnicodeError) as e:
        sys.stderr.write(f"memory-index: --restore failed: {e}\n")
        return 1
    finally:
        if rlock is not None:
            os.close(rlock)
        if lock is not None:
            lock.close()


# --- health: one row a run -----------------------------------------------------
#
# Every apply run (ok, noop, failed or disabled) ends by appending one row to
# $STATE/memory-health.tsv (tab-separated; the first line names the columns
# and readers go by name): time, box, run id (the status file's
# last_attempt_at), commit, result, entries moved, per-pool live and archived
# counts, and the night's duplicate count. The duplicate count:
# every entry git added to a live pool in the last 24 hours, read from the
# checkout's log (renames are not additions, so a restore is not counted), is
# scored by the --find scorer with itself excluded; it counts when the best
# match shares at least DUPE_MIN_WORDS distinct words and scores DUPE_MIN_SCORE
# or more (the hint's strong-match bar). One line per scored entry goes to
# $STATE/memory-dupes.jsonl with the best ref and score, never a body. A
# column that could not be measured holds "unmeasured", never 0. A second
# row for the same run id is never appended (memory-index --health re-runs it).
HEALTH_VERSION = 1
HEALTH_COLUMNS = ("v", "timestamp", "box", "run_id", "commit", "outcome", "moved", "pools",
                  "dupes_scored", "dupes")
DUPES_NAME = "memory-dupes.jsonl"
DUPE_MIN_WORDS = 2
DUPE_MIN_SCORE = 4.0


def nightly_dupes(clone, ops, now):
    """[row] for each entry added to a live pool of this host key in the
    checkout's history in the 24 hours before now and still live there."""
    host = host_key()
    top = git_top(ops)
    if not host or not top:
        raise SettleError("no host key or no shared checkout to score against")
    _rc, out, _e = run_git(clone, ["log", "-M", "--diff-filter=A", "--name-only", "-z",
                                   "--format=format:%x01%ct", "--", STORE_NAME + "/"],
                           read_only=True, timeout=120)
    added, t = {}, None
    for tok in out.split("\0"):
        for piece in tok.split("\n"):
            if not piece:
                continue
            if piece.startswith("\x01"):
                t = int(piece[1:])
            elif t is not None and piece not in added:
                added[piece] = t
    root = os.path.join(clone, STORE_NAME, host + claude_key(canonical_root(top)))
    lessons = load_lessons(ops)
    rows = []
    for rel, ct in sorted(added.items()):
        parts = rel.split("/")
        if not (now - 86400 <= ct <= now and len(parts) == 3 and parts[1].startswith(host + "-")
                and parts[2].endswith(".md") and parts[2] != "MEMORY.md"):
            continue
        path = os.path.join(clone, rel)
        if os.path.islink(path) or not os.path.isfile(path):
            continue  # archived or removed since: nothing live to score
        pool = os.path.dirname(path)
        fm = parse_frontmatter(path, limit=FM_READ, errors="replace")
        rpool = root if os.path.isdir(root) else None
        cands = candidates_for(pool, rpool, rpool is not None and os.path.realpath(rpool) == os.path.realpath(pool))
        cands = [e for e in cands + lessons if os.path.realpath(e["path"]) != os.path.realpath(path)]
        scored = score_prompt(tokens(parts[2][:-3] + " " + (fm["description"] or "")), cands)
        best = scored[0] if scored else None
        ref = None
        if best:
            bp = os.path.realpath(best[1]["path"])
            if inside(bp, clone):  # a pool entry: name it where sessions read it
                bp = os.path.join(top, os.path.relpath(bp, os.path.realpath(clone)))
            ref = f"{bp}:{best[1]['line']}" if best[1].get("line") else bp
        rows.append({"entry": rel, "added_at": iso(ct), "best_ref": ref,
                     "best_source": source_of(best[1]) if best else None,
                     "score": best[0] if best else None,
                     "matched_words": sorted(best[2]) if best else [],
                     "duplicate": bool(best and len(best[2]) >= DUPE_MIN_WORDS and best[0] >= DUPE_MIN_SCORE)})
    return rows


def pool_counts(store):
    host = host_key()
    out = {}
    for d in sorted(os.listdir(store)):
        p = os.path.join(store, d)
        if host and d.startswith(host + "-") and os.path.isdir(p) and not os.path.islink(p):
            out[d] = [count_md(p), count_md(os.path.join(p, ARCHIVE_DIR))]
    return out


def append_health(ops, status, clone=None):
    """Append the row for status (one settle attempt), and its duplicate
    lines; nothing when that attempt is already recorded. clone is the
    configured checkout when it is usable after a good run (ok or noop): the
    duplicate count and the pool counts are read there, the pool counts from
    the checkout the arguments name otherwise. Returns a one-line note."""
    run_id = status.get("last_attempt_at") if status.get("schema") == STATUS_SCHEMA else None
    path = os.path.join(state_dir(), HEALTH_NAME)
    if run_id:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    cells = line.rstrip("\n").split("\t")
                    if len(cells) > 3 and cells[0] == str(HEALTH_VERSION) and cells[3] == run_id:
                        return f"attempt {run_id} already recorded"
        except FileNotFoundError:
            pass
    now = settle_now()
    try:
        store = os.path.join(clone, STORE_NAME) if clone else os.path.join(git_top(ops) or ops, STORE_NAME)
        pools_cell = json.dumps(pool_counts(store), separators=(",", ":"), sort_keys=True)
    except (OSError, DigestError, SettleError) as e:
        sys.stderr.write(f"memory-index: health: pool counts unmeasured ({e})\n")
        pools_cell = "unmeasured"
    dupes = None
    if clone and status.get("last_attempt_result") in ("ok", "noop"):
        try:
            dupes = nightly_dupes(clone, ops, now)
        except (OSError, DigestError, SettleError) as e:
            sys.stderr.write(f"memory-index: health: duplicate count unmeasured ({e})\n")
    moved = (str(sum(int(p.get("moved") or 0) for p in status["pools"].values() if isinstance(p, dict)))
             if run_id and isinstance(status.get("pools"), dict) else "unmeasured")
    row = [str(HEALTH_VERSION), iso(now), (socket.gethostname() or "").lower(), run_id or "none",
           (status.get("commit") or "none") if run_id else "unmeasured",
           status.get("last_attempt_result") or "unmeasured" if run_id else "unmeasured",
           moved, pools_cell,
           str(len(dupes)) if dupes is not None else "unmeasured",
           str(sum(1 for d in dupes if d["duplicate"])) if dupes is not None else "unmeasured"]
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    if dupes:
        with open(os.path.join(state_dir(), DUPES_NAME), "a", encoding="utf-8") as fh:
            for d in dupes:
                fh.write(json.dumps(dict({"v": 1, "run_id": run_id, "time": iso(now)}, **d),
                                    ensure_ascii=False, sort_keys=True) + "\n")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        if fh.tell() == 0:
            fh.write("\t".join(HEALTH_COLUMNS) + "\n")
        fh.write("\t".join(tsv_field(str(c)) for c in row) + "\n")
    return f"recorded {row[5]} attempt {row[3]}; duplicates {row[9]} of {row[8]}"


def health_main(ops):
    """memory-index --health: the row for the latest attempt, when the settle
    did not record it (the settle appends its own row at the end of a run)."""
    try:
        _mode, ops = settle_target(ops)
        note = append_health(ops, read_status(), usable_local(ops))
    except (OSError, SettleError) as e:
        sys.stderr.write(f"memory-index: --health failed: {e}\n")
        return 1
    sys.stdout.write(f"memory health: {note}\n")
    return 0
