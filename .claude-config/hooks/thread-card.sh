#!/usr/bin/env bash
# thread-card.sh: SessionStart hook that prints this thread's card after a compaction.
#
# Why: measured across hundreds of compactions, the summary and the baton both dropped the
# thread's mission and finish line, its whole to-do list, its how-to knowledge,
# and who set each hold. The card (bin/card) keeps those four; this hook puts it
# back in front of the agent as the first thing after every compaction, with how
# stale it is, so a stale card is read as a hypothesis.
#
# What it does (bin/README.md, "card"):
#   - acts only on source "compact"; every other source prints nothing;
#   - prints nothing for a lane: a payload with an agent_id (an in-process
#     lane's own compaction), and bin/lane-class on the payload for a T3-delegated
#     lane, whose own thread has no card and must not be told to make one. OPS
#     has no PreCompact lane marker, so a lane compaction whose payload carries
#     no agent_id is not told apart here (the same limit as post-compact-resume.sh);
#   - prints nothing with no thread key ($CARD_THREAD, else $T3CODE_THREAD_ID);
#   - CC_THREAD_CARD=0 prints nothing (bin/card keeps working);
#   - counts the compaction (card seen-compaction), then prints card show --resume;
#   - never more than 8,000 characters (card caps its own print and counts what
#     it cut; the cap here is a second guard that also counts);
#   - always exits 0: a corrupt card, an unreadable asks register, a T3 read
#     failure or a missing Python cost the agent one line, never the session.
# Its own SessionStart entry (hook output is capped per hook, and the resume hook
# already prints about 5,000 characters). Registered in the Stage-1 settings,
# first in the resume|compact group with a 30 second timeout, not here.

set -uo pipefail

[ "${CC_THREAD_CARD:-1}" = "0" ] && exit 0

PAYLOAD=""
if [[ ! -t 0 ]]; then
  PAYLOAD="$(cat 2>/dev/null || true)"
fi
[ -n "$PAYLOAD" ] || exit 0

HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="$(cd "$HOOK_DIR/../bin" 2>/dev/null && pwd)" || exit 0
# shellcheck source=hooklib.sh
. "$HOOK_DIR/hooklib.sh" 2>/dev/null || exit 0

SOURCE="$(printf '%s' "$PAYLOAD" | hook_field source 2>/dev/null)" || exit 0
[ "$SOURCE" = "compact" ] || exit 0

AGENT_ID="$(printf '%s' "$PAYLOAD" | hook_field agent_id 2>/dev/null)" || AGENT_ID=""
[ -z "$AGENT_ID" ] || exit 0

KEY="${CARD_THREAD:-${T3CODE_THREAD_ID:-}}"
[ -n "$KEY" ] || exit 0

CLASS="foreman"
if [ -r "$BIN/lane-class" ]; then
  CLASS="$(bash "$BIN/lane-class" <<<"$PAYLOAD" 2>/dev/null)" || CLASS="foreman"
fi
case "$CLASS" in t3-lane|agent-lane) exit 0 ;; esac

CAP=8000

emit() { # print at most CAP characters, counting what the guard cut
  local text="$1" marker keep
  if (( ${#text} > CAP )); then
    marker="+$(( ${#text} - (CAP - 120) )) characters cut: $BIN/card show --full"
    keep=$(( CAP - 120 ))
    text="${text:0:keep}"$'\n'"$marker"
  fi
  printf '%s\n' "$text"
}

PY="$(hook_python 2>/dev/null)" || PY=""
if [ -z "$PY" ]; then
  emit "THREAD CARD: not printed, no Python 3 was found for $BIN/card; run it by hand once Python is on PATH."
  exit 0
fi

TO="$(hook_timeout 2>/dev/null)" || TO=""
run_card() {
  if [ -n "$TO" ]; then "$TO" 15 "$PY" "$BIN/card" "$@"
  else "$PY" "$BIN/card" "$@"; fi
}

run_card seen-compaction >/dev/null 2>&1 || true
OUT="$(run_card show --resume 2>/dev/null)"
RC=$?
if [ -z "$OUT" ]; then
  emit "THREAD CARD: could not be printed (card show --resume exited $RC); run $BIN/card show --full."
  exit 0
fi
emit "$OUT"
exit 0
