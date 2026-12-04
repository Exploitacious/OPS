#!/usr/bin/env python3
"""Behavior tests for the owner review in bin/desk: `desk review`, `desk commit-review`, `desk undo`
(clean desk piece D).

Why pin it (AGENTS.md C1): commit-review rewrites a person's own rulings on their own box from their
answers, and undo rewrites them back. Changing a ruling the owner did not see, retiring a guardrail in
a batch, sweeping their other work into the commit, or an undo that overwrites a later edit would cost
them silently. Every case builds a throwaway box (a git repository) under a temp dir inside the sandbox;
nothing names the real checkout, and a sentinel file beside the box must survive every case.

Covered:
  * review: at most ten items in a deterministic order over thirteen candidates (setup, then overrides
    of a default, absolute words, the worth-a-look collision, a dead reference, then size); a
    guardrail shown alone with what it protects; read-only; answered items not shown again;
  * the older layout (working-preferences.md, no table): its list items are the items, and a retire
    archives the exact lines;
  * the owner's layout (the table under "Standing orders" in how-i-work.md);
  * a dead reference with a provable correction (one tracked file of that name) and without one;
  * commit-review keep, narrow and retire: one commit of exactly the intended paths, with an unrelated
    staged file, a dirty file and an untracked file untouched; the archive entry (original row, date,
    reason `retired`, the owner's reason);
  * refusals that change nothing: a stale item (its text changed since the review), a batch retire
    that includes a guardrail (a single guardrail retire is accepted), a retire of a line that is not a
    ruling, a malformed request (exit 2);
  * undo: exact bytes back (existing archive), the created archive left with its header only, refused
    after a later committed or uncommitted owner edit with that edit intact, twice is a no-op.

Run: .claude-config/bin/sandbox-run --no-net --ro-bind <checkout> -- python3 <this file>
"""
import os, runpy; runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "sandbox_guard.py"))["require"]()
import hashlib
import importlib.machinery
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DESK = Path(os.environ.get("DESK_UNDER_TEST") or Path(__file__).resolve().parent.parent / "desk")
ACTIVE = "CONTEXT/standing-orders.md"
ARCHIVE = "CONTEXT/standing-orders-archive.md"
LEGACY = "CONTEXT/working-preferences.md"
HEAD = "| Ruling date | Area | Ruling and why | Kind |\n|---|---|---|---|\n"
INTRO = "# Standing orders\n\nThe owner's rulings.\n\n"
OUTRO = "\nA closing paragraph the tool must never touch.\n"
SETUP_ROW = "| 2026-11-20 | Autonomy | Checkpoint mode: pause at each major step. | setup, review by 2026-12-04 |"
PREF_ROW = "| 2026-11-01 | Backups | Keep them nightly. | preference |"
GUARD_ROW = ("| 2026-11-02 | Remote | This box has no git remote; do not add one (protects: the backup "
             "pushes elsewhere). | guardrail |")
OLD_ARCHIVE = ("# Standing orders archive\n\nAn existing archive the owner already has.\n\n### 2026-10-01 | Old\n\n"
               "- Reason: lapsed\n- Moved: 2026-10-20\n- Original row:\n\n~~~text\n"
               "| 2026-10-01 | Old | An old setup row. | setup, review by 2026-10-15 |\n~~~\n")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_desk():
    loader = importlib.machinery.SourceFileLoader("desk_review_mod", str(DESK))
    spec = importlib.util.spec_from_loader("desk_review_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Box:
    """A box: a git checkout with core.md and a rulings file, and a sentinel file beside it."""

    def __init__(self, rows=(SETUP_ROW, PREF_ROW, GUARD_ROW), files=None, active=True):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="desk-review-")))
        self.root = self.tmp / "OPS"
        self.home = self.tmp / "home"
        self.state = self.tmp / "state"
        self.outside = self.tmp / "outside"
        for d in (self.root, self.home, self.outside):
            d.mkdir()
        self.gitcfg = self.tmp / "gitconfig"
        self.gitcfg.write_text("[user]\n\tname = Desk Test\n\temail = desk@example.invalid\n"
                               "[init]\n\tdefaultBranch = main\n")
        (self.outside / "sentinel.md").write_text("outside the box; must survive\n")
        self.sentinel = sha(self.outside / "sentinel.md")
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home), "LC_ALL": "C",
                    "GIT_CONFIG_GLOBAL": str(self.gitcfg), "GIT_CONFIG_NOSYSTEM": "1", "DESK_TODAY": "2026-12-05",
                    "DESK_LOCK_WAIT": "1"}
        self.git("init", "-q")
        self.write("CONTEXT/core.md", "core\n")
        if active:
            self.write(ACTIVE, INTRO + HEAD + "".join(r + "\n" for r in rows) + OUTRO)
        for rel, text in (files or {}).items():
            self.write(rel, text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "box")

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
        return p.stdout.decode().rstrip("\n")

    def desk(self, *args, stdin=None):
        cmd = [sys.executable, "-I", str(DESK)] + list(args) + ["--root", str(self.root), "--state-dir", str(self.state)]
        p = subprocess.run(cmd, cwd=str(self.tmp), env=self.env, input=(stdin or "").encode(),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        return p.returncode, p.stdout.decode(), p.stderr.decode()

    def review(self, *extra):
        rc, out, err = self.desk("review", "--json", *extra)
        if rc != 0:
            raise AssertionError("desk review failed: %s" % err)
        return json.loads(out)

    def commit_review(self, answers):
        return self.desk("commit-review", stdin=json.dumps({"answers": answers}))

    def undo(self):
        return self.desk("undo")

    def head(self):
        return self.git("rev-parse", "HEAD")

    def changed_in_head(self):
        return sorted(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").split())

    def snapshot(self):
        files = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            if ".git" in dirnames:
                dirnames.remove(".git")
            for n in filenames:
                p = Path(dirpath) / n
                files[str(p.relative_to(self.root))] = p.read_bytes()
        return {"files": files, "index": self.git("ls-files", "-s"), "head": self.head(),
                "status": self.git("status", "--porcelain=v1", "--untracked-files=all")}

    def owner_work(self):
        """An unrelated staged file, a dirty tracked file and an untracked file, as an owner leaves them."""
        self.write("notes/staged.md", "staged by the owner\n")
        self.write("notes/dirty.md", "committed\n")
        self.git("add", "notes/dirty.md")
        self.git("commit", "-q", "-m", "a tracked note")
        self.write("notes/dirty.md", "edited, not committed\n")
        self.git("add", "notes/staged.md")
        self.write("notes/untracked.md", "never added\n")

    def owner_work_intact(self, tc):
        tc.assertEqual(self.git("diff", "--cached", "--name-only"), "notes/staged.md")
        tc.assertEqual(self.read("notes/dirty.md"), b"edited, not committed\n")
        tc.assertEqual(self.read("notes/untracked.md"), b"never added\n")
        st = self.git("status", "--porcelain=v1", "--untracked-files=all")
        tc.assertIn("A  notes/staged.md", st)
        tc.assertIn(" M notes/dirty.md", st)
        tc.assertIn("?? notes/untracked.md", st)


def item_for(rv, needle):
    hits = [it for it in rv["items"] if needle in it["content"]]
    assert len(hits) == 1, (needle, [it["content"] for it in rv["items"]])
    return hits[0]


class Case(unittest.TestCase):
    maxDiff = None

    def box(self, **kw):
        b = Box(**kw)
        self.addCleanup(shutil.rmtree, b.tmp, True)
        self.addCleanup(lambda: self.assertEqual(sha(b.outside / "sentinel.md"), b.sentinel,
                                                 "the outside sentinel changed"))
        return b

    def assertRefusedUnchanged(self, box, before, result, words):
        rc, out, err = result
        self.assertEqual(rc, 1, out + err)
        self.assertIn(words, err)
        self.assertEqual(box.snapshot(), before)
        self.assertFalse((box.state / "desk-write-journal.json").exists())


# ---------------------------------------------------------------------------------------------------
# review

RANK_ROWS = (
    "| 2026-11-21 | Plans | Show the plan first and wait. | setup, review by 2026-12-05 |",
    "| 2026-11-22 | Steps | Pause at each step and say what comes next, in detail. | setup, review by 2026-12-06 |",
    "| 2026-10-01 | Asks | This overrides the core.md default on asking first. | preference |",
    "| 2026-10-02 | Lanes | This overrides the foreman.md default on lanes for every build here. | preference |",
    "| 2026-10-03 | Tests | Always run the tests. | preference |",
    "| 2026-10-04 | Fridays | Never push on a Friday afternoon after four. | preference |",
    "| 2026-10-05 | Vault | Stay signed in to the vault (protects: the lockout of 2026-09-30). | guardrail |",
    "| 2026-09-01 | P1 | Plain one. | preference |",
    "| 2026-09-02 | P2 | Plain two, a little longer. | preference |",
    "| 2026-09-03 | P3 | Plain three, longer again than two. | preference |",
    "| 2026-09-04 | P4 | Plain four, the longest plain ruling of them all here. | preference |",
    "| 2026-09-05 | P5 | Plain five, mid. | preference |",
    "| 2026-09-06 | P6 | Plain six. | preference |",
)


class Review(Case):
    def test_ten_items_in_a_deterministic_ranked_order(self):
        # RED first: no `review` subcommand existed, so the scan rejected the argument (exit 2)
        b = self.box(rows=RANK_ROWS)
        before = b.snapshot()
        first, second = b.review(), b.review()
        self.assertEqual(first["candidates"], 13)
        self.assertEqual(first["shown"], 10)
        self.assertEqual(len(first["items"]), 10)
        order = [it["area"] for it in first["items"]]
        self.assertEqual(order, [it["area"] for it in second["items"]])
        self.assertEqual([it["id"] for it in first["items"]], [it["id"] for it in second["items"]])
        # setup (longer first), overrides, absolute words, then the rest largest first
        self.assertEqual(order[:6], ["Steps", "Plans", "Lanes", "Asks", "Fridays", "Tests"])
        rest = [it for it in first["items"][6:]]
        self.assertEqual([it["bytes"] for it in rest], sorted((it["bytes"] for it in rest), reverse=True))
        self.assertEqual([it["rank"] for it in first["items"]], list(range(1, 11)))
        self.assertEqual(b.snapshot(), before)                       # read-only
        self.assertFalse(b.state.exists())                           # and writes no state

    def test_worth_a_look_and_dead_reference_order_between_absolute_and_size(self):
        mod = load_desk()

        def it(area, nbytes, **flags):
            f = {"setup": False, "overrides": False, "absolute": False, "worth_a_look": False, "dead_reference": False}
            f.update(flags)
            return {"flags": f, "bytes": nbytes, "file": "f", "line": nbytes, "content": area, "area": area}
        items = [it("plain-big", 900), it("dead", 10, dead_reference=True), it("worth", 20, worth_a_look=True),
                 it("absolute", 30, absolute=True), it("override", 40, overrides=True), it("setup", 5, setup=True)]
        ranked = [x["area"] for x in sorted(items, key=mod.review_key)]
        self.assertEqual(ranked, ["setup", "override", "absolute", "worth", "dead", "plain-big"])

    def test_a_guardrail_is_shown_alone_with_what_it_protects(self):
        b = self.box()
        g = item_for(b.review(), "no git remote")
        self.assertEqual(g["kind"], "guardrail")
        self.assertTrue(g["alone"])
        self.assertIn("protects: the backup pushes elsewhere", g["protects"])
        self.assertFalse(item_for(b.review(), "Keep them nightly")["alone"])
        rc, out, _e = b.desk("review")
        self.assertIn("(answered alone)", out)
        self.assertIn("protects:", out)

    def test_each_item_is_its_file_and_exact_content(self):
        b = self.box()
        s = item_for(b.review(), "Checkpoint mode")
        self.assertEqual(s["file"], ACTIVE)
        self.assertEqual(s["content"], SETUP_ROW)
        self.assertEqual(s["content_sha256"], hashlib.sha256(SETUP_ROW.encode()).hexdigest())
        self.assertEqual(s["kind"], "setup")
        self.assertEqual(s["review_by"], "2026-12-04")
        self.assertEqual(s["answers"], ["keep", "narrow", "retire"])

    def test_answered_items_are_not_shown_again(self):
        b = self.box()
        rc, _o, err = b.commit_review([{"file": ACTIVE, "content": PREF_ROW, "answer": "keep"}])
        self.assertEqual(rc, 0, err)
        rv = b.review()
        self.assertEqual(rv["already_answered"], 1)
        self.assertNotIn(PREF_ROW, [it["content"] for it in rv["items"]])
        self.assertIn(PREF_ROW, [it["content"] for it in b.review("--all")["items"]])

    def test_legacy_layout_lists_its_live_preference_lines(self):
        prefs = ("# Working preferences\n\nThese are the rules of engagement; a paragraph, never an item.\n\n"
                 "## Before starting\n\n"
                 "1. **Read my context files first.** Every time,\n   before anything else.\n"
                 "2. Use the task list for multi-step work.\n\n"
                 "```text\n- an example inside a fence, never an item\n```\n\n"
                 "<!-- - a commented-out line, never an item -->\n\n---\n\n## Output\n\n"
                 "- Always save outputs in the project folder.\n")
        b = self.box(active=False, files={LEGACY: prefs})
        rv = b.review()
        self.assertEqual(rv["layout"], "working-preferences")
        self.assertEqual(rv["source"]["format"], "legacy")
        contents = [it["content"] for it in rv["items"]]
        self.assertEqual(sorted(contents), sorted([
            "1. **Read my context files first.** Every time,\n   before anything else.",
            "2. Use the task list for multi-step work.",
            "- Always save outputs in the project folder."]))
        first = item_for(rv, "Always save")
        self.assertEqual(first["rank"], 1)                            # absolute words outrank size
        self.assertEqual(first["type"], "legacy_preference")
        self.assertEqual(first["area"], "Output")

    def test_owner_layout_reads_the_standing_orders_table_in_how_i_work(self):
        how = ("# How I work\n\n| Date | Other table | x |\n|---|---|---|\n| 2026-01-01 | not this | no |\n\n"
               "## Standing orders\n\nIntro.\n\n| Ruling date | Owner | Distinct context |\n|---|---|---|\n"
               "| 2026-12-01 | Every thread | Always say what changed. |\n"
               "| 2026-11-01 | Lanes | Keep lanes small. |\n\n## Next section\n")
        b = self.box(active=False, files={"CONTEXT/how-i-work.md": how, ".claude-config/ops-port-ref": "x\n"})
        rv = b.review()
        self.assertEqual(rv["mode"], "owner")
        self.assertEqual(rv["source"]["file"], "CONTEXT/how-i-work.md")
        self.assertEqual([it["area"] for it in rv["items"]], ["Every thread", "Lanes"])
        self.assertIsNone(rv["items"][0]["kind"])


class DeadReferences(Case):
    def files(self):
        return {"CLAUDE.md": "# Box\n\nRead `CONTEXT/old/guide.md` before work.\n\nFollow `CONTEXT/nowhere.md` too.\n",
                "CONTEXT/guide.md": "the guide\n"}

    def test_a_provable_correction_and_none(self):
        b = self.box(files=self.files())
        rv = b.review()
        moved = item_for(rv, "CONTEXT/old/guide.md")
        self.assertEqual(moved["type"], "dead_reference")
        self.assertEqual(moved["answers"], ["keep", "narrow"])
        ref = moved["dead_references"][0]
        self.assertEqual(ref["ref"], "CONTEXT/old/guide.md")
        self.assertEqual(ref["correction"], {"ref": "CONTEXT/guide.md",
                                             "content": "Read `CONTEXT/guide.md` before work."})
        gone = item_for(rv, "CONTEXT/nowhere.md")
        self.assertIsNone(gone["dead_references"][0]["correction"])

    def test_two_files_of_that_name_is_not_provable(self):
        files = dict(self.files(), **{"SKILLS/x/guide.md": "another\n"})
        b = self.box(files=files)
        self.assertIsNone(item_for(b.review(), "CONTEXT/old/guide.md")["dead_references"][0]["correction"])

    def test_the_correction_commits_only_that_file(self):
        b = self.box(files=self.files())
        b.owner_work()
        moved = item_for(b.review(), "CONTEXT/old/guide.md")
        rc, out, err = b.commit_review([{"file": "CLAUDE.md", "content": moved["content"], "answer": "narrow",
                                         "text": moved["dead_references"][0]["correction"]["content"]}])
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.changed_in_head(), ["CLAUDE.md"])
        self.assertIn(b"Read `CONTEXT/guide.md` before work.\n", b.read("CLAUDE.md"))
        b.owner_work_intact(self)

    def test_a_dead_reference_line_cannot_be_retired(self):
        b = self.box(files=self.files())
        before = b.snapshot()
        moved = item_for(b.review(), "CONTEXT/old/guide.md")
        self.assertRefusedUnchanged(b, before, b.commit_review(
            [{"file": "CLAUDE.md", "content": moved["content"], "answer": "retire", "reason": "x"}]),
            "only a ruling can be retired")

    def test_a_dead_reference_in_a_ruling_is_attached_to_it(self):
        row = "| 2026-11-03 | Docs | Read `CONTEXT/old/guide.md` first. | preference |"
        b = self.box(rows=(PREF_ROW, row), files={"CONTEXT/guide.md": "the guide\n"})
        it = item_for(b.review(), "Read `CONTEXT/old/guide.md`")
        self.assertEqual(it["type"], "ruling")
        self.assertEqual(it["dead_references"][0]["correction"]["ref"], "CONTEXT/guide.md")
        self.assertTrue(it["flags"]["dead_reference"])


# ---------------------------------------------------------------------------------------------------
# commit-review

class CommitReview(Case):
    def test_keep_makes_a_setup_ruling_a_preference_and_commits_only_that_file(self):
        b = self.box()
        b.owner_work()
        rc, out, err = b.commit_review([{"file": ACTIVE, "content": SETUP_ROW, "answer": "keep"},
                                        {"file": ACTIVE, "content": PREF_ROW, "answer": "keep"}])
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.changed_in_head(), [ACTIVE])
        active = b.read(ACTIVE).decode()
        self.assertIn("| 2026-11-20 | Autonomy | Checkpoint mode: pause at each major step. | preference |", active)
        self.assertIn(PREF_ROW, active)
        self.assertIn("kept: 2026-11-20, Autonomy (setup, now a preference)", out)
        self.assertIn("unchanged: 2026-11-01, Backups (kept as it is)", out)
        msg = b.git("log", "-1", "--format=%B")
        self.assertRegex(msg, r"\nDesk-Review: [0-9a-f]{12}\nDesk-Review-Path: CONTEXT/standing-orders.md$")
        b.owner_work_intact(self)

    def test_keep_only_on_preferences_makes_no_commit(self):
        b = self.box()
        head = b.head()
        rc, out, err = b.commit_review([{"file": ACTIVE, "content": PREF_ROW, "answer": "keep"}])
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.head(), head)
        self.assertIn("nothing to change; no commit", out)

    def test_narrow_replaces_only_the_ruling_text(self):
        b = self.box()
        b.owner_work()
        rc, out, err = b.commit_review([{"file": ACTIVE, "content": PREF_ROW, "answer": "narrow",
                                         "text": "Keep them nightly, except | on weekends."}])
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.changed_in_head(), [ACTIVE])
        active = b.read(ACTIVE).decode()
        self.assertIn("| 2026-11-01 | Backups | Keep them nightly, except \\| on weekends. | preference |", active)
        self.assertNotIn(PREF_ROW, active)
        self.assertIn(SETUP_ROW, active)
        self.assertTrue(active.endswith(OUTRO))
        b.owner_work_intact(self)

    def test_retire_moves_the_row_to_a_new_archive_with_the_owners_reason(self):
        b = self.box()
        b.owner_work()
        old_active = b.read(ACTIVE).decode()
        rc, out, err = b.commit_review([{"file": ACTIVE, "content": PREF_ROW, "answer": "retire",
                                         "reason": "Backups moved to the NAS job."}])
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.changed_in_head(), [ARCHIVE, ACTIVE])
        self.assertEqual(b.read(ACTIVE).decode(), old_active.replace(PREF_ROW + "\n", ""))
        arch = b.read(ARCHIVE).decode()
        self.assertTrue(arch.startswith("# Standing orders archive\n"))
        self.assertIn("### 2026-11-01 | Backups\n\n- Reason: retired\n- Moved: 2026-12-05\n", arch)
        self.assertIn("\n~~~text\n" + PREF_ROW + "\n~~~\n- Owner's reason: Backups moved to the NAS job.\n", arch)
        b.owner_work_intact(self)
        # C's parser still reads the archive, and the scan's lapsed count ignores a retire
        entries = load_desk().parse_archive(arch)
        self.assertEqual([(e["reason"], e["date"], e["area"]) for e in entries], [("retired", "2026-11-01", "Backups")])

    def test_keep_narrow_and_retire_in_one_commit(self):
        b = self.box(files={ARCHIVE: OLD_ARCHIVE})
        b.owner_work()
        rc, out, err = b.commit_review([
            {"file": ACTIVE, "content": SETUP_ROW, "answer": "keep"},
            {"file": ACTIVE, "content": PREF_ROW, "answer": "retire", "reason": "No longer needed."},
            {"file": ACTIVE, "content": GUARD_ROW, "answer": "narrow", "text": "No git remote on this box."}])
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.changed_in_head(), [ARCHIVE, ACTIVE])
        self.assertTrue(b.read(ARCHIVE).decode().startswith(OLD_ARCHIVE))
        self.assertEqual(int(b.git("rev-list", "--count", "HEAD")), 3)
        b.owner_work_intact(self)

    def test_retire_of_a_legacy_line_archives_its_exact_lines(self):
        prefs = "# Prefs\n\n## Output\n\n- Save to the project.\n- Ask before\n  sending anything.\n"
        b = self.box(active=False, files={LEGACY: prefs})
        content = "- Ask before\n  sending anything."
        rc, out, err = b.commit_review([{"file": LEGACY, "content": content, "answer": "retire", "reason": "Done."}])
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.read(LEGACY).decode(), "# Prefs\n\n## Output\n\n- Save to the project.\n")
        arch = b.read(ARCHIVE).decode()
        self.assertIn("~~~markdown\n" + content + "\n~~~\n", arch)
        self.assertIn("- Reason: retired\n", arch)
        self.assertIn("- Owner's reason: Done.\n", arch)
        self.assertEqual(len(load_desk().parse_archive(arch)), 1)

    def test_retire_cannot_strip_the_parent_rule_from_its_nested_list(self):
        parent = "- Never restart these services:"
        prefs = f"# Prefs\n\n{parent}\n  - VPN during open hours.\n  - Database during backups.\n"
        b = self.box(active=False, files={LEGACY: prefs})
        before = b.snapshot()
        self.assertRefusedUnchanged(b, before, b.commit_review(
            [{"file": LEGACY, "content": parent, "answer": "retire", "reason": "No longer in force."}]),
            "no longer a review item")
        self.assertNotIn(parent, [it["content"] for it in b.review()["items"]])

    def test_a_stale_item_is_refused(self):
        # RED PROOF case: without the exact-content check the old text would be written over the edit
        b = self.box()
        stale = item_for(b.review(), "Keep them nightly")["content"]
        b.write(ACTIVE, b.read(ACTIVE).decode().replace("Keep them nightly.", "Keep them nightly and weekly."))
        b.git("commit", "-q", "-am", "owner edits a ruling after the review")
        before = b.snapshot()
        self.assertRefusedUnchanged(b, before, b.commit_review(
            [{"file": ACTIVE, "content": stale, "answer": "retire", "reason": "x"}]), "no longer in")

    def test_a_ruling_moved_to_a_fence_cannot_be_narrowed(self):
        b = self.box()
        item = item_for(b.review(), "Keep them nightly")
        lines = b.read(ACTIVE).decode().replace(PREF_ROW + "\n", "")
        b.write(ACTIVE, lines + "\n~~~text\n" + PREF_ROW + "\n~~~\n")
        b.git("commit", "-q", "-am", "owner moves the ruling into an example")
        before = b.snapshot()
        self.assertRefusedUnchanged(b, before, b.commit_review(
            [{"file": item["file"], "content": item["content"], "answer": "narrow", "text": "Weekly."}]),
            "no longer a review item")

    def test_a_batch_retire_that_includes_a_guardrail_is_refused(self):
        # RED PROOF case: a guardrail retires only alone
        b = self.box()
        before = b.snapshot()
        self.assertRefusedUnchanged(b, before, b.commit_review([
            {"file": ACTIVE, "content": PREF_ROW, "answer": "retire", "reason": "x"},
            {"file": ACTIVE, "content": GUARD_ROW, "answer": "retire", "reason": "y"}]),
            "a guardrail is retired only alone")
        self.assertRefusedUnchanged(b, before, b.commit_review([
            {"file": ACTIVE, "content": PREF_ROW, "answer": "keep"},
            {"file": ACTIVE, "content": GUARD_ROW, "answer": "retire", "reason": "y"}]),
            "a guardrail is retired only alone")

    def test_a_single_guardrail_retire_is_accepted(self):
        b = self.box()
        rc, out, err = b.commit_review([{"file": ACTIVE, "content": GUARD_ROW, "answer": "retire",
                                         "reason": "The box has a backup remote now."}])
        self.assertEqual(rc, 0, err)
        self.assertNotIn(GUARD_ROW, b.read(ACTIVE).decode())
        self.assertIn(GUARD_ROW, b.read(ARCHIVE).decode())

    def test_a_dirty_rulings_file_is_refused(self):
        b = self.box()
        b.write(ACTIVE, b.read(ACTIVE) + b"an uncommitted owner line\n")
        before = b.snapshot()
        self.assertRefusedUnchanged(b, before, b.commit_review(
            [{"file": ACTIVE, "content": PREF_ROW, "answer": "retire", "reason": "x"}]), "uncommitted or staged")

    def test_paths_outside_the_rules_are_refused(self):
        b = self.box()
        before = b.snapshot()
        for rel in ("../outside/sentinel.md", ARCHIVE, "CONTEXT/core.md", ".git/config.md"):
            self.assertRefusedUnchanged(b, before, b.commit_review(
                [{"file": rel, "content": "core", "answer": "narrow", "text": "x"}]), rel)

    def test_a_malformed_request_is_a_usage_error(self):
        b = self.box()
        before = b.snapshot()
        for raw in ("not json", json.dumps({"answers": []}),
                    json.dumps({"answers": [{"file": ACTIVE, "content": PREF_ROW, "answer": "drop"}]}),
                    json.dumps({"answers": [{"file": ACTIVE, "content": PREF_ROW, "answer": "retire"}]}),
                    json.dumps({"answers": [{"file": ACTIVE, "content": PREF_ROW, "answer": "narrow"}]})):
            rc, _o, err = b.desk("commit-review", stdin=raw)
            self.assertEqual(rc, 2, raw + err)
        self.assertEqual(b.snapshot(), before)


# ---------------------------------------------------------------------------------------------------
# undo

class Undo(Case):
    def test_undo_refuses_a_commit_on_a_checkout_with_no_matching_review_record(self):
        b = self.box()
        self.assertEqual(b.commit_review(
            [{"file": ACTIVE, "content": PREF_ROW, "answer": "narrow", "text": "Weekly."}])[0], 0)
        # git commit -C reuses the review message when the owner adds a correction.
        b.write(ACTIVE, b.read(ACTIVE) + b"\nThe owner added this paragraph.\n")
        b.git("commit", "-q", "-a", "-C", "HEAD")
        b.state = b.tmp / "other-checkout-state"
        before = b.snapshot()
        self.assertRefusedUnchanged(b, before, b.undo(), "no matching local review record")

    def test_undo_after_an_interrupted_next_review_keeps_the_previous_binding(self):
        b = self.box()
        original = b.read(ACTIVE)
        self.assertEqual(b.commit_review(
            [{"file": ACTIVE, "content": PREF_ROW, "answer": "narrow", "text": "Weekly."}])[0], 0)
        b.env["DESK_FAULT"] = "before-commit"
        self.assertEqual(b.commit_review([{"file": ACTIVE, "content": SETUP_ROW, "answer": "keep"}])[0], 70)
        del b.env["DESK_FAULT"]
        rc, out, err = b.undo()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(b.read(ACTIVE), original)

    def test_undo_can_prove_a_review_that_committed_before_its_state_was_finalized(self):
        b = self.box()
        original = b.read(ACTIVE)
        b.env["DESK_FAULT"] = "after-commit"
        self.assertEqual(b.commit_review(
            [{"file": ACTIVE, "content": PREF_ROW, "answer": "narrow", "text": "Weekly."}])[0], 70)
        del b.env["DESK_FAULT"]
        rc, out, err = b.undo()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(b.read(ACTIVE), original)

    def test_undo_refuses_an_amended_review_with_only_pending_state(self):
        b = self.box()
        self.assertEqual(b.commit_review(
            [{"file": ACTIVE, "content": PREF_ROW, "answer": "narrow", "text": "Weekly."}])[0], 0)
        # Model a kill after CheckedWrite finished and before commit-review finalized the record.
        path = b.state / "desk-review-last.json"
        state = json.loads(path.read_text())
        path.write_text(json.dumps({**state, "status": "pending", "commit": None}))
        b.write(ACTIVE, b.read(ACTIVE) + b"\nOwner's correction.\n")
        b.git("commit", "-q", "-a", "--amend", "--no-edit")
        before = b.snapshot()
        self.assertRefusedUnchanged(b, before, b.undo(), "does not have the planned review bytes")

    def test_failed_archive_tree_read_is_not_an_absent_archive(self):
        mod = load_desk()
        mod.review_git = lambda *_args: (128, b"", "tree could not be read")
        with self.assertRaisesRegex(mod.Refused, "tree could not be read"):
            mod.blob_at("fixture", "a" * 40, ARCHIVE)

    def test_undo_restores_exact_bytes(self):
        b = self.box(files={ARCHIVE: OLD_ARCHIVE})
        b.owner_work()
        active, archive = b.read(ACTIVE), b.read(ARCHIVE)
        rc, _o, err = b.commit_review([
            {"file": ACTIVE, "content": SETUP_ROW, "answer": "keep"},
            {"file": ACTIVE, "content": PREF_ROW, "answer": "retire", "reason": "x"}])
        self.assertEqual(rc, 0, err)
        review = b.head()
        rc, out, err = b.undo()
        self.assertEqual(rc, 0, err)
        self.assertIn("undone in commit", out)
        self.assertEqual(b.read(ACTIVE), active)
        self.assertEqual(b.read(ARCHIVE), archive)
        self.assertEqual(b.git("rev-parse", "HEAD^"), review)
        self.assertEqual(b.changed_in_head(), [ARCHIVE, ACTIVE])
        self.assertIn("Desk-Review-Undo: ", b.git("log", "-1", "--format=%B"))
        b.owner_work_intact(self)
        state = json.loads((b.state / "desk-review-last.json").read_text())
        self.assertEqual((state["status"], state["commit"], state["undone_by"]), ("undone", review, b.head()))

    def test_undo_leaves_an_archive_the_review_created_with_its_header_only(self):
        b = self.box()
        active = b.read(ACTIVE)
        rc, _o, err = b.commit_review([{"file": ACTIVE, "content": PREF_ROW, "answer": "retire", "reason": "x"}])
        self.assertEqual(rc, 0, err)
        rc, _o, err = b.undo()
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.read(ACTIVE), active)
        self.assertEqual(b.read(ARCHIVE).decode(), load_desk().ARCHIVE_HEADER)

    def test_undo_twice_is_a_no_op(self):
        b = self.box()
        rc, _o, err = b.commit_review([{"file": ACTIVE, "content": PREF_ROW, "answer": "narrow", "text": "Weekly."}])
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.undo()[0], 0)
        before = b.snapshot()
        rc, out, err = b.undo()
        self.assertEqual(rc, 0, err)
        self.assertIn("nothing to undo", out)
        self.assertIn("already undone", out)
        self.assertEqual(b.snapshot(), before)

    def test_undo_with_no_review_is_a_no_op(self):
        b = self.box()
        before = b.snapshot()
        rc, out, err = b.undo()
        self.assertEqual(rc, 0, err)
        self.assertIn("nothing to undo", out)
        self.assertEqual(b.snapshot(), before)

    def test_undo_refused_after_a_later_owner_commit_and_the_edit_survives(self):
        b = self.box()
        rc, _o, err = b.commit_review([{"file": ACTIVE, "content": PREF_ROW, "answer": "narrow", "text": "Weekly."}])
        self.assertEqual(rc, 0, err)
        b.write(ACTIVE, b.read(ACTIVE) + b"\nThe owner's own later paragraph.\n")
        b.git("commit", "-q", "-am", "owner: a later edit")
        edited = b.read(ACTIVE)
        before = b.snapshot()
        rc, out, err = b.undo()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("CONTEXT/standing-orders.md changed since the review", err)
        self.assertIn("owner: a later edit", err)
        self.assertEqual(b.snapshot(), before)
        self.assertEqual(b.read(ACTIVE), edited)

    def test_undo_refused_over_an_uncommitted_owner_edit(self):
        b = self.box()
        rc, _o, err = b.commit_review([{"file": ACTIVE, "content": PREF_ROW, "answer": "narrow", "text": "Weekly."}])
        self.assertEqual(rc, 0, err)
        b.write(ACTIVE, b.read(ACTIVE) + b"pending owner work\n")
        before = b.snapshot()
        rc, out, err = b.undo()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("uncommitted or staged", err)
        self.assertEqual(b.snapshot(), before)

    def test_undo_ignores_an_unrelated_later_commit(self):
        b = self.box()
        active = b.read(ACTIVE)
        rc, _o, err = b.commit_review([{"file": ACTIVE, "content": PREF_ROW, "answer": "narrow", "text": "Weekly."}])
        self.assertEqual(rc, 0, err)
        b.write("notes/later.md", "unrelated\n")
        b.git("add", "notes/later.md")
        b.git("commit", "-q", "-m", "unrelated")
        rc, _o, err = b.undo()
        self.assertEqual(rc, 0, err)
        self.assertEqual(b.read(ACTIVE), active)
        self.assertEqual(b.read("notes/later.md"), b"unrelated\n")


if __name__ == "__main__":
    unittest.main()
