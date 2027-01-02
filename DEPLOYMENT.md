# OPS Deployment

How to deploy OPS on a new machine, from zero to fully working. Read this first
when setting up a new host.

This doc is the authoritative deployment reference. `AGENTS.md` and the
READMEs point here. Do not duplicate steps elsewhere; reference this file.

## Architecture: Two-Stage Deploy

Deployment splits cleanly into two stages with no overlap. Stage 1 invokes
Stage 2 automatically; there is no manual step between them.

| Stage | Owner | Repo | What it does |
|-------|-------|------|--------------|
| **1. Host setup** | `shellSetup.sh` / `winSetup.ps1` | `linuxploitacious` (public) | OS packages, dotfiles via Stow, AI CLI install, `gh` auth, Level 1 Claude files (`CLAUDE.md`, `settings.json`, `statusline.sh`), clone your private OPS copy, **then invoke Stage 2**. |
| **2. OPS setup** | `.claude-config/deploy.sh` (Linux/macOS) / `deploy.ps1` (Windows) | your private OPS copy | Symlink `~/.claude/{skills,commands,agents,workflows}`. Link the always-loaded core into `~/.claude/rules/`. Strip the retired fleet wiring. Wire the root wrapper. Write the ultracode shim. Initialize auto-memory git-sync. Schedule daily backup. Report the caveman and ponytail plugins (never removes them). Seed the trust anchor. |

Rule: **anything OPS-specific lives in Stage 2.** linuxploitacious clones the
repo and hands off; it does not configure OPS itself.

Stage 2 never writes `settings.json`. On Linux and macOS,
`~/.claude/settings.json` is a symlink into your linuxploitacious checkout, so
a write there would dirty that tracked public repo, and its next
`git pull --ff-only` fails whenever upstream changed the same file. The model
pins, the permission mode, and the other defaults that file sets are Stage
1's; README "Opinionated by design" lists them, and BOOTSTRAP's permission step
shows how to change the permission defaults without editing that file.

On Linux, Stage 1's OPS routine ends with `bash ~/OPS/.claude-config/deploy.sh`.
The operator does nothing extra.

## How the core loads

`CONTEXT/core.md` is the one file every session and lane must have loaded.
Stage 2 links it into `~/.claude/rules/ops-core.md`, and Claude Code loads
every user rule file at launch, for every project, with no approval prompt, on
every launch path that reads user settings: the terminal, T3 Code threads, IDE
extensions, `claude -p`, cron, and the subagents they spawn (Explore and Plan
excepted, as for any instruction file). Nothing about it depends on a shell
function or a launch flag.

The Stage-1 `~/.claude/CLAUDE.md` imports the maintainer's private core and,
when that import is absent (every OPS host), asks the model to read
`~/OPS/CONTEXT/core.md`. That is a requested read, not a load: a session can
answer before it reads, and Explore and Plan never see the instruction. The
rule link is the guarantee; the first lines of `core.md` tell a session that
already has it loaded not to read it again.

Check it on a host: `readlink -f ~/.claude/rules/ops-core.md` prints
`~/OPS/CONTEXT/core.md`, the session briefing's `Boot:` line says
`core.md loaded via rules/ops-core.md`, and `/context` in a new session lists
the rule under memory files. A second Claude Code profile
(`CLAUDE_CONFIG_DIR`) needs the same link in its own `rules/`.

`CONTEXT/foreman.md` is not a rule file. It binds only the main thread, so
loading it into every lane would charge each lane for rules it is told not to
apply. The `foreman-context.sh` SessionStart hook prints it into a foreman
session at startup, resume, clear, and compact, and prints nothing into a lane
(`bin/lane-class` decides). The Stage-1 settings register the hook behind a
`test -x` guard, so a copy without the script stays silent and the hook needs
no Stage 2 step. It fails open, and a file over 8,192 bytes prints nothing at
all: Claude Code shows the model only a short preview of hook output past
10,000 characters, and a preview that opens with the heading would pass for the
whole rule set. In every silent case `core.md` tells a main thread with no
"Foreman doctrine" block to read the file itself, so a fault degrades to a
manual read, never to a missing rule. Check it on a host:
`bash ~/OPS/.claude-config/hooks/foreman-context.sh </dev/null | head -1`
prints `# Foreman doctrine`.

## Stage 1: Host setup

Run on a fresh machine. Source:
<https://github.com/Exploitacious/linuxploitacious> (public).

The installer lives at **`~/linuxploitacious/`** on both Linux and Windows,
outside the `OPS/PROJECTS/` convention because Stow and the matching symlink
layouts expect it as a home-folder sibling. See its README for the full reason.

**Linux:**
```bash
curl -fsSL https://raw.githubusercontent.com/Exploitacious/linuxploitacious/main/shellSetup.sh | bash
```

In the menu, pick:
- `SSHKEY` (provisions a GitHub key + `gh auth`; **required before the OPS
  clone**: your OPS copy is a private repo, so the clone can't see it without an
  authenticated `gh`)
- `AI Harness` (the `HARNESS` menu item: clones your private OPS copy to
  `~/OPS`; if you don't have one yet, it offers to create one from the
  `Exploitacious/OPS` template)
- Anything else relevant (zsh, omp, btop, etc.)

**Windows:** Run from an elevated PowerShell. Same source repo.

```powershell
Set-ExecutionPolicy Bypass -Scope Process -Force
.\winSetup.ps1
```

In the checkbox menu, toggle on:
- `SSHKEY` (provisions `gh auth login`; required before the OPS clone)
- `AI Harness` (the `HARNESS` menu item: clones your private OPS copy to
  `~/OPS`, then auto-invokes Stage 2)
- Anything else relevant (PS7, WezTerm, OMP, Claude Code, etc.)

After Stage 1 completes with the `AI Harness` item selected, the installer
invokes Stage 2 (`bash ~/OPS/.claude-config/deploy.sh` on Linux,
`& "$HOME\OPS\.claude-config\deploy.ps1"` on Windows) once the clone finishes.

## Stage 2: OPS setup

Auto-invoked by Stage 1 on both Linux and Windows (when the `AI Harness` menu
item is selected). Run it by hand when:

- You deselected the `AI Harness` item and want to invoke it later
- You pulled updates and want to re-run idempotent setup
- Stage 1's auto-invoke failed and you're recovering

**Linux / macOS (bash):**
```bash
bash ~/OPS/.claude-config/deploy.sh
```

**Windows (PowerShell):**
```powershell
& "$HOME\OPS\.claude-config\deploy.ps1"
```

Both scripts are idempotent: safe to re-run anytime. Both take a flag that
skips every write outside your home directory (the root rc wiring, the
crontab entry, the scheduled task), for a test install under a throwaway
`HOME`: `deploy.sh --no-system` (or `OPS_DEPLOY_NO_SYSTEM=1`),
`deploy.ps1 -NoSystem`. A deploy that hits a failure it cannot work around
finishes the other steps, prints the failure, and exits non-zero.

### What Stage 2 does (Linux, `deploy.sh`)

In order:

1. **Symlink `~/.claude/{skills,commands,agents,workflows}` to the matching OPS
   directories.** `skills` points at `SKILLS/`; the other three at
   `.claude-config/{commands,agents,workflows}/`. Any real dir already at a
   target is backed up, not clobbered.

2. **No skill step.** The template's harness skills ship in `SKILLS/` and reach
   Claude Code through the step 1 link; deploy clones and mounts nothing. An
   organization's shared skills are delivered separately by that organization.
   (Until 2026-11-17 this step cloned a public skill source; "Updating an
   existing deploy" says what that left behind. The later steps keep their
   numbers.)

3. **Link the always-loaded core** into `~/.claude/rules/ops-core.md` (see "How
   the core loads"). A regular file in the way is backed up under a name Claude
   Code does not load; a symlinked `rules/` dir is refused rather than written
   through. A missing core or a failed link fails the deploy.

4. **Strip the retired fleet wiring.** Earlier deploys appended a PATH export
   for `WORKFORCE/bin` to `~/.zshrc.local` and `~/.bashrc.local`, and a source
   line for the fleet's `claude-wrapper.sh` to `~/.zshrc` and `~/.bashrc` when
   those were real files. Deploy removes exactly those lines (whole-line
   matches; anything you wrote stays) and the blank line the old append put
   before them.

5. **Wire `claude-root-wrapper.sh` into root's shellrcs** (passwordless sudo
   only). The wrapper handles two problems that appear when `claude` runs as
   root on a host where you also run it: Claude Code refuses
   `bypassPermissions` as root, so the wrapper injects `--permission-mode auto`
   at the CLI level; and two UIDs sharing one config dir corrupt its state, so
   for root (or with `CLAUDE_SHARED_HOST` exported) the wrapper holds a `flock`
   on `<config dir>/.instance.lock`. Your own shell is not wrapped: a
   per-config-dir lock would block your concurrent sessions. A fleet-era block
   in `/root/.zshrc` or `/root/.bashrc` is healed in place.

6. **Write the always-on ultracode shim** to the untracked `~/.zshrc.local` and
   `~/.bashrc.local`: a `claude()` function that adds
   `--settings '{"ultracode":true}'` unless the caller passed `--settings`.
   It appends no system prompt (the core loads through `~/.claude/rules`). A
   version tag keys idempotency: a current block is left alone even if you
   edited it (BOOTSTRAP Round F does), and an older block (the retired boot
   shim, or the original ultracode-only one) is replaced, carrying over a
   customized `--settings` JSON. An ambiguous block is reported and left as it
   was. The ultracode default is an operator choice kept out of the public
   Stage-1 files on purpose.

7. **Check the git identity, then initialize Claude Code auto-memory
   git-sync.** Deploy first asks `git var` for your author and committer
   identity. A fresh account often has none (an empty name field and no
   FQDN to build an email from), and then every commit fails: memory-init's,
   the daily backup's, and every agent's. Without one, deploy prints the two
   `git config --global user.name` / `user.email` commands and finishes with
   a failure (`git-identity`). Where the checkout is on ext4 it then sets git's
   global `core.fsync=added,reference` and `core.fsyncMethod=batch`, each only
   when unset, so a crash or a power cut cannot leave git's files empty; commits
   get a little slower. `git config --global core.fsync none` turns it off for
   good. On any other filesystem (ZFS, btrfs, Windows) it does nothing. Then it runs
   `.claude-config/bin/memory-init --auto-commit`, which walks Claude's encoded
   cwd subdirs under `~/.claude/projects/` and symlinks each `memory/` into
   `.claude-memory/<host>-<encoded>/` so per-session memory survives in this
   repo and syncs to your other machines. It commits each new pool and pushes
   only to a private origin (see "The push gate" below). Which loader reads a
   pool into a session follows your auto-memory setting: with Claude Code's
   native auto-memory on, Claude Code loads the pool's `MEMORY.md`; with it off
   (the current Stage-1 settings turn it off), the `memory-digest.sh`
   SessionStart hook prints the pool's digest instead (`.claude-memory/README.md`).

8. **Schedule daily backup.** Installs a user crontab entry
   (`0 9 * * * ~/OPS/.claude-config/backup/daily-sync.sh`). The sync script
   commits any uncommitted changes and pushes them to the OPS origin when the
   push gate verifies it private (no-op if clean; an origin with no branch of
   that name yet gets it as a first push), pulls every project repo, then runs
   `branch-gc --apply` to remove merged branches and park their worktrees in a
   7-day trash. It needs a signed-in `gh`, git 2.45 or newer and GNU coreutils
   9.5 or newer: without `gh` it removes nothing, an older git skips every
   repository, and an older `mv` cannot move a worktree to the trash; each case
   is logged. The sync script logs to `.claude-config/backup/sync.log`, and
   always exits 0, so the session briefing's `Backup:` line repeats the last
   run's OPS-stage errors and skipped pushes at boot. Skipped with `--no-system`.

   **A copy with no `origin` remote.** That is a supported setup (OPS works
   without GitHub), and deploy schedules the job there too. Each run still
   commits the day's work, then its OPS stage logs one line, `OPS: INFO no
   origin remote: the day's commit is kept locally; nothing pulled or pushed`
   (or `no local changes to commit` on a clean day), instead of an error, and
   the project pull and `branch-gc --apply` run as on any copy (branch-gc skips
   the OPS repo itself, which has no GitHub origin, and cleans the project
   repos). A remote under another name does not count: the sync script pulls
   and pushes only `origin`. The briefing then reads `Backup:  local only (no
   origin remote)`, so a copy whose work never leaves the machine does not
   pass as backed up. To back it up off the machine: `git -C ~/OPS remote add
   origin <url>` (a private repo; see the push gate below); the next run pulls
   and pushes every local commit. An origin that exists but cannot be reached
   (offline, a dead URL, no credentials) is a different case and stays loud:
   the failed pull is an `ERROR` in the log and the briefing. (A deploy from
   2026-11-05 skipped the schedule on a copy with no origin; rerun `deploy.sh`
   to add it.)

   **The push gate.** Your copy holds your memory, context, and notes, so the
   two automatic pushes (memory-init's and the daily backup's) run only when
   `.claude-config/bin/origin-private-check` verifies that every push URL of
   `origin` is a private GitHub repo, asking through `gh api`. A public origin
   (a tryout clone of the `Exploitacious/OPS` template, a copy made public by
   mistake, a public fork) is refused; so is an origin it cannot verify (`gh`
   missing or signed out, offline, or a host other than github.com). Either way
   the commit stays local, and the deploy output or `sync.log` names the
   reason and the fix; the next daily run that passes the gate pushes every
   held commit. Your own git server, which `gh` cannot ask: after confirming
   the repo is private, run `git -C ~/OPS config ops.pushVerified true`. That
   opt-in is per repo, covers only what cannot be verified, and never
   overrides a public answer. `memory-init.ps1` applies the same rule on
   Windows, and the Windows backup task runs this same script in Git Bash.
   Agent pushes meet the same gate: the git-guard hook runs it on the pushes
   an agent makes from this copy (through `cd`, `git -C`, `--git-dir`,
   `bash -c`, pipes, `$(...)` and aliases) and blocks one it cannot verify,
   one to a remote other than origin, and one carrying a `-c` setting that
   could move it. Where it cannot follow a command (no Python 3, an
   unparseable line, a directory held in a loop variable) it falls back to
   checking every OPS copy the command names. It is a seatbelt for normal
   agent pushes, not a sandbox: exotic wrappers (`setsid`, `find -exec`,
   `ssh`, `python -c` and the like) and scripts run from a file are not
   parsed. The real protection is a private origin. The hook header in
   `.claude-config/hooks/git-guard.sh` lists what it covers and its limits.

9. **Report the caveman and ponytail plugins.** OPS no longer installs
   either one: their modes are now part of the harness's own operating rules,
   and an earlier Stage 2 had installed caveman, unpinned, from its third-party
   marketplace. Whether a copy keeps one is its owner's call, so this step only
   reads `claude plugin list --json`, `claude plugin marketplace list --json`
   and `settings.json`, warns about each one it finds, and prints the command
   that would remove it (`claude plugin uninstall <name>@<name> --scope user`,
   `claude plugin marketplace remove <name> --scope user`); it runs neither.
   An earlier release removed them itself; that step is gone. Nothing found is
   a quiet no-op. A bare `bash deploy.sh` doesn't source a login profile, so it
   probes known install locations (`~/.local/bin`, pnpm, npm-global,
   `/usr/local/bin`, `/opt/homebrew/bin`) to find `claude`.

   A plugin or marketplace still declared in `settings.json` gets a warning
   that points at Stage 1 instead of a command: the CLI's removal would rewrite
   that file through its Stage-1 symlink. One installed in a project or local
   scope is that project's choice and is only named. An inventory that cannot
   be read is a visible warning, never a silent pass.

10. **Seed the trust anchor.** Marks `$HOME` trusted in `~/.claude.json`, which
    sits beside `~/.claude/`, not inside it (`hasTrustDialogAccepted: true`), so
    Claude Code's parent-dir trust walk
    covers every repo under `$HOME` with no folder-trust prompt. Keyed off
    `$HOME`; idempotent; merges into the existing file without touching other
    keys. A second profile via `CLAUDE_CONFIG_DIR` is not covered
    automatically.
11. **Keep the nightly memory settle current where it is installed.** The
    settle (`memory-index --settle`) archives what each memory pool's digest
    cannot describe, committing in this checkout. It is off until a box's
    named rollout installs its units, the local-mode drop-in and
    `~/.config/ops/memory-settle.env` and enables the timer
    (`.claude-config/bin/README.md`, "The nightly memory settle"). Deploy only
    brings copies that are already installed current: it never installs a
    first one, never creates the env file and never enables or starts the
    timer, so an update never starts the settle on a box by itself.
12. **Link the agent browser's and the shared desktop's commands** (Linux):
    `agent-browser`, `pkc`, `agent-browser-view` and `adesk` into
    `~/.local/bin`, so an agent's shell finds them as bare commands. A file or
    link of your own already at one of those paths is left alone with a
    warning; only a missing link is made. Links are all deploy does: the
    browser and the desktop are the per-box steps under "Agent browser" and
    "Shared desktop" below.

On a host where a T3 Code runtime is present, deploy ends with a pointer to the
one-time browser setup ("T3 Code hosts" below); it never runs it.

### What Stage 2 does (Windows, `deploy.ps1`)

Windows runs single-user, so the pipeline is shorter: the same four
`~/.claude` links; the core rule (a symlink, or, where Windows refuses one
without Developer Mode, a rule file that imports the core by absolute path;
UNVERIFIED that Claude Code resolves a drive-letter import, so run `/context`
once to confirm); removal of the retired `WORKFORCE\bin` PATH block from the
untracked `profile.local.ps1` seams (one per PowerShell edition, under
`Documents/PowerShell` and `Documents/WindowsPowerShell`; never `$PROFILE`,
which is tied to the public linuxploitacious repo); the git identity check
(step 7); auto-memory git-sync
(`bin\memory-init.ps1`, behind the same push gate as step 8); the trust
anchor; the ultracode shim in the seam; an `OPS Daily Backup` scheduled task
that runs `daily-sync.sh` in Git Bash (skipped with `-NoSystem`; registered
with or without an `origin` remote, as on Linux); the plugin report (same
CLI reads as step 9); and a Git Bash pin plus the guard self-test (its
`--quick` probe set, with a line saying it is running, because the full set
is slow under Git Bash).

**Windows parity gap:** the root wrapper is Linux-only (a root/user lock is
meaningless on single-user Windows). So are the agent browser and the shared
desktop (step 12, "Agent browser" and "Shared desktop" below): they need Linux
pidfds, Xvfb and Wayland.

### Agent browser (Linux, one step per box)

The agent browser is the box's shared Chrome: agents drive it from the shell
with `pkc`, and it is their default for sign-in and portal work, because its
profile keeps sign-ins and the owner can step in through a view of it
(`.claude-config/bin/README.md`, sections `agent-browser` and
`hooks/browser-guard.sh`). Deploy only links its commands (step 12). The
browser is a node install plus two Chromium downloads (about 300 MB), so each
box that wants it runs, once:

```bash
agent-browser install        # npm ci from the lockfile, then Playwright's chromium and chromium-headless-shell
agent-browser sandbox-test && agent-browser sandbox-test virtual   # expect: ok, ok
```

Chrome runs in its own sandbox. On Ubuntu that needs an AppArmor rule, which
`agent-browser install` puts in place (asks for sudo); Debian needs none, and a
container has what its host allows. If `sandbox-test` prints `failed:`, the
browser will not start: fix that first, never with `--no-sandbox`.

It needs node 20 or newer with npm, and Python 3.9 or newer with Linux pidfd
support to stop a live browser. The state directory is
`~/.local/share/agent-browser` (`AGENT_BROWSER_HOME` moves it). Chromium may
ask for system libraries (`sudo node
~/.local/share/agent-browser/node_modules/playwright-core/cli.js install-deps
chromium`). Check the install with `agent-browser start virtual &&
AGENT_BROWSER_MODE=virtual pkc goto about:blank && agent-browser stop virtual`
(the headless passkey browser, which needs nothing else on the box). A bare
`agent-browser start` and `pkc` mean the shared `ext` browser, which loads any
unpacked extension under `~/.local/share/agent-browser/ext/*` and runs without
one when there is none: which password manager, if any, goes there is the
owner's choice.

The shared browser's permanent services are a second, per-box step that needs
no Tailscale. It needs five apt packages, which `agent-browser install` lists
and never installs: `sudo apt install xvfb xauth x11vnc novnc websockify`.
Then `agent-browser-view install` installs, enables and starts five systemd
user services (display, browser, VNC, web and API), says so and exits 0. Where
Tailscale is signed in it also publishes the owner's view with two `sudo
tailscale serve` entries (the view and its `api/` path), and
`agent-browser-view allow <device>` names each of the owner's devices that may
open it. Where it is not, the view is the owner's later opt-in: sign in to
Tailscale, run `agent-browser-view install` again, then `agent-browser-view
allow <device>`. If either route already serves something else or the port
uses Tailscale Funnel, install leaves that configuration alone. Choose an
unused port with `AGENT_BROWSER_VIEW_PORT` to publish the view.

**After an update, on a box that already has the browser.** The new daemon is in
use from the browser's next start, whoever causes it, so check the sandbox as
soon as the update is in. In this order:

```bash
agent-browser install                      # on Ubuntu, the AppArmor rule (sudo); restarts nothing
agent-browser sandbox-test && agent-browser sandbox-test virtual   # ok, ok: stop here if not
systemctl --user show -p NeedDaemonReload --value t3code.service   # T3 Code hosts: must say no (the next step reloads)
agent-browser-view install                 # writes the units and their limits; restarts nothing
systemctl --user restart agent-browser-ext.service   # closes every tab of the shared browser: ask its owner
```

An optional third step, the idle tab sweep, closes the shared browser's tabs
that nobody has used for 24 hours: every T3 thread gets a tab of its own and
few close theirs. Nothing installs it, deploy and `agent-browser-view install`
included; the commands, and the check to run before them, are in
`.claude-config/bin/README.md`, section `agent-browser`
(`agent-browser-idle-sweep`).

To turn it off on a box, run `systemctl --user disable --now
'agent-browser-*.service'` (and `agent-browser-idle-sweep.timer`, if the idle
sweep is on). If you published the view, check `tailscale serve
status` for the `/api` and `/` routes that point to its sockets. Append `off`
to the original Serve command for each of those routes. Then run
`agent-browser stop` for each remaining instance
(`agent-browser status` lists them), and delete the state directory, the
three links in `~/.local/bin` and, on Ubuntu where the shared desktop is not
installed either, `/etc/apparmor.d/agent-desktop-chrome`. A rerun of
`deploy.sh` makes the links again; move a file of your own to each path to
keep them out. The sign-in guard needs no step: with no live browser it allows
everything.

### Shared desktop (Linux x86_64, one step per box)

A Linux desktop that agents drive with `adesk` and the owner can open in a
browser: for a native or multi-window program, for motion and layout judged
live, and for short clips an agent puts in its reply
(`.claude-config/bin/README.md`, section `adesk`). Deploy only links the
command (step 12). A box that wants it runs, once and again after an update
(programs and windows on it stay; an owner watching it may have to reload the
page):

```bash
adesk install                # about 80 MB of apt packages, three user services and one root socket; asks for sudo
adesk status                 # what runs, and whether the owner can open it
```

It needs a systemd user session that outlives the login (`loginctl
enable-linger`), and `agent-browser install` for its Chrome build. Tested on
Ubuntu 26.04 and Debian 13, also in an unprivileged container. It opens
nothing on the local network and uses about 200 MB while idle.

Agents have it from there. Opening it from the owner's own devices is the
owner's choice: sign in to Tailscale, `adesk publish`, then `adesk allow
<device>` for each device (one list with the agent browser's view).
`adesk unpublish` takes it back. The removal steps end the `adesk` section of
`.claude-config/bin/README.md`.

### Verifying Stage 2

After the script finishes:

```bash
# The core loads on every launch path (expect: the path of CONTEXT/core.md)
readlink -f ~/.claude/rules/ops-core.md

# Skills resolve
diff <(ls ~/.claude/skills/) <(ls ~/OPS/SKILLS/)   # empty diff == correct

# Deploy reported, and did not remove, any caveman or ponytail plugin
# (remove one yourself only if you choose: the commands are in its warning)
claude plugin list

# Stage 2 left the Stage-1 settings alone (expect: no output)
git -C ~/linuxploitacious status --short -- claude/.claude/settings.json

# The drift gate passes (expect: no FAIL line, and "0 fail" in the last line,
# "verify-ops: <n> ok · <n> warn · 0 fail (<timestamp>)")
bash ~/OPS/.claude-config/bin/verify-ops.sh

# Backup scheduler
crontab -l | grep OPS                       # Linux
schtasks /Query /TN "OPS Daily Backup"      # Windows

# The backup may push (expect exit 0 and the line
# "origin-private-check: private: github.com/<you>/<repo> is private";
# exit 1 is a public origin, exit 2 one it cannot verify)
bash ~/OPS/.claude-config/bin/origin-private-check ~/OPS; echo "exit $?"

# Commits can run (expect one line, "Your Name <you@example.com> <timestamp> <offset>";
# an error means every commit will fail)
git -C ~/OPS var GIT_AUTHOR_IDENT
```

Then open a new session (any launch path) and check the briefing's `Boot:`
line. If all succeed, deployment is complete.

### Testing a deploy under a throwaway HOME

To try a deploy, or a change to the deployer, without touching your real setup,
run it under a throwaway `HOME`. CI does exactly this on every pull request
(the `smoke` job in `.github/workflows/gate.yml`). The subshell keeps the new
`HOME` out of your session:

```bash
(
  export HOME="$(mktemp -d)"; unset CLAUDE_CONFIG_DIR
  git config --global user.name "Throwaway" && git config --global user.email throwaway@example.invalid
  mkdir -p ~/.claude
  curl -fsSL https://raw.githubusercontent.com/Exploitacious/linuxploitacious/HEAD/claude/.claude/settings.json -o ~/.claude/settings.json
  git clone <path or URL of your checkout> ~/OPS
  git -C ~/OPS remote set-url --push origin /dev/null   # see below: never push from the copy
  bash ~/OPS/.claude-config/deploy.sh --no-system
  bash ~/OPS/.claude-config/bin/verify-ops.sh
)
```

The `curl` line fetches the Stage-1 settings a new host has; the git identity
is the prerequisite from step 7. Expect `Deploy complete.` and, on the last
line of the gate, `verify-ops: <n> ok · 0 warn · 0 fail (<timestamp>)`, with
both commands exiting 0. `--no-system` keeps deploy off your crontab and root's
rc files. The throwaway directory stays in your temp dir until you delete it.

Do not drop the `set-url --push` line when you clone a URL. Deploy's memory sync
commits to the copy and pushes it whenever the push gate finds origin private,
and a new `HOME` hides neither your GitHub login (an exported `GH_TOKEN` or
`GITHUB_TOKEN`, or `GH_CONFIG_DIR`) nor your SSH keys (ssh finds `~/.ssh`
through the passwd entry, not `$HOME`). Without the line, a clone of your
private repository gets a `feat(memory): seed .claude-memory/...` commit pushed
to the real origin, and `--no-system` does not prevent that. With the push URL
at `/dev/null` the gate answers "origin is a local path" and the commit stays in
the throwaway copy (the same answer a clone of a local path gets).

## T3 Code hosts

T3 Code runs Claude Code as a provider thread, so nothing on the OPS boot path
may depend on a shell function: the core loads through `~/.claude/rules`, the
hooks through the Stage-1 settings, exactly as in a terminal
(`CONTEXT/how-i-work.md` § "Hosted inside T3 Code" has the working rules).

**Enable T3's headless browser once per host.** T3's page previews and browser
tools run a headless Chrome that needs host setup:

```bash
t3="$(ls -1d ~/.t3/runtime/versions/*/t3 | sort -V | tail -1)"
sudo "$t3" browser setup
```

The binary is `~/.t3/runtime/versions/<version>/t3`; the line above picks the
newest. The setup installs the browser's system libraries and, on Ubuntu 23.10
and later, an AppArmor profile scoped to T3's chrome-headless-shell
(`/etc/apparmor.d/t3-chrome-headless-shell`); it never changes the system-wide
user-namespace restriction. It needs sudo, so deploy only points at it;
BOOTSTRAP Round G offers to run it with your yes. Run it again after a T3
upgrade if the browser tools stop working.

**Permission mode under T3.** T3 sets each Claude thread's permission mode from
its own settings, not from the `claude()` shell function, so BOOTSTRAP Round F's
terminal option does not reach T3 threads; the managed-settings option does.

**Self-compaction needs a harness token.** A T3 thread on a box with a harness
token compacts itself; everything else stays manual. `bin/compact-cycle.sh`
waits for the thread to go idle, sends `/compact` through T3's orchestration
API, sends the resume baton only after T3 confirms a completed compaction for
that exact request, and talks to T3 through `bin/t3-api.sh` (with
`bin/lib/t3_api_v2.py` and `bin/lib/t3_ws.py`). They need Linux (`setsid`),
`python3`, `curl`, T3 Code 0.1.0 or later (orchestration protocol 2) on the
same box, and the token file. Issue the token once per box, as the account that
runs the sessions:

```bash
mkdir -p ~/.config/ops && chmod 700 ~/.config/ops
( umask 077
  t3 auth session issue --ttl 365d --label "$(hostname -s)-ops-harness" --token-only \
    --scope orchestration:read --scope orchestration:operate \
    > ~/.config/ops/t3-harness.token )
ls -l ~/.config/ops/t3-harness.token   # expect -rw------- and your own account as owner
```

`t3` is the binary under `~/.t3/runtime/versions/<version>/t3` (the browser
setup above shows how to pick the newest). The file lives at
`~/.config/ops/t3-harness.token` (`OPS_T3_TOKEN_FILE` overrides), owned by that
account, mode 0600. The token grants orchestration access to every thread on
the box: never paste it into a chat, a log or a command line, and reissue it
(same command) if it leaks or expires. The scripts read it from the file and
send it only in a request header; it never appears in their argv, output or
logs. Unverified: that these two scopes cover `thread.settle` (and so
`t3-api.sh settle`) on a freshly issued token; no fresh-box acceptance run has
been recorded yet. If the server refuses a request, the script prints its error,
which names what is missing.

Without the file, `t3-api.sh` exits 3 with one line
(`t3-api: token file not found: <path>`) and sends nothing, and
`compact-cycle.sh` stops with an `ERR_T3API` line (exit 6) before it spawns a
worker. The context-watch hook offers the self-compact route only when the
session is a T3 thread on Linux and both scripts and a readable, non-empty token
file are present; otherwise its nags end with the Operator's `/compact` and name
no compactor command. A T3 delegated child thread is not a target either:
`compact-cycle.sh` targets top-level threads only (it stops with `ERR_TARGET`,
exit 3, on a `thread:delegated-task:` id), so such a thread keeps the manual
route. To turn self-compaction off on a box, remove the token file.

**The thread card and the two-step rest stop.** On a self-compacting box the
context-watch nag names `bin/rest-stop prep` (review the Operator's new messages,
write a draft baton from the thread card), then `bin/rest-stop arm` (check the draft
and the thread, publish the baton, start `compact-cycle.sh`); `bin/card` keeps the
thread's mission, finish line, open list, how-to and holds under
`${OPS_STATE_DIR:-~/.local/state/ops}/cards/`, and `hooks/thread-card.sh` prints
the card back after every compaction (`.claude-config/bin/README.md`, `card` and
`rest-stop`). The hook is registered in the Stage-1 settings, first in the
`resume|compact` SessionStart group so the card leads the resume, with a 30 second
timeout; it is inert until this checkout ships the file (the `test -x` guard):

```json
{"type": "command", "command": "H=\"$HOME/COWORK\"; [ -d \"$H\" ] || H=\"$HOME/OPS\"; test -x \"$H/.claude-config/hooks/thread-card.sh\" && \"$H/.claude-config/hooks/thread-card.sh\" 2>/dev/null || true", "timeout": 30}
```

The `$HOME/COWORK` probe is the Stage-1 file's shared form, which also serves the
maintainer's private harness; on an OPS box it falls through to `$HOME/OPS`. To
turn the card off, set `CC_THREAD_CARD=0` in the session environment: the hook
prints nothing, and `rest-stop`, `session-end pause` and the context-watch nag go
back to the hand-written baton and `compact-cycle.sh` line. Card files stay
readable and editable.

**The rest stop notice.** `hooks/rest-stop-notice.sh` tells a thread's agent, at its
next turn, that its armed rest stop stood down without compacting, so it re-arms and
tells the Operator the pause did not happen (`.claude-config/bin/README.md`,
`compact-cycle.sh`, "Stand-down notice"). T3 cannot show a line in a thread without
starting a turn, so `compact-cycle.sh` leaves
`~/.claude-compact-cycle/standdown-<thread key>.json` and this hook adds it as context once
and consumes it. The Stage-1 settings register it in its own `.*` UserPromptSubmit
group beside the other UserPromptSubmit hooks, with a 5 second timeout, inert until
this checkout ships the file. It is silent with no record, no thread key
(`$CARD_THREAD`, else `$T3CODE_THREAD_ID`) or `CC_THREAD_CARD=0`, costs one file test
then, and always exits 0. Until a box has it, `rest-stop prep` still prints the notice:

```json
{"type": "command", "command": "H=\"$HOME/COWORK\"; [ -d \"$H\" ] || H=\"$HOME/OPS\"; test -x \"$H/.claude-config/hooks/rest-stop-notice.sh\" && \"$H/.claude-config/hooks/rest-stop-notice.sh\" 2>/dev/null || true", "timeout": 5}
```

To turn it off, remove the entry from the Stage-1 `settings.json` or set
`CC_THREAD_CARD=0` (which also turns the card off).

**The browser guard.** On a box with the agent browser ("Agent browser"
above), sign-in and portal work goes there, not to T3's headless browser:
`hooks/browser-guard.sh` blocks `preview_open` and `preview_navigate` on a
sign-in or portal URL while the shared browser is live and the owner's view is
published, allows it with a note when there is no view (the built-in browser
is then the only way a person can step in), and allows everything when the
browser is not running. The session briefing's `Browser:` line says which
state the box is in. The Stage-1 settings register it on PreToolUse, inert
until this checkout ships the file:

```json
{"matcher": "mcp__t3-code__preview_open|mcp__t3-code__preview_navigate", "hooks": [{"type": "command", "command": "H=\"$HOME/COWORK\"; [ -d \"$H\" ] || H=\"$HOME/OPS\"; [ ! -x \"$H/.claude-config/hooks/browser-guard.sh\" ] || \"$H/.claude-config/hooks/browser-guard.sh\"", "timeout": 10}]}
```

When the owner asks for the built-in browser in their own words,
`~/OPS/.claude-config/bin/browser-default builtin --words "<their words>"`
allows it for that thread for 12 hours. To turn the guard off, remove the
entry from the Stage-1 `settings.json`, set `BROWSER_GUARD=off` in the session
environment, or empty `.claude-config/hooks/browser-guard.conf` of rules.

## Hooks and the drift gate (activated outside Stage 2)

Three pieces of OPS machinery ship in the repo but are **not** wired by the
Stage 2 deploy scripts.

- **Hooks:** the scripts in `.claude-config/hooks/` (SessionStart briefing,
  foreman-context, lane-rules, standard-search, pre-compact snapshot, the thread card print,
  post-compact resume with the deferred-tool re-select list, handoff-check, memory-index, memory-digest,
  memory-hint, report-lint, askuser-cancel, unarmed-pause-stop, model-fallback-watch, the rest stop notice, the context-watch ladder and
  readout, the secrets/git guards, and the browser guard) are registered
  in `settings.json`, a **Level 1 file owned by Stage 1**. Its hook entries
  point at these scripts by path, so they come alive once Stage 1 has deployed
  `settings.json` and this repo is at `~/OPS`. Editing a hook script here takes
  effect immediately; adding a *new* hook means registering it in the Stage-1
  `settings.json`. Two retired hooks must not be registered:
  `foreman-charter.sh` and `remote-session-register.sh` (both deleted;
  `verify-ops.sh` check 17 warns while an entry remains). The PreCompact hook
  also starts `branch-gc --apply` for the repo holding the cwd, detached. No
  hook compacts by itself, and none forces a compact: the context-watch ladder
  sends mid-turn notes at 65, 78 and 86% of the window (PostToolUse, never a
  block) and blocks a stop only at 92%; when to compact stays the agent's call.
  A T3 thread on a box with a harness token compacts itself through the route
  the note names (`bin/rest-stop`, which starts `bin/compact-cycle.sh`; "T3 Code
  hosts" above); everything else stays manual, and the Operator fires
  `/compact` (T3 Code's composer, or the terminal). The notes need the Stage-1
  PostToolUse entry for `context-watch.sh posttool`, which the published
  settings carry.

- **Destructive-tool tests run in a sandbox:** every suite that runs a tool
  that deletes or moves files (branch-gc, pre-compact, memory-init, deploy, session-end,
  the memory settle)
  refuses to start outside `.claude-config/bin/sandbox-run`,
  which needs `bwrap` (bubblewrap; `apt install bubblewrap`).
  `verify-ops.sh` check 24 fails a suite that names one of those tools
  without the guard; `.claude-config/bin/README.md` ("sandbox-run") has the
  command line.

- **The `ops-verify` timer:** `.claude-config/systemd/` ships a user unit that
  runs `.claude-config/bin/verify-ops.sh` nightly and writes the report to
  `~/.local/state/ops/`, which `session-briefing.sh` surfaces. Enable it
  per user:

  ```bash
  mkdir -p ~/.config/systemd/user
  ln -sf ~/OPS/.claude-config/systemd/ops-verify.{service,timer} ~/.config/systemd/user/
  systemctl --user daemon-reload
  systemctl --user enable --now ops-verify.timer
  ```

  The weekly `ops-memory-gc` timer is retired with the fleet tool it ran. If
  you enabled it, disable it:
  `systemctl --user disable --now ops-memory-gc.timer` and remove its links
  from `~/.config/systemd/user/`. The thread that closes prunes the memory it
  touched (`session-end` lists the entries; the `harness` skill).

**SessionStart matchers.** Keep the Stage-1 SessionStart hooks split by source,
so a resume or compact does not re-pay the full boot: a `"startup|clear"` group
for the full set and a `"resume|compact"` group for the light continuity hooks
(thread-card first, then post-compact-resume, handoff-check, session-briefing,
memory-digest, foreman-context, lane-rules, standard-search, session-work-init).
`session-work-init.sh` belongs in both groups: a revived session fires
`source=resume` for its whole life. `verify-ops.sh` checks the split (check 18)
and the stdout budget of every SessionStart payload (check 19).

## Deploying without linuxploitacious

linuxploitacious is the paved road, not a hard dependency. Stage 2 only needs
this repo cloned to `~/OPS` and the Claude Code CLI installed. On any Linux or
macOS host:

```bash
git clone git@github.com:<you>/<your-name>.git ~/OPS
bash ~/OPS/.claude-config/deploy.sh
```

On Windows:

```powershell
git clone git@github.com:<you>/<your-name>.git $HOME\OPS
& "$HOME\OPS\.claude-config\deploy.ps1"
```

What you give up by skipping Stage 1: the Level 1 Claude files (`CLAUDE.md`,
`settings.json`, `statusline.sh`) and the OS-level shell setup. Provide your
own `settings.json` (that is where hooks register); the core still loads,
because the rule link does not depend on the Stage-1 `CLAUDE.md`. If your own
`~/.zshrc` does not source `~/.zshrc.local`, the ultracode shim stays inert.

## Multi-machine

OPS runs on several machines off **one private repo**. Clone the same repo to
`~/OPS` on each host and run Stage 2 there. Auto-memory is the shared surface:
`memory-init` symlinks each machine's Claude session-memory dirs into
`.claude-memory/<host>-<encoded>/`, and the daily backup commits them and
pushes them to your private origin (the push gate in "What Stage 2 does" step
8 refuses a public one). Doctrine, identity (`CONTEXT/`), project lessons, and
handoff batons ride the same git sync, so every machine boots from the same
durable state.

## Updating an existing deploy

Pull latest, then re-run Stage 2:

```bash
cd ~/OPS && git pull --ff-only
bash ~/OPS/.claude-config/deploy.sh   # or deploy.ps1 on Windows
```

Stage 2 is idempotent: it no-ops where state is already correct.

### Leftovers from the skill mounts (copies older than 2026-11-17)

Before 2026-11-17, deploy cloned a public skill source into
`PROJECTS/Exploitacious/agent-skills` and mirrored skills from it into
`SKILLS/`. Neither deploy nor a template sync deletes files, so an older copy
keeps them. Inspect them before choosing what to remove; keep skills and
sources you added yourself.

- `SKILLS/.vendored-state.tsv` lists old mirror names in its first column.
  A listed `SKILLS/<name>/` folder can have changed since its digest was
  recorded. Compare it with its source and preserve any local edits and
  GUI-only files (`00_System_Prompt.md`, `05_gui_dual_track.md`, `SETUP.md`)
  before removing an unwanted mirror. Keep the ledger until that review is done.
- `SKILLS/.vendor.XXXXXX` is staging from an interrupted sync. Its `previous/`
  or `tree/` can hold the only copy of local or GUI files, including a mirror
  that is missing from `SKILLS/`. Recover or save those files before removing
  staging. These directories remain gitignored so the daily backup does not
  commit them while they await review.
- Check `PROJECTS/Exploitacious/agent-skills` for uncommitted work and unpushed
  commits before removing the clone, after reviewing its mirrors.
  `verify-ops.sh` warns that it is absent from `projects-map.md` until it is gone.

Once you have preserved the files you want and removed unwanted mirrors, the
old ledger can be removed too.

### Leftovers from the six retired skills (copies older than 2026-11-17)

On 2026-11-17 the `harness` skill replaced `pre-compact-synthesis`,
`session-close`, `session-handoff`, `grabit`, `t3-html-render` and
`harness-update`. A template sync lists their files as REMOVED and deletes
nothing, so an updated copy keeps the six folders under `SKILLS/` and they still
load as skills, describing the old hand-run procedure. Nothing in the new tree
reads them. Delete them once you have kept anything you added to them yourself;
the inline-page assets now live in `SKILLS/harness/`.

### Upgrading from a copy older than 2026-11-07

The 2026-11-07 release split the always-loaded core. The rules that bind only
the main thread (intake and reporting, orchestration, review and merge, model
choice, rhythm) moved from `CONTEXT/core.md` to the new `CONTEXT/foreman.md`,
and `core.md` shrank to what a lane needs too. Nothing is taken away from a
copy: the sync only adds and updates files, and every `core.md#...` anchor
still resolves. After you sync the template (`harness-update-scan.sh`):

1. **Read the sync report for `core.md`.** If you never edited it, it arrives
   as an UPDATE. If you did, it is a CONFLICT, which the sync lists and leaves
   alone: take the template's `core.md` by hand and move your own addition to
   `standing-orders.md`, where a template sync cannot touch it. Rulings written
   into `core.md` are the one thing a split can strand.
2. **Check that the foreman rules reach the main thread.** The Stage-1
   settings already register the `foreman-context.sh` hook behind a `test -x`
   guard, so nothing needs registering. Run the check in "How the core
   loads"; until the script is on the host, the core tells the main thread to
   read `CONTEXT/foreman.md` itself.
3. **Run the gate.** `bash ~/OPS/.claude-config/bin/verify-ops.sh` should end
   with `0 fail`.

### Migrating to the core boot (copies older than 2026-10-19)

The 2026-10-19 release replaced the charter-and-digest boot with
`CONTEXT/core.md`, retired the `WORKFORCE/` fleet, and moved the identity
layer to new file names. A copy from before it boots through the old
`claude()` shim, which fails open once the charter is gone, so it keeps
working but without doctrine until you migrate. After you sync the template
(`harness-update-scan.sh` pulls `core.md`, `how-i-work.md`, `AGENTS.md`, and
the code; it never copies your identity files in either direction):

1. **Re-run Stage 2.** `bash ~/OPS/.claude-config/deploy.sh` links the core
   into `~/.claude/rules/`, replaces the boot shim in your `.local` files
   (keeping a Round F `--settings` edit), strips the fleet PATH and wrapper
   lines, and runs the ported `memory-init`.
2. **Create the new identity files from the template**, then move your content
   into them. From the OPS root:
   ```bash
   for f in USER.md standing-orders.md; do
     [ -e "CONTEXT/$f" ] || git show ops-template/main:"CONTEXT/$f" > "CONTEXT/$f"
   done
   git show ops-template/main:CONTEXT/voice.md > /tmp/voice-template.md
   ```
   - `about-me.md` and the identity sections of `boot-digest.md` go into
     `USER.md`; remove its `USER-TEMPLATE: unfilled` canary line when done.
   - `brand-voice.md` becomes `voice.md`: your old `voice.md` was only a
     pointer, so replace it with your brand-voice content, using the template
     in `/tmp/voice-template.md` for the section shape.
   - Every dated ruling under `working-preferences.md` § "Standing Orders",
     the "Always-binding standing orders" of `boot-digest.md`, and any knob you
     changed in `working-preferences.md` (autonomy posture, frameworks, output
     defaults, the Round F permission line) become rows in
     `standing-orders.md`.
3. **Move anything of yours out of the root `CLAUDE.md`** into `AGENTS.md` (repo
   working rules) or `standing-orders.md` (rulings), then delete `CLAUDE.md`. A
   root `CLAUDE.md` makes Claude Code skip `AGENTS.md` here and in every repo
   under `PROJECTS/` (`verify-ops.sh` check 1b fails while it exists).
4. **Delete the retired files** once their content has moved:
   `CONTEXT/about-me.md`, `brand-voice.md`, `working-preferences.md`,
   `boot-digest.md`, and, if a template sync left them, `foreman-charter.md`,
   `worker-digest.md`, `operating-doctrine.md`, `fleet-doctrine.md`, and
   `WORKFORCE/` (check 21b warns while any remain). Git history keeps them.
5. **Retire the fleet's leftovers on the host:** remove an `@reboot
   ... start-remote-claude.sh` line from your crontab, the
   `remote-session-register.sh` and `foreman-charter.sh` entries from your
   Stage-1 settings if you added them, and the `ops-memory-gc` timer (see
   "Hooks and the drift gate").
6. **Run the gate.** `bash ~/OPS/.claude-config/bin/verify-ops.sh` should end
   with `0 fail`, and a new session's `Boot:` line should read
   `core.md loaded via rules/ops-core.md`.

### Upgrading from a copy older than 2026-10-18

Copies from before the 2026-10-18 release pinned retired models, ran a deploy
step that rewrote the model pin inside your Stage-1 settings, and reinstalled
the caveman plugin. After you sync the template (`harness-update-scan.sh`)
and re-run Stage 2:

1. **Restore the Stage-1 settings file if an earlier deploy edited it.** Check
   `git -C ~/linuxploitacious diff -- claude/.claude/settings.json`. If the only
   change is the `"model"` line, restore it with
   `git -C ~/linuxploitacious checkout -- claude/.claude/settings.json`, then
   `git -C ~/linuxploitacious pull --ff-only`. If the diff holds edits of your
   own, keep them and fix only the `"model"` line by hand: `checkout` discards
   every local change to that file.
2. **Run the gate.** `bash ~/OPS/.claude-config/bin/verify-ops.sh` should end
   with `0 fail`. A FAIL from check 15 or 15b names the file and the id to
   change; on the Stage-1 file, pull linuxploitacious rather than editing it.
3. **Optional cleanup.** The old probe's state files are inert:
   `rm -f ~/.local/state/ops/model-probe-*`.
4. **Carry two fixes into your own rulings.** The 2026-10-18 release changed
   two passages of the then-current `working-preferences.md` (ask with the
   structured question tool where one exists; auto-compaction is on as a
   backstop). Both now live in `CONTEXT/core.md`, which the template sync
   updates, so the migration below covers them: do not copy them by hand.
5. **Decide on the permission defaults.** README "Opinionated by design" now
   discloses what Stage 1 sets; `BOOTSTRAP.md` Round F shows how to keep them
   or switch to normal permission prompts without editing the Stage-1 file.

## What stays out of these scripts

Explicitly NOT handled by Stage 2 (`deploy.sh` / `deploy.ps1`):

- **Level 1 Claude files** (`CLAUDE.md`, `settings.json`, `statusline.sh`):
  these come from linuxploitacious (Stage 1). Editing them inside OPS does
  nothing.
- **OS-level shell config** (`.bashrc`, `.zshrc`, prompts, AI CLI installs):
  Stage 1's responsibility.
- **System packages and host security settings**, including T3's browser
  setup (see "T3 Code hosts").
- **Your own choices.** Your git remotes, your backup arrangements, your memory
  layout and sync, your plugins, your hooks, and your model pins are yours: neither deploy
  nor the template sync changes them (`CONTEXT/how-i-work.md`, "The template
  and a copy's owner"). A shim over a system command, such as the one
  `safe-pkill --install-shims` places over `pkill` and `pgrep` where that tool
  ships, is a step you run by hand; deploy never installs one.
- **The `ops-verify` timer**: shipped here but enabled manually (see "Hooks
  and the drift gate").
- **Project-scoped skills** inside specific
  `PROJECTS/<org>/<repo>/.claude/skills/` directories: those deploy with each
  project's own workflow.

## Adding a new step to Stage 2

If a new piece of OPS setup needs to run on every host:

1. Add it to **both** `deploy.sh` and `deploy.ps1`, with the same semantics.
2. Make it idempotent (check state before acting; no-op if already correct).
3. Keep it inside `$HOME`, or put it behind `--no-system` / `-NoSystem`.
4. Update this doc's "What Stage 2 does" list, and cover it in
   `.claude-config/bin/tests/`.
5. Test on both OSes.

## Reference

- `.claude-config/deploy.sh`: Linux/macOS Stage 2 entry point.
- `.claude-config/deploy.ps1`: Windows Stage 2 entry point.
- `.claude-config/backup/daily-sync.sh`: backup script invoked by the scheduler.
- `.claude-config/bin/origin-private-check`: the push gate for the backup and memory-init.
- `.claude-config/hooks/`: SessionStart, pre-compact, and guard hooks (registered via the Stage-1 `settings.json`).
- `.claude-config/systemd/`: the `ops-verify` timer and the optional `tmux-main` unit.
- `.claude-config/bin/branch-gc`: merged-branch and worktree cleanup (nightly, pre-compaction, closeout).
- `.claude-config/bin/compact-cycle.sh`, `t3-api.sh`, `lib/`: T3 self-compaction and the T3 orchestration client (Linux, harness token; "T3 Code hosts").
- `.claude-config/bin/sandbox-run`: the sandbox destructive-tool tests run in.
- `.claude-config/bin/verify-ops.sh`: the drift gate.
- `.claude-config/bin/claude-root-wrapper.sh`: root permission mode and shared-host lock (Linux).
- `.claude-config/bin/memory-init`, `memory-init.ps1`, `memory-index`: auto-memory git-sync and its index.
- `.claude-config/bin/tests/`: the tests for the above.
- `.github/workflows/gate.yml`: the CI gate (syntax checks, every suite, a fresh-install smoke test with `verify-ops.sh`, a secrets scan); it runs on the template repository only.
- `SKILLS/THIRD_PARTY_NOTICES.md`: the third-party works the skills adapt, and their licenses.
- `SKILLS/README.md`: what gets symlinked into `~/.claude/skills/`.
- [`Exploitacious/linuxploitacious`](https://github.com/Exploitacious/linuxploitacious):
  the public Stage 1 repo (dotfiles + host provisioning).
