#!/usr/bin/env bash
# Reversible lifecycle for the dedicated echo-demo-app update origin (T-6019).
# This script manages the local backend and the persistent services.conf line. It deliberately
# never invokes Tailscale; deployment.json carries the future operator commands.
set -euo pipefail

usage() {
  echo "usage: $0 {install|configure|check|update|remove}" >&2
  exit 2
}

[ "$#" -eq 1 ] || usage
COMMAND="$1"
case "$COMMAND" in install|configure|check|update|remove) ;; *) usage ;; esac

ROOT="${ECHO_UPDATES_INSTALL_ROOT:-}"
SYSTEMCTL="${ECHO_UPDATES_SYSTEMCTL:-/usr/bin/systemctl}"
SS="${ECHO_UPDATES_SS:-/usr/bin/ss}"
RESTORE_CP="${ECHO_UPDATES_RESTORE_CP:-/usr/bin/cp}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UID_NOW="${ECHO_UPDATES_TEST_UID:-$(id -u)}"

SERVER_SRC="$HERE/echo_updates_server.py"
UNIT_SRC="$HERE/echo-updates.service"
SERVER_DST=/usr/local/libexec/pantheon-echo-updates/echo_updates_server.py
UNIT_DST=/etc/systemd/system/echo-updates.service
CONF=/etc/tailscale/services.conf
STATE=/var/lib/pantheon/echo-updates-origin/install-state
STATE_DIR=/var/lib/pantheon/echo-updates-origin
FALLBACK='echo-recorder:/updates:/var/lib/pantheon/echo-updates'
DEDICATED='echo-updates:8457'
UNIT=echo-updates.service
URL=http://127.0.0.1:8457/latest.json

rooted() { printf '%s%s' "$ROOT" "$1"; }
fail() { echo "echo-updates install: $*" >&2; exit 1; }

if [ "$UID_NOW" -ne 0 ]; then
  fail "must run as root"
fi

line_count() {
  local needle="$1" file="$2"
  grep -Fxc -- "$needle" "$file" 2>/dev/null || true
}

require_fallback() {
  local conf
  conf="$(rooted "$CONF")"
  [ -s "$conf" ] || fail "$CONF is missing or empty"
  [ "$(line_count "$FALLBACK" "$conf")" -eq 1 ] \
    || fail "$CONF must contain exactly one preserved fallback line"
}

write_state() {
  local dir state tmp
  dir="$(rooted "$STATE_DIR")"
  state="$(rooted "$STATE")"
  mkdir -p "$dir"
  tmp="$(mktemp "$dir/install-state.XXXXXX")"
  {
    echo 'schema=1'
    echo "server_sha256=$(sha256sum "$SERVER_SRC" | awk '{print $1}')"
    echo "unit_sha256=$(sha256sum "$UNIT_SRC" | awk '{print $1}')"
  } > "$tmp"
  chmod 0600 "$tmp"
  mv -f "$tmp" "$state"
}

probe_manifest() {
  if [ -n "${ECHO_UPDATES_PROBE:-}" ]; then
    "$ECHO_UPDATES_PROBE" "$URL"
  else
    /usr/bin/python3 -c \
      'import sys,urllib.request; r=urllib.request.urlopen(sys.argv[1], timeout=5); sys.exit(0 if r.status == 200 and r.read() else 1)' \
      "$URL"
  fi
}

runtime_ok() {
  "$SYSTEMCTL" is-active --quiet "$UNIT" && probe_manifest
}

listener_ok() {
  local listeners
  listeners="$($SS -H -ltn | awk '$4 ~ /:8457$/ {print $4}')"
  [ "$listeners" = '127.0.0.1:8457' ]
}

install_one() {
  local source="$1" destination="$2" mode="$3" full dir tmp
  full="$(rooted "$destination")"
  dir="$(dirname "$full")"
  mkdir -p "$dir"
  tmp="$(mktemp "$dir/.echo-updates.XXXXXX")"
  install -m "$mode" "$source" "$tmp"
  mv -f "$tmp" "$full"
}

backup_files() {
  BACKUP_DIR="$(mktemp -d)"
  SERVER_WAS=0
  UNIT_WAS=0
  if [ -e "$(rooted "$SERVER_DST")" ]; then
    cp -p "$(rooted "$SERVER_DST")" "$BACKUP_DIR/server"
    SERVER_WAS=1
  fi
  if [ -e "$(rooted "$UNIT_DST")" ]; then
    cp -p "$(rooted "$UNIT_DST")" "$BACKUP_DIR/unit"
    UNIT_WAS=1
  fi
}

restore_files() {
  if [ "$SERVER_WAS" -eq 1 ]; then
    mkdir -p "$(dirname "$(rooted "$SERVER_DST")")" || return 2
    "$RESTORE_CP" -p "$BACKUP_DIR/server" "$(rooted "$SERVER_DST")" || return 2
    cmp -s "$BACKUP_DIR/server" "$(rooted "$SERVER_DST")" || return 2
  else
    rm -f "$(rooted "$SERVER_DST")" || return 2
    [ ! -e "$(rooted "$SERVER_DST")" ] || return 2
  fi
  if [ "$UNIT_WAS" -eq 1 ]; then
    mkdir -p "$(dirname "$(rooted "$UNIT_DST")")" || return 2
    "$RESTORE_CP" -p "$BACKUP_DIR/unit" "$(rooted "$UNIT_DST")" || return 2
    cmp -s "$BACKUP_DIR/unit" "$(rooted "$UNIT_DST")" || return 2
  else
    rm -f "$(rooted "$UNIT_DST")" || return 2
    [ ! -e "$(rooted "$UNIT_DST")" ] || return 2
  fi
  "$SYSTEMCTL" daemon-reload || return 1
  if [ "$UNIT_WAS" -eq 1 ]; then
    "$SYSTEMCTL" restart "$UNIT" || return 1
    runtime_ok || return 1
  fi
  return 0
}

rollback_after_failure() {
  local reason="$1" restore_status
  if restore_files; then
    rm -rf "$BACKUP_DIR"
    if [ "$UNIT_WAS" -eq 1 ]; then
      fail "$reason; previous files restored and runtime recovered"
    fi
    fail "$reason; new files removed and inactive state recovered"
  else
    restore_status="$?"
  fi
  if [ "$restore_status" -eq 2 ]; then
    fail "$reason; restoration incomplete/runtime uncertain; backup retained at $BACKUP_DIR"
  fi
  rm -rf "$BACKUP_DIR"
  fail "$reason; files restored but runtime uncertain"
}

cleanup_failed_install() {
  local reason="$1"
  if ! "$SYSTEMCTL" disable --now "$UNIT"; then
    rm -rf "$BACKUP_DIR"
    fail "$reason; cleanup also failed, so installed files were left in place because the unit may still be running"
  fi
  rollback_after_failure "$reason"
}

deploy_files() {
  local action="$1"
  require_fallback
  if [ "$action" = install ] && [ ! -f "$(rooted "$STATE")" ] \
     && { [ -e "$(rooted "$SERVER_DST")" ] || [ -e "$(rooted "$UNIT_DST")" ]; }; then
    fail "unmanaged destination exists; refusing to overwrite"
  fi
  if [ "$action" = update ] && [ ! -f "$(rooted "$STATE")" ]; then
    fail "update requires prior managed install state"
  fi

  backup_files
  install_one "$SERVER_SRC" "$SERVER_DST" 0755
  install_one "$UNIT_SRC" "$UNIT_DST" 0644
  if ! "$SYSTEMCTL" daemon-reload; then
    rollback_after_failure "daemon-reload failed"
  fi
  if [ "$action" = install ]; then
    if ! "$SYSTEMCTL" enable --now "$UNIT"; then
      cleanup_failed_install "service activation failed"
    fi
  elif ! "$SYSTEMCTL" restart "$UNIT"; then
    rollback_after_failure "service restart failed"
  fi
  if ! runtime_ok; then
    if [ "$action" = install ]; then
      cleanup_failed_install "service is inactive or latest.json is unavailable"
    fi
    rollback_after_failure "service is inactive or latest.json is unavailable"
  fi
  write_state
  rm -rf "$BACKUP_DIR"
  echo "$action complete"
}

configure_mapping() {
  local conf count tmp
  require_fallback
  conf="$(rooted "$CONF")"
  count="$(line_count "$DEDICATED" "$conf")"
  [ "$count" -le 1 ] || fail "$CONF contains duplicate dedicated mappings"
  if [ "$count" -eq 0 ]; then
    tmp="$(mktemp "$(dirname "$conf")/.services.conf.XXXXXX")"
    cp -p "$conf" "$tmp"
    printf '%s\n' "$DEDICATED" >> "$tmp"
    mv -f "$tmp" "$conf"
  fi
  echo "configure complete"
}

check_all() {
  local conf
  require_fallback
  conf="$(rooted "$CONF")"
  [ -f "$(rooted "$STATE")" ] || fail "managed install state is missing"
  cmp -s "$SERVER_SRC" "$(rooted "$SERVER_DST")" || fail "installed server differs from repository source"
  cmp -s "$UNIT_SRC" "$(rooted "$UNIT_DST")" || fail "installed unit differs from repository source"
  [ "$(line_count "$DEDICATED" "$conf")" -eq 1 ] || fail "dedicated persistence mapping is not unique"
  runtime_ok || fail "service is inactive or latest.json is unavailable"
  listener_ok || fail "port 8457 is not bound exactly once to IPv4 loopback"
  echo "check complete"
}

remove_all() {
  local conf count tmp
  require_fallback
  conf="$(rooted "$CONF")"
  count="$(line_count "$DEDICATED" "$conf")"
  [ "$count" -le 1 ] || fail "$CONF contains duplicate dedicated mappings"
  if [ -e "$(rooted "$UNIT_DST")" ] || [ -e "$(rooted "$SERVER_DST")" ] \
     || [ -e "$(rooted "$STATE")" ]; then
    "$SYSTEMCTL" disable --now "$UNIT" || fail "could not disable and stop $UNIT"
  fi
  rm -f "$(rooted "$SERVER_DST")" "$(rooted "$UNIT_DST")"
  "$SYSTEMCTL" daemon-reload || fail "daemon-reload failed after removal"
  if [ "$count" -eq 1 ]; then
    tmp="$(mktemp "$(dirname "$conf")/.services.conf.XXXXXX")"
    awk -v line="$DEDICATED" '$0 != line { print }' "$conf" > "$tmp"
    chmod --reference="$conf" "$tmp"
    chown --reference="$conf" "$tmp"
    mv -f "$tmp" "$conf"
  fi
  [ "$(line_count "$FALLBACK" "$conf")" -eq 1 ] || fail "fallback was not preserved"
  rm -f "$(rooted "$STATE")"
  rmdir "$(rooted "$STATE_DIR")" 2>/dev/null || true
  rmdir "$(dirname "$(rooted "$SERVER_DST")")" 2>/dev/null || true
  echo "remove complete"
}

case "$COMMAND" in
  install) deploy_files install ;;
  configure) configure_mapping ;;
  check) check_all ;;
  update) deploy_files update ;;
  remove) remove_all ;;
esac
