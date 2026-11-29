#!/usr/bin/env bash
# install.sh — install the Pantheon early-OOM killer (T-5227 / ORG-104). Root only. Idempotent.
#
# ORDER IS THE SAFETY PROPERTY: the box must never be left without OOM handling.
#   1. record prior state (earlyoom unit states, the oomd drop-ins) — written once
#   2. install the killer + unit, start it, VERIFY it (active + a root --dry-run exits 0)
#      -> on failure abort here with earlyoom and the oomd drop-ins UNTOUCHED
#   3. only then disable earlyoom, move the pantheon systemd-oomd drop-ins aside, and
#      try-restart systemd-oomd (the oomd SERVICE stays running, with no pantheon policy)
#
# Usage: install.sh [--dry-run]     (--dry-run prints every action and changes nothing)
#
# Test hooks (never needed in production): OOM_INSTALL_ROOT prefixes every filesystem path,
# OOM_TEST_UID overrides the uid used by the root check, OOM_PYTHON picks the interpreter,
# OOM_VERIFY_SLEEP sets the settle delay.
set -euo pipefail

DRY=0
case "${1:-}" in
  --dry-run) DRY=1 ;;
  "") ;;
  -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
  *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

ROOT="${OOM_INSTALL_ROOT:-}"
PY="${OOM_PYTHON:-python3}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKUP="$ROOT/var/lib/pantheon/oom/install-backup"
BIN="$ROOT/usr/local/sbin/pantheon_oom_killer.py"
UNIT=pantheon-oom-killer.service

# Existing drop-ins this installer neutralizes (backed up, then removed). Extend here.
NEUTRALIZE=(
  /etc/systemd/oomd.conf.d/50-pantheon.conf
  /etc/systemd/system/user.slice.d/50-pantheon-oomd.conf
  /etc/systemd/system/user-.slice.d/50-pantheon-oomd.conf
)
# Files this installer adds: "<source relative to tools/oom>|<destination>|<mode>".
# Recovery's rule-3 drop-ins are added here (and to REMOVE in uninstall.sh).
INSTALL=(
  "pantheon_oom_killer.py|/usr/local/sbin/pantheon_oom_killer.py|0755"
  "pantheon-oom-killer.service|/etc/systemd/system/pantheon-oom-killer.service|0644"
)

if [ "${OOM_TEST_UID:-$(id -u)}" -ne 0 ]; then
  if [ "$DRY" -eq 0 ]; then
    echo "install.sh: must run as root (use --dry-run to preview)" >&2
    exit 1
  fi
  echo "# dry-run as non-root: nothing below is executed"
fi

run() { echo "+ $*"; if [ "$DRY" -eq 0 ]; then "$@"; fi; }
bname() { echo "$1" | tr '/' '%'; }

# --- 1. record prior state (once) --------------------------------------------------------
if [ -f "$BACKUP/state" ]; then
  echo "# prior-state backup already present ($BACKUP/state); keeping it"
else
  run mkdir -p "$BACKUP"
  EO_ENABLED=unknown
  EO_ACTIVE=unknown
  if [ "$DRY" -eq 0 ]; then
    EO_ENABLED="$(systemctl is-enabled earlyoom 2>/dev/null || true)"
    EO_ACTIVE="$(systemctl is-active earlyoom 2>/dev/null || true)"
  fi
  echo "+ record prior state: earlyoom enabled=${EO_ENABLED:-unknown} active=${EO_ACTIVE:-unknown}"
  if [ "$DRY" -eq 0 ]; then
    printf 'earlyoom_enabled=%s\nearlyoom_active=%s\n' "${EO_ENABLED:-unknown}" "${EO_ACTIVE:-unknown}" > "$BACKUP/state"
  fi
fi
for f in "${NEUTRALIZE[@]}"; do
  if [ -e "$ROOT$f" ] && [ ! -e "$BACKUP/$(bname "$f")" ]; then
    run cp -p "$ROOT$f" "$BACKUP/$(bname "$f")"
  fi
done

# --- 2. install, start, verify -------------------------------------------------------------
for spec in "${INSTALL[@]}"; do
  IFS='|' read -r src dst mode <<<"$spec"
  run install -D -m "$mode" "$HERE/$src" "$ROOT$dst"
done
run systemctl daemon-reload
run systemctl enable "$UNIT"
# T-5231: restart, not `enable --now`, so a re-run (the update leg) replaces an
# already-running killer's old code; on a first install it simply starts it.
run systemctl restart "$UNIT"

echo "+ verify: sleep ${OOM_VERIFY_SLEEP:-3}; systemctl is-active --quiet $UNIT; $PY $BIN --dry-run"
if [ "$DRY" -eq 0 ]; then
  sleep "${OOM_VERIFY_SLEEP:-3}"
  if ! systemctl is-active --quiet "$UNIT"; then
    echo "install.sh: $UNIT is not active after start; ABORTING with earlyoom and the oomd drop-ins untouched" >&2
    exit 1
  fi
  if ! "$PY" "$BIN" --dry-run >/dev/null; then
    echo "install.sh: killer --dry-run failed; ABORTING with earlyoom and the oomd drop-ins untouched" >&2
    exit 1
  fi
fi

# --- 3. only now retire the old layers -------------------------------------------------------
run systemctl disable --now earlyoom || echo "# earlyoom not installed or already disabled"
for f in "${NEUTRALIZE[@]}"; do
  if [ -e "$ROOT$f" ]; then
    run rm -f "$ROOT$f"
  else
    echo "# $f absent; nothing to move aside"
  fi
done
run systemctl daemon-reload
run systemctl try-restart systemd-oomd.service || echo "# systemd-oomd not restarted"

# --- 4. ORG-104 rule 3: system-orchestrator restart (sysorch_restart.py) ---------------------
# A failed install/check is reported loudly but NEVER rolls back the killer.
WARN=0
sysorch() {
  echo "+ $PY $HERE/sysorch_restart.py $*"
  if [ "$DRY" -eq 0 ]; then "$PY" "$HERE/sysorch_restart.py" "$@"; fi
}
if [ "$DRY" -eq 1 ]; then
  sysorch install
else
  sysorch install --apply || { echo "install.sh: WARNING sysorch_restart install failed (killer left in place)" >&2; WARN=1; }
fi
sysorch check || { echo "install.sh: WARNING sysorch_restart check FAILED (killer left in place)" >&2; WARN=1; }

# --- 5. T-6418: alert-only system-orchestrator watch (sysorch_watch.py) ---------------------
# Pages the operator when a system orchestrator stays down; never restarts anything. Best-effort:
# a failure here is reported but never rolls back the killer. Installed AFTER section 4 because
# the installed watch imports the installed pantheon_sysorch_restart.py.
WATCH_UNIT=pantheon-sysorch-watch.timer
for spec in "sysorch_watch.py|/usr/local/sbin/pantheon_sysorch_watch.py|0755" \
            "pantheon-sysorch-watch.service|/etc/systemd/system/pantheon-sysorch-watch.service|0644" \
            "pantheon-sysorch-watch.timer|/etc/systemd/system/pantheon-sysorch-watch.timer|0644"; do
  IFS='|' read -r src dst mode <<<"$spec"
  run install -D -m "$mode" "$HERE/$src" "$ROOT$dst" \
    || { echo "install.sh: WARNING installing $src failed (killer left in place)" >&2; WARN=1; }
done

run systemctl daemon-reload
run systemctl enable --now "$WATCH_UNIT" \
  || { echo "install.sh: WARNING enabling $WATCH_UNIT failed (killer left in place)" >&2; WARN=1; }
echo "+ verify: $PY $ROOT/usr/local/sbin/pantheon_sysorch_watch.py --dry-run"
if [ "$DRY" -eq 0 ]; then
  "$PY" "$ROOT/usr/local/sbin/pantheon_sysorch_watch.py" --dry-run >/dev/null \
    || { echo "install.sh: WARNING sysorch_watch --dry-run failed (killer left in place)" >&2; WARN=1; }
fi
if [ "$DRY" -eq 1 ]; then
  echo "+ (a daemon-reload in each system orchestrator's user manager, derived from sysorch_restart)"
else
  while read -r uid account; do
    [ -n "${account:-}" ] || continue
    run systemctl --user --machine="${account}@.host" daemon-reload \
      || { echo "install.sh: WARNING user-manager reload failed for $account (uid $uid)" >&2; WARN=1; }
  done < <("$PY" -c 'import sys; sys.path.insert(0, sys.argv[1]); import sysorch_restart as s; [print(x.uid, x.account) for x in s.system_orchestrators(s.load_instance())]' "$HERE" 2>/dev/null || true)
fi
# --- 6. T-6685: password-free OOM-hold release for system orchestrators --------------------
# the operator TG 13575: a hold must never need the operator. Installs the root release wrapper and a
# sudoers drop-in giving each system-orchestrator account (sysorch_restart) NOPASSWD on exactly
# that path. The drop-in is checked with `visudo -cf` before it lands (a bad sudoers file can
# lock out sudo). Best-effort: a failure here never rolls back the killer.
RELEASE_BIN=/usr/local/sbin/pantheon-oom-release
SUDOERS=/etc/sudoers.d/pantheon-oom-release
run install -D -m 0755 "$HERE/pantheon-oom-release" "$ROOT$RELEASE_BIN" \
  || { echo "install.sh: WARNING installing pantheon-oom-release failed (killer left in place)" >&2; WARN=1; }
if [ "$DRY" -eq 1 ]; then
  echo "+ (render $SUDOERS for each system orchestrator from sysorch_restart; visudo -cf; install -m 0440)"
  ACCOUNTS=dry-run-skip
else
ACCOUNTS="$("$PY" -c 'import sys; sys.path.insert(0, sys.argv[1]); import sysorch_restart as s; [print(x.uid, x.account) for x in s.system_orchestrators(s.load_instance())]' "$HERE" 2>/dev/null | awk '{print $2}' || true)"
fi
if [ "$ACCOUNTS" = dry-run-skip ]; then
  :
elif [ -z "$ACCOUNTS" ]; then
  echo "install.sh: WARNING no system-orchestrator accounts resolved; sudoers drop-in not written" >&2; WARN=1
else
  TMP_SUDOERS="$(mktemp)"
  {
    echo "# Managed by tools/oom/install.sh (T-6685, the operator TG 13575). Do not edit by hand."
    echo "# System orchestrators release ORG-104 OOM holds with no password prompt."
    for a in $ACCOUNTS; do
      if [[ "$a" =~ ^[a-z_][a-z0-9_-]*$ ]]; then
        echo "$a ALL=(root) NOPASSWD: $RELEASE_BIN"
      else
        echo "install.sh: WARNING skipping malformed account name in sudoers render" >&2
      fi
    done
  } > "$TMP_SUDOERS"
  echo "+ render $SUDOERS for: $(echo $ACCOUNTS)"
  if "${OOM_VISUDO:-visudo}" -cf "$TMP_SUDOERS" >/dev/null; then
    run install -D -m 0440 "$TMP_SUDOERS" "$ROOT$SUDOERS" \
      || { echo "install.sh: WARNING installing $SUDOERS failed (killer left in place)" >&2; WARN=1; }
  else
    echo "install.sh: WARNING rendered sudoers failed visudo -c; NOT installed" >&2; WARN=1
  fi
  rm -f "$TMP_SUDOERS"
fi

if [ "$WARN" -ne 0 ]; then echo "# done WITH WARNINGS (see above)"; exit 3; fi
echo "# done"
