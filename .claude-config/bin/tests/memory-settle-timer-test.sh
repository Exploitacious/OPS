#!/usr/bin/env bash
# memory-settle-timer-test.sh - behavior tests for the wiring of the nightly memory mover
# (memory-index --settle): the two tracked units, the local-mode drop-in, the env template,
# and deploy.sh's keep_memory_settle_units(). The gate's own cases for check 6b
# (check_memory_settle) live in verify-ops-selftest.sh.
#
# Why pin these: the timer commits archive moves into the owner's checkout every night and
# runs unattended. What would go wrong without a test, and not be seen:
#   - the service running on a box that never opted in, or its condition failing the unit
#     instead of skipping it, which paints a red unit on every box that did not opt in;
#   - the unit swallowing the mover's exit status (a "-" prefix, a shell wrapper that exits 0, a
#     SuccessExitStatus), so a failed settle reads as success in systemd while the gate, which
#     reads the status file, disagrees;
#   - a oneshot bounded by RuntimeMaxSec, which systemd ignores for Type=oneshot, so a hung run
#     would hold the timer's next start forever (the bound is TimeoutStartSec);
#   - the schedule drifting off 03:10 (ahead of the 03:30 drift gate that reads its status) or
#     losing Persistent=true;
#   - deploy.sh installing a first copy of a unit or the drop-in, creating the env file,
#     enabling or starting the timer, running a reload while t3code.service awaits one
#     (arming its pending version switch), or aborting the whole deploy on a failure here;
#   - the shipped template opting every box in (MEMORY_SETTLE_OWNER=1).
#
# Exit-status propagation is pinned from the unit text (systemd's documented behaviour for an
# ExecStart without "-", with no wrapper and no SuccessExitStatus). It is not run through a live
# unit: this suite starts no unit, writes no ~/.config, and never reaches the real user manager.
# The first live run is the activation step, read back by hand.
#
# Every path under test is a temp dir (HOME, OPS_DIR); systemctl is a shim.
#
# Usage: memory-settle-timer-test.sh    (exit 0 all pass, 1 otherwise)
# shellcheck disable=SC2016
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/../sandbox-guard.sh" && sandbox_guard || exit 97
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
REPO="$(cd "$HERE/../../.." && pwd -P)"
DEPLOY="$REPO/.claude-config/deploy.sh"
SRC="$REPO/.claude-config/systemd"
SVC="$SRC/memory-settle.service"
TMR="$SRC/memory-settle.timer"
TPL="$SRC/memory-settle.env"
DROP="$SRC/memory-settle.service.d/local-mode.conf"
[ -f "$DEPLOY" ] || { echo "FAIL: deploy.sh missing"; exit 1; }

T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "PASS: $1"; }
bad() { fail=$((fail+1)); echo "FAIL: $1"; [ $# -gt 1 ] && printf '    %s\n' "$2"; }

echo "memory-settle-timer-test:"

# --- the units ---------------------------------------------------------------------------------
# unit_value FILE KEY: every value of KEY= in FILE, comment lines excluded.
unit_value() { grep -E "^$2=" "$1" | sed -E "s/^$2=//"; }

[ -f "$SVC" ] && [ -f "$TMR" ] && [ -f "$TPL" ] && ok "both units and the env template are tracked" \
  || bad "memory-settle.service, .timer or .env missing from .claude-config/systemd"

[ "$(unit_value "$SVC" Type)" = oneshot ] && ok "service: Type=oneshot" || bad "service: Type is not oneshot"
exec_start="$(unit_value "$SVC" ExecStart)"
[ "$exec_start" = '%h/OPS/.claude-config/bin/memory-index --settle' ] \
  && ok "service: ExecStart is memory-index --settle from the OPS checkout" \
  || bad "service: ExecStart is not '%h/OPS/.claude-config/bin/memory-index --settle'" "$exec_start"

# The unit's result must be the mover's own exit status: no "-" prefix (which ignores failure), no
# shell wrapper (whose `; exit 0` or `||` would mask it), no SuccessExitStatus or restart mask.
case "$exec_start" in -*|@*|:*|'!'*) bad "service: ExecStart prefix ignores or changes the exit status" "$exec_start" ;; *) ok "service: ExecStart has no ignore-failure prefix" ;; esac
case "$exec_start" in *'|'*|*';'*|*'&'*|*'sh -c'*|*bash*) bad "service: ExecStart goes through a shell or a pipeline, which can mask the exit status" "$exec_start" ;; *) ok "service: ExecStart is the mover itself, no shell wrapper" ;; esac
grep -vE '^[[:space:]]*#' "$SVC" | grep -qE '^(SuccessExitStatus|RestartPreventExitStatus|RestartForceExitStatus)=' \
  && bad "service: an exit-status directive changes what counts as success" "$(grep -E '^(SuccessExitStatus|RestartPreventExitStatus|RestartForceExitStatus)=' "$SVC")" \
  || ok "service: no SuccessExitStatus, so any non-zero exit of the mover marks the unit failed"

# A oneshot ignores RuntimeMaxSec (systemd-analyze verify: "RuntimeMaxSec= has no effect in
# combination with Type=oneshot"), so a run is bounded by TimeoutStartSec, and the bound is finite.
grep -vE '^[[:space:]]*#' "$SVC" | grep -qE '^RuntimeMaxSec=' \
  && bad "service: RuntimeMaxSec is ignored for Type=oneshot; bound the run with TimeoutStartSec" \
  || ok "service: no RuntimeMaxSec (a oneshot ignores it)"
tmo="$(unit_value "$SVC" TimeoutStartSec)"
case "$tmo" in
  *min) n="${tmo%min}"; { [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -ge 1 ] && [ "$n" -le 120 ]; } && ok "service: TimeoutStartSec=$tmo bounds a hung run" || bad "service: TimeoutStartSec is not a sane bound" "$tmo" ;;
  *h) n="${tmo%h}"; { [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -ge 1 ] && [ "$n" -le 2 ]; } && ok "service: TimeoutStartSec=$tmo bounds a hung run" || bad "service: TimeoutStartSec is not a sane bound" "$tmo" ;;
  *) bad "service: TimeoutStartSec is missing or not in minutes or hours" "${tmo:-none}" ;;
esac
[ "$(unit_value "$SVC" Nice)" = 10 ] && ok "service: Nice=10" || bad "service: Nice is not 10"
if grep -qE '^\[Install\]' "$SVC"; then bad "service: has an [Install] section (only the timer is enabled)"; else ok "service: no [Install] section"; fi

# The env file the unit, the gate check and deploy.sh share.
[ "$(unit_value "$SVC" EnvironmentFile)" = '-%h/.config/ops/memory-settle.env' ] \
  && ok "service: EnvironmentFile is the optional (-) ~/.config/ops/memory-settle.env, the path the gate and deploy use" \
  || bad "service: EnvironmentFile is not '-%h/.config/ops/memory-settle.env'" "$(unit_value "$SVC" EnvironmentFile)"

# The owner condition, run as systemd would run it ("$$" is systemd's escape for "$"). A condition
# failure must exit 1 to 254 (the unit is skipped, not failed); 255 or a signal would fail the unit.
cond="$(unit_value "$SVC" ExecCondition)"
if [ -z "$cond" ]; then
  bad "service: no ExecCondition, so the unit would run on a box that is not the memory owner"
else
  cond_sh="${cond//\$\$/\$}"
  run_cond() { env -i PATH=/usr/bin:/bin "$@" bash -c "$cond_sh"; }
  run_cond MEMORY_SETTLE_OWNER=1;  rc1=$?
  run_cond MEMORY_SETTLE_OWNER=0;  rc0=$?
  run_cond MEMORY_SETTLE_OWNER=;   rce=$?
  run_cond A=b;                    rcu=$?
  run_cond MEMORY_SETTLE_OWNER=10; rcl=$?
  run_cond 'MEMORY_SETTLE_OWNER=1 ';  rcs=$?
  [ "$rc1" = 0 ] && ok "ExecCondition: MEMORY_SETTLE_OWNER=1 lets the unit run" || bad "ExecCondition: an owner box is skipped (rc=$rc1)" "$cond"
  skipped=yes
  for rc in "$rc0" "$rce" "$rcu" "$rcl" "$rcs"; do { [ "$rc" -ge 1 ] && [ "$rc" -le 254 ]; } || skipped=no; done
  [ "$skipped" = yes ] && ok "ExecCondition: 0, empty, unset, 10 and '1 ' all skip the unit with an exit of 1 to 254, never 0 or 255 (rc $rc0 $rce $rcu $rcl $rcs)" \
    || bad "ExecCondition: a non-owner value does not exit 1 to 254" "rc0=$rc0 empty=$rce unset=$rcu ten=$rcl spaced=$rcs"
fi

# systemd's own static check of both units (documented behaviour: it warns on a directive that has no
# effect, such as RuntimeMaxSec on a oneshot, and fails on an unknown or malformed one). %h resolves to
# the temp HOME, so the stub below stands in for the mover and the check never reads a real checkout.
# systemd-analyze --user needs a user runtime directory: with XDG_RUNTIME_DIR unset (a bare cron or
# ssh environment, a team box rehearsal of 2026-12-04) it stops at "Failed to lookup RuntimeDirectory
# path" before reading a unit, which is no verdict on the units. A private empty one under $T lets the
# same static check run there; an existing runtime dir is used as it is.
if [ -z "${XDG_RUNTIME_DIR:-}" ] || [ ! -d "$XDG_RUNTIME_DIR" ]; then
  mkdir -m 700 "$T/xdg-runtime" && export XDG_RUNTIME_DIR="$T/xdg-runtime"
fi
if command -v systemd-analyze >/dev/null 2>&1; then
  VH="$T/vhome"; mkdir -p "$VH/OPS/.claude-config/bin" "$VH/units"
  printf '#!/bin/sh\nexit 0\n' > "$VH/OPS/.claude-config/bin/memory-index"; chmod +x "$VH/OPS/.claude-config/bin/memory-index"
  cp "$SVC" "$TMR" "$VH/units/"
  vout="$(HOME="$VH" systemd-analyze --user verify "$VH/units/memory-settle.service" "$VH/units/memory-settle.timer" 2>&1)"; vrc=$?
  if [ "$vrc" = 0 ] && ! printf '%s' "$vout" | grep -qiE 'no effect|ignoring|unknown|bad setting|invalid'; then
    ok "systemd-analyze verify accepts both units with no ignored directive"
  elif printf '%s' "$vout" | grep -qiE 'bus|connect|permission denied|not permitted|operation not'; then
    echo "SKIP: systemd-analyze cannot run here (the static unit check): $(printf '%s' "$vout" | head -1)"
  else
    bad "systemd-analyze verify reports a problem with the units (rc=$vrc)" "$(printf '%s' "$vout" | head -5)"
  fi
  # The same check with the local-mode drop-in beside the service (systemd-analyze reads a
  # <unit>.d directory next to the unit file it is given).
  if [ -f "$DROP" ]; then
    mkdir -p "$VH/units/memory-settle.service.d"; cp "$DROP" "$VH/units/memory-settle.service.d/"
    vout="$(HOME="$VH" systemd-analyze --user verify "$VH/units/memory-settle.service" "$VH/units/memory-settle.timer" 2>&1)"; vrc=$?
    if [ "$vrc" = 0 ] && ! printf '%s' "$vout" | grep -qiE 'no effect|ignoring|unknown|bad setting|invalid'; then
      ok "systemd-analyze verify accepts the service with the local-mode drop-in, no ignored directive"
    elif printf '%s' "$vout" | grep -qiE 'bus|connect|permission denied|not permitted|operation not'; then
      echo "SKIP: systemd-analyze cannot run here (the drop-in check): $(printf '%s' "$vout" | head -1)"
    else
      bad "systemd-analyze verify reports a problem with the local-mode drop-in (rc=$vrc)" "$(printf '%s' "$vout" | head -5)"
    fi
  fi
else echo "SKIP: systemd-analyze not installed (the static unit check)"; fi

oncal="$(unit_value "$TMR" OnCalendar)"
[ "$oncal" = '*-*-* 03:10' ] && ok "timer: OnCalendar is every day at 03:10, ahead of the 03:30 drift gate" || bad "timer: OnCalendar is not '*-*-* 03:10'" "$oncal"
[ "$(unit_value "$TMR" Persistent)" = true ] && ok "timer: Persistent=true" || bad "timer: Persistent is not true"
[ "$(unit_value "$TMR" WantedBy)" = timers.target ] && ok "timer: WantedBy=timers.target" || bad "timer: WantedBy is not timers.target"
if command -v systemd-analyze >/dev/null 2>&1; then
  cal="$(systemd-analyze calendar "$oncal" 2>&1)"
  if printf '%s\n' "$cal" | grep -q 'Normalized form: \*-\*-\* 03:10:00' && printf '%s\n' "$cal" | grep -q '03:10:00'; then ok "timer: systemd parses the schedule as daily 03:10:00"
  else bad "timer: systemd-analyze does not read a daily 03:10 schedule" "$cal"; fi
fi

# The template. A shipped =1 would opt every box in once a rollout copies it unedited.
owner_lines="$(grep -E '^MEMORY_SETTLE_OWNER=' "$TPL")"
[ "$owner_lines" = 'MEMORY_SETTLE_OWNER=0' ] && ok "template: the one active MEMORY_SETTLE_OWNER line is 0, so a copied template opts nothing in" \
  || bad "template: MEMORY_SETTLE_OWNER lines are not exactly one '=0'" "$owner_lines"
grep -qE '^MEMORY_SETTLE=' "$TPL" && bad "template: MEMORY_SETTLE is active, so a box ships with the mover off" "$(grep -E '^MEMORY_SETTLE=' "$TPL")" \
  || ok "template: MEMORY_SETTLE is only a commented example"
# Local mode is the template's only mode, so it ships active; the root is the rollout's to fill in.
[ "$(grep -E '^[[:space:]]*MEMORY_SETTLE_MODE=' "$TPL")" = 'MEMORY_SETTLE_MODE=local' ] \
  && ok "template: MEMORY_SETTLE_MODE=local is the one active mode line" \
  || bad "template: the active mode line is not exactly MEMORY_SETTLE_MODE=local" "$(grep -E 'MEMORY_SETTLE_MODE' "$TPL")"
! grep -qE '^[[:space:]]*MEMORY_SETTLE_ROOT=' "$TPL" && grep -qE '^#MEMORY_SETTLE_ROOT=/' "$TPL" \
  && ok "template: MEMORY_SETTLE_ROOT is a commented example the rollout fills in" \
  || bad "template: MEMORY_SETTLE_ROOT is active or its example is missing" "$(grep -E 'MEMORY_SETTLE_ROOT' "$TPL")"
# memory-index reads the template the way it reads a real env file: it must parse, fail-closed rules and all.
TPLV="$(python3 -I -c 'import sys
from importlib.machinery import SourceFileLoader as L
sys.dont_write_bytecode = True
m = L("mi", sys.argv[1]).load_module()
print(m.settle_env_values(sys.argv[2]))' "$REPO/.claude-config/bin/memory-index" "$TPL" 2>&1)"
[ "$TPLV" = "{'MEMORY_SETTLE_MODE': 'local'}" ] && ok "template: memory-index reads it as local mode with no root (refused until the rollout fills it in)" \
  || bad "template: memory-index does not read the template as local mode with no root" "$TPLV"

# --- the local-mode drop-in -------------------------------------------------------------------
# What would go wrong unseen: the drop-in adding a second ExecStart or ExecCondition to the base
# unit's instead of replacing them (systemd appends to a list unless it is reset first), so a box
# would also run the base unit's command; a condition that lets the unit run without local mode or
# an absolute root; an ExecStart behind a shell that masks the mover's exit status.
if [ ! -f "$DROP" ]; then
  bad "the local-mode drop-in systemd/memory-settle.service.d/local-mode.conf is missing"
else
  drop_body="$(grep -vE '^[[:space:]]*(#|$)' "$DROP")"
  [ "$(printf '%s\n' "$drop_body" | grep -E '^(ExecCondition|ExecStart)=' | sed -E 's/=.*/=/' | tr '\n' ' ')" = 'ExecCondition= ExecCondition= ExecStart= ExecStart= ' ] \
    && [ "$(printf '%s\n' "$drop_body" | grep -cE '^(ExecCondition|ExecStart)=$')" = 2 ] \
    && [ "$(printf '%s\n' "$drop_body" | grep -E '^ExecCondition=' | head -1)" = 'ExecCondition=' ] \
    && [ "$(printf '%s\n' "$drop_body" | grep -E '^ExecStart=' | head -1)" = 'ExecStart=' ] \
    && ok "drop-in: resets ExecCondition and ExecStart before setting one of each" \
    || bad "drop-in: ExecCondition and ExecStart are not each reset and then set once" "$drop_body"
  [ "$(printf '%s\n' "$drop_body" | grep -cvE '^(\[Service\]|ExecCondition=.*|ExecStart=.*)$')" = 0 ] \
    && ok "drop-in: changes nothing else in the base unit" || bad "drop-in: sets more than the condition and the command" "$drop_body"
  d_start="$(printf '%s\n' "$drop_body" | grep -E '^ExecStart=.' | sed -E 's/^ExecStart=//')"
  [ "$d_start" = '/usr/bin/env python3 ${MEMORY_SETTLE_ROOT}/.claude-config/bin/memory-index --settle' ] \
    && ok "drop-in: ExecStart runs the configured root's memory-index --settle, no shell, no ignore prefix" \
    || bad "drop-in: ExecStart is not the root's memory-index --settle" "$d_start"
  d_cond="$(printf '%s\n' "$drop_body" | grep -E '^ExecCondition=.' | sed -E 's/^ExecCondition=//')"
  d_cond_sh="${d_cond//\$\$/\$}"
  d_run() { env -i PATH=/usr/bin:/bin "$@" bash -c "$d_cond_sh"; }
  d_run MEMORY_SETTLE_OWNER=1 MEMORY_SETTLE_MODE=local MEMORY_SETTLE_ROOT=/home/x/OPS; d_ok=$?
  d_skips=""
  for combo in "MEMORY_SETTLE_OWNER=0 MEMORY_SETTLE_MODE=local MEMORY_SETTLE_ROOT=/home/x/OPS" \
               "MEMORY_SETTLE_OWNER=1 MEMORY_SETTLE_ROOT=/home/x/OPS" \
               "MEMORY_SETTLE_OWNER=1 MEMORY_SETTLE_MODE=clone MEMORY_SETTLE_ROOT=/home/x/OPS" \
               "MEMORY_SETTLE_OWNER=1 MEMORY_SETTLE_MODE=local" \
               "MEMORY_SETTLE_OWNER=1 MEMORY_SETTLE_MODE=local MEMORY_SETTLE_ROOT=" \
               "MEMORY_SETTLE_OWNER=1 MEMORY_SETTLE_MODE=local MEMORY_SETTLE_ROOT=relative/OPS" \
               "MEMORY_SETTLE_OWNER=1 MEMORY_SETTLE_MODE=local MEMORY_SETTLE_ROOT=/"; do
    # shellcheck disable=SC2086
    d_run $combo; rc=$?
    { [ "$rc" -ge 1 ] && [ "$rc" -le 254 ]; } || d_skips="$d_skips [$combo -> $rc]"
  done
  [ "$d_ok" = 0 ] && [ -z "$d_skips" ] \
    && ok "drop-in ExecCondition: runs only with owner 1, mode local and an absolute root; every other combination skips (exit 1 to 254)" \
    || bad "drop-in ExecCondition: wrong verdict" "ok-case rc=$d_ok; not skipped:$d_skips"
fi

# --- deploy.sh's keep_memory_settle_units() -------------------------------------------------------
DFN="$(awk '/^keep_memory_settle_units\(\) \{/,/^}/' "$DEPLOY")"
DH="$T/dhome"; mkdir -p "$DH"
# run_deploy_fn: the real function, evaluated with its message helpers and systemctl shimmed.
# SYSTEMD_USER=0 makes `show-environment` fail (no user manager on the box).
run_deploy_fn() {
  (
    export HOME="$DH"; unset XDG_CONFIG_HOME
    # Consumed by the real function evaluated below.
    # shellcheck disable=SC2034
    CONFIG_DIR="$REPO/.claude-config"; DEPLOY_FAILED=""
    msg_ok() { echo "OK $*"; }; msg_warn() { echo "WARN $*"; }; msg_bad() { echo "BAD $*"; }; msg_action() { echo "ACT $*"; }
    systemctl() {
      echo "systemctl $*" >> "$T/dcalls"
      case "$*" in
        *show-environment*) [ "${SYSTEMD_USER:-1}" = 1 ]; return $? ;;
        *NeedDaemonReload*)
          [ "${SYSTEMD_T3_QUERY_FAIL:-0}" = 0 ] || return 1
          cat "$T/dneed" 2>/dev/null || echo no ;;
        *is-enabled*) return 1 ;;
      esac
    }
    eval "$DFN"
    keep_memory_settle_units
    echo "FAILED=[$DEPLOY_FAILED]"
  ) > "$T/dout" 2>&1
}
UD="$DH/.config/systemd/user"; ENVF="$DH/.config/ops/memory-settle.env"
no_enable() { ! grep -qE 'systemctl --user (enable|start|restart|stop|disable|mask|link)|--now' "$T/dcalls"; }
if [ -z "$DFN" ]; then
  bad "deploy.sh: keep_memory_settle_units() not found"
else
  # A box that never opted in: nothing is installed, created, reloaded or enabled.
  : > "$T/dcalls"; run_deploy_fn
  if [ ! -e "$UD" ] && [ ! -e "$ENVF" ] && [ ! -s "$T/dcalls" ] && grep -q '^OK Nightly memory settle not installed on this box' "$T/dout" \
     && grep -q '^FAILED=\[\]' "$T/dout"; then
    ok "a box that never opted in: no unit, drop-in or env file is created, systemctl is never called"
  else bad "a deploy installed something on a box that never opted in" "$(tr '\n' ' ' < "$T/dout") :: $(tr '\n' ' ' < "$T/dcalls") :: $(ls -R "$DH/.config" 2>&1 | tr '\n' ' ')"; fi
  : > "$T/dcalls"; run_deploy_fn
  [ ! -e "$UD" ] && [ ! -s "$T/dcalls" ] && ok "a second run on that box is the same no-op" || bad "second run on a box that never opted in" "$(tr '\n' ' ' < "$T/dout")"

  # An installed box (the rollout's copies, here older than the tracked ones): each is brought current,
  # one reload, nothing enabled; the env file is the owner's and never touched.
  mkdir -p "$UD/memory-settle.service.d" "$(dirname "$ENVF")"
  for f in memory-settle.service memory-settle.timer memory-settle.service.d/local-mode.conf; do printf '# an older copy\n' > "$UD/$f"; done
  printf 'MEMORY_SETTLE_OWNER=1\nMEMORY_SETTLE_MODE=local\nMEMORY_SETTLE_ROOT=/home/x/OPS\n# owner edit\n' > "$ENVF"
  env_before="$(sha256sum < "$ENVF")"
  : > "$T/dcalls"; run_deploy_fn
  if cmp -s "$SRC/memory-settle.service" "$UD/memory-settle.service" && cmp -s "$SRC/memory-settle.timer" "$UD/memory-settle.timer" \
     && cmp -s "$DROP" "$UD/memory-settle.service.d/local-mode.conf" \
     && [ "$(grep -c 'systemctl --user daemon-reload' "$T/dcalls")" = 1 ] && no_enable \
     && [ "$env_before" = "$(sha256sum < "$ENVF")" ] && grep -q '^FAILED=\[\]' "$T/dout"; then
    ok "an installed box: both units and the drop-in brought current, one reload, nothing enabled, the env file untouched"
  else bad "keeping an installed box current" "$(tr '\n' ' ' < "$T/dout") :: $(tr '\n' ' ' < "$T/dcalls")"; fi
  sum_before="$(cat "$UD/memory-settle.service" "$UD/memory-settle.timer" "$UD/memory-settle.service.d/local-mode.conf" | sha256sum)"
  : > "$T/dcalls"; run_deploy_fn
  if grep -q '^OK memory-settle units already current' "$T/dout" && ! grep -q daemon-reload "$T/dcalls" && no_enable \
     && [ "$sum_before" = "$(cat "$UD/memory-settle.service" "$UD/memory-settle.timer" "$UD/memory-settle.service.d/local-mode.conf" | sha256sum)" ]; then
    ok "a second run on an installed box changes nothing: no reload, nothing enabled"
  else bad "second run on an installed box is not idempotent" "$(tr '\n' ' ' < "$T/dout") :: $(tr '\n' ' ' < "$T/dcalls")"; fi

  # Only what is installed is kept: a box with the units but no drop-in never gets the drop-in.
  rm -rf "${UD:?}/memory-settle.service.d"; echo "# drift" >> "$UD/memory-settle.timer"
  : > "$T/dcalls"; run_deploy_fn
  if [ ! -e "$UD/memory-settle.service.d" ] && cmp -s "$SRC/memory-settle.timer" "$UD/memory-settle.timer" && no_enable; then
    ok "a drifted unit is re-copied, and a drop-in the rollout did not install is never added"
  else bad "the drop-in was added, or the drifted unit was not re-copied" "$(ls -la "$UD" 2>&1 | tr '\n' ' ')"; fi

  # While t3code.service awaits a reload, a deploy must not run one (it would arm the pending T3 version switch).
  echo "# drift" >> "$UD/memory-settle.timer"; echo yes > "$T/dneed"; : > "$T/dcalls"; run_deploy_fn
  if cmp -s "$SRC/memory-settle.timer" "$UD/memory-settle.timer" && ! grep -q "daemon-reload" "$T/dcalls" \
     && grep -q "^WARN t3code.service changed on disk" "$T/dout" && no_enable; then
    ok "re-copies a drifted unit but skips the reload while t3code.service awaits one"
  else bad "reload guard" "$(tr '\n' ' ' < "$T/dout") :: $(tr '\n' ' ' < "$T/dcalls")"; fi
  rm -f "$T/dneed"

  # A failed property read cannot rule out a pending T3 version switch.
  echo "# drift" >> "$UD/memory-settle.timer"; : > "$T/dcalls"; SYSTEMD_T3_QUERY_FAIL=1 run_deploy_fn
  if cmp -s "$SRC/memory-settle.timer" "$UD/memory-settle.timer" && ! grep -q 'systemctl --user daemon-reload' "$T/dcalls" \
     && grep -q '^WARN Could not check whether t3code.service needs a daemon-reload' "$T/dout" && no_enable; then
    ok "a failed T3 property read defers the reload and keeps the updated unit"
  else bad "failed T3 property read" "$(tr '\n' ' ' < "$T/dout") :: $(tr '\n' ' ' < "$T/dcalls")"; fi

  # A symlinked unit is the owner's (systemctl link): never written through or replaced.
  ln -sf "$T/nowhere.service" "$UD/memory-settle.service"
  : > "$T/dcalls"; run_deploy_fn
  [ -L "$UD/memory-settle.service" ] && [ ! -e "$T/nowhere.service" ] && no_enable \
    && ok "a symlinked unit is left alone, never written through" || bad "a symlinked unit was followed or replaced" "$(ls -l "$UD" 2>&1 | tr '\n' ' ')"

  # No systemd user manager after a change: a WARN, the files current, and never an aborted deploy.
  DH="$T/dhome5"; UD="$DH/.config/systemd/user"; mkdir -p "$UD"; printf '# old\n' > "$UD/memory-settle.timer"
  ( set -e; SYSTEMD_USER=0 run_deploy_fn ); [ $? -eq 0 ] && cont=yes || cont=no
  if [ "$cont" = yes ] && grep -q "^WARN No systemd user manager here" "$T/dout" && cmp -s "$SRC/memory-settle.timer" "$UD/memory-settle.timer" \
     && [ ! -e "$UD/memory-settle.service" ]; then
    ok "no systemd user manager: the installed unit is brought current with a WARN, nothing else is added"
  else bad "no-manager case (cont=$cont)" "$(tr '\n' ' ' < "$T/dout")"; fi

  # A copy that cannot be written is a [XX] line and a deploy failure, never a silent pass.
  DH="$T/dhome6"; UD="$DH/.config/systemd/user"; mkdir -p "$UD"; printf '# old\n' > "$UD/memory-settle.timer"; chmod 444 "$UD/memory-settle.timer"; chmod 555 "$UD"
  if [ "$(id -u)" != 0 ]; then
    ( set -e; run_deploy_fn ); [ $? -eq 0 ] && cont=yes || cont=no
    if [ "$cont" = yes ] && grep -q '^BAD Could not update' "$T/dout" && grep -q '^FAILED=\[ memory-settle\]' "$T/dout"; then
      ok "an installed unit that cannot be updated is reported and marks the deploy failed"
    else bad "unwritable unit (cont=$cont)" "$(tr '\n' ' ' < "$T/dout")"; fi
  else echo "SKIP: unwritable-unit case (root writes a read-only directory)"; fi
  chmod 755 "$UD"
fi

echo
echo "memory-settle-timer-test: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
