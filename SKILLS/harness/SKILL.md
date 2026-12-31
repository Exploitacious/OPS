---
name: harness
description: "Must always apply when working in a T3 Code thread on an OPS harness box. Facts about the box and T3 that an agent cannot work out: how a thread pauses, moves and closes, how to reach the owner and get a file to them, how waiting and helper agents behave, and the commands the box provides."
---

# Harness

Facts about the box you are running on. The machinery (hooks, scripts, T3's own tools) does the work; this page says what exists and what bites. The harness root is `~/OPS` (or `$OPS_DIR`); commands below live in `<root>/.claude-config/bin/`.

## What survives

A conversation is lost at a compact or a close. Four things are not: git, the memory pool for this directory (the session-start digest prints it), the thread card, and the resume note. Anything worth keeping goes into one of them before either happens.

## Ending a thread

Three endings. Pause: the same thread continues after a compact. Move: the work continues in another thread, profile or machine. Close: the purpose is done.

- Every ending starts with `session-end <pause|move|close>`. It snapshots git, starts the merged-branch and worktree cleanup (`branch-gc`) for this repo (add `--repo PATH` for each other repo the thread changed; it prints the candidates), rebuilds the memory index, lints when the thread touched harness files, and prints this thread's open asks and what is left for you to decide. Fix the lint findings on files this thread changed and name the rest as other work's.
- It never commits, pushes, logs time, edits a ticket, writes a baton, compacts, settles or deletes scratch. Those stay yours.
- What only you can do, every time:
  - Save to the memory pool only a trap with no other home, one fact per file; a ruling, a repo fact or a client fact goes to its home instead. A session with none saves none.
  - Leave the memory pool better than you found it: correct an entry this thread proved wrong, merge duplicates you touched, move a lesson that belongs in a repo's docs. The closing thread owns this; nothing else tidies the pool (`verify-ops.sh` only warns when one outgrows its budget).
  - Put knowledge where the next person will look. A client or technical fact goes to its page in the documentation system, a repo fact to that repo's docs, a decision to the changelog. Fix any document this thread made untrue.
  - For a move or a close, write the resume note at the top of the anchor or baton: NEXT ACTION (one step), VERIFY FIRST, DO NOT (with who said so), DEAD ENDS, ASK THE OWNER. A pause on the card route uses the five baton fields below instead.
- Then run `session-end finish`. After a close it needs `--logged N` (time entries created and read back; 0 when entries already on the ticket cover the work) or `--declined REASON`. Skip it and the closeout stamp never moves, so the next ending redoes this one's work.
- The thread card: one per main thread, `${OPS_STATE_DIR:-~/.local/state/ops}/cards/<T3 thread id>.json`, changed only through `card` (`card show` prints it, `card check` lists gaps). Mission and finish line in the owner's words with the message they came from (only what they typed in T3, on web or mobile, counts as their words), the open backlog, how-to, holds (who set each, their words, what lifts it) and your own plan. It is printed back after every compaction. `card` and `rest-stop` refuse helpers and delegated threads; a guard blocks their writes from an in-process helper.
- Pause, Claude thread in T3 with the box's harness token: `rest-stop prep`, then `rest-stop arm --confirm-arming "<one line>"`, then end the turn; `session-end pause` prints the same route. `prep` lists the owner's messages since the card was last reconciled (`card reviewed --through <id>`, with `--nothing-changes` when none changes it), writes a draft baton (`~/.claude-compact-cycle/baton-draft-<thread>.txt`) and prints the line for your reply. The baton has five fields: MISSION, NOW, EXPECT, IN FLIGHT, CARD; holds and how-to stay on the card. `arm` refuses with nothing armed when the draft is missing or over 30 minutes old, NOW or EXPECT is unfilled, the body is over 4,000 characters (`--allow-long`), `card check` is not ok (unreviewed messages, an unreadable card or a failed T3 read), the worktree has uncommitted changes (`--allow-dirty` only when they are another session's, in a shared checkout), or a T3 question card is pending. A question in the `asks` register does not stop it: the last reply the owner received travels with the baton. A cycle that ends before T3 accepts /compact puts the baton back as the draft. `CC_THREAD_CARD=0` turns the route off.
- Pause elsewhere (no harness token, Codex, no T3): `session-end pause` prints the compact line. Without the token the cycle stops with `ERR_T3API` before it sends anything, and the owner fires `/compact`. Never compact over an unanswered question.
- Move: the baton is `<root>/.claude-handoffs/pending/<key>.md`, key from `key.sh`. One pending baton per project; never overwrite an unread one. Commit and push it, or the other machine never sees it.
- Close: only on the owner's word; a thread never closes itself. `session-end close` lists what this thread made (scratch files, containers, temporary worktrees): remove them yourself by exact path or id, never another thread's and never one it marks as ownership unknown. Then settle the way `session-end close` prints it (T3's own settle tool; `t3-api.sh settle-when-idle` only where that tool is missing), and print the receipt first, because nothing after the settle reaches the owner.
- Time: when this thread worked a ticket, log its time before closing. `session-end close` prints the measured minutes (`active-minutes` is the tool); read what is already on the ticket first so nothing is billed twice. Ending a thread never changes a ticket's status. Closing a ticket follows `CONTEXT/work-tracking.md` (or your organization's platform skill, when this copy has it), and it does not end the thread.

## Talking to the owner

- Text written mid-turn may not be seen until the turn ends. What they must read in full goes through `send_to_user` or the final reply.
- Anything they must click within a time window (an approval link) goes last, with its expiry time, and then the turn ends.
- At most three asks in a reply, each with your recommendation and what happens if they say nothing. A hook checks this.
- They read cold. Say what a thing is before using its name; give a link beside every id.
- Data, comparisons and decisions read better as an inline page: build one HTML file from `assets/starter.html`, check it with `html_preview` at 728 and 390 wide (zero console errors), show it with `html_render`. Colors: `references/palette.md`. One page per reply.

## Getting a file to them

Pick by what they need:

- To read or look at it: show it in the thread, as an inline page or a link to its absolute path (T3 opens it in its files viewer). Nothing is transferred.
- On their computer: `grabit`, over Tailscale. It works only when `tailscale status` on this box shows it signed in and their computer online; Taildrop lands the file in their Downloads on Windows. A T3 thread has no SSH connection to find their machine from, so name it: `grabit --list`, then `grabit --to <their computer> FILE...`. Plain `grabit FILE` picks the right machine only from an SSH shell. Named files only, never a folder. "Permission denied" means the box never ran `sudo tailscale set --operator=<owner>`: tell them, do not work around it.
- Large or many files, or they want a link: `grabit --serve PATH...` prints a link that works only on their tailnet; it needs sudo and stays up until `grabit --serve-off`. Where the box's own doctrine names another delivery command, use that.
- Tailscale signed out, or none of their devices online: say so and link the path in T3. Do not paste the file into chat or invent another route.
- They sent you something: an image attached in T3 is already a saved path, read it. A file they Taildropped: `grabit --queue` pulls it into `~/grabit-inbox`; an empty queue means nothing arrived.

## Waiting

- What can be run or tested on past data now is done now. A schedule over a day out needs a date set from outside.
- A thread wakes only on a message, a task notice or a schedule. If nothing else will wake you, arm `schedule_task`, bound here, deleting itself when done.
- A background command stops after 30 minutes unless the call passes a longer `timeout` (2 hours at most).
- Wait on a background command with `t3_background_wait`, on a pull request with `watch_pull_request`. Never a sleep loop.
- Waiting on a person's approval while you keep working: `approval-wake new` prints a `callback_url` and `callback_ref` to pass on the request, and the decision arrives as a message mid-turn. Exit 3 means the box has no relay: bind a webhook task to the thread and end the turn.

## Helper agents and other threads

- A helper's result is only its last message. Brief it: "your final message is the deliverable, in full".
- A helper that writes files gets its own worktree. One that shares your checkout moves your branch.
- Never message a running workflow agent: it starts a second copy.
- Another thread's worktree, scratch or documents are not yours to clean. Message that thread (`t3_thread_send`).
- No new top-level threads unless the owner asks.

## Review

- When the box has an OpenAI subscription (or another vendor's) wired into `OPS_REVIEWER_CMD`, code where a miss is expensive (production writes, guards, secrets, auth) gets a second-vendor review before it lands: `second-vendor-review`. Without one, say so and land on your own verification.

## The browser

- Sign-in and portal work runs in the box's shared Chrome, the agent browser, on every box where it is installed (the session briefing's `Browser:` line says). It is a full Chrome with a profile that keeps sign-ins across restarts and any extension the owner added; agents and the owner use it together. `pkc <command>` drives it with nothing to set: `pkc goto URL`, `pkc text`, `pkc ui`, `pkc shot`. In a T3 thread your commands stay in a tab of your own (`pkc tab` prints its name); close it with `pkc closepage` when done.
- T3's built-in browser (`preview_*`) is for local dev servers and quick public lookups. It is headless, loads no extension or passkey and holds none of the owner's sessions. A guard blocks it on sign-in and portal pages while Chrome and the owner's view are both up. Use it for a sign-in only when a person has to step in and has no view on this box, or when the owner asks for it in their own words (the block message names the command that records that).
- Try the page in Chrome before asking anyone to sign in: the session is usually already there. Before calling a sign-in blocked, take `pkc shot` and read `pkc deeptext`: a password manager's passkey prompt is drawn where `pkc text` cannot see it.
- A human check ("verify you are human", a captcha) is yours to clear: tick it or do the challenge yourself and carry on. Raise it to the owner only when it will not clear after a real attempt, and then look for another route first (a check that rejects the driven browser loops for the owner too). Never send a page or a session to an outside solving service.
- When a person has to step in (a code they hold, a first sign-in, an approval on their phone), they do it in the same Chrome through the view: `agent-browser-view url` prints its permanent address, which they can bookmark or install as an app. Raise it there: `pkc ask "what you need"` puts a banner and a notification on their page (`pkc unask` when done), `pkc show` puts your tab on top. "The owner is driving the browser" means they paused agents from the view: wait and retry, never work around it.
- The view is published over the owner's Tailscale and opens only on devices they allowed. Tailscale is each owner's choice. `agent-browser-view published` exits 1 with the reason on a box without it; Chrome still works there, the owner just cannot watch or step in. If they want to: they sign the box in to their own Tailscale (`sudo tailscale up`), then `agent-browser-view install` publishes the view and `agent-browser-view allow <device>` admits each of their devices. Walk them through it when they ask; never sign a box in to a tailnet that is not its owner's.
- A password manager is the owner's own choice and install; nothing is shared between boxes. Its unpacked extension goes under `~/.local/share/agent-browser/ext/<name>/` and loads at the next browser start.
- Chrome and the view are services every thread on the box shares: never start, stop or restart them, and never close a tab that is not yours. The one exception is the box's idle sweep where the owner turned it on: it closes a tab nobody has used for 24 hours, so a tab you still need gets a `pkc` command or an open `pkc ask` (`pkc state` and `pkc pages` do not count). A secret goes in on stdin, never as an argument: `<command that prints it> | pkc fill '#pw' -`.
- A subagent shares its thread's tab; a parallel helper sets `AGENT_BROWSER_TAB=<name>` on every `pkc` call. Workers that must not share a session at all each start their own throwaway browser: `agent-browser start plain <name>`, driven with `AGENT_BROWSER_MODE=plain AGENT_BROWSER_NAME=<name> pkc ...`, and stop only the one they started. `agent-browser status` lists what is running.
- Not installed on this box: `agent-browser install`, then `agent-browser-view install` (`bin/README.md`, section `agent-browser`; `DEPLOYMENT.md`, "Agent browser"). Linux only.

## The shared desktop

- Where the briefing has a `Desktop:` line, the box has a Linux desktop you drive with `adesk` (`adesk --help`). Use it for a native or multi-window program, or motion judged live. Sign-ins stay in `pkc`, pages in `preview_*`.
- Show that something works with a clip: `adesk record FILE.mp4`, then `![what it shows](/absolute/file.mp4)` in your reply.
- Need the owner there: `adesk ask "what you need"`, give the link in your reply, and run `adesk wait` in the background; it wakes you at their Done.
- Exit 4: not your turn, nothing was done; look again before you repeat a click. Exit 5: the owner stepped in partway. Never go around it with `swaymsg` or `wtype`.
- Opening it from their own devices is the owner's choice: Tailscale signed in, `adesk publish`, `adesk allow <device>`. Never unasked.
- `adesk close` when you are done. Not installed: `adesk install` (`DEPLOYMENT.md`, "Shared desktop").

## The desk

- "Clean my desk" means the owner's review of their own standing rulings: `desk review` lists at most ten, and for each one the owner says keep, narrow (with new text) or retire (with their reason).
- A ruling has a kind. `setup`: a posture chosen at first-day setup as temporary; it lapses 14 days after its ruling date unless the owner says keep. `preference`: how the owner wants things done; it never lapses. `guardrail`: protects a named event or box fact; it never lapses and is answered alone, never in a batch.
- A lapsed or retired ruling is in `CONTEXT/standing-orders-archive.md` with its original row, date and reason. Nothing is deleted.
- `desk` checks the box read-only. `desk review` lists items, `desk commit-review` commits the owner's answers in one commit, `desk keep` keeps one ruling (before or after its lapse), and `desk undo` reverses the latest review commit while nothing it touched has changed since.
- The `desk` commands arrive with the template update that carries them; a copy without `.claude-config/bin/desk` does not have them yet.

## The box

- T3's tools arrive as names only. Fetch a tool's definition before first use.
- Never kill processes by name pattern (`pkill -f`): your own shell and sibling agents match. Use `safe-pkill` or a recorded PID.
- A test of anything that deletes or moves files runs under `sandbox-run`.
- Guards block force-pushes, history rewrites, hook bypasses, secrets written into memory, and a push of this copy to an origin not proven private. A blocked call is a ruling, not an error to route around.
- Scratch goes in `$TMPDIR`, outputs in the project's folder, never the harness root.
- "Update the harness" in a copy of the template: `harness-update-scan.sh` compares the copy with the template. A file changed both upstream and locally is never applied automatically.
