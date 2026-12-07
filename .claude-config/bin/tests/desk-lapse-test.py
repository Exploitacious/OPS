#!/usr/bin/env python3
"""Behavior tests for `desk lapse` and `desk keep` (bin/desk), clean desk piece C.

Why pin it (AGENTS.md C1): these two commands rewrite a person's own standing rulings, on their box,
from a daily job. Moving a row that should have stayed, losing a row, sweeping an unrelated change into
the commit or disturbing the owner's other work would cost them silently. Every case builds a
throwaway team box (a git repository with a four-column rulings table) under a temp dir inside the
sandbox; nothing names the real checkout, and a sentinel tree beside the box must survive every case.

Covered:
  * the date boundary, both sides: a setup row is in force through its review date and lapses the
    day after; the Kind cell form ("setup, review by ...") and the older in-text form;
  * the archive: first use (created with its header) and an existing one (its bytes kept as a prefix),
    the original row byte for byte, the move date and the reason;
  * one commit with exactly the two files' planned bytes (a plumbing commit), an unrelated staged change
    still staged and unrelated dirty and untracked files byte for byte;
  * the review's three findings: an owner save after desk's rename stays out of the commit and is not
    overwritten; an executable commit hook (any of the five) refuses with HEAD, index and files
    unchanged; an owner `git commit -a` cannot run inside the write (desk holds index.lock);
  * an owner commit before the index lock or before update-ref, and an owner stage before the lock:
    a clean refusal with the files as they were;
  * an editor's atomic save between desk's last read and its rename (the second review's finding), during
    a rollback, and twice in one instant: never overwritten, never deleted; a first archive someone else
    created is left intact; no renameat2 (missing or EINVAL) refuses before anything is written; a kill
    between the exchange and its comparison is recovered only from verified bytes;
  * refusals that change nothing: a dirty or staged rulings or archive file, a symlink, an untracked
    archive, an unparseable row, an operation in progress, a detached or unborn HEAD, the checkout
    lock held, an identity two rows share, a root that is not the box's without --state-dir;
  * a three-column table is never touched, by lapse or by keep;
  * interrupted writes (a kill after the first rename, before update-ref, after update-ref): the next
    run undoes or finishes them unless a merge, a changed index or a symlinked parent prevents safe
    recovery, and only a finished lapse leaves a notice;
  * keep: before the date (kind becomes preference, review date gone, text unchanged), after the lapse
    (the row back as a preference, the archive entry marked restored), twice (no-op), ambiguous;
  * the notice receipt survives a fresh scan, and the counts (record and --counts) carry
    rulings_lapsed_recent for 7 days;
  * a restored ruling's receipt row is marked restored, by keep and by the daily run, so the notice
    never asks to keep what is already back.

Run: .claude-config/bin/sandbox-run --no-net --ro-bind <checkout> -- python3 <this file>
"""
import os, runpy; runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "sandbox_guard.py"))["require"]()
import fcntl
import hashlib
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

DESK = Path(os.environ.get("DESK_UNDER_TEST") or Path(__file__).resolve().parent.parent / "desk")
ACTIVE = "CONTEXT/standing-orders.md"
ARCHIVE = "CONTEXT/standing-orders-archive.md"
HEAD = "| Ruling date | Area | Ruling and why | Kind |\n|---|---|---|---|\n"
INTRO = "# Standing orders\n\nThe owner's rulings.\n\n"
OUTRO = "\nA closing paragraph the tool must never touch.\n"
SETUP_ROW = "| 2026-11-20 | Autonomy | Checkpoint mode: pause at each major step. | setup, review by 2026-12-04 |"
PREF_ROW = "| 2026-11-01 | Backups | Keep them nightly. | preference |"
GUARD_ROW = "| 2026-11-02 | Remote | This box has no git remote; never add one (the backup pushes elsewhere). | guardrail |"


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Box:
    """A team box: a git checkout with core.md and a rulings table, plus a sentinel tree beside it."""

    def __init__(self, tc, rows=(SETUP_ROW, PREF_ROW, GUARD_ROW), table_head=HEAD, extra=None):
        self.tc = tc
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="desk-lapse-")))
        self.root = self.tmp / "OPS"
        self.home = self.tmp / "home"
        self.state = self.tmp / "state"
        self.outside = self.tmp / "outside"
        for d in (self.root, self.home, self.outside):
            d.mkdir()
        self.gitcfg = self.tmp / "gitconfig"
        self.gitcfg.write_text("[user]\n\tname = Desk Test\n\temail = desk@example.invalid\n"
                               "[init]\n\tdefaultBranch = main\n[advice]\n\tdetachedHead = false\n")
        # the sentinel tree: a file and a git repo beside the box that no run may touch
        (self.outside / "sentinel.md").write_text("outside the box; must survive\n")
        self.sentinel = {p: sha(p) for p in [self.outside / "sentinel.md"]}
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home), "LC_ALL": "C",
                    "GIT_CONFIG_GLOBAL": str(self.gitcfg), "GIT_CONFIG_NOSYSTEM": "1", "DESK_TODAY": "2026-12-05",
                    "DESK_LOCK_WAIT": "1"}
        self.git("init", "-q")
        self.write("CONTEXT/core.md", "core\n")
        self.write(ACTIVE, INTRO + table_head + "".join(r + "\n" for r in rows) + OUTRO)
        for rel, text in (extra or {}).items():
            self.write(rel, text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "box")

    # -- helpers
    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode() if isinstance(text, str) else text)

    def read(self, rel):
        p = self.root / rel
        return p.read_bytes() if p.exists() else None

    def git(self, *args, check=True):
        p = subprocess.run(["git", "-C", str(self.root)] + list(args), env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        if check and p.returncode != 0:
            raise AssertionError("git %s failed: %s" % (args, p.stderr.decode()))
        return p.stdout.decode().rstrip("\n")      # rstrip only: status lines start with a space

    def desk(self, *args, today=None, extra_env=None, state=True):
        env = dict(self.env)
        if today:
            env["DESK_TODAY"] = today
        env.update(extra_env or {})
        cmd = [sys.executable, "-I", str(DESK)] + list(args) + ["--root", str(self.root)]
        if state:
            cmd += ["--state-dir", str(self.state)]
        p = subprocess.run(cmd, cwd=str(self.tmp), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=120)
        return p.returncode, p.stdout.decode(), p.stderr.decode()

    def lapse(self, **kw):
        return self.desk("lapse", **kw)

    def keep(self, date, area, **kw):
        return self.desk("keep", date, area, **kw)

    def head(self):
        return self.git("rev-parse", "-q", "--verify", "HEAD", check=False)     # "" while unborn

    def commits(self):
        return int(self.git("rev-list", "--count", "HEAD"))

    def show(self, rev, rel):
        """The exact bytes rev holds at rel."""
        p = subprocess.run(["git", "-C", str(self.root), "cat-file", "blob", "%s:%s" % (rev, rel)], env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode != 0:
            raise AssertionError("cannot read %s:%s: %s" % (rev, rel, p.stderr.decode()))
        return p.stdout

    def changed_in_head(self):
        return sorted(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").split())

    def notice(self):
        p = self.state / "desk-lapse-notice.json"
        return json.loads(p.read_text()) if p.exists() else None

    def snapshot(self):
        """Every byte the owner could care about: worktree files, the index listing, HEAD and status."""
        files = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            if ".git" in dirnames:
                dirnames.remove(".git")
            for n in filenames:
                p = Path(dirpath) / n
                files[str(p.relative_to(self.root))] = p.read_bytes()
        return {"files": files, "index": self.git("ls-files", "-s"), "head": self.head(),
                "status": self.git("status", "--porcelain=v1", "--untracked-files=all")}

    def sentinel_intact(self):
        return all(sha(p) == h for p, h in self.sentinel.items())


class Case(unittest.TestCase):
    maxDiff = None

    def box(self, **kw):
        b = Box(self, **kw)
        self.addCleanup(shutil.rmtree, b.tmp, True)
        self.addCleanup(lambda: self.assertTrue(b.sentinel_intact(), "the outside sentinel changed"))
        return b

    def assertUnchanged(self, box, before, rc_err):
        rc, _out, err = rc_err
        self.assertEqual(rc, 1, err)
        self.assertEqual(box.snapshot(), before)
        self.assertIsNone(box.notice())
        self.assertFalse((box.state / "desk-write-journal.json").exists())


class Boundary(Case):
    def test_in_force_through_the_review_date(self):
        b = self.box()
        before = b.snapshot()
        rc, out, err = b.lapse(today="2026-12-04")
        self.assertEqual(rc, 0, err)
        self.assertIn("no setup ruling is past its review date", out)
        self.assertEqual(b.snapshot(), before)
        self.assertIsNone(b.notice())

    def test_lapses_the_day_after(self):
        b = self.box()
        old_active = b.read(ACTIVE).decode()
        rc, out, err = b.lapse(today="2026-12-05")
        self.assertEqual(rc, 0, err)
        self.assertIn("1 setup ruling moved", out)
        # the active file is the old one minus exactly that line
        self.assertEqual(b.read(ACTIVE).decode(), old_active.replace(SETUP_ROW + "\n", ""))
        arch = b.read(ARCHIVE).decode()
        self.assertIn("\n~~~text\n" + SETUP_ROW + "\n~~~\n", arch)      # byte for byte
        self.assertIn("- Reason: lapsed\n- Moved: 2026-12-05\n", arch)
        self.assertIn("### 2026-11-20 | Autonomy", arch)

    def test_the_older_in_text_review_form_and_the_scan_agree(self):
        row = "| 2026-11-20 | Plans | Show the plan first, review by 2026-12-04. | setup |"
        b = self.box(rows=(row, PREF_ROW))
        self.assertEqual(b.lapse(today="2026-12-04")[0], 0)
        self.assertIn(row, b.read(ACTIVE).decode())
        rc, _o, err = b.lapse(today="2026-12-05")
        self.assertEqual(rc, 0, err)
        self.assertNotIn(row, b.read(ACTIVE).decode())

    def test_a_setup_row_with_no_review_date_stays(self):
        b = self.box(rows=("| 2026-11-20 | Dateless | text | setup |", PREF_ROW))
        before = b.snapshot()
        self.assertEqual(b.lapse(today="2027-06-01")[0], 0)
        self.assertEqual(b.snapshot(), before)

    def test_preference_and_guardrail_rows_never_lapse(self):
        rows = ("| 2026-01-01 | P | old, review by 2026-01-02 | preference |",
                "| 2026-01-01 | G | old, review by 2026-01-02 | guardrail |")
        b = self.box(rows=rows)
        before = b.snapshot()
        self.assertEqual(b.lapse(today="2027-01-01")[0], 0)
        self.assertEqual(b.snapshot(), before)


class Archive(Case):
    def test_first_use_creates_the_archive_with_its_header(self):
        b = self.box()
        self.assertIsNone(b.read(ARCHIVE))
        self.assertEqual(b.lapse()[0], 0)
        arch = b.read(ARCHIVE).decode()
        self.assertTrue(arch.startswith("# Standing orders archive\n"))
        self.assertEqual(b.git("ls-files", ARCHIVE), ARCHIVE)

    def test_an_existing_archive_keeps_its_bytes_as_a_prefix(self):
        existing = "# Standing orders archive\n\nThe owner's own note, no trailing newline"
        b = self.box(extra={ARCHIVE: existing})
        self.assertEqual(b.lapse()[0], 0)
        arch = b.read(ARCHIVE).decode()
        self.assertTrue(arch.startswith(existing + "\n"))
        self.assertEqual(arch.count("- Reason: lapsed"), 1)

    def test_two_due_rows_move_in_one_commit(self):
        second = "| 2026-11-21 | Writes | Confirm before any write. | setup (review by 2026-12-01) |"
        b = self.box(rows=(SETUP_ROW, second, PREF_ROW))
        n = b.commits()
        rc, out, err = b.lapse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.commits(), n + 1)
        self.assertIn("2 setup rulings moved", out)
        self.assertEqual(b.read(ARCHIVE).decode().count("- Reason: lapsed"), 2)

    def test_crlf_lines_are_kept(self):
        b = self.box()
        text = b.read(ACTIVE).decode().replace("\n", "\r\n")
        b.write(ACTIVE, text)
        b.git("commit", "-q", "-am", "crlf")
        self.assertEqual(b.lapse()[0], 0)
        self.assertEqual(b.read(ACTIVE).decode(), text.replace(SETUP_ROW + "\r\n", ""))
        self.assertIn("~~~text\n" + SETUP_ROW + "\r\n~~~", b.read(ARCHIVE).decode())


class Commit(Case):
    def test_exactly_the_two_files_and_unrelated_work_survives_byte_for_byte(self):
        b = self.box(extra={"notes/staged.md": "base\n", "notes/dirty.md": "base\n"})
        b.write("notes/staged.md", "staged change\n")
        b.git("add", "notes/staged.md")
        b.write("notes/dirty.md", "dirty, not staged\n")
        b.write("notes/untracked.md", "untracked\n")
        staged_entry = b.git("ls-files", "-s", "notes/staged.md")
        parent = b.head()
        rc, _o, err = b.lapse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.git("rev-parse", "HEAD^"), parent)
        self.assertEqual(b.changed_in_head(), sorted([ACTIVE, ARCHIVE]))
        self.assertEqual(b.read("notes/staged.md"), b"staged change\n")
        self.assertEqual(b.read("notes/dirty.md"), b"dirty, not staged\n")
        self.assertEqual(b.read("notes/untracked.md"), b"untracked\n")
        self.assertEqual(b.git("ls-files", "-s", "notes/staged.md"), staged_entry)
        self.assertEqual(b.git("diff", "--cached", "--name-only"), "notes/staged.md")
        self.assertEqual(b.git("status", "--porcelain=v1", "--untracked-files=all").splitlines(),
                         [" M notes/dirty.md", "M  notes/staged.md", "?? notes/untracked.md"])
        self.assertTrue(b.git("log", "-1", "--format=%s").startswith("chore(rulings): lapse 1 setup ruling"))

    def test_a_commit_msg_hook_with_an_existing_archive_is_refused(self):
        b = self.box(extra={ARCHIVE: "# Standing orders archive\n"})
        hooks = b.tmp / "hooks"
        hooks.mkdir()
        (hooks / "commit-msg").write_text("#!/bin/sh\nexit 1\n")
        (hooks / "commit-msg").chmod(0o755)
        b.git("config", "core.hooksPath", str(hooks))
        before = b.snapshot()
        self.assertUnchanged(b, before, b.lapse())


class Refusals(Case):
    def refuses(self, b, why=None, **kw):
        before = b.snapshot()
        rc, out, err = b.lapse(**kw)
        self.assertUnchanged(b, before, (rc, out, err))
        if why:
            self.assertIn(why, err)
        return err

    def test_a_dirty_rulings_file(self):
        b = self.box()
        b.write(ACTIVE, b.read(ACTIVE) + b"an owner edit in progress\n")
        self.refuses(b, "uncommitted or staged")

    def test_a_staged_change_in_the_rulings_file(self):
        b = self.box()
        b.write(ACTIVE, b.read(ACTIVE) + b"staged\n")
        b.git("add", ACTIVE)
        self.refuses(b, "uncommitted or staged")

    def test_a_staged_change_in_the_archive(self):
        b = self.box(extra={ARCHIVE: "# Standing orders archive\n"})
        b.write(ARCHIVE, "# Standing orders archive\n\nstaged note\n")
        b.git("add", ARCHIVE)
        self.refuses(b, "uncommitted or staged")

    def test_a_new_archive_already_staged(self):
        b = self.box()
        b.write(ARCHIVE, "# mine\n")
        b.git("add", ARCHIVE)
        self.refuses(b, "uncommitted or staged")

    def test_an_untracked_archive_in_the_way(self):
        b = self.box()
        b.write(ARCHIVE, "# the owner's own file\n")
        self.refuses(b, "not tracked")

    def test_a_symlinked_rulings_file(self):
        b = self.box()
        real = b.root / "CONTEXT/real-orders.md"
        (b.root / ACTIVE).rename(real)
        os.symlink("real-orders.md", b.root / ACTIVE)
        b.git("add", "-A")
        b.git("commit", "-q", "-m", "link")
        self.refuses(b, "symlink")

    def test_a_symlinked_archive(self):
        b = self.box(extra={"CONTEXT/elsewhere.md": "x\n"})
        os.symlink("elsewhere.md", b.root / ARCHIVE)
        b.git("add", "-A")
        b.git("commit", "-q", "-m", "link")
        self.refuses(b, "symlink")

    def test_a_row_with_the_wrong_cell_count(self):
        b = self.box(rows=(SETUP_ROW, "| 2026-11-03 | Odd | a | b | preference |"))
        self.refuses(b, "cells")

    def test_an_unparseable_archive(self):
        b = self.box(extra={ARCHIVE: "# A\n\n### broken\n\n- Reason: lapsed\n"})
        self.refuses(b, "Moved")

    def test_a_merge_in_progress(self):
        b = self.box()
        (b.root / ".git/MERGE_HEAD").write_text(b.head() + "\n")
        self.refuses(b, "a merge is in progress")

    def test_a_rebase_in_progress(self):
        b = self.box()
        (b.root / ".git/rebase-merge").mkdir()
        self.refuses(b, "a rebase is in progress")

    def test_a_locked_index(self):
        b = self.box()
        (b.root / ".git/index.lock").write_text("")
        self.refuses(b, "index.lock")

    def test_a_detached_head(self):
        b = self.box()
        b.git("checkout", "-q", "--detach")
        self.refuses(b, "detached")

    def test_an_unborn_head(self):
        b = self.box()
        b.git("checkout", "-q", "--orphan", "fresh")
        self.refuses(b, "unborn")

    def test_the_checkout_lock_held_by_the_team_sync(self):
        b = self.box()
        fd = os.open(str(b.root), os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.refuses(b, "holds the checkout lock")

    def test_two_rows_with_one_identity(self):
        twin = "| 2026-11-20 | autonomy | A second ruling with the same date and area. | preference |"
        b = self.box(rows=(SETUP_ROW, twin))
        self.refuses(b, "shares its date and area")

    def test_a_root_that_is_not_the_box_root_needs_a_state_dir(self):
        b = self.box()
        before = b.snapshot()
        rc, _o, err = b.desk("lapse", state=False)
        self.assertEqual(rc, 1)
        self.assertIn("--state-dir", err)
        self.assertEqual(b.snapshot(), before)

    def test_a_dirty_rulings_file_with_nothing_due_is_left_alone_quietly(self):
        b = self.box()
        b.write(ACTIVE, b.read(ACTIVE) + b"an owner edit in progress\n")
        before = b.snapshot()
        rc, out, err = b.lapse(today="2026-12-01")
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.snapshot(), before)


class ConcurrentEdit(Case):
    """CheckedWrite re-reads each file just before its rename. Driven in process, because the only way to
    land an edit between read() and the rename from outside is a race."""

    def load(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("desk_mod", str(DESK))
        spec = importlib.util.spec_from_loader("desk_mod", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_an_edit_after_read_refuses_and_both_files_stay_as_found(self):
        b = self.box(extra={ARCHIVE: "# Standing orders archive\n"})
        mod = self.load()
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(b.env)
        with mod.CheckedWrite(str(b.root), str(b.state), "test") as w:
            w.read(ARCHIVE)
            w.read(ACTIVE)
            b.write(ACTIVE, b"an owner's session saved this meanwhile\n")
            with self.assertRaises(mod.Refused) as cm:
                # the archive is replaced first, then the active file's re-read finds the edit
                w.commit([(ARCHIVE, b"new archive\n"), (ACTIVE, b"new active\n")], "chore: test")
        self.assertIn("changed while desk was working", str(cm.exception))
        self.assertEqual(b.read(ARCHIVE), b"# Standing orders archive\n")
        self.assertEqual(b.read(ACTIVE), b"an owner's session saved this meanwhile\n")
        self.assertFalse((b.state / "desk-write-journal.json").exists())
        self.assertFalse((b.root / "CONTEXT/.standing-orders.md.desk-tmp").exists())
        self.assertEqual(b.commits(), 1)

    def test_a_directory_sync_failure_after_the_active_rename_rolls_back(self):
        b = self.box(extra={ARCHIVE: "# Standing orders archive\n"})
        mod = self.load()
        before = b.snapshot()
        sync = os.fsync
        failed = False

        def fail_after_active_rename(fd):
            nonlocal failed
            if not failed and stat.S_ISDIR(os.fstat(fd).st_mode) and SETUP_ROW.encode() not in b.read(ACTIVE):
                failed = True
                raise OSError("directory sync failed")
            sync(fd)

        with patch.dict(os.environ, b.env), patch.object(os, "fsync", side_effect=fail_after_active_rename):
            rc = mod.cmd_lapse(["--root", str(b.root), "--state-dir", str(b.state)])
        self.assertTrue(failed)
        self.assertEqual(rc, 1)
        self.assertEqual(b.snapshot(), before)
        self.assertFalse((b.state / "desk-write-journal.json").exists())


class Plumbing(Case):
    """The commit is made from the planned bytes with plumbing, never from the live files, and no git command
    of the owner's can slip into desk's write. Each case drives cmd_lapse in process with the fault points
    replaced by a stand-in for the owner, acting at that exact moment (the 2026-12-04 review's high
    findings, reproduced in fixtures, are the first three)."""

    def run_lapse(self, b, on_fault=None, mod=None):
        import contextlib
        import io
        mod = mod or ConcurrentEdit.load(self)
        err = io.StringIO()
        with patch.dict(os.environ, b.env), patch.object(mod, "fault", side_effect=on_fault), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = mod.cmd_lapse(["--root", str(b.root), "--state-dir", str(b.state)])
        return rc, err.getvalue()

    def planned_active(self, b):
        return b.read(ACTIVE).replace(SETUP_ROW.encode() + b"\n", b"")

    def test_an_owner_save_after_the_last_rename_stays_out_of_desks_commit(self):
        b = self.box()
        planned = self.planned_active(b)

        def owner_saves(point):
            if point == "before-commit":
                b.write(ACTIVE, b.read(ACTIVE) + b"an owner's unfinished edit\n")
        rc, err = self.run_lapse(b, owner_saves)
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.show("HEAD", ACTIVE), planned)                       # the planned bytes, exactly
        self.assertEqual(b.read(ACTIVE), planned + b"an owner's unfinished edit\n")   # never overwritten
        self.assertEqual(b.git("status", "--porcelain=v1"), " M " + ACTIVE)    # theirs, uncommitted
        self.assertIn("changed after desk wrote it", err)

    def test_an_owner_commit_a_cannot_run_inside_the_write(self):
        b = self.box(extra={"notes/dirty.md": "base\n"})
        b.write("notes/dirty.md", "the owner's edit\n")
        parent, owner = b.head(), []

        def owner_commits_all(point):
            if point == "before-commit":
                p = subprocess.run(["git", "-C", str(b.root), "commit", "-a", "-q", "-m", "owner"], env=b.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                owner.append(p.returncode)
        rc, err = self.run_lapse(b, owner_commits_all)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(owner), 1)
        self.assertNotEqual(owner[0], 0, "the owner's commit -a ran in the middle of desk's write")
        self.assertEqual(b.git("rev-parse", "HEAD^"), parent)
        self.assertEqual(b.changed_in_head(), sorted([ACTIVE, ARCHIVE]))
        self.assertEqual(b.git("status", "--porcelain=v1"), " M notes/dirty.md")

    def test_an_owner_commit_between_capture_and_update_ref_refuses_and_rolls_back(self):
        b = self.box()
        before = b.snapshot()

        def owner_moves_the_branch(point):
            if point == "before-commit":
                # a writer that does not need the index (plumbing), so desk's index.lock does not stop it
                tree = b.git("rev-parse", "HEAD^{tree}")
                new = b.git("commit-tree", tree, "-p", "HEAD", "-m", "owner")
                b.git("update-ref", "refs/heads/main", new)
        rc, err = self.run_lapse(b, owner_moves_the_branch)
        self.assertEqual(rc, 1, err)
        after = b.snapshot()
        self.assertEqual((after["files"], after["index"], after["status"]),
                         (before["files"], before["index"], before["status"]))
        self.assertEqual(b.git("log", "-1", "--format=%s"), "owner")
        self.assertIsNone(b.notice())
        self.assertFalse((b.state / "desk-write-journal.json").exists())
        self.assertFalse(os.path.exists(b.root / ".git/index.lock"))

    def test_a_failed_ref_read_cannot_trigger_rollback_after_update_ref(self):
        b = self.box()
        mod = ConcurrentEdit.load(self)
        real_git = mod.CheckedWrite._git
        update_returned_error = False

        def update_lands_but_cannot_be_confirmed(w, args, **kwargs):
            nonlocal update_returned_error
            if args[0] == "update-ref":
                rc, out, err = real_git(w, args, **kwargs)
                self.assertEqual(rc, 0, err)
                update_returned_error = True
                return 1, out, "update-ref interrupted after moving the ref"
            if update_returned_error and args[:3] == ["rev-parse", "-q", "--verify"]:
                return 128, "", "ref temporarily unreadable"
            return real_git(w, args, **kwargs)

        planned = self.planned_active(b)
        with patch.object(mod.CheckedWrite, "_git", update_lands_but_cannot_be_confirmed):
            rc, err = self.run_lapse(b, mod=mod)
        self.assertEqual(rc, 1, err)
        self.assertIn("ref temporarily unreadable", err)
        self.assertEqual(b.show("HEAD", ACTIVE), planned)
        self.assertEqual(b.read(ACTIVE), planned)
        self.assertIn(SETUP_ROW.encode(), b.read(ARCHIVE))
        self.assertTrue((b.state / "desk-write-journal.json").exists())
        self.assertFalse((b.root / ".git/index.lock").exists())
        self.assertEqual(b.lapse()[0], 0)
        self.assertEqual(b.git("status", "--porcelain"), "")

    def test_a_journal_directory_sync_failure_refuses_before_renaming_files(self):
        b = self.box()
        before = b.snapshot()
        mod = ConcurrentEdit.load(self)
        real_fsync = os.fsync
        state_syncs = 0

        def fail_writing_phase_sync(fd):
            nonlocal state_syncs
            opened = os.fstat(fd)
            if stat.S_ISDIR(opened.st_mode) and opened.st_ino == b.state.stat().st_ino:
                state_syncs += 1
                if state_syncs == 2:
                    raise OSError("journal directory sync failed")
            real_fsync(fd)

        with patch.object(mod.os, "fsync", fail_writing_phase_sync):
            rc, err = self.run_lapse(b, mod=mod)
        self.assertIn("journal directory sync failed", err)
        self.assertUnchanged(b, before, (rc, "", err))
        self.assertFalse((b.root / ".git/index.lock").exists())

    def test_a_failed_rollback_never_leaves_the_ruling_in_neither_file(self):
        b = self.box()
        mod = ConcurrentEdit.load(self)
        replace = mod.CheckedWrite._replace

        def active_restore_fails(w, rel, data, expect):
            # the rollback's restore of the active file (expect is desk's version, without the row)
            if rel == ACTIVE and expect is not None and SETUP_ROW.encode() not in expect:
                raise OSError("no space left on device")
            return replace(w, rel, data, expect)

        def owner_moves_the_branch(point):
            if point == "before-commit":
                new = b.git("commit-tree", b.git("rev-parse", "HEAD^{tree}"), "-p", "HEAD", "-m", "owner")
                b.git("update-ref", "refs/heads/main", new)
        import contextlib
        import io
        err = io.StringIO()
        with patch.dict(os.environ, b.env), patch.object(mod, "fault", side_effect=owner_moves_the_branch), \
                patch.object(mod.CheckedWrite, "_replace", active_restore_fails), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = mod.cmd_lapse(["--root", str(b.root), "--state-dir", str(b.state)])
        self.assertEqual(rc, 1)
        self.assertIn("NOT fully restored", err.getvalue())
        held = [rel for rel in (ACTIVE, ARCHIVE) if b.read(rel) and SETUP_ROW.encode() in b.read(rel)]
        self.assertEqual(held, [ARCHIVE])                 # the archive copy stays until the row is back
        self.assertTrue((b.state / "desk-write-journal.json").exists())
        self.assertFalse(os.path.exists(b.root / ".git/index.lock"))

    def test_the_planned_paths_are_clean_after_a_lapse_and_after_each_keep(self):
        # desk undo (piece D) calls CheckedWrite.read right after a commit, and read refuses any path
        # with a non-empty status: the real index must match the new HEAD and the files on disk
        def clean():
            return b.git("status", "--porcelain=v1", "--untracked-files=all", "--", ACTIVE, ARCHIVE)
        b = self.box(rows=(SETUP_ROW, "| 2026-11-21 | Writes | Confirm writes. | setup, review by 2026-12-20 |"))
        self.assertIsNone(b.read(ARCHIVE))
        self.assertEqual(b.lapse()[0], 0)                                    # the first-ever archive
        self.assertEqual(clean(), "")
        for rel in (ACTIVE, ARCHIVE):
            self.assertEqual(b.git("ls-files", "-s", rel).split()[1], b.git("rev-parse", "HEAD:" + rel))
        self.assertEqual(b.keep("2026-11-21", "Writes", today="2026-12-05")[0], 0)     # promote
        self.assertEqual(clean(), "")
        self.assertEqual(b.keep("2026-11-20", "Autonomy", today="2026-12-06")[0], 0)   # restore
        self.assertEqual(clean(), "")
        self.assertEqual(b.git("status", "--porcelain=v1", "--untracked-files=all"), "")

    def test_an_owner_commit_before_the_index_lock_refuses_with_nothing_written(self):
        b = self.box(extra={"notes/n.md": "base\n"})

        def owner_commits(point):
            if point == "captured":
                b.write("notes/n.md", "owner\n")
                b.git("commit", "-q", "-am", "owner")
        before = (b.read(ACTIVE), b.read(ARCHIVE))
        rc, err = self.run_lapse(b, owner_commits)
        self.assertEqual(rc, 1, err)
        self.assertIn("the branch moved while desk prepared; nothing was written", err)   # before any rename
        self.assertEqual((b.read(ACTIVE), b.read(ARCHIVE)), before)
        self.assertEqual(b.git("log", "-1", "--format=%s"), "owner")
        self.assertEqual(b.git("status", "--porcelain=v1"), "")

    def test_an_owner_merge_before_the_index_lock_refuses_with_nothing_written(self):
        b = self.box()
        tree = b.git("rev-parse", "HEAD^{tree}")
        incoming = b.git("commit-tree", tree, "-p", "HEAD", "-m", "incoming")
        before = b.snapshot()

        def owner_starts_merge(point):
            if point == "captured":
                b.git("merge", "--no-ff", "--no-commit", incoming)

        rc, err = self.run_lapse(b, owner_starts_merge)
        self.assertTrue((b.root / ".git/MERGE_HEAD").exists())
        self.assertIn("a merge is in progress", err)
        self.assertUnchanged(b, before, (rc, "", err))

    def test_an_owner_stage_before_the_index_lock_refuses_with_nothing_written(self):
        b = self.box(extra={ARCHIVE: "# Standing orders archive\n"})

        def owner_stages(point):
            if point == "captured":
                # staged only: the file on disk goes back to its committed bytes, so only the index differs
                b.write(ARCHIVE, "# Standing orders archive\n\nthe owner's note\n")
                b.git("add", ARCHIVE)
                b.write(ARCHIVE, "# Standing orders archive\n")
        rc, err = self.run_lapse(b, owner_stages)
        self.assertEqual(rc, 1, err)
        self.assertIn("has a staged change", err)                       # the recheck under index.lock
        self.assertEqual(b.read(ARCHIVE), b"# Standing orders archive\n")
        self.assertIn(SETUP_ROW.encode(), b.read(ACTIVE))
        self.assertEqual(b.git("status", "--porcelain=v1"), "MM " + ARCHIVE)
        self.assertEqual(b.git("show", ":" + ARCHIVE),                     # the owner's staged entry
                         "# Standing orders archive\n\nthe owner's note")


class Swap(Case):
    """An editor saves by writing a temp file and renaming it over the rulings file. Such a save landing
    between desk's last read and its own rename was overwritten without a word (second review, high).
    desk now swaps its file in with renameat2 RENAME_EXCHANGE (RENAME_NOREPLACE for a new file) and
    compares what it displaced; an owner's save goes back to the path and desk refuses."""

    OWNER = b"# the owner's save\n"

    def owner_save(self, b, rel, data):
        """An editor's atomic save: a temp file in the same directory renamed over rel."""
        tmp = b.root / os.path.dirname(rel) / (".editor-%d.tmp" % os.getpid())
        tmp.write_bytes(data)
        os.replace(tmp, b.root / rel)

    def save_after_read(self, mod, b, rel, nth=1, after=None, data=None):
        """Patch CheckedWrite._current so the owner saves rel right after desk's nth read of it (counted
        from when after() first says True): the instant between the read and desk's rename."""
        orig = mod.CheckedWrite._current
        seen = {"n": 0}

        def current(w, r):
            value = orig(w, r)
            if r == rel and (after is None or after()):
                seen["n"] += 1
                if seen["n"] == nth:
                    self.owner_save(b, rel, data or self.OWNER)
            return value
        return patch.object(mod.CheckedWrite, "_current", current)

    def state(self, b):
        snap = b.snapshot()
        return snap["index"], snap["head"]

    def test_a_save_between_the_last_read_and_the_rename_is_kept_and_desk_refuses(self):
        b = self.box()
        mod = ConcurrentEdit.load(self)
        before = self.state(b)
        with self.save_after_read(mod, b, ACTIVE):
            rc, err = Plumbing.run_lapse(self, b, mod=mod)
        self.assertEqual(rc, 1, err)
        self.assertIn("changed while desk was working", err)
        self.assertEqual(b.read(ACTIVE), self.OWNER)                    # the owner's save, at the path
        self.assertIsNone(b.read(ARCHIVE))                              # the other file rolled back
        self.assertEqual(self.state(b), before)                         # HEAD and the index unchanged
        self.assertEqual(sorted(p.name for p in (b.root / "CONTEXT").iterdir()),
                         ["core.md", "standing-orders.md"])
        self.assertFalse((b.state / "desk-write-journal.json").exists())

    def test_a_save_during_the_rollback_is_kept(self):
        b = self.box()
        mod = ConcurrentEdit.load(self)
        moved = {"done": False}

        def owner_moves_the_branch(point):
            if point == "before-commit":
                new = b.git("commit-tree", b.git("rev-parse", "HEAD^{tree}"), "-p", "HEAD", "-m", "owner")
                b.git("update-ref", "refs/heads/main", new)
                moved["done"] = True
        # the rollback reads the active file twice (its check, then the swap's early read): save after the second
        with self.save_after_read(mod, b, ACTIVE, nth=2, after=lambda: moved["done"]):
            rc, err = Plumbing.run_lapse(self, b, owner_moves_the_branch, mod=mod)
        self.assertEqual(rc, 1, err)
        self.assertIn("NOT fully restored", err)
        self.assertEqual(b.read(ACTIVE), self.OWNER)                    # not overwritten by the rollback
        self.assertIn(SETUP_ROW.encode(), b.read(ARCHIVE))              # the row still has a copy
        self.assertTrue((b.state / "desk-write-journal.json").exists())

    def test_a_second_save_during_the_exchange_back_is_kept_beside_the_file(self):
        b = self.box()
        mod = ConcurrentEdit.load(self)
        second = b"# the owner's second save\n"

        def second_save(point):
            if point == "before-swap-back":
                self.owner_save(b, ACTIVE, second)
        with self.save_after_read(mod, b, ACTIVE):
            rc, err = Plumbing.run_lapse(self, b, second_save, mod=mod)
        self.assertEqual(rc, 1, err)
        kept = sorted((b.root / "CONTEXT").glob("standing-orders.md.desk-displaced-*"))
        self.assertEqual(len(kept), 1, err)
        self.assertEqual(b.read(ACTIVE), second)                        # the latest save is at the path
        self.assertEqual(kept[0].read_bytes(), self.OWNER)              # the one it displaced is kept
        self.assertIn(kept[0].name, err)
        self.assertIsNone(b.read(ARCHIVE))

    def test_a_failed_exchange_back_does_not_undo_the_archive(self):
        import errno
        b = self.box()
        mod = ConcurrentEdit.load(self)
        original = mod.renameat2
        swaps = 0

        def exchange(src, dst, flags):
            nonlocal swaps
            if flags == mod.RENAME_EXCHANGE and dst == str(b.root / ACTIVE):
                swaps += 1
                if swaps == 2:
                    raise OSError(errno.EIO, "exchange back failed")
            return original(src, dst, flags)

        with self.save_after_read(mod, b, ACTIVE), patch.object(mod, "renameat2", side_effect=exchange):
            rc, err = Plumbing.run_lapse(self, b, mod=mod)
        self.assertEqual(rc, 1, err)
        self.assertIn("exchange back failed", err)
        self.assertIn(SETUP_ROW.encode(), b.read(ARCHIVE) or b"")
        self.assertEqual(b.read("CONTEXT/.standing-orders.md.desk-tmp"), self.OWNER)
        self.assertTrue((b.state / "desk-write-journal.json").exists())
        self.assertTrue((b.root / ".git/index.lock").exists())
        self.assertEqual(b.commits(), 1)

    def test_a_first_archive_someone_else_created_in_the_window_is_left_intact(self):
        b = self.box()
        mod = ConcurrentEdit.load(self)
        before = self.state(b)
        with self.save_after_read(mod, b, ARCHIVE, data=b"# someone else's archive\n"):
            rc, err = Plumbing.run_lapse(self, b, mod=mod)
        self.assertEqual(rc, 1, err)
        self.assertEqual(b.read(ARCHIVE), b"# someone else's archive\n")
        self.assertIn(SETUP_ROW.encode(), b.read(ACTIVE))
        self.assertEqual(self.state(b), before)

    def test_without_renameat2_nothing_is_written(self):
        b = self.box()
        mod = ConcurrentEdit.load(self)
        before = b.snapshot()
        with patch.object(mod, "libc_renameat2", return_value=None):
            rc, err = Plumbing.run_lapse(self, b, mod=mod)
        self.assertEqual(rc, 1, err)
        self.assertIn("renameat2", err)
        self.assertEqual(b.snapshot(), before)
        self.assertFalse((b.state / "desk-write-journal.json").exists())

    def test_a_probe_does_not_delete_an_existing_directory(self):
        b = self.box()
        notes = "CONTEXT/.desk-probe-notes/owner.md"
        b.write(notes, self.OWNER)
        rc, _o, err = b.lapse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.read(notes), self.OWNER)

    def test_a_filesystem_that_answers_einval_is_refused_before_any_write(self):
        import ctypes
        import errno
        b = self.box()
        mod = ConcurrentEdit.load(self)
        before = b.snapshot()

        def einval(*_args):
            ctypes.set_errno(errno.EINVAL)
            return -1
        with patch.object(mod, "libc_renameat2", return_value=einval):
            rc, err = Plumbing.run_lapse(self, b, mod=mod)
        self.assertEqual(rc, 1, err)
        self.assertIn("renameat2", err)
        self.assertEqual(b.snapshot(), before)
        self.assertEqual(sorted(p.name for p in (b.root / "CONTEXT").iterdir()), ["core.md", "standing-orders.md"])

    def test_a_filesystem_without_exchange_never_gets_a_partial_write(self):
        # no-replace works, exchange answers EINVAL: the probe must refuse before either rulings file is touched
        import ctypes
        import errno
        b = self.box()
        mod = ConcurrentEdit.load(self)
        real = mod.libc_renameat2()
        calls = []

        def no_exchange(olddir, src, newdir, dst, flags):
            calls.append((os.fsdecode(src), os.fsdecode(dst)))
            if flags == 2:
                ctypes.set_errno(errno.EINVAL)
                return -1
            return real(olddir, src, newdir, dst, flags)
        before = b.snapshot()
        with patch.object(mod, "libc_renameat2", return_value=no_exchange):
            rc, err = Plumbing.run_lapse(self, b, mod=mod)
        self.assertEqual(rc, 1, err)
        self.assertIn("nothing was written", err)
        self.assertTrue(calls)
        self.assertTrue(all("/.desk-probe-" in src and "/.desk-probe-" in dst for src, dst in calls), calls)
        self.assertEqual(b.snapshot(), before)
        self.assertFalse((b.state / "desk-write-journal.json").exists())

    def test_a_save_to_a_new_archive_during_the_rollback_is_kept(self):
        b = self.box()
        mod = ConcurrentEdit.load(self)
        moved = {"done": False}

        def owner_moves_the_branch(point):
            if point == "before-commit":
                new = b.git("commit-tree", b.git("rev-parse", "HEAD^{tree}"), "-p", "HEAD", "-m", "owner")
                b.git("update-ref", "refs/heads/main", new)
                moved["done"] = True
        # the rollback checks the new archive, then takes it away: the owner saves in between
        with self.save_after_read(mod, b, ARCHIVE, nth=1, after=lambda: moved["done"]):
            rc, err = Plumbing.run_lapse(self, b, owner_moves_the_branch, mod=mod)
        self.assertEqual(rc, 1, err)
        self.assertIn("NOT fully restored", err)
        self.assertEqual(b.read(ARCHIVE), self.OWNER)                   # not deleted by the rollback
        self.assertIn(SETUP_ROW.encode(), b.read(ACTIVE))               # the active file was restored first
        self.assertTrue((b.state / "desk-write-journal.json").exists())

    def test_a_kill_between_the_exchange_and_the_comparison(self):
        b = self.box()
        rc, _o, _e = b.lapse(extra_env={"DESK_FAULT": "after-swap"})
        self.assertEqual(rc, 70)
        tmp = b.root / "CONTEXT/.standing-orders.md.desk-tmp"
        self.assertTrue(tmp.exists())                                   # it holds the displaced old bytes
        rc, _o, err = b.lapse()
        self.assertEqual(rc, 0, err)                                    # verified, removed, undone, redone
        self.assertFalse(tmp.exists())
        self.assertEqual(b.changed_in_head(), sorted([ACTIVE, ARCHIVE]))
        self.assertEqual(b.git("status", "--porcelain=v1", "--untracked-files=all"), "")

    def test_a_kill_after_an_exchange_that_displaced_an_owner_save(self):
        b = self.box()
        self.assertEqual(b.lapse(extra_env={"DESK_FAULT": "after-swap"})[0], 70)
        tmp = b.root / "CONTEXT/.standing-orders.md.desk-tmp"
        tmp.write_bytes(self.OWNER)                                     # what the exchange displaced was a save
        rc, _o, err = b.lapse()
        self.assertEqual(rc, 1, err)
        kept = sorted((b.root / "CONTEXT").glob("standing-orders.md.desk-displaced-*"))
        self.assertEqual([k.read_bytes() for k in kept], [self.OWNER])  # never deleted
        self.assertIn(kept[0].name, err)
        self.assertTrue((b.state / "desk-write-journal.json").exists())
        before = b.snapshot()
        rc, _o, err = b.lapse()
        self.assertEqual(rc, 1, err)
        self.assertIn(kept[0].name, err)
        self.assertEqual(b.snapshot(), before)
        self.assertTrue((b.state / "desk-write-journal.json").exists())
        self.assertTrue((b.root / ".git/index.lock").exists())

    def test_recovery_keeps_an_unreadable_displaced_first_archive(self):
        b = self.box()
        mod = ConcurrentEdit.load(self)
        self.assertEqual(b.lapse(extra_env={"DESK_FAULT": "after-first-write"})[0], 70)
        self.owner_save(b, ARCHIVE, self.OWNER)
        tmp = b.root / "CONTEXT/.standing-orders-archive.md.desk-tmp"
        os.replace(b.root / ARCHIVE, tmp)  # the move by _remove, before it can inspect the save
        original = mod.read_bytes

        def read(path):
            if Path(path) == tmp:
                raise PermissionError("cannot read displaced archive")
            return original(path)

        with patch.object(mod, "read_bytes", side_effect=read):
            rc, err = Plumbing.run_lapse(self, b, mod=mod)
        self.assertEqual(rc, 1, err)
        kept = sorted((b.root / "CONTEXT").glob("standing-orders-archive.md.desk-displaced-*"))
        self.assertEqual([k.read_bytes() for k in kept], [self.OWNER])
        self.assertIn(kept[0].name, err)
        self.assertTrue((b.root / ".git/index.lock").exists())


class Hooks(Case):
    """desk's plumbing commit runs no commit hook and hooks are never bypassed, so a checkout with one is
    refused before anything is written (the review's finding: a pre-commit `git add -A` swept the owner's
    work into the lapse commit)."""

    def hook(self, b, name, body="#!/bin/sh\ngit add -A\n", where=None, mode=0o755):
        d = where or (b.root / ".git/hooks")
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(body)
        (d / name).chmod(mode)

    def test_a_pre_commit_hook_is_refused_with_head_index_and_files_unchanged(self):
        b = self.box(extra={"notes/dirty.md": "base\n"})
        b.write("notes/dirty.md", "the owner's edit\n")
        b.write("notes/untracked.md", "untracked\n")
        self.hook(b, "pre-commit")
        before = b.snapshot()
        rc, out, err = b.lapse()
        self.assertUnchanged(b, before, (rc, out, err))
        self.assertIn("pre-commit hook", err)

    def test_every_commit_hook_under_core_hookspath_is_refused(self):
        for name in ("prepare-commit-msg", "commit-msg", "pre-merge-commit", "post-commit"):
            with self.subTest(hook=name):
                b = self.box()
                self.hook(b, name, where=b.root / "githooks")
                b.git("config", "core.hooksPath", "githooks")          # relative to the checkout's top
                before = b.snapshot()
                rc, out, err = b.lapse()
                self.assertUnchanged(b, before, (rc, out, err))
                self.assertIn(name + " hook", err)

    def test_a_hook_in_a_path_with_trailing_whitespace_is_refused(self):
        b = self.box()
        directory = "team hooks "
        self.hook(b, "pre-commit", where=b.root / directory, body="#!/bin/sh\nexit 1\n")
        b.git("config", "core.hooksPath", directory)
        before = b.snapshot()
        b.git("commit", "--allow-empty", "-qm", "the hook should reject this", check=False)
        self.assertEqual(b.head(), before["head"])
        rc, out, err = b.lapse()
        self.assertUnchanged(b, before, (rc, out, err))
        self.assertIn("pre-commit hook", err)

    def test_a_hook_that_is_not_executable_or_not_a_commit_hook_is_not_refused(self):
        b = self.box()
        self.hook(b, "pre-commit", mode=0o644)
        self.hook(b, "pre-push")
        rc, _o, err = b.lapse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.changed_in_head(), sorted([ACTIVE, ARCHIVE]))

    def test_the_nothing_due_path_refuses_nothing(self):
        b = self.box()
        self.hook(b, "pre-commit")
        rc, out, err = b.lapse(today="2026-12-01")
        self.assertEqual(rc, 0, err)


class Unmigrated(Case):
    LEGACY = "| Ruling date | Area | Ruling and why |\n|---|---|---|\n"

    def test_a_three_column_table_is_never_touched(self):
        rows = ("| 2026-11-20 | Autonomy | Checkpoint mode, setup, review by 2026-12-01 |",)
        b = self.box(rows=rows, table_head=self.LEGACY)
        before = b.snapshot()
        rc, out, err = b.lapse(today="2027-01-01")
        self.assertEqual(rc, 0, err)
        self.assertIn("not migrated", out)
        self.assertEqual(b.snapshot(), before)
        self.assertIsNone(b.notice())
        rc, _o, err = b.keep("2026-11-20", "Autonomy", today="2027-01-01")
        self.assertEqual(rc, 1)
        self.assertIn("not migrated", err)
        self.assertEqual(b.snapshot(), before)

    def test_no_table_at_all_is_nothing_to_do(self):
        b = self.box()
        b.write(ACTIVE, "# Standing orders\n\nNo table yet.\n")
        b.git("commit", "-q", "-am", "no table")
        before = b.snapshot()
        rc, out, _e = b.lapse()
        self.assertEqual(rc, 0)
        self.assertIn("no rulings table", out)
        self.assertEqual(b.snapshot(), before)


class Interrupted(Case):
    def test_a_kill_after_the_first_rename_is_undone_then_redone(self):
        b = self.box()
        before = b.snapshot()
        rc, _o, _e = b.lapse(extra_env={"DESK_FAULT": "after-first-write"})
        self.assertEqual(rc, 70)
        # the archive was written first: the row is in both files, never in neither
        self.assertIn(SETUP_ROW, b.read(ACTIVE).decode())
        self.assertIn(SETUP_ROW, b.read(ARCHIVE).decode())
        self.assertIsNone(b.notice())
        self.assertEqual(b.head(), before["head"])
        rc, out, err = b.lapse()
        self.assertEqual(rc, 0, err)
        self.assertIn("interrupted lapse write", err)
        self.assertEqual(b.commits(), int(b.git("rev-list", "--count", before["head"])) + 1)
        self.assertNotIn(SETUP_ROW, b.read(ACTIVE).decode())
        self.assertEqual(b.read(ARCHIVE).decode().count(SETUP_ROW), 1)
        self.assertEqual(len(b.notice()["events"]), 1)
        self.assertEqual(b.git("status", "--porcelain"), "")

    def test_a_kill_before_the_commit_is_undone_even_when_nothing_looks_due(self):
        b = self.box()
        before = b.snapshot()
        rc, _o, _e = b.lapse(extra_env={"DESK_FAULT": "before-commit"})
        self.assertEqual(rc, 70)
        self.assertNotIn(SETUP_ROW, b.read(ACTIVE).decode())      # both renames done, nothing committed
        self.assertIsNone(b.notice())
        # the next run sees no due row in the active file, but the journal sends it through recovery
        rc, out, err = b.lapse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.commits(), int(b.git("rev-list", "--count", before["head"])) + 1)
        self.assertEqual(b.changed_in_head(), sorted([ACTIVE, ARCHIVE]))
        self.assertEqual(b.git("status", "--porcelain"), "")

    def test_recovery_does_not_undo_a_write_during_an_owner_merge(self):
        b = self.box()
        tree = b.git("rev-parse", "HEAD^{tree}")
        incoming = b.git("commit-tree", tree, "-p", "HEAD", "-m", "incoming")
        self.assertEqual(b.lapse(extra_env={"DESK_FAULT": "before-commit"})[0], 70)
        (b.root / ".git/index.lock").unlink()
        b.git("merge", "--no-ff", "--no-commit", incoming)
        before = b.snapshot()

        rc, _out, err = b.lapse()
        self.assertEqual(rc, 1, err)
        self.assertIn("a merge is in progress", err)
        self.assertEqual(b.snapshot(), before)
        self.assertTrue((b.state / "desk-write-journal.json").exists())

    def test_a_missing_active_file_does_not_skip_recovery(self):
        for command in (("lapse",), ("keep", "2026-11-20", "Autonomy")):
            with self.subTest(command=command[0]):
                b = self.box()
                self.assertEqual(b.lapse(extra_env={"DESK_FAULT": "before-commit"})[0], 70)
                (b.root / ACTIVE).unlink()
                before = b.snapshot()

                rc, _out, err = b.desk(*command)
                self.assertEqual(rc, 1, err)
                self.assertIn("could not be undone", err)
                self.assertEqual(b.snapshot(), before)
                self.assertTrue((b.state / "desk-write-journal.json").exists())
                self.assertFalse((b.root / ".git/index.lock").exists())

    def test_a_kill_after_the_commit_is_finished_and_its_notice_recovered(self):
        b = self.box()
        rc, _o, _e = b.lapse(extra_env={"DESK_FAULT": "after-commit"})
        self.assertEqual(rc, 70)
        self.assertEqual(b.changed_in_head(), sorted([ACTIVE, ARCHIVE]))
        self.assertIsNone(b.notice())                                # killed before the receipt
        # killed after update-ref and before the index update: desk's index.lock is left and the index
        # still holds the old entries for the two paths
        self.assertTrue((b.root / ".git/index.lock").exists())
        files = b.snapshot()["files"]
        rc, out, err = b.lapse()
        self.assertEqual(rc, 0, err)
        self.assertIn("finished the index of commit", err)
        self.assertEqual(b.snapshot()["files"], files)                   # recovery keeps the files
        self.assertFalse((b.root / ".git/index.lock").exists())
        events = b.notice()["events"]
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["id"].startswith("recovered-"))
        self.assertEqual(events[0]["rows"], [{"date": "2026-11-20", "area": "Autonomy"}])
        self.assertFalse((b.state / "desk-write-journal.json").exists())
        self.assertEqual(b.git("status", "--porcelain"), "")

    def test_a_kill_after_commit_keeps_the_archive_when_git_normalizes_it(self):
        b = self.box(extra={".gitattributes": "* text=auto eol=lf\n" + ACTIVE + " text eol=crlf\n"})
        (b.root / ACTIVE).unlink()
        b.git("checkout-index", "-f", "-u", "--", ACTIVE)
        self.assertIn(b"\r\n", b.read(ACTIVE))
        self.assertEqual(b.git("status", "--porcelain"), "")
        self.assertEqual(b.lapse(extra_env={"DESK_FAULT": "after-commit"})[0], 70)
        after_commit = b.snapshot()
        self.assertIn(SETUP_ROW.encode() + b"\r\n", b.read(ARCHIVE))

        rc, _out, err = b.lapse()
        self.assertEqual(rc, 0, err)
        after = b.snapshot()
        self.assertEqual((after["files"], after["head"]), (after_commit["files"], after_commit["head"]))
        self.assertEqual(after["status"], "")                         # the index finished, nothing to commit
        self.assertTrue(b.notice()["events"][0]["id"].startswith("recovered-"))

    def test_recovery_preserves_an_archive_the_owner_staged_after_interruption(self):
        b = self.box()
        self.assertEqual(b.lapse(extra_env={"DESK_FAULT": "before-commit"})[0], 70)
        b.git("add", ARCHIVE, check=False)
        self.assertEqual(b.git("ls-files", ARCHIVE), "")                 # desk's index.lock stopped the add
        (b.root / ".git/index.lock").unlink()                           # the owner follows git's advice
        b.git("add", ARCHIVE)
        staged = b.git("ls-files", "-s", ARCHIVE)
        archive, head = b.read(ARCHIVE), b.head()

        rc, _out, err = b.lapse()
        self.assertEqual(rc, 1, err)
        self.assertIn("staged", err)
        self.assertEqual(b.git("ls-files", "-s", ARCHIVE), staged)
        self.assertEqual(b.read(ARCHIVE), archive)
        self.assertEqual(b.head(), head)
        self.assertTrue((b.state / "desk-write-journal.json").exists())

    def test_recovery_keeps_the_archive_after_the_owner_commits_only_the_active_file(self):
        b = self.box()
        self.assertEqual(b.lapse(extra_env={"DESK_FAULT": "before-commit"})[0], 70)
        (b.root / ".git/index.lock").unlink()                           # the owner follows git's advice
        b.git("commit", "-q", "-m", "owner commit", "--only", "--", ACTIVE)
        self.assertEqual(b.changed_in_head(), [ACTIVE])
        before = b.snapshot()

        rc, _out, err = b.lapse()
        self.assertEqual(rc, 1, err)
        self.assertIn("the branch moved since", err)
        self.assertEqual(b.snapshot(), before)
        self.assertIn(SETUP_ROW.encode(), b.read(ARCHIVE))
        self.assertTrue((b.state / "desk-write-journal.json").exists())

    def test_after_a_kill_past_update_ref_an_entry_the_owner_staged_is_left_as_theirs(self):
        b = self.box()
        self.assertEqual(b.lapse(extra_env={"DESK_FAULT": "after-commit"})[0], 70)
        (b.root / ".git/index.lock").unlink()                           # the owner follows git's advice
        b.write(ACTIVE, b.read(ACTIVE) + b"the owner's staged edit\n")
        b.git("add", ACTIVE)
        before = b.snapshot()
        rc, _o, err = b.lapse()
        self.assertEqual(rc, 1, err)
        self.assertIn("the index changed after desk started", err)
        self.assertEqual(b.snapshot(), before)
        self.assertTrue((b.state / "desk-write-journal.json").exists())

    def test_recovery_cannot_replace_an_explicitly_staged_old_entry(self):
        b = self.box()
        self.assertEqual(b.lapse(extra_env={"DESK_FAULT": "after-commit"})[0], 70)
        (b.root / ".git/index.lock").unlink()
        # The owner explicitly selects the pre-lapse entry. Git rewrites the index, but the entry
        # is byte-for-byte the one desk captured, even without a save to the working file.
        captured_entry = b.git("ls-files", "-s", ACTIVE)
        b.git("restore", "--staged", "--source=HEAD^", "--", ACTIVE)
        self.assertEqual(b.git("ls-files", "-s", ACTIVE), captured_entry)
        before = b.snapshot()

        rc, _out, err = b.lapse()
        self.assertEqual(rc, 1, err)
        self.assertIn("the index changed after desk started", err)
        self.assertEqual(b.snapshot(), before)
        self.assertTrue((b.state / "desk-write-journal.json").exists())

    def test_recovery_does_not_clean_up_through_a_symlinked_parent(self):
        b = self.box()
        self.assertEqual(b.lapse(extra_env={"DESK_FAULT": "after-first-write"})[0], 70)
        # The owner moved the directory and linked it back before retrying. The old temp name
        # in the linked directory is outside this checkout.
        context = b.root / "CONTEXT"
        shared = b.outside / "shared-context"
        context.rename(shared)
        context.symlink_to(shared, target_is_directory=True)
        sentinel = shared / ".standing-orders.md.desk-tmp"
        sentinel.write_text("belongs to the owner\n")

        rc, _out, err = b.lapse()
        self.assertEqual(rc, 1, err)
        self.assertIn("is not a plain directory in the checkout", err)
        self.assertEqual(sentinel.read_text(), "belongs to the owner\n")
        self.assertTrue((b.state / "desk-write-journal.json").exists())

    def test_an_owner_edit_after_an_interruption_is_never_overwritten(self):
        b = self.box()
        b.lapse(extra_env={"DESK_FAULT": "after-first-write"})
        b.write(ARCHIVE, "the owner rewrote this by hand\n")
        rc, _o, err = b.lapse()
        self.assertEqual(rc, 1)
        self.assertIn("could not be undone", err)
        self.assertEqual(b.read(ARCHIVE), b"the owner rewrote this by hand\n")
        self.assertTrue((b.state / "desk-write-journal.json").exists())


class Keep(Case):
    def test_keep_before_the_date_makes_it_a_preference(self):
        b = self.box()
        old = b.read(ACTIVE).decode()
        rc, out, err = b.keep("2026-11-20", "autonomy", today="2026-12-01")
        self.assertEqual(rc, 0, err)
        new_row = "| 2026-11-20 | Autonomy | Checkpoint mode: pause at each major step. | preference |"
        self.assertEqual(b.read(ACTIVE).decode(), old.replace(SETUP_ROW, new_row))
        self.assertEqual(b.changed_in_head(), [ACTIVE])
        n = b.commits()
        rc, out, err = b.keep("2026-11-20", "Autonomy", today="2026-12-01")
        self.assertEqual(rc, 0, err)
        self.assertIn("already a preference", out)
        self.assertEqual(b.commits(), n)
        self.assertEqual(b.lapse(today="2027-01-01")[0], 0)            # never lapses now
        self.assertIn(new_row, b.read(ACTIVE).decode())

    def test_keep_after_the_lapse_restores_it_as_a_preference(self):
        b = self.box()
        self.assertEqual(b.lapse()[0], 0)
        rc, out, err = b.keep("2026-11-20", "Autonomy", today="2026-12-06")
        self.assertEqual(rc, 0, err)
        self.assertIn("back in force", out)
        active = b.read(ACTIVE).decode()
        self.assertIn("| 2026-11-20 | Autonomy | Checkpoint mode: pause at each major step. | preference |\n", active)
        self.assertTrue(active.endswith(OUTRO))
        arch = b.read(ARCHIVE).decode()
        self.assertIn("- Restored: 2026-12-06, by desk keep\n", arch)
        self.assertIn("~~~text\n" + SETUP_ROW + "\n~~~", arch)          # the original stays in the archive
        self.assertEqual(b.changed_in_head(), sorted([ACTIVE, ARCHIVE]))
        n = b.commits()
        rc, out, err = b.keep("2026-11-20", "Autonomy", today="2026-12-07")
        self.assertEqual(rc, 0, err)
        self.assertIn("already a preference", out)
        self.assertEqual(b.commits(), n)
        self.assertEqual(b.lapse(today="2027-01-01")[0], 0)            # a preference never lapses
        self.assertIn("Autonomy", b.read(ACTIVE).decode())

    def test_keep_refuses_an_ambiguous_identity(self):
        twin = "| 2026-11-20 | Autonomy | Another ruling, same identity. | preference |"
        b = self.box(rows=(SETUP_ROW, twin))
        before = b.snapshot()
        rc, _o, err = b.keep("2026-11-20", "Autonomy", today="2026-12-01")
        self.assertEqual(rc, 1)
        self.assertIn("more than one ruling", err)
        self.assertEqual(b.snapshot(), before)

    def test_keep_of_an_unknown_identity_refuses(self):
        b = self.box()
        before = b.snapshot()
        rc, _o, err = b.keep("2026-11-20", "Nothing like it")
        self.assertEqual(rc, 1)
        self.assertIn("no ruling is", err)
        self.assertEqual(b.snapshot(), before)

    def test_keep_refuses_a_dirty_rulings_file(self):
        b = self.box()
        b.write(ACTIVE, b.read(ACTIVE) + b"edit\n")
        before = b.snapshot()
        rc, _o, err = b.keep("2026-11-20", "Autonomy", today="2026-12-01")
        self.assertEqual(rc, 1)
        self.assertEqual(b.snapshot(), before)


class NoticeAndCounts(Case):
    def scan(self, b, today="2026-12-05", *args):
        env = dict(b.env, DESK_TODAY=today)
        p = subprocess.run([sys.executable, "-I", str(DESK), "--root", str(b.root), "--state-dir", str(b.state)]
                           + list(args), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        return p.stdout.decode()

    def test_one_event_per_lapse_and_a_fresh_scan_does_not_clear_it(self):
        b = self.box()
        self.assertEqual(b.lapse()[0], 0)
        receipt = b.state / "desk-lapse-notice.json"
        before = receipt.read_bytes()
        rec = json.loads(before)
        self.assertEqual(rec["root"], str(b.root))
        self.assertEqual(len(rec["events"]), 1)
        ev = rec["events"][0]
        self.assertEqual((ev["moved"], ev["commit"], ev["rows"]),
                         ("2026-12-05", b.head(), [{"date": "2026-11-20", "area": "Autonomy"}]))
        self.scan(b, "2026-12-05", "--json")
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(b.lapse()[0], 0)                       # a second run adds nothing
        self.assertEqual(receipt.read_bytes(), before)

    def test_counts_carry_rulings_lapsed_recent_for_seven_days(self):
        b = self.box()
        self.assertEqual(b.lapse()[0], 0)
        rec = json.loads(self.scan(b, "2026-12-05", "--json"))
        self.assertEqual(rec["counts"]["rulings_lapsed_recent"], 1)
        view = json.loads(self.scan(b, "2026-12-11", "--counts"))
        self.assertEqual(view["counts"]["rulings_lapsed_recent"], 1)
        view = json.loads(self.scan(b, "2026-12-12", "--counts"))
        self.assertEqual(view["counts"]["rulings_lapsed_recent"], 0)
        # a restored ruling still lapsed in the period: the weekly line counts it
        self.assertEqual(b.keep("2026-11-20", "Autonomy", today="2026-12-06")[0], 0)
        self.assertEqual(json.loads(self.scan(b, "2026-12-06", "--counts"))["counts"]["rulings_lapsed_recent"], 1)

    def test_a_restored_ruling_is_marked_so_the_notice_never_asks_to_keep_it(self):
        """A team box rehearsal follow-up (2026-12-04): the one-time notice said "say keep to restore"
        for a ruling its owner had already brought back. desk keep marks the receipt row restored, the
        other row of the same lapse stays unmarked, and the daily lapse run marks a restore the
        committed archive records that the receipt missed."""
        two = "| 2026-11-21 | Prompts | Ask before each tool call. | setup, review by 2026-12-04 |"
        b = self.box(rows=(SETUP_ROW, two, PREF_ROW))
        self.assertEqual(b.lapse()[0], 0)
        receipt = b.state / "desk-lapse-notice.json"
        unmarked = receipt.read_bytes()
        rows = b.notice()["events"][0]["rows"]
        self.assertEqual(sorted(r["area"] for r in rows), ["Autonomy", "Prompts"])
        self.assertFalse(any("restored" in r for r in rows))
        rc, out, err = b.keep("2026-11-20", "Autonomy", today="2026-12-06")
        self.assertEqual(rc, 0, err)
        self.assertIn("back in force", out)
        rows = {r["area"]: r for r in b.notice()["events"][0]["rows"]}
        self.assertEqual(rows["Autonomy"].get("restored"), "2026-12-06")
        self.assertNotIn("restored", rows["Prompts"])
        # The receipt as it was before the keep (a restore it never heard of): the daily run marks it.
        receipt.write_bytes(unmarked)
        rc, _out, err = b.lapse(today="2026-12-07")
        self.assertEqual(rc, 0, err)
        rows = {r["area"]: r for r in b.notice()["events"][0]["rows"]}
        self.assertEqual(rows["Autonomy"].get("restored"), "2026-12-06")
        self.assertNotIn("restored", rows["Prompts"])
        marked = receipt.read_bytes()
        self.assertEqual(b.lapse(today="2026-12-08")[0], 0)
        self.assertEqual(receipt.read_bytes(), marked, "a run with nothing new rewrites nothing")

    def test_keep_with_no_receipt_creates_none(self):
        b = self.box()
        self.assertEqual(b.lapse()[0], 0)
        (b.state / "desk-lapse-notice.json").unlink()
        rc, _out, err = b.keep("2026-11-20", "Autonomy", today="2026-12-06")
        self.assertEqual(rc, 0, err)
        self.assertIsNone(b.notice())

    def test_the_scan_no_longer_calls_a_lapsed_row_overdue(self):
        b = self.box()
        rec = json.loads(self.scan(b, "2026-12-05", "--json"))
        self.assertEqual(rec["counts"]["rulings_setup_overdue"], 1)        # the kind-cell form is read
        self.assertEqual(rec["findings"]["rulings"]["no_kind"], [])
        self.assertEqual(b.lapse()[0], 0)
        rec = json.loads(self.scan(b, "2026-12-05", "--json"))
        self.assertEqual(rec["counts"]["rulings_setup_overdue"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
