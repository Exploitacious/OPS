# Project Kata

> A portable system for organizing any repository: documentation,
> scaffolding, and the rules that hold them together. Not tied to a
> particular project, language, or domain. Apply wherever the doc set
> is starting to sprawl, the root directory is growing files faster
> than rules, or a new project needs a sane starting shape.
>
> The core fits on one page. If you remember six rules, one directory
> layout, and the scaffolding checklist, you have it.
>
> Read this file when scaffolding a repo or reorganizing its docs.
> Operator-specific overlays live at the bottom (`BOOTSTRAP.md` fills
> them in); everything above the overlays is portable and applies to
> any repo.

---

## The six rules

These are the only rules. Everything else in this file is mechanics
that follow from them.

1. **The root holds canonical entry points only.** A repo's root has
   four documentation files, no more:
   - `README.md`: _what exists_. The first file a visitor reads.
   - `CONTRIBUTING.md` (or your project's equivalent: `CLAUDE.md`,
     `AGENTS.md`, `STYLE.md`, etc.): _how we work in this repo_. The
     first file a contributor reads.
   - One spec / rulebook file (commonly `RULEBOOK.md`, `SPEC.md`,
     `RFC.md`, or `ARCHITECTURE.md`): _the rules of the road_. The
     authoritative document everything else defers to.
   - `CHANGELOG.md`: _every merged change_. The history.

   Any new file at the root needs a positive justification, not just
   "couldn't think of where else to put it." If you want to add a
   fifth root file, your rulebook gets a note explaining the
   exception.

2. **`docs/` holds every deep-dive.** Runbooks, lifecycle
   walkthroughs, migration playbooks, backlogs, deep architectural
   discussions. Anything longer than a paragraph that doesn't fit
   one of the four canonical files goes here. Every file in `docs/`
   opens with a one-line "what this is" and ends with a "see also"
   pointer back to related docs.

3. **Component-specific docs live next to their code.** If a doc is
   only meaningful in the context of a single directory, that's where
   it lives. Examples:
   - `<component>/README.md` for per-component notes
   - Schema or data-model docs adjacent to the schema files
   - Per-module READMEs in monorepos

   The test: would a contributor working on this component find the
   doc faster from the directory listing or from a `docs/` index?
   If the directory listing wins, the doc belongs there.

   **User-facing help is the same principle, applied externally.**
   If the project has a UI and non-technical users, user-facing docs
   live where users find them (in-app, a `/docs` route, a customer
   portal), not in the repo root. Repo docs are for contributors;
   user docs are for users. Don't mix them.

4. **No fact lives in two places.** If you find yourself writing the
   same paragraph twice, one of them must become a link by anchor.
   Cross-link instead of duplicating. The rulebook is the source of
   truth for _rules_; everything else references it. The README is
   the source of truth for the _infrastructure surface_; everything
   else references that.

5. **Drift is a bug.** A PR that touches a documented surface either
   updates the doc in the same PR or leaves a dated TODO at the top
   of the doc and a tracked task elsewhere. Stale docs are worse than
   missing docs because they actively mislead. Treat doc-staleness
   the way you treat broken tests. **When code and docs disagree,
   code wins.** The doc gets fixed in the same PR; flag as tech debt
   only if explicitly deferred.

6. **Soft cap on file lengths.** README around 500 lines. The
   spec/rulebook is the deliberate exception (it's a spec). Any other
   file approaching the cap is a signal to split it. A long file
   isn't comprehensive; it's a sign the topic isn't carved up well
   yet.

That's the whole kata. The rest of this file is application detail.

---

## The directory layout

```
<repo>/
├── README.md             What exists
├── <RULEBOOK>.md         The rules
├── <CONTRIBUTING>.md     How we work
├── CHANGELOG.md          Every merged change
└── docs/
    ├── README.md         Index + the six rules + per-repo specifics
    ├── <runbooks>.md     Operational procedures
    ├── <deep-dives>.md   Lifecycle / subsystem walkthroughs
    ├── <backlog>.md      Unscoped + scoped task list
    └── migrations/       One-time playbooks
        └── <NAME>.md
```

Sub-categorization inside `docs/` is by content type, not by
filename prefix. A four-line table at the top of `docs/README.md`
groups entries:

| Category            | What it is                            | Examples                                      |
| ------------------- | ------------------------------------- | --------------------------------------------- |
| Runbook             | Things an operator does on demand     | `BOOTSTRAP.md`, `DEPLOY.md`, `DR.md`          |
| Lifecycle deep-dive | End-to-end walkthrough of a subsystem | `SECRETS.md`, `NETWORKING.md`, `DATA-FLOW.md` |
| One-time playbook   | Procedure for a single cutover        | `migrations/<NAME>.md`                        |
| Backlog             | Unscoped + scoped work                | `IDEAS.md`, `ROADMAP.md`                      |

Migrations get their own subdirectory because they're write-once,
historical-after; they shouldn't crowd the active runbooks.

---

## The README ↔ CONTRIBUTING boundary

The two most-read files in any repo are the README and the
how-we-work file (CONTRIBUTING.md, CLAUDE.md, AGENTS.md, whatever
the project calls it). They have distinct jobs and content drifts
between them constantly if the boundary isn't enforced.

**The rule:** if it changes when the infrastructure changes, it's a
README item. If it changes when the workflow or tooling changes,
it's a CONTRIBUTING/CLAUDE.md item.

| Goes in README                          | Goes in CONTRIBUTING/CLAUDE.md         |
| --------------------------------------- | -------------------------------------- |
| What the project is and does            | How we work in this repo               |
| Requirements / dependencies             | Where to put new files                 |
| Getting started / installation          | Code style and naming conventions      |
| Server, infra, and deployment maps      | Branching and PR rules                 |
| Configuration surface                   | Examples of good patterns              |
| Examples and troubleshooting            | Tooling, agents, dev workflow          |

Cross-link by anchor, never copy-paste. If a fact lives in both
files, one of them is going to go stale and you won't notice until
it bites someone.

---

## Each doc's shape

Every file in `docs/` follows the same pattern:

```markdown
# <Title>

> One-line "what this is". A reader who only reads this line should
> know whether the rest of the doc is what they want.
>
> Authoritative pointers: <root spec> § <section> (rules), <other
> related doc> (related procedure). This file is the _map_; the
> spec is the rules.

---

## <First substantive section>

...content...

---

## See also

- `<related doc 1>`: what it covers
- `<related doc 2>`: what it covers
- `<root spec>` § <section>: the underlying rule
```

The opening blockquote and the closing "See also" are
non-negotiable. They make a doc skimmable and link the doc graph.

---

## Adding a new doc

The procedure when something needs to be written down:

1. **Check whether it belongs in an existing doc.** New docs earn
   their place when the topic is clearly distinct AND the content
   would bloat an existing file past its soft cap. If neither is
   true, append to the existing doc.

2. **Decide where it lives:**
   - Root? Almost never. Unless it joins the four canonical files,
     adding to root needs a rulebook update.
   - `docs/`? Default for cross-cutting deep-dives.
   - `docs/migrations/`? One-time cutover playbooks only.
   - Adjacent to code? Yes for component-specific notes.

3. **Add a row to `docs/README.md`** with a one-line "what it
   covers". Don't skip this: an unindexed doc is invisible.

4. **Add a "see also" footer** to the new file pointing at the
   relevant entry points (the rulebook section it derives from, any
   sibling docs).

5. **Update the rulebook only if the directory shape itself
   changes** (new subdirectory under `docs/`, new convention).

6. **CHANGELOG entry.** Always.

---

## Project scaffolding

Documentation rules govern an existing repo. Scaffolding rules
govern how a new one starts. The kata is opinionated about both
because the wrong starting shape produces sprawl no amount of
discipline can fix later.

### The init flow

When creating a new project, scaffold with defaults: a git repo, the
project type (`Work` or `Personal`) from its `PROJECTS/` cluster, private, and
the license from the overlays (Personal and private: no license). Ask only
before making a repo public.

### Required files at the root

Every git-initialized project starts with these files. They are
exempt from Rule 1 (canonical entry points): they're not
documentation, they're tooling configuration.

**`.gitattributes`**: prevents line-ending and binary-diff issues
between Windows and Linux contributors:

```
# Auto-detect text files and normalize line endings
* text=auto

# Force LF for shell and scripting
*.sh text eol=lf
*.py text eol=lf
*.js text eol=lf
*.ts text eol=lf
*.json text eol=lf
*.yml text eol=lf
*.yaml text eol=lf
*.md text eol=lf
*.css text eol=lf
*.html text eol=lf

# Force CRLF for Windows-native scripting
*.ps1 text eol=crlf
*.bat text eol=crlf
*.cmd text eol=crlf

# Binary: never diff or normalize
*.png binary
*.jpg binary
*.jpeg binary
*.gif binary
*.ico binary
*.zip binary
*.gz binary
*.pdf binary
*.woff binary
*.woff2 binary
*.ttf binary
*.eot binary
```

**`.gitignore`**: baseline patterns. Extend with
language/framework-specific entries based on the stack:

```
# Secrets
.env
*.key
credentials.*

# OS
.DS_Store
Thumbs.db
desktop.ini

# Editors / IDEs
.vscode/
.idea/
*.swp
*.swo
*~

# Agent tooling
.claude/

# Python
__pycache__/
*.pyc
*.pyo
.venv/
venv/

# Node
node_modules/
package-lock.json

# Build artifacts
dist/
build/
*.log
```

`.claude/` is in the baseline for Claude Code and desktop-agent
workflows. If the project uses other agent tooling (`.cursor/`,
`.aider/`, etc.), add those too. None of these should ever be
committed.

**`README.md`**: at minimum, project name and a one-line description.

### Public-repo additions

Public repos take everything above, plus:

**Sensitivity banner** at the top of `README.md`, directly below
the title:

```
> **This is a public repository.** Do not commit API keys, passwords,
> tokens, internal URLs, or any credentials. Use `.env` for secrets
> and verify `.gitignore` is working before every commit.
```

**`LICENSE`** file per the overlays' defaults. Copyright line
depends on project type; see overlays.

**`.env.example`** if the project uses environment variables:
document every required variable with placeholder values, never
real credentials.

**Tighter `.gitignore` review**: confirm coverage of all secret
patterns, build outputs, and environment-specific files before the
first push.

### Private-repo notes

- `.gitignore` still covers secrets: private isn't an excuse for
  laziness here. Repos get cloned, forked, and re-shared.
- No `LICENSE` needed unless explicitly requested.
- README doesn't need the sensitivity banner, but should still note
  if the project uses `.env` and point to `.env.example`.

### The four canonical files, instantiated

The kata's Rule 1 lists four canonical roles. For most repos that
follow this kata, the files are:

| Role                      | File                | What it is                          |
| ------------------------- | ------------------- | ----------------------------------- |
| What exists               | `README.md`         | Infra surface, requirements, setup  |
| How we work               | `CONTRIBUTING.md` or `CLAUDE.md` | Workflow, tooling, conventions |
| The rules / spec          | `ARCHITECTURE.md`   | System design, decision records     |
| Every merged change       | `CHANGELOG.md`      | Keep a Changelog format             |

`ARCHITECTURE.md` is the spec/rulebook slot, required only for
mid-to-large projects. Break it out of `README.md` when the README
crosses ~500 lines (the kata's soft cap) or when three or more
major sections start competing for space (infra maps, data flow,
service dependencies, onboarding).

### Secrets handling

Secrets never live in the repo. The pattern:

- A `SECRETS.md` pointer file is allowed at the root or in `docs/`:
  it lists *where* credentials actually live (1Password, Key
  Vault, vendor-specific stores). It contains zero secrets itself.
- Pair with a pre-commit hook that blocks `.env` files and common
  credential patterns from reaching staging.
- `.env.example` documents the surface; `.env` (gitignored) holds
  the real values locally.

### Image-publishing repos: GHCR retention workflow

Any repo that publishes container images to GHCR gets a retention
workflow at scaffold time, because registries accumulate versions forever,
and the cost surfaces only after thousands of stale versions pile
up (one dashboard repo hit ~3,000 before its first cleanup).

The standard shape is `ghcr-cleanup.yml` using
`dataaxiom/ghcr-cleanup-action`, manual-first:

- `workflow_dispatch` only: no schedule until the config has
  proven itself on a real run.
- A `dry_run` input defaulting to `true`: nothing deletes until
  someone deliberately runs it dry, reviews, then runs it live.
- Keep the last N tagged versions (10-25 depending on release
  cadence).
- `exclude-tags` for `latest`, `prod`, and any sha pins.

Two platform gotchas, learned live:

- **`workflow_dispatch` only fires from the repo's GitHub default
  branch.** A cleanup workflow merged to a non-default working
  branch (e.g. a fork's long-lived integration branch) cannot be
  triggered until either the default branch is switched or the file
  lands on the default. Check this before declaring the workflow
  deployed.
- **Guessed package names 404.** The workflow's package list must
  name packages that actually exist in the registry: a plausible
  but never-published name fails the run. Always dry-run first and
  confirm the package exists and `latest`/pins are excluded before
  the real deletion.

### A note on backlogs

Per Rule 1, backlog files (`IDEAS.md`, `ROADMAP.md`,
`BACKLOG.md`) are not canonical entry points. They live in
`docs/`, not at the root. A backlog at the root is the most common
form of root sprawl in practice, so resist it.

Keep the backlog one flat file (`docs/IDEAS.md`), not a
`docs/ideas/` subfolder. Folders of improvement files become
graveyards.

---

## Anti-patterns

The mistakes the kata exists to prevent.

### Root sprawl

Adding files to the root because "it's the most visible place."
Every file at the root competes with the four canonical files for
attention. Visibility is a fixed quantity; spending it on a
non-canonical doc is taking it away from the four that matter.

### Duplicated paragraphs

Writing the same thing in two places "for convenience." Convenient
to write, expensive to maintain: the second copy goes stale within
a quarter. Always link by anchor.

### Topic creep

A doc that started as "how X works" growing sections on Y, Z, and
W until it's a 1500-line everything-doc. Split when the table of
contents stops fitting on one screen.

### Phantom docs

Files that haven't been touched in 18 months and reference systems
that no longer exist. Either resurrect (update + verify) or delete.
A doc no one reads is fine; a doc that lies is dangerous.

### Setup-only files

Bootstrap or handoff documents that were useful once and are now
historical artifacts. After the bootstrap is done, fold the
permanent rules into the rulebook + how-we-work doc and delete the
setup file. Source-of-truth for "what to do today" should not
include "what we did to set this up two years ago."

### Migration playbooks left at root

A one-time cutover document at the root, three quarters after the
cutover ran. Move to `docs/migrations/` so the active runbooks
aren't crowded by historical procedures.

### "When in doubt, make a new file"

The opposite of the kata. If you can't decide where something
belongs, the answer is _not_ a new top-level file. It's a section in
an existing doc, plus a link.

---

## When to break the rules

The kata is a default, not a law. Break it when:

- **You're writing a spec.** Specs are long. The rulebook is allowed
  to exceed the soft cap because it IS the rulebook.
- **The rule conflicts with a tool's expectations.** Some tools
  expect specific filenames at the root (`LICENSE`, `SECURITY.md`,
  `CODE_OF_CONDUCT.md`, `.github/`). Those files get an automatic
  exception, since they're not documentation in the kata's sense.
- **You're at the very start.** A brand-new repo with two files in
  total doesn't need a `docs/` directory. The kata kicks in when the
  doc set is starting to sprawl, not before.

When you break the rules, document why in the spec. A documented
exception is fine; a silent one is drift.

---

## Bootstrapping the kata in an existing repo

For a repo that doesn't have this structure yet:

1. Read every `*.md` at the root. Decide which of the four canonical
   roles each fills (or if it's a deep-dive that belongs in `docs/`).
2. Create `docs/`. Move every non-canonical `*.md` into it. Use
   `git mv` so blame stays intact.
3. Create `docs/README.md` with the index of moved files + the six
   rules from this kata.
4. Update every cross-reference. A `(?<![/.])\bFILE\.md\b` perl
   substitution with the right replacement is idempotent and safe.
5. Fold any "handoff" or "setup" files into the four canonical
   files. Delete the originals.
6. Open one PR titled "chore: consolidate docs into docs/, codify
   documentation philosophy". The diff should be: many file moves,
   one new index, four canonical files updated, zero new content
   added except `docs/README.md`.

The whole reorg is mechanical. The discipline is in keeping the
shape after the reorg.

---

## Why this works

The kata is built on three observations.

1. **Most docs are read at most once per project lifetime.** The
   four canonical files get read every time someone joins the
   project. Everything else gets read on demand. Treating them
   differently saves the canonical files from sprawl and lets the
   on-demand files live where they're easiest to find.

2. **The thing that kills documentation is drift, not absence.** A
   missing doc gets written when someone needs it. A wrong doc
   misleads forever. Rules 4 (no duplication) and 5 (drift is a bug)
   exist for this reason and are the most-violated.

3. **Conventions beat completeness.** A repo where every doc is in
   the right place is easier to navigate than a repo with twice as
   many docs in the wrong places. The kata trades documentation
   quantity for documentation findability.

If your doc set follows the kata, a new contributor's path is:

```
README.md → I now know what exists
CONTRIBUTING.md (or equivalent) → I now know how you work
RULEBOOK.md → I now know the rules
docs/README.md → I now know where to find the deep dive I need
```

Four files to read. Everything else is on demand.

---

## The agent-loaded how-we-work file

Rule 1's how-we-work slot has a second reader when the repo is worked on by
coding agents: every session opened in the repo loads that file on every turn,
right after `core.md`. It is the repo's own core, and the same shape applies:
rules a session needs every turn, each stated once, with everything
situational reachable through a table. The rules above still govern the file's
role (Rule 1, the README boundary, Rules 4 and 5); this section adds what an
agent-loaded file needs that a human-read CONTRIBUTING.md does not: a content
class test and a hard size budget, which for this one file replaces Rule 6's
soft cap.

### Which file

`AGENTS.md` holds the content, and beside it sits a `CLAUDE.md` whose only
line is `@AGENTS.md`. Other agents (Codex, OpenCode) read only `AGENTS.md`, so
a repo whose rules live only in `CLAUDE.md` is worked on by them without the
rules. Convert with `git mv CLAUDE.md AGENTS.md`, then add the one-line
`CLAUDE.md`, so blame survives. Never keep content in `CLAUDE.md`, and never
set `claude-md-and-agents-md`, which would load the pointer's target twice.

How Claude Code chooses, measured on 2.1.322 (2026-11-10) with marker files in
headless runs (a T3 Code thread is one too). Re-measure on a newer release
before relying on a line here:

- One `CLAUDE.md` anywhere from the session's directory upward switches the
  whole session to `CLAUDE.md` files, and every bare `AGENTS.md` is skipped.
  So inside a repo, every `AGENTS.md`, nested ones included, has its pointer
  beside it.
- The pointer's import is followed only when the pointer sits at or below the
  directory the session started in. Start sessions at the repo root, as T3
  Code does: a session started in a subfolder, or in a repo beneath a folder
  that holds only a pointer, reads the line `@AGENTS.md` and nothing else.
- A bare `AGENTS.md` loads when no `CLAUDE.md` is on the path, from folders
  above the repo too, but only with user settings loaded.

So a folder whose rules must reach the repos beneath it keeps a bare
`AGENTS.md` and no `CLAUDE.md`: a harness copy's root is the example (its
`AGENTS.md` says "No root `CLAUDE.md`"). Those rules reach only repos that
carry no `CLAUDE.md` of their own. An upstream clone that ships its own
`CLAUDE.md` gets your rules as a git-ignored `CLAUDE.local.md` at its root,
which loads whenever the session loads the `local` setting source (T3 Code
passes `--setting-sources=user,project,local`; a run with only `project,user`
skipped it). Symlinked `.claude/rules/*.md` files are ignored; real ones load.

A symlink (`CLAUDE.md` linked to `AGENTS.md`) loaded in every layout tested,
and is the fallback where the pointer does not; it is not the default because
a Windows clone without symlink support turns it into a text file holding one
word.

### What it holds

Write it to the agent as a peer who is about to change this repo: what the
thing is, who relies on it, and what the owner cares about, in plain sentences
with the reason beside each rule. Defaults with their reasons carry further
than shouted rules, and the owner's own words, where they have given them,
belong near the top. The size budget below still holds.

Fixed sections, in this order, so a session finds a rule by heading and a
missing section is visible. Sections 1, 3, 5, 6 and 8 are required; 2, 4 and 7
are written when the repo has something real to put in them.

1. **What this repo is**, in a few lines: what it does, who uses it, and what
   it is not (a "what this is NOT" line stops the most common wrong build).
   Then what it must never compromise: the two to four things its users rely
   on, each with its reason, so a change is weighed against them before it is
   written.
2. **How to hurt yourself here**: the two or three mistakes that do real damage
   in this repo, each with how it happens and the safe way instead (killing a
   process by pattern, writing to the live install, baking a dev URL into a
   bundle). Hazards only; a style preference is not one.
3. **Build, test, land**: the exact commands; what to run before pushing, and
   what never to run locally because CI owns it; what proof a change needs by
   its kind (a logic or data bug gets a test that fails first, a visual fix
   gets before and after captures and no test, a config change gets a
   read-back); what is worth testing here and what is not. Only the branch,
   review, CI, and deploy gates that differ from `core.md`: core already
   carries the commit format, the PR rule, the review gate, and the no-bypass
   rule, and a restated rule drifts from its original (Rule 4).
4. **Every surface**: the repo's most common defect, written as the list a
   session walks before calling work done, saying which entries applied. Build
   it from defects the repo has shipped: a change that worked where it was
   tested and was missing everywhere else.
5. **Conventions and taste**: code style, naming, where new files go, and the
   judgment calls the owner would make, each with its reason and, where one
   exists, the lint, hook or test that enforces it, by name. Only the deltas
   from core and this kata. It ends with the way out: when a rule here fights
   the task, say so, break it if the task needs it, and note why in the PR.
6. **Invariants and bans**: what a change must never break, each with its
   one-line why (P1), leading with what removing the rule would break.
7. **Glossary**: the dozen words this repo uses, one meaning each, and who
   "you", "we" and "the user" are. Use them in every message and doc; a second
   name for the same thing is a defect.
8. **Where to look**: a table routing everything situational. Shape:

   ```markdown
   | Need                                | Home                                          |
   | ----------------------------------- | --------------------------------------------- |
   | Infrastructure, services, env vars  | `README.md`                                   |
   | Internals, decisions, schemas       | `ARCHITECTURE.md`, component docs by the code |
   | Runbooks, deep dives, backlog       | `docs/README.md` index                        |
   | History                             | `CHANGELOG.md`, `git log`                     |
   | Current state                       | the handoff baton                             |
   | Gotchas, rulings, dead ends         | `CONTEXT/projects/<project>-lessons.md`       |
   ```

The test for any line: would a session that never touches this area still
need it this turn? If not, it is on demand and belongs behind the table.

Two habits from the same file apply to every repo. Most changes need no doc
change: before adding a paragraph, ask what a maintainer would get wrong
without it, and when a documented decision changes, rewrite or remove the text
instead of appending a second account (Rule 5). And plans, research notes and
agent scratch stay out of the repo's tree: the merged PR is the record of what
was built.

### What it never holds

- Session history, dated narratives, incident write-ups, shipped logs, resume
  protocols, per-PR or per-wave state. Homes: `git log`, `CHANGELOG.md`,
  `docs/archive/`, the handoff baton. Why: a session reads them at most once;
  this file is read every turn.
- Reference material: API route inventories, table and schema catalogs,
  response shapes, environment-variable and retention tables, port maps.
  Homes: README for the infrastructure surface, the spec slot (allowed to be
  long), `docs/`, or the code that already defines it. Why: it changes with
  the code, so the copy drifts (Rule 5), and a session that needs it reads the
  source anyway.
- Procedures longer than a command block (a three-phase checklist, a
  page-build workflow): a `docs/` runbook or a skill, with the one-line rule
  that invokes it kept under Invariants. Why: a procedure is read when run.
- Anything `core.md` already says, including this kata's documentation rules;
  link the section instead of restating it.
- Private hosts, keys, people, clients, and ticket numbers in a public repo
  ([core: Memory](core.md#memory-and-where-knowledge-goes)).

### Size budget

Hard cap 16 KiB (16,384 bytes); target 8 KiB. Measure in bytes (`wc -c`),
which any session can do; at about 4 bytes per token the cap is about 4K
tokens. Why this number: the file rides every turn behind `core.md`, which
this repo holds under 15 KiB and which carries the universal rules for all
work. One repo's delta rules needing more room than the harness's universal
rules is evidence of reference or history leaking in, not of a complex repo.
The two files together are re-sent with every tool call, in the foreman and in
every lane, so a large file is paid for many times a turn. A file over the cap
is restructured against the class test above, never trimmed by cutting facts:
every moved block gets a home and a row in Where to look, so nothing useful is
thrown away.

### Lessons file

The home follows [core: Memory](core.md#memory-and-where-knowledge-goes): the
repo's own docs by PR when the team reads that tree, else
`CONTEXT/projects/<project>-lessons.md`, with a one-line pointer from the
repo's Where to look. Fixed sections: `## Durable lessons` grouped by topic,
each lesson one paragraph naming the defect it prevents and pointing at the
commit or PR that holds the narrative; `## Standing rulings`, dated, each with
its why; `## Dead ends`, each with the new input that would reopen it (P14);
`## References`. Not in it: active-program state and batons (the handoff
baton), shipped logs (`CHANGELOG.md`, `git log`), and dated session sections
appended rather than merged ("2026-09-08 PM", "Folded from ..."): fold a
lesson into its topic when writing it, because the next reader searches by
topic, not by date. Soft cap 32 KiB (about 8K tokens): the file is read whole
once per session that enters the project, not every turn, so it may run twice
the context file; over that, split by topic (`<project>-<topic>-lessons.md`,
indexed from the parent) or fold narratives into their lessons.

### The check

Run from the repo root at a pass and before merging a change to the file. The
harness gate does not sweep project repos, so this is the check.

```bash
f=AGENTS.md; [ -f CLAUDE.md ] && ! grep -qx '@AGENTS.md' CLAUDE.md && f=CLAUDE.md
wc -c "$f"                                  # 16384 or less; 8192 is the target
grep -cE '\b20[0-9]{2}-[01][0-9]-[0-3][0-9]\b|\bPR[ -]?#?[0-9]+|\bWave [0-9]' "$f"
                                            # dated, per-PR, per-wave lines: target 0
grep -c '^## ' "$f"                         # the fixed sections, few others
wc -c ~/OPS/CONTEXT/projects/<project>-lessons.md   # 32768 or less
```

---

## Sandboxed-agent git constraint

**Scope: sandboxed agent environments only**: any agent surface
that runs shell commands inside a sandbox against a host-mounted
filesystem (Anthropic's desktop app is the common case). Claude
Code, chat Claude, and any other environment have no such
constraint and handle git normally. Don't carry this rule outside
the sandbox.

**Inside the sandbox, 99% of repo work is fine.** Edit files, read
files, restructure folders, run scripts, browse history. All
normal. A sandboxed session is a perfectly capable environment for
working in a repo.

**The narrow exception** is git write operations (`add`, `commit`,
`push`, `merge`, `rebase`, `reset`, `tag`, etc.) run through the
sandbox shell. These create `.git/index.lock` files on the mounted
filesystem that persist after the command finishes and break
subsequent git operations on the host.

The rule:

- Read-only git commands (`status`, `log`, `diff`, `show`,
  `branch -l`): fine in the sandbox.
- File edits, scaffolding, doc work, code changes: fine in the
  sandbox. The lock-file issue is about the `git` CLI specifically,
  not about touching files in a repo.
- Git write commands: don't run them from the sandbox shell.
  Either let the Operator run them outside the sandbox, or switch
  to Claude Code if a continuous build-commit-iterate cycle is
  needed.

This is a tooling workaround, not a kata rule. It lives here so it
has a single home.

---

## Operator overlays

Everything above this section is portable: apply it to any repo,
any team, any domain. This section is where the kata's portable
rules meet one specific setup: project portfolio layout, LICENSE
defaults, which file plays which canonical role, backlog
conventions, and anything else true of *your* machine and *your*
organizations but not true of the kata in general.

This section ships as a template. `BOOTSTRAP.md` fills it in on
first run: it asks a short set of structured questions (repo home
path, organization name(s), license defaults, which file plays the
spec/rulebook role) and writes the answers here as a living record.
Until bootstrap has run, treat the entries below as illustrative
only; they are not real configuration.

### EXAMPLE: project portfolio + license defaults

*(Synthetic. Replace this entire subsection with your own answers
during bootstrap; it shows the shape an overlay entry takes, not a
default to inherit.)*

Project repos live under `PROJECTS/<organization>/<repo>`. The
organization folder is mandatory: never drop a repo directly under
`PROJECTS/`. Example organizations for a two-context setup:
`ExampleCorp` (work), `personal` (side projects). New organizations
get added when warranted; the canonical description of current
clusters, cross-repo relationships, and keyword routing lives in
`PROJECTS/projects-map.md`.

| Project type | License default      | Copyright line              |
| ------------ | --------------------- | ---------------------------- |
| Work         | MIT                    | Copyright (c) Example Corp   |
| Personal     | None (skip the file)   | n/a (only add if asked)      |

If a personal project is going public and a license is wanted, ask
before defaulting, and don't auto-attach a work organization's name to
a personal repo.

### EXAMPLE: layered IDEAS files

*(Synthetic, same caveat as above.)*

The kata keeps each repo's backlog at `docs/IDEAS.md`. A portfolio
overlay can extend the same discipline upward, so every scope has a
place to park ideas that span its members but don't fit any single
one:

```
~/OPS/IDEAS.md                            # harness-itself + general
~/OPS/PROJECTS/IDEAS.md                   # cross-cluster portfolio
~/OPS/PROJECTS/<org>/IDEAS.md             # cluster-wide (shared doctrine, a vendor matrix)
~/OPS/PROJECTS/<org>/<repo>/docs/IDEAS.md # repo-scoped (lives in the repo's own git, per the kata)
```

Each file declares its scope at the top and routes anything
narrower down to the next level. IDEAS and TODO are interchangeable
in this layout: pick one and stick with it per file. CHANGELOGs
are not duplicated at cluster level (a cluster folder is a
grouping, not a project; track its changes via the parent harness
CHANGELOG).

Add further overlay entries below these the same way, as your
setup accumulates rules that are true of your machine but not true
of the kata in general (spec-slot naming, how-we-work file, backlog
tag taxonomy, and similar).
