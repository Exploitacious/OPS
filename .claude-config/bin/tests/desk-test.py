#!/usr/bin/env python3
"""Behavior tests for bin/desk, the read-only check of the AI context on a box.

desk reports only what it can prove, and its one-line result reaches every teammate's session
briefing, so a false alarm or a false "clean" costs the whole team's trust in it. These cases
test the rules a wrong desk would break:

  * the stale-core proof: the five shared proof cases (the same list the team sync's suite
    replays), plus current, the owner's box, and a pin supplied by a controller;
  * dead references: a required missing path, an exact retired model id and a missing skill are
    found; examples, optional paths, placeholders, bans, history and on-demand folders are not;
  * rulings: kinds, review dates at their boundary, the unmigrated table, worth a look;
  * duplicate memory pools, and that memory never reaches the briefing line or the counts;
  * both older layouts and an unknown one: recognized or unread, never a crash, never "clean";
  * the cache: atomic, stale after 8 days, another root's ignored, a failed scan leaves the
    last success alone, counts-only never writes;
  * read-only: no write into the checkout, no fetch, no remote, and no import from the repo.

Every case runs the real script against fixture trees under a temp dir (a fake template git
repo with history, boxes cloned from it, a fake HOME). The environment is rebuilt from scratch,
so nothing reads the real ~ or the real checkout. desk lapse and desk keep move rulings between
files (tests/desk-lapse-test.py covers them), so this suite runs inside sandbox-run too (the guard
below, AGENTS.md C1): the daily-sync cases here run the lapse stage.
"""
import os, runpy; runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "sandbox_guard.py"))["require"]()
import ast
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

# DESK_UNDER_TEST points the suite at a mutated copy (the injected-defect run); unset in the gate.
DESK = Path(os.environ.get("DESK_UNDER_TEST") or Path(__file__).resolve().parent.parent / "desk")
NOW = "2026-12-04"          # the date every case pretends it is


def sh(cmd, cwd=None, env=None, check=True):
    p = subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and p.returncode != 0:
        raise AssertionError("%s failed: %s" % (cmd, p.stderr.decode()))
    return p


GIT_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_SYSTEM": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "HOME": "/nonexistent"}


def git(repo, *args, date=None, check=True):
    env = dict(GIT_ENV)
    if date:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date
    return sh(["git", "-C", str(repo)] + list(args), env=env, check=check).stdout.decode().strip()


def write(path, text, mode=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    if mode:
        path.chmod(mode)


# --- the template fixture: one core file, three template commits, edits far apart -------------------

def base_lines():
    return ["paragraph %02d: stable template text that no edit touches" % i for i in range(1, 25)]


EDITS = {"A": (2, "paragraph 03: EDIT A from the first template commit"),
         "B": (11, "paragraph 12: EDIT B from the second template commit"),
         "C": (20, "paragraph 21: EDIT C from the third template commit")}


def doc(*edits, extra=None):
    lines = base_lines()
    for e in edits:
        idx, text = EDITS[e]
        lines[idx] = text
    if extra:
        lines.append(extra)
    return "\n".join(lines) + "\n"


class Template:
    """A template repo: V0 = base, V1 = +A, V2 = +A+B, V3 = +A+B+C (the pin)."""

    def __init__(self, root):
        self.path = Path(root) / "template"
        self.path.mkdir()
        git(self.path, "init", "-q", "-b", "main")
        self.commits = []
        for n, edits in enumerate([(), ("A",), ("A", "B"), ("A", "B", "C")]):
            write(self.path / "CONTEXT/core.md", doc(*edits))
            write(self.path / "CONTEXT/foreman.md", "foreman doctrine\n")
            write(self.path / "CONTEXT/how-i-work.md", "how i work\n")
            git(self.path, "add", "-A")
            git(self.path, "commit", "-q", "-m", "v%d" % n, date="2026-11-%02dT12:00:00+00:00" % (10 + n * 5))
            self.commits.append(git(self.path, "rev-parse", "HEAD"))
        self.pin = self.commits[-1]


class DeskCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="desk-test-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "state"
        self.addCleanup(shutil.rmtree, self.tmp, True)

    # -- helpers
    def env(self, **extra):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home), "LC_ALL": "C",
               "DESK_TODAY": NOW}
        env.update(extra)
        return env

    def desk(self, root, *args, extra_env=None, cwd=None, python_flags=("-I",)):
        cmd = [sys.executable] + list(python_flags) + [str(DESK), "--root", str(root)] + list(args)
        p = subprocess.run(cmd, cwd=str(cwd or self.tmp), env=self.env(**(extra_env or {})),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return p.returncode, p.stdout.decode(), p.stderr.decode()

    def scan(self, root, *args, extra_env=None):
        rc, out, err = self.desk(root, "--json", "--cache", str(self.state / "c.json"), *args, extra_env=extra_env)
        self.assertEqual(rc, 0, err)
        return json.loads(out)

    def box(self, tpl, core_text, layout="standing-orders", extra=None, pin=None):
        """A team box cloned from the template, with its own core.md committed on top."""
        root = self.tmp / ("box%d" % len(list(self.tmp.glob("box*"))))
        sh(["git", "clone", "-q", "--no-hardlinks", str(tpl.path), str(root)], env=GIT_ENV)
        write(root / "CONTEXT/core.md", core_text)
        write(root / ".claude-config/ops-upstream-ref", "upstream=example/tpl\nlast_synced=%s\n" % (pin or tpl.pin))
        if layout == "standing-orders":
            write(root / "CONTEXT/standing-orders.md",
                  "# Standing orders\n\n| Ruling date | Area | Ruling and why | Kind |\n|---|---|---|---|\n")
        elif layout == "working-preferences":
            write(root / "CONTEXT/working-preferences.md", "# Working preferences\n")
        for rel, text in (extra or {}).items():
            write(root / rel, text)
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "local state")
        return root

    def plain_root(self, files, owner=False, at=None):
        """A harness tree with no git: enough for every check except the stale-core proof, which a team
        box with no pin reports as unread. owner=True marks the owner's box, where that check does not apply."""
        root = Path(at) if at else self.tmp / ("plain%d" % len(list(self.tmp.glob("plain*"))))
        for rel, text in files.items():
            write(root / rel, text)
        if owner:
            write(root / ".claude-config/ops-port-ref", "ops_commit=x\n")
        return root

    def core_state(self, rec, rel="CONTEXT/core.md"):
        return next(r for r in rec["core"] if r["path"] == rel)


class StaleCoreProof(DeskCase):
    """The five proof cases shared with the team sync's suite, plus the cases around them."""

    def setUp(self):
        super().setUp()
        self.tpl = Template(self.tmp)

    def test_current_file_is_not_stale(self):
        rec = self.scan(self.box(self.tpl, doc("A", "B", "C")))
        self.assertEqual(self.core_state(rec)["state"], "current")
        self.assertEqual(rec["findings"]["stale_core"], [])

    def test_case1_local_equals_an_older_template_version(self):
        rec = self.scan(self.box(self.tpl, doc("A")))
        st = self.core_state(rec)
        self.assertEqual((st["state"], st["match"]), ("stale", "older_version"))
        self.assertEqual(st["template_commit"], self.tpl.commits[1])
        self.assertEqual(rec["counts"]["stale_core"], 1)

    def test_case2_older_version_with_one_later_patch_replayed_is_proven(self):
        # the 2026-12-02 shape: the box was behind, and one template change was copied in by hand
        rec = self.scan(self.box(self.tpl, doc("C")))
        st = self.core_state(rec)
        self.assertEqual((st["state"], st["match"]), ("stale", "rebuild"))
        self.assertEqual(st["template_commit"], self.tpl.commits[3])
        self.assertEqual(st["base_commit"], self.tpl.commits[0])

    def test_case3_proven_shape_plus_one_line_no_version_holds_is_not_proven(self):
        rec = self.scan(self.box(self.tpl, doc("C", extra="a line the owner added")))
        self.assertEqual(self.core_state(rec)["state"], "unresolved")
        self.assertEqual(rec["findings"]["stale_core"], [])
        self.assertEqual(rec["counts"]["stale_core"], 0)
        self.assertEqual(rec["counts"]["unresolved_core"], 1)
        self.assertEqual(rec["line"], "")        # an owner edit is possible, so the briefing says nothing

    def test_case4_needing_two_separate_later_patches_is_not_proven(self):
        rec = self.scan(self.box(self.tpl, doc("B", "C")))
        self.assertEqual(self.core_state(rec)["state"], "unresolved")
        self.assertEqual(rec["counts"]["stale_core"], 0)

    def test_case5_history_that_cannot_be_read_is_unread_never_stale(self):
        # a checkout that holds no template objects at all: the pin names a commit it does not have
        root = self.tmp / "noobjects"
        write(root / "CONTEXT/core.md", doc("A"))
        write(root / "CONTEXT/standing-orders.md", "# s\n")
        write(root / ".claude-config/ops-upstream-ref", "last_synced=%s\n" % self.tpl.pin)
        git(root.parent, "init", "-q", str(root))
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "x")
        rec = self.scan(root)
        self.assertEqual(self.core_state(rec)["state"], "unread")
        self.assertEqual(rec["counts"]["stale_core"], 0)
        self.assertEqual(rec["coverage"]["status"], "incomplete")
        self.assertTrue(any(u["check"] == "stale_core" and "never fetches" in u["reason"] for u in rec["coverage"]["unread"]))
        self.assertIn("not checked", rec["line"])
        self.assertIn("not a clean result", rec["line"])

    def test_case5b_a_shallow_checkout_is_unread(self):
        shallow = self.tmp / "shallow"
        sh(["git", "clone", "-q", "--depth", "1", "file://%s" % self.tpl.path, str(shallow)], env=GIT_ENV)
        write(shallow / "CONTEXT/core.md", doc("A"))
        write(shallow / ".claude-config/ops-upstream-ref", "last_synced=%s\n" % self.tpl.pin)
        write(shallow / "CONTEXT/standing-orders.md", "# s\n")
        git(shallow, "add", "-A")
        git(shallow, "commit", "-q", "-m", "local")
        rec = self.scan(shallow)
        st = self.core_state(rec)
        self.assertEqual(st["state"], "unread")
        self.assertIn("shallow", st["reason"])

    def test_no_pin_is_unread(self):
        root = self.box(self.tpl, doc("A"))
        os.unlink(root / ".claude-config/ops-upstream-ref")
        rec = self.scan(root)
        self.assertEqual(self.core_state(rec)["state"], "unread")
        self.assertEqual(rec["pin"]["source"], "none")

    def test_a_controller_pin_wins_over_the_marker(self):
        root = self.box(self.tpl, doc("A", "B"))
        rec = self.scan(root, "--pin", self.tpl.commits[2])
        self.assertEqual(self.core_state(rec)["state"], "current")
        self.assertEqual(rec["pin"], {"sha": self.tpl.commits[2], "source": "supplied"})
        rec = self.scan(root, extra_env={"DESK_PIN": self.tpl.commits[2]})
        self.assertEqual(self.core_state(rec)["state"], "current")

    def test_a_malformed_pin_is_refused_without_a_scan(self):
        rc, _out, err = self.desk(self.box(self.tpl, doc("A")), "--pin", "not-a-sha", "--cache", str(self.state / "c.json"))
        self.assertEqual(rc, 1)
        self.assertIn("pin", err)
        self.assertFalse((self.state / "c.json").exists())

    def test_untracked_core_is_unread(self):
        root = self.box(self.tpl, doc("A"))
        git(root, "rm", "-q", "--cached", "CONTEXT/core.md")
        git(root, "commit", "-q", "-m", "untrack")
        rec = self.scan(root)
        self.assertEqual(self.core_state(rec)["state"], "unread")
        self.assertIn("not tracked", self.core_state(rec)["reason"])

    def test_symlinked_core_is_unread(self):
        root = self.box(self.tpl, doc("A"))
        real = root / "CONTEXT/core-real.md"
        shutil.move(str(root / "CONTEXT/core.md"), str(real))
        os.symlink(real, root / "CONTEXT/core.md")
        rec = self.scan(root)
        self.assertEqual(self.core_state(rec)["state"], "unread")

    def test_the_owner_box_has_no_stale_core_check(self):
        root = self.box(self.tpl, doc("A"))
        write(root / ".claude-config/ops-port-ref", "ops_commit=%s\n" % self.tpl.pin)
        rec = self.scan(root)
        self.assertEqual(rec["mode"], "owner")
        self.assertEqual({r["state"] for r in rec["core"]}, {"not_applicable"})
        self.assertEqual(rec["findings"]["stale_core"], [])
        self.assertEqual(rec["pin"]["sha"], None)

    def test_the_proof_does_not_touch_the_checkout(self):
        root = self.box(self.tpl, doc("C"))
        before = tree_state(root)
        self.scan(root)
        self.assertEqual(tree_state(root), before)
        self.assertEqual(git(root, "status", "--porcelain"), "")

    def test_a_missing_core_file_is_not_applicable(self):
        root = self.box(self.tpl, doc("A"))
        os.unlink(root / "CONTEXT/how-i-work.md")
        rec = self.scan(root)
        self.assertEqual(self.core_state(rec, "CONTEXT/how-i-work.md")["state"], "not_applicable")


def tree_state(root):
    """Every path under root with size and mtime, .git included: a read must leave this unchanged."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in filenames + dirnames:
            p = os.path.join(dirpath, name)
            st = os.lstat(p)
            out[p] = (st.st_size, st.st_mtime_ns, stat.S_IFMT(st.st_mode))
    return out


class DeadReferences(DeskCase):
    CORE = "\n".join([
        "# Core",
        "The doctrine lives in `CONTEXT/missing-required.md` and nowhere else.",
        "Read `CONTEXT/present.md` first.",
        "Example only: write the note to `CONTEXT/example-missing.md`.",
        "```",
        "cat CONTEXT/in-a-fence.md",
        "```",
        "| Machines | `CONTEXT/machines.md` (when the Operator keeps one) |",
        "If that file exists, read `CONTEXT/maybe.md`.",
        "Lessons go to `CONTEXT/projects/<project>-lessons.md`.",
        "Notes land in `NOTES/MASTER/anything.md`.",
        "A link [the plan](plan-missing.md) points nowhere.",
        "The old layout kept `CONTEXT/was-removed.md`, which was removed in 2026.",
        "<!-- hidden `CONTEXT/in-a-comment.md` -->",
        "Pin the lane to `claude-sonnet-5[1m]` for builds.",
        "Banned everywhere: Opus 5 (the exact id `claude-opus-5`, not 5.5).",
        "The current foreman is `claude-opus-5-5[1m]`.",
        "Cheap reading runs on `claude-haiku-5-5` only.",
        "Cheap lanes pin `claude-haiku-4-5-20251001` for summaries.",
        "Use `claude-haiku-4-5` for summaries.",
        "Follow the `ghost` skill for intake.",
        "Follow the `present-skill` skill for intake.",
        "The `draft-skill` skill is a draft and not built yet.",
    ]) + "\n"

    def root(self, extra=None):
        files = {"CONTEXT/core.md": self.CORE, "CONTEXT/present.md": "x\n",
                 "SKILLS/present-skill/SKILL.md": "---\nname: present-skill\n---\n"}
        files.update(extra or {})
        return self.plain_root(files)

    def refs(self, rec):
        return {(d["kind"], d["ref"]) for d in rec["findings"]["dead_references"]}

    def test_finds_what_is_provably_dead(self):
        refs = self.refs(self.scan(self.root()))
        self.assertIn(("missing_path", "CONTEXT/missing-required.md"), refs)
        self.assertIn(("missing_path", "plan-missing.md"), refs)
        self.assertIn(("retired_model", "claude-sonnet-5"), refs)
        self.assertIn(("retired_model", "claude-haiku-4-5"), refs)
        self.assertIn(("retired_model", "claude-haiku-4-5-20251001"), refs)       # the dated form is its own id
        self.assertIn(("missing_skill", "ghost"), refs)

    def test_leaves_examples_optional_paths_and_history_alone(self):
        refs = {r for _k, r in self.refs(self.scan(self.root()))}
        for quiet in ("CONTEXT/example-missing.md", "CONTEXT/in-a-fence.md", "CONTEXT/machines.md", "CONTEXT/maybe.md",
                      "CONTEXT/was-removed.md", "CONTEXT/in-a-comment.md", "CONTEXT/present.md",
                      "NOTES/MASTER/anything.md", "draft-skill", "present-skill"):
            self.assertNotIn(quiet, refs)
        self.assertFalse([r for r in refs if "lessons" in r])      # a placeholder is not a path

    def test_a_path_named_as_the_condition_is_not_dead(self):
        """A team box rehearsal (2026-12-04): on a box not yet bootstrapped, "without
        `CONTEXT/.bootstrapped`" was reported as a dead reference. A path that is itself the condition
        ("without X", "when X is absent", "unless X exists") is skipped; a plain reference to a missing
        file, in the same sentence or after an unrelated "without", is still reported."""
        core = "\n".join([
            "# Core",
            "First launch: without `CONTEXT/.bootstrapped`, this copy has never met its Operator.",
            "Without a [marker](CONTEXT/.linked-marker), the box is new.",
            "When `CONTEXT/.absent-marker` is absent, run the setup.",
            "Unless `CONTEXT/.exists-marker` exists, stop here.",
            "Without `CONTEXT/.first-marker`, read `CONTEXT/required-too.md` first.",
            "The setup lives in `CONTEXT/plain-missing.md`.",
            "Do it without asking; the steps are in `CONTEXT/steps-missing.md`.",
        ]) + "\n"
        refs = {r for _k, r in self.refs(self.scan(self.plain_root({"CONTEXT/core.md": core})))}
        for quiet in ("CONTEXT/.bootstrapped", "CONTEXT/.linked-marker", "CONTEXT/.absent-marker",
                      "CONTEXT/.exists-marker", "CONTEXT/.first-marker"):
            self.assertNotIn(quiet, refs)
        for dead in ("CONTEXT/required-too.md", "CONTEXT/plain-missing.md", "CONTEXT/steps-missing.md"):
            self.assertIn(dead, refs)

    def test_a_ban_is_not_a_use_and_the_allowed_ids_are_not_flagged(self):
        refs = {r for _k, r in self.refs(self.scan(self.root()))}
        self.assertNotIn("claude-opus-5", refs)           # "Banned everywhere: ... not 5.5"
        self.assertNotIn("claude-opus-5-5", refs)         # the boundary rule: -5-5 is the current id
        self.assertNotIn("claude-haiku-5-5", refs)

    def test_findings_carry_file_and_line(self):
        rec = self.scan(self.root())
        hit = next(d for d in rec["findings"]["dead_references"] if d["ref"] == "CONTEXT/missing-required.md")
        self.assertEqual((hit["file"], hit["line"]), ("CONTEXT/core.md", 2))
        self.assertEqual(rec["counts"]["dead_references"], len(rec["findings"]["dead_references"]))
        self.assertIn("dead reference", rec["line"])

    def test_the_retired_list_comes_from_model_roles(self):
        roles = ("| Role | Model | Id | How |\n|---|---|---|---|\n"
                 "| Retired | Old One | `claude-test-9`; `claude-opus-4-8` | pinned nowhere |\n"
                 "| Banned | Opus 5; every Haiku except 5.5 | `claude-opus-5` (the exact id); every haiku id except "
                 "`claude-haiku-5-5` | see Bans |\n")
        core = "Pin builds to `claude-test-9` today.\nPin builds to `claude-sonnet-5` today.\n"
        rec = self.scan(self.root({"CONTEXT/model-roles.md": roles, "CONTEXT/core.md": core}))
        refs = {r for _k, r in self.refs(rec)}
        self.assertIn("claude-test-9", refs)
        self.assertNotIn("claude-sonnet-5", refs)          # not in this fixture's Retired row
        self.assertEqual(rec["coverage"]["checks"]["dead_references"]["model_list"], "model-roles.md")

    def test_without_model_roles_the_builtin_list_is_used_and_says_so(self):
        rec = self.scan(self.root())
        self.assertEqual(rec["coverage"]["checks"]["dead_references"]["model_list"], "builtin")
        self.assertTrue(any("built-in list" in n for n in rec["coverage"]["notes"]))

    def test_imports_are_followed_and_unresolved_ones_are_honest(self):
        glob = self.home / ".claude/CLAUDE.md"
        write(glob, "@~/OPS/CONTEXT/imported.md\n@~/COWORK/CONTEXT/gone.md\n")
        write(self.home / "OPS/CONTEXT/imported.md", "Pin `claude-sonnet-5` here.\n")
        rec = self.scan(self.root())
        self.assertTrue(any(d["file"].endswith("imported.md") for d in rec["findings"]["dead_references"]))
        unread = [u for u in rec["coverage"]["unread"] if u["check"] == "always_loaded"]
        self.assertTrue(any("gone.md" in u["reason"] for u in unread))      # no fallback named: unread
        self.assertIn("not checked", rec["line"])

    def test_an_unresolved_import_with_a_named_fallback_is_a_note_not_unread(self):
        write(self.home / ".claude/CLAUDE.md",
              "@~/COWORK/CONTEXT/core.md\nIf that is unavailable read ~/OPS/CONTEXT/core.md if it exists.\n")
        write(self.home / "OPS/CONTEXT/core.md", "x\n")
        rec = self.scan(self.root())
        self.assertFalse([u for u in rec["coverage"]["unread"] if u["check"] == "always_loaded"])
        self.assertTrue(any("fallback" in n for n in rec["coverage"]["notes"]))

    def test_a_named_fallback_that_is_absent_is_still_unread(self):
        write(self.home / ".claude/CLAUDE.md",
              "@~/COWORK/CONTEXT/core.md\nIf that is unavailable read ~/OPS/CONTEXT/core.md if it exists.\n")
        rec = self.scan(self.root())          # ~/OPS/CONTEXT/core.md is not there either
        unread = [u for u in rec["coverage"]["unread"] if u["check"] == "always_loaded"]
        self.assertTrue(any("core.md" in u["reason"] for u in unread))

    def test_a_broken_rules_link_is_a_dead_reference_and_a_live_one_is_loaded(self):
        # a team box loads core through ~/.claude/rules/ops-core.md; a link whose target is gone means
        # sessions start without it (found on a team box 2026-11-16), so it is never passed over as clean
        rules = self.home / ".claude/rules"
        rules.mkdir(parents=True)
        os.symlink(str(self.home / "OPS/CONTEXT/core.md"), rules / "ops-core.md")          # target absent
        write(self.home / "elsewhere/extra.md", "Pin `claude-sonnet-5` here.\n")
        os.symlink(str(self.home / "elsewhere/extra.md"), rules / "extra.md")
        rec = self.scan(self.root())
        broken = [d for d in rec["findings"]["dead_references"] if d["kind"] == "broken_link"]
        self.assertEqual([(d["file"], d["ref"]) for d in broken],
                         [("~/.claude/rules/ops-core.md", str(self.home / "OPS/CONTEXT/core.md"))])
        self.assertTrue(any(d["kind"] == "retired_model" and d["file"].endswith("extra.md")
                            for d in rec["findings"]["dead_references"]))    # the live link was read
        self.assertIn("dead reference", rec["line"])
        self.assertIn("broken link", self.desk(rec["root"], "--no-cache")[1])

    def test_an_unreadable_rules_folder_is_unread(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        rules = self.home / ".claude/rules"
        rules.mkdir(parents=True)
        os.chmod(rules, 0)
        self.addCleanup(os.chmod, rules, 0o755)
        rec = self.scan(self.root())
        self.assertTrue(any(u["check"] == "always_loaded" and "rules" in u["subject"] for u in rec["coverage"]["unread"]))
        self.assertIn("not checked", rec["line"])

    def test_an_unreadable_file_is_unread_not_clean(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        root = self.root({"AGENTS.md": "text\n"})
        os.chmod(root / "AGENTS.md", 0)
        self.addCleanup(os.chmod, root / "AGENTS.md", 0o644)
        rec = self.scan(root)
        self.assertTrue(any("AGENTS.md" in u["subject"] for u in rec["coverage"]["unread"]))
        self.assertEqual(rec["coverage"]["status"], "incomplete")

    def test_a_clean_tree_has_an_empty_line(self):
        rec = self.scan(self.plain_root({"CONTEXT/core.md": "Plain text with `CONTEXT/core.md` in it.\n",
                                         "CONTEXT/standing-orders.md": "# s\n"}))
        self.assertEqual(rec["findings"]["dead_references"], [])
        self.assertEqual(rec["counts"]["dead_references"], 0)


class Rulings(DeskCase):
    HEAD = "| Ruling date | Area | Ruling and why | Kind |\n|---|---|---|---|\n"

    def rec(self, table, extra=None):
        files = {"CONTEXT/standing-orders.md": "# Standing orders\n\n" + table}
        files.update(extra or {})
        tpl = getattr(self, "_tpl", None) or Template(self.tmp)
        self._tpl = tpl
        return self.scan(self.box(tpl, doc("A", "B", "C"), extra=files))

    def test_rows_without_a_valid_kind_are_found(self):
        rec = self.rec(self.HEAD + "| 2026-11-01 | Backups | Keep them. | preference |\n"
                                   "| 2026-11-02 | Plans | Show the plan. |  |\n"
                                   "| 2026-11-03 | Odd | Something. | whatever |\n")
        self.assertEqual([r["line"] for r in rec["findings"]["rulings"]["no_kind"]], [6, 7])
        self.assertEqual(rec["counts"]["rulings_no_kind"], 2)
        self.assertIn("2 rulings with no kind", rec["line"])

    def test_a_setup_row_is_overdue_only_after_its_review_date(self):
        rows = ("| 2026-11-20 | Past | x review by 2026-12-03 | setup |\n"
                "| 2026-11-20 | On the day | x review by 2026-12-04 | setup |\n"
                "| 2026-11-20 | Future | x review by 2026-12-05 | setup |\n"
                "| 2026-11-20 | Pref | x review by 2026-11-01 | preference |\n"
                "| 2026-11-20 | Guard | x review by 2026-11-01 | guardrail |\n")
        rec = self.rec(self.HEAD + rows)
        over = rec["findings"]["rulings"]["setup_overdue"]
        self.assertEqual([r["area"] for r in over], ["Past"])
        self.assertEqual(over[0]["review_by"], "2026-12-03")
        self.assertEqual(rec["findings"]["rulings"]["no_kind"], [])
        self.assertIn("1 setup ruling past its review date", rec["line"])

    def test_the_review_date_in_the_kind_cell_is_read(self):
        rows = ("| 2026-11-20 | Cell past | x | setup, review by 2026-12-03 |\n"
                "| 2026-11-20 | Cell today | x | setup (review by 2026-12-04) |\n"
                "| 2026-11-20 | Junk | x | setupish |\n")
        rec = self.rec(self.HEAD + rows)
        self.assertEqual([r["area"] for r in rec["findings"]["rulings"]["setup_overdue"]], ["Cell past"])
        self.assertEqual([r["area"] for r in rec["findings"]["rulings"]["no_kind"]], ["Junk"])

    def test_a_setup_row_with_no_review_date_is_unread(self):
        rec = self.rec(self.HEAD + "| 2026-11-20 | Dateless | text | setup |\n")
        self.assertTrue(any("no review date" in u["reason"] for u in rec["coverage"]["unread"]))
        self.assertEqual(rec["findings"]["rulings"]["setup_overdue"], [])

    def test_an_unmigrated_table_is_not_judged(self):
        rec = self.rec("| Ruling date | Area | Ruling and why |\n|---|---|---|\n| 2026-11-01 | A | text |\n")
        self.assertEqual(rec["coverage"]["checks"]["rulings"]["status"], "unmigrated")
        self.assertEqual(rec["counts"]["rulings_no_kind"], 0)
        self.assertEqual(rec["line"], "")

    def test_the_template_example_row_is_skipped(self):
        rec = self.rec(self.HEAD + "| YYYY-MM-DD | EXAMPLE: permission mode | Keep the defaults. |  |\n")
        self.assertEqual(rec["findings"]["rulings"]["no_kind"], [])

    def test_a_table_inside_a_fence_or_comment_is_not_the_table(self):
        rec = self.rec("<!--\n| Ruling date | Area | Text | Kind |\n|---|---|---|---|\n| 2026-01-01 | A | b | |\n-->\n"
                       "```\n| Ruling date | Area | Text | Kind |\n|---|---|---|---|\n| 2026-01-01 | A | b | |\n```\n")
        self.assertEqual(rec["coverage"]["checks"]["rulings"]["status"], "unread")

    def test_a_missing_table_is_unread(self):
        rec = self.rec("No table here.\n")
        self.assertEqual(rec["coverage"]["checks"]["rulings"]["status"], "unread")
        self.assertIn("not checked", rec["line"])

    def test_worth_a_look_is_separate_and_never_counted(self):
        tpl = getattr(self, "_tpl", None) or Template(self.tmp)       # its last change to core.md is 2026-11-25
        self._tpl = tpl
        rows = ("| 2026-11-01 | Old override | This overrides the `core.md` default for plans. | preference |\n"
                "| 2026-11-30 | New override | This overrides the `core.md` default for plans. | preference |\n"
                "| 2026-11-01 | No override | Keep it. | preference |\n")
        root = self.box(tpl, doc("A", "B", "C"), extra={"CONTEXT/standing-orders.md":
                        "# Standing orders\n\n" + self.HEAD + rows})
        rec = self.scan(root)
        self.assertEqual([w["area"] for w in rec["worth_a_look"]], ["Old override"])
        self.assertEqual(rec["worth_a_look"][0]["template_changed"], "2026-11-25")
        self.assertEqual(rec["counts"]["worth_a_look"], 1)
        self.assertEqual(rec["line"], "")             # not a defect: no briefing text

    def test_parse_rulings_table_is_reusable(self):
        loader = importlib.machinery.SourceFileLoader("desk_mod", str(DESK))
        spec = importlib.util.spec_from_loader("desk_mod", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        text = ("intro\n\n| Ruling date | Area | Ruling and why | Kind |\n|---|---|---|---|\n"
                "| 2026-11-01 | A \\| B | a `x | y` b | setup |\n| 2026-11-02 | C | d | preference |\n\nafter\n")
        table = mod.parse_rulings_table(text)
        self.assertEqual(table["columns"]["kind"], 3)
        self.assertEqual([r["line"] for r in table["rows"]], [5, 6])
        self.assertEqual(table["rows"][0]["cells"][1], "A | B")
        self.assertIsNone(mod.parse_rulings_table("no table\n"))
        legacy = mod.parse_rulings_table("| Ruling date | Area | Ruling and why |\n|---|---|---|\n| 2026-01-01 | A | b |\n")
        self.assertIsNone(legacy["columns"]["kind"])


class MemoryPools(DeskCase):
    def pools(self, spec):
        files = {"CONTEXT/core.md": "core\n"}
        for pool, entries in spec.items():
            files[".claude-memory/%s/MEMORY.md" % pool] = "index of %s\n" % pool        # differs per pool
            for name, text in entries.items():
                files[".claude-memory/%s/%s" % (pool, name)] = text
        return self.plain_root(files)

    def test_identical_pools_are_found_and_stay_out_of_the_line(self):
        same = {"a.md": "alpha\n", "b.md": "beta\n", "c.md": "gamma\n"}
        rec = self.scan(self.pools({"pool-one": same, "pool-two": dict(same), "pool-three": {"a.md": "other\n", "b.md": "x\n"}}))
        self.assertEqual(len(rec["findings"]["duplicate_pools"]), 1)
        self.assertEqual(len(rec["findings"]["duplicate_pools"][0]["pools"]), 2)
        self.assertEqual(rec["counts"]["duplicate_pools"], 1)
        self.assertNotIn("pool", rec["line"])
        self.assertNotIn("duplicate_pools", json.loads(self.desk(rec["root"], "--counts")[1])["counts"])

    def test_one_changed_byte_is_not_a_duplicate(self):
        rec = self.scan(self.pools({"p1": {"a.md": "alpha\n", "b.md": "beta\n"}, "p2": {"a.md": "alpha\n", "b.md": "beta!\n"}}))
        self.assertEqual(rec["findings"]["duplicate_pools"], [])

    def test_a_missing_entry_is_not_a_duplicate(self):
        rec = self.scan(self.pools({"p1": {"a.md": "alpha\n", "b.md": "beta\n"}, "p2": {"a.md": "alpha\n", "b.md": "beta\n", "c.md": "c\n"}}))
        self.assertEqual(rec["findings"]["duplicate_pools"], [])

    def test_tiny_pools_are_not_called_duplicates(self):
        rec = self.scan(self.pools({"p1": {"a.md": "alpha\n"}, "p2": {"a.md": "alpha\n"}}))
        self.assertEqual(rec["findings"]["duplicate_pools"], [])

    def test_a_symlink_to_a_pool_is_not_a_second_pool(self):
        root = self.pools({"p1": {"a.md": "alpha\n", "b.md": "beta\n"}})
        os.symlink(root / ".claude-memory/p1", root / ".claude-memory/p1-link")
        rec = self.scan(root)
        self.assertEqual(rec["findings"]["duplicate_pools"], [])

    def test_a_profile_pool_that_duplicates_a_store_pool_is_found(self):
        same = {"a.md": "alpha\n", "b.md": "beta\n"}
        root = self.pools({"p1": same})
        for n, t in same.items():
            write(self.home / ".claude/projects/-home-x/memory" / n, t)
        rec = self.scan(root)
        self.assertEqual(len(rec["findings"]["duplicate_pools"]), 1)


class Layouts(DeskCase):
    def test_the_older_preferences_layout_is_recognized(self):
        root = self.plain_root({"CONTEXT/core.md": "core\n", "CONTEXT/working-preferences.md": "Pin `claude-opus-4-8`.\n",
                                "CONTEXT/about-me.md": "me\n"})
        rec = self.scan(root)
        self.assertEqual(rec["layout"], "working-preferences")
        self.assertEqual(rec["coverage"]["checks"]["rulings"]["status"], "not_applicable")
        self.assertTrue(any(d["ref"] == "claude-opus-4-8" for d in rec["findings"]["dead_references"]))
        self.assertTrue(any(f["path"].endswith("working-preferences.md") for f in rec["size"]["files"]))

    def test_a_fork_with_no_core_file_is_recognized(self):
        root = self.plain_root({"CONTEXT/working-preferences.md": "prefs\n", "CLAUDE.md": "Read `CONTEXT/missing-doc.md` now.\n"})
        rec = self.scan(root)
        self.assertEqual(rec["layout"], "fork")
        self.assertEqual({r["state"] for r in rec["core"]}, {"not_applicable"})
        self.assertEqual(rec["coverage"]["unread_count"], 0)        # recognized, so not "unread"
        self.assertTrue(any(d["ref"] == "CONTEXT/missing-doc.md" for d in rec["findings"]["dead_references"]))

    def test_an_unknown_layout_is_unread_not_clean_and_not_a_crash(self):
        root = self.plain_root({"CONTEXT/notes.md": "something\n"})
        rec = self.scan(root)
        self.assertEqual(rec["layout"], "unknown")
        self.assertEqual(rec["coverage"]["status"], "incomplete")
        self.assertTrue(any(u["check"] == "rulings" for u in rec["coverage"]["unread"]))
        self.assertIn("not checked", rec["line"])
        self.assertIn("not a clean result", rec["line"])

    def test_a_directory_that_is_not_a_harness_root_is_an_error(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        rc, _out, err = self.desk(empty, "--cache", str(self.state / "c.json"))
        self.assertEqual(rc, 1)
        self.assertIn("not a harness root", err)
        self.assertFalse((self.state / "c.json").exists())
        rc, _out, err = self.desk(self.tmp / "nope", "--cache", str(self.state / "c.json"))
        self.assertEqual(rc, 1)

    def test_roster_is_not_checked_in_this_release(self):
        rec = self.scan(self.plain_root({"CONTEXT/core.md": "x\n", "CONTEXT/standing-orders.md": "# s\n"}))
        self.assertEqual(rec["coverage"]["roster"], "not checked")
        self.assertFalse([d for d in rec["findings"]["dead_references"] if d["kind"] == "person"])


class SizeReport(DeskCase):
    def test_bytes_per_file_and_total_with_no_judgment(self):
        core = "c" * 700 + "\n"
        rec = self.scan(self.plain_root({"CONTEXT/core.md": core, "AGENTS.md": "a" * 50}, owner=True))
        sizes = {f["path"]: f["bytes"] for f in rec["size"]["files"]}
        self.assertEqual(sizes["CONTEXT/core.md"], 701)
        self.assertEqual(sizes["AGENTS.md"], 50)
        self.assertEqual(rec["size"]["total"], 701 + 50)
        self.assertIsNone(rec["size"]["threshold"])
        self.assertIsNone(rec["size"]["over_threshold"])
        self.assertEqual(rec["line"], "")                       # size never speaks in the briefing

    def test_a_threshold_is_reported_but_never_a_finding_or_a_count(self):
        rec = self.scan(self.plain_root({"CONTEXT/core.md": "c" * 700}, owner=True),
                        extra_env={"DESK_SIZE_THRESHOLD": "100"})
        self.assertTrue(rec["size"]["over_threshold"])
        self.assertEqual(rec["line"], "")
        self.assertNotIn("size", rec["counts"])


class CacheAndLine(DeskCase):
    def root(self):
        return self.plain_root({"CONTEXT/core.md": "See `CONTEXT/gone.md` first.\n", "CONTEXT/standing-orders.md": "# s\n"})

    def run_default(self, root, *extra):
        return self.desk(root, "--state-dir", str(self.state), *extra)

    def test_a_scan_writes_only_desk_last_json_atomically(self):
        root = self.root()
        before = tree_state(root)
        rc, out, _err = self.run_default(root)
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["desk-last.json"])      # no temp file left
        cache = json.loads((self.state / "desk-last.json").read_text())
        self.assertEqual(cache["root"], str(root.resolve()))
        self.assertEqual(cache["schema"], 1)
        self.assertIn("scanned_at", cache)
        self.assertEqual(tree_state(root), before)               # nothing written inside the harness tree
        self.assertIn("Result:", out)

    def test_line_reads_the_cache_and_never_scans(self):
        root = self.root()
        self.run_default(root)
        rc, out, _e = self.run_default(root, "--line")
        self.assertEqual(rc, 0)
        self.assertIn("1 dead reference", out)
        write(root / "CONTEXT/core.md", "clean now\n")           # the tree changes; --line must still say the old thing
        rc, out2, _e = self.run_default(root, "--line")
        self.assertEqual(out2, out)
        cache = json.loads((self.state / "desk-last.json").read_text())
        self.assertEqual(out.strip(), cache["line"])

    def test_line_is_empty_when_the_cache_is_absent_stale_or_another_roots(self):
        root = self.root()
        rc, out, _e = self.run_default(root, "--line")
        self.assertEqual((rc, out), (0, ""))                      # absent
        self.run_default(root)
        path = self.state / "desk-last.json"
        cache = json.loads(path.read_text())
        cache["scanned_epoch"] = int(time.time()) - 8 * 86400 - 60
        path.write_text(json.dumps(cache))
        self.assertEqual(self.run_default(root, "--line")[1], "")             # older than 8 days
        cache["scanned_epoch"] = int(time.time()) - 7 * 86400
        path.write_text(json.dumps(cache))
        self.assertIn("dead reference", self.run_default(root, "--line")[1])   # 7 days is still fresh
        other = self.root()
        self.assertEqual(self.run_default(other, "--line")[1], "")             # a cache for a different root
        path.write_text("{not json")
        self.assertEqual(self.run_default(root, "--line")[1], "")

    def test_line_is_empty_when_there_is_nothing_to_show(self):
        root = self.plain_root({"CONTEXT/core.md": "fine\n"}, owner=True)
        self.run_default(root)
        self.assertEqual(self.run_default(root, "--line")[1], "")
        cache = json.loads((self.state / "desk-last.json").read_text())
        self.assertEqual(cache["line"], "")

    def test_a_failed_scan_leaves_the_last_success_alone(self):
        root = self.root()
        self.run_default(root)
        path = self.state / "desk-last.json"
        before = path.read_bytes()
        rc, _o, err = self.desk(self.tmp / "gone", "--state-dir", str(self.state))
        self.assertEqual(rc, 1)
        self.assertEqual(path.read_bytes(), before)
        rc, _o, _e = self.run_default(root, "--pin", "zzz")
        self.assertEqual(rc, 1)
        self.assertEqual(path.read_bytes(), before)

    def test_counts_and_no_cache_never_write_the_cache(self):
        root = self.root()
        rc, out, _e = self.run_default(root, "--counts")
        self.assertEqual(rc, 0)
        self.assertFalse(self.state.exists())
        counts = json.loads(out)
        self.assertEqual(set(counts["counts"]), {"stale_core", "dead_references", "rulings_setup_overdue",
                                                  "rulings_lapsed_recent"})
        self.assertTrue(all(isinstance(v, int) for v in counts["counts"].values()))
        self.assertIn(counts["coverage"], ("complete", "incomplete"))
        self.assertNotIn("findings", counts)
        self.assertNotIn("gone.md", out)                          # content never leaves the box in counts
        self.run_default(root, "--no-cache")
        self.assertFalse(self.state.exists())

    def test_the_cache_cannot_be_written_inside_the_checkout(self):
        root = self.root()
        rc, _o, err = self.desk(root, "--cache", str(root / "desk-last.json"))
        self.assertEqual(rc, 1)
        self.assertIn("inside the checkout", err)
        self.assertFalse((root / "desk-last.json").exists())

    def test_state_dir_defaults_by_box(self):
        team = self.plain_root({"CONTEXT/core.md": "x\n"}, at=self.home / "OPS")
        rc, _o, _e = self.desk(team)
        self.assertEqual(rc, 0)
        self.assertTrue((self.home / ".local/state/ops/desk-last.json").is_file())
        rc, _o, _e = self.desk(team, extra_env={"OPS_STATE_DIR": str(self.tmp / "ops-state")})
        self.assertTrue((self.tmp / "ops-state/desk-last.json").is_file())
        owner = self.plain_root({"CONTEXT/core.md": "x\n"}, owner=True, at=self.home / "COWORK")
        self.desk(owner)
        self.assertTrue((self.home / ".local/state/cowork/desk-last.json").is_file())
        self.desk(owner, extra_env={"COWORK_STATE_DIR": str(self.tmp / "cw-state")})
        self.assertTrue((self.tmp / "cw-state/desk-last.json").is_file())

    def test_a_worktree_or_scratch_copy_never_replaces_the_boxs_cache(self):
        box = self.plain_root({"CONTEXT/core.md": "See `CONTEXT/gone.md` first.\n"}, owner=True, at=self.home / "COWORK")
        self.desk(box)
        path = self.home / ".local/state/cowork/desk-last.json"
        before = path.read_bytes()
        scratch = self.plain_root({"CONTEXT/core.md": "fine\n"}, owner=True)
        rc, out, err = self.desk(scratch)
        self.assertEqual(rc, 0)
        self.assertIn("Result:", out)                       # it still scans and prints
        self.assertIn("cache not refreshed", err)
        self.assertEqual(path.read_bytes(), before)
        rc, _o, _e = self.desk(scratch, "--cache", str(self.tmp / "mine.json"))     # an explicit cache is the caller's choice
        self.assertTrue((self.tmp / "mine.json").is_file())


class DailySync(DeskCase):
    """Stage 6 of backup/daily-sync.sh. Only run_lapse and run_desk are cut out and run: the other stages
    pull, stash and push, and a test must never reach them."""
    SYNC = Path(__file__).resolve().parent.parent.parent / "backup" / "daily-sync.sh"
    HOOKLIB = Path(__file__).resolve().parent.parent.parent / "hooks" / "hooklib.sh"

    def run_stage(self, root, desk_text=None, stages=("run_desk",)):
        import re as _re
        text = self.SYNC.read_text()
        function = "\n".join(_re.search(r"^%s\(\) \{.*?^\}" % name, text, _re.M | _re.S).group()
                             for name in ("run_lapse", "run_desk"))
        (root / ".claude-config/bin").mkdir(parents=True, exist_ok=True)
        (root / ".claude-config/hooks").mkdir(parents=True, exist_ok=True)
        shutil.copy(self.HOOKLIB, root / ".claude-config/hooks/hooklib.sh")
        if desk_text is not False:
            (root / ".claude-config/bin/desk").write_text(DESK.read_text() if desk_text is None else desk_text)
        log = self.tmp / "sync.log"
        # Both roots: the owner's daily-sync reads COWORK_DIR, the template's OPS_DIR.
        command = ('COWORK_DIR="$1"; OPS_DIR="$1"; LOG_FILE="$2"; log() { printf "%s\\n" "$*" >> "$LOG_FILE"; };\n'
                   + function + "\n" + "; ".join(stages) + '; echo "stage-exit=$?"')
        p = subprocess.run(["bash", "-c", command, "_", str(root), str(log)], env=self.env(), timeout=120,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return p.stdout.decode(), log.read_text() if log.exists() else ""

    def test_the_stage_refreshes_the_cache_and_logs_one_line(self):
        root = self.plain_root({"CONTEXT/core.md": "See `CONTEXT/gone.md` first.\n", "CONTEXT/standing-orders.md": "# s\n"},
                               at=self.home / "OPS")
        out, log = self.run_stage(root)
        self.assertIn("stage-exit=0", out)
        self.assertTrue((self.home / ".local/state/ops/desk-last.json").is_file())
        self.assertIn("DESK: 1 dead reference", log)

    def test_a_clean_result_is_logged_as_nothing_to_show(self):
        root = self.plain_root({"CONTEXT/core.md": "fine\n"}, owner=True, at=self.home / "COWORK")
        out, log = self.run_stage(root)
        self.assertIn("DESK: nothing to show", log)

    def test_a_desk_that_errors_never_fails_the_sync_and_keeps_the_old_cache(self):
        root = self.plain_root({"CONTEXT/core.md": "fine\n"}, owner=True, at=self.home / "COWORK")
        self.run_stage(root)
        cache = self.home / ".local/state/cowork/desk-last.json"
        before = cache.read_bytes()
        out, log = self.run_stage(root, desk_text="import sys\nprint('boom', file=sys.stderr)\nsys.exit(3)\n")
        self.assertIn("stage-exit=0", out)
        self.assertIn("WARN desk exited 3", log)
        self.assertIn("boom", log)
        self.assertEqual(cache.read_bytes(), before)

    def lapse_box(self, legacy=False):
        """A team box at ~/OPS (the box root, so desk uses its default state dir) with one setup ruling
        past its review date, committed with the fixture HOME's git identity."""
        write(self.home / ".gitconfig", "[user]\n\tname = t\n\temail = t@example.invalid\n")
        head = "| Ruling date | Area | Ruling and why |%s\n|---|---|---|%s\n" % (("", "") if legacy else (" Kind |", "---|"))
        row = ("| 2026-11-20 | Autonomy | Pause at each step, setup, review by 2026-12-01 |\n" if legacy else
               "| 2026-11-20 | Autonomy | Pause at each step. | setup, review by 2026-12-01 |\n")
        root = self.plain_root({"CONTEXT/core.md": "core\n", "CONTEXT/standing-orders.md": "# s\n\n" + head + row},
                               at=self.home / "OPS")
        env = dict(GIT_ENV, HOME=str(self.home))
        env.pop("GIT_CONFIG_GLOBAL", None)
        for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "box"]):
            sh(["git", "-C", str(root)] + args, env=env)
        return root

    def test_the_lapse_stage_moves_a_due_ruling_before_the_check(self):
        root = self.lapse_box()
        out, log = self.run_stage(root, stages=("run_lapse", "run_desk"))
        self.assertIn("stage-exit=0", out)
        self.assertIn("LAPSE: desk lapse: 1 setup ruling moved", log)
        self.assertTrue((root / "CONTEXT/standing-orders-archive.md").is_file())
        self.assertTrue((self.home / ".local/state/ops/desk-lapse-notice.json").is_file())
        cache = json.loads((self.home / ".local/state/ops/desk-last.json").read_text())
        self.assertEqual(cache["counts"]["rulings_setup_overdue"], 0)          # the check ran after the move
        self.assertEqual(cache["counts"]["rulings_lapsed_recent"], 1)
        self.assertLess(log.index("LAPSE:"), log.index("DESK: running desk"))

    def test_the_lapse_stage_leaves_an_unmigrated_table_alone(self):
        root = self.lapse_box(legacy=True)
        before = (tree_state(root / "CONTEXT"), tree_state(root / ".git"))   # run_stage adds .claude-config itself
        out, log = self.run_stage(root, stages=("run_lapse",))
        self.assertIn("stage-exit=0", out)
        self.assertIn("not migrated", log)
        self.assertEqual((tree_state(root / "CONTEXT"), tree_state(root / ".git")), before)
        self.assertFalse((self.home / ".local/state/ops/desk-lapse-notice.json").exists())

    def test_a_refused_lapse_never_fails_the_sync(self):
        root = self.lapse_box()
        orders = root / "CONTEXT/standing-orders.md"
        orders.write_text(orders.read_text() + "an owner edit not yet committed\n")
        before = orders.read_bytes()
        out, log = self.run_stage(root, stages=("run_lapse", "run_desk"))
        self.assertIn("stage-exit=0", out)
        self.assertIn("LAPSE: WARN desk lapse exited 1", log)
        self.assertEqual(orders.read_bytes(), before)
        cache = json.loads((self.home / ".local/state/ops/desk-last.json").read_text())
        self.assertEqual(cache["counts"]["rulings_setup_overdue"], 1)          # still in force, and visible

    def test_a_missing_desk_is_skipped_with_a_warning(self):
        root = self.plain_root({"CONTEXT/core.md": "fine\n"}, owner=True)
        out, log = self.run_stage(root, desk_text=False)
        self.assertIn("stage-exit=0", out)
        self.assertIn("WARN desk unreadable", log)


class ReadOnlyAndSelfContained(DeskCase):
    def test_a_scan_changes_nothing_in_a_git_checkout_and_never_fetches(self):
        tpl = Template(self.tmp)
        root = self.box(tpl, doc("A"))
        git(root, "remote", "add", "ops-template", str(tpl.path))
        remotes = git(root, "remote", "-v")
        before = tree_state(root)
        rec = self.scan(root)
        self.assertEqual(self.core_state(rec)["state"], "stale")
        self.assertEqual(tree_state(root), before)                       # .git included: index, refs, objects
        self.assertEqual(git(root, "remote", "-v"), remotes)
        self.assertFalse((root / ".git/FETCH_HEAD").exists())
        self.assertEqual(git(root, "status", "--porcelain"), "")

    def test_an_absent_pin_object_is_not_fetched(self):
        tpl = Template(self.tmp)
        root = self.tmp / "lonely"
        write(root / "CONTEXT/core.md", doc("A"))
        write(root / ".claude-config/ops-upstream-ref", "last_synced=%s\n" % tpl.pin)
        git(root.parent, "init", "-q", str(root))
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "x")
        git(root, "remote", "add", "ops-template", str(tpl.path))     # a reachable remote that desk must not use
        self.scan(root)
        self.assertFalse((root / ".git/FETCH_HEAD").exists())
        self.assertEqual(git(root, "cat-file", "-t", tpl.pin, check=False), "")

    def test_it_imports_nothing_from_the_repo(self):
        tree = ast.parse(DESK.read_text())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "a relative import")
                names.add((node.module or "").split(".")[0])
        stdlib = set(sys.stdlib_module_names) if hasattr(sys, "stdlib_module_names") else None
        if stdlib is not None:
            self.assertEqual(names - stdlib, set())
        self.assertFalse([n for n in names if n in ("sandbox_guard", "hooklib")])

    def test_it_runs_isolated_from_an_empty_directory_and_from_a_pipe(self):
        root = self.plain_root({"CONTEXT/core.md": "x\n", "CONTEXT/standing-orders.md": "# s\n"})
        empty = self.tmp / "emptycwd"
        empty.mkdir()
        rc, out, _e = self.desk(root, "--no-cache", cwd=empty)
        self.assertEqual(rc, 0)
        # piped to the interpreter, as the fleet read does: no __file__, no repo
        p = subprocess.run([sys.executable, "-I", "-", "--root", str(root), "--no-cache", "--json"],
                           input=DESK.read_bytes(), cwd=str(empty), env=self.env(), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        self.assertEqual(json.loads(p.stdout)["schema"], 1)


class Record(DeskCase):
    def test_the_json_record_has_the_documented_shape(self):
        tpl = Template(self.tmp)
        rec = self.scan(self.box(tpl, doc("C")))
        for key in ("schema", "scanned_at", "scanned_epoch", "root", "mode", "layout", "pin", "findings", "worth_a_look",
                    "core", "size", "coverage", "counts", "line"):
            self.assertIn(key, rec)
        self.assertEqual(rec["mode"], "team")
        self.assertEqual(rec["pin"]["source"], "ops-upstream-ref")
        self.assertEqual(set(rec["coverage"]), {"status", "unread_count", "unread", "roster", "checks", "notes", "indeterminate_skipped"})
        self.assertIn("1 core file behind the template", rec["line"])
        self.assertIn("worth_a_look", rec["counts"])

    def test_text_output_names_unread_coverage_and_is_not_json(self):
        root = self.plain_root({"CONTEXT/notes.md": "x\n"})
        rc, out, _e = self.desk(root, "--no-cache")
        self.assertEqual(rc, 0)
        self.assertIn("NOT CHECKED", out)
        self.assertIn("not a clean result", out)
        self.assertFalse(out.lstrip().startswith("{"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
