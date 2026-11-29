# Credential notification relay — disabled-first installation recipe (T-6504)

This recipe is an operator surface, not an activation. The repository service and timer
remain inert until an HO coordinates the proxy restart, a supervised first fire, and the
final timer enable. The relay runs as Orchestrator (`claude`), never as `pantheon-credproxy`, and
uses `usage_monitor`'s credential-proxy sender; it does not receive a Telegram bot token.

`REPO` is a clean pantheon-config checkout. `SHA` is the reviewed commit on `main`.
All installed bytes must be extracted with `git show "$SHA:<path>"`, not copied from a
working tree. The commands below are intentionally not run by this ticket.

## Preflight and backups (root)

Verify `SHA` is on `origin/main`, the proxy is healthy, and take the backups:

```sh
git -C "$REPO" merge-base --is-ancestor "$SHA" origin/main
systemctl is-active pantheon-credential-proxy.service
TS=$(date -u +%Y%m%dT%H%M%SZ)
install -d -m 0700 /root/t6504-$TS
cp -a /opt/pantheon-credential-proxy/credential_proxy.py \
  /etc/systemd/system/pantheon-credential-proxy.service /root/t6504-$TS/
```

Record `TS`; rollback uses that exact directory.

## Narrow spool access and reviewed bytes (root)

The existing clients group remains the socket boundary. A second group owns only the
value-free notification spool, so no other seat gains write access and Orchestrator gains no
read access to grants, requests, acquisitions, or AppRole material.

Pick exactly one branch.

**Fresh install.** The base proxy recipe (`tools/credential_proxy.install-recipe.md`) already
created the group, both memberships and the 2770 spool. This branch only checks them:

```sh
getent group pantheon-credproxy-notify | grep -q . || { echo "base install missing the notify group"; exit 1; }
id -nG claude | tr ' ' '\n' | grep -qx pantheon-credproxy-notify || exit 1
id -nG pantheon-credproxy | tr ' ' '\n' | grep -qx pantheon-credproxy-notify || exit 1
```

**Existing install migration.** The proxy was installed before this change, so the group does
not exist and the state directory is still 0700. Check for group bits BEFORE the directory
mode changes (`ls -la /var/lib/pantheon-credential-proxy`: every file must be 0600 or 0400,
none may carry group bits), then create the group, memberships and spool:

```sh
ls -la /var/lib/pantheon-credential-proxy
getent group pantheon-credproxy-notify >/dev/null || groupadd --system pantheon-credproxy-notify
usermod -aG pantheon-credproxy-notify claude
usermod -aG pantheon-credproxy-notify pantheon-credproxy
install -d -m 0710 -o pantheon-credproxy -g pantheon-credproxy-clients \
  /var/lib/pantheon-credential-proxy
install -d -m 2770 -o pantheon-credproxy -g pantheon-credproxy-notify \
  /var/lib/pantheon-credential-proxy/notify
```

For both branches, verify the spool mode AFTER the `install -d` above, never before it:

```sh
test "$(stat -c '%a %U:%G' /var/lib/pantheon-credential-proxy/notify)" = \
  "2770 pantheon-credproxy:pantheon-credproxy-notify"
```

Then install the reviewed bytes:

```sh
find /var/lib/pantheon-credential-proxy/notify -maxdepth 1 -type f -name '*.json' \
  -exec chown pantheon-credproxy:pantheon-credproxy-notify {} + \
  -exec chmod 0660 {} +
git -C "$REPO" show "$SHA:tools/credential_proxy.py" \
  | install -m 0755 -o root -g root /dev/stdin /opt/pantheon-credential-proxy/credential_proxy.py
install -d -m 0755 /etc/systemd/system/pantheon-credential-proxy.service.d
git -C "$REPO" show \
  "$SHA:tools/systemd/pantheon-credential-proxy.service.d/20-notify-relay.conf" \
  | install -m 0644 -o root -g root /dev/stdin \
      /etc/systemd/system/pantheon-credential-proxy.service.d/20-notify-relay.conf
```

The reviewed drop-in clears the original 0700 `ExecStartPre`, installs the spool as 2770,
sets `StateDirectoryMode=0710`, and adds only the dedicated supplementary group. Run
`systemd-analyze verify`, then restart the proxy once. Verify its data and admin
sockets retain their prior modes, every non-notify state file remains `0600`, the notify
directory is `2770 pantheon-credproxy:pantheon-credproxy-notify`, and a newly generated
dummy/no-secret notification is `0660` in that group. Before the proxy restart makes the
`0710` `StateDirectoryMode` live, run `ls -la /var/lib/pantheon-credential-proxy` and confirm no
file there carries group bits: everything must be 0600 or 0400, except `notify/`, which is
2770 `pantheon-credproxy:pantheon-credproxy-notify`. Do not enable the relay yet.

## OnFailure route preflight (as `claude`)

The relay service names `OnFailure=pantheon-unit-failure-alert@%n.service`. That template is
"Recovery-only today; install per account", so check it exists for the `claude` user and install it
from the reviewed bytes if not. Without it the one escalation silently goes nowhere.

```sh
systemctl --user cat pantheon-unit-failure-alert@.service >/dev/null 2>&1 \
  || ls ~/.config/systemd/user/pantheon-unit-failure-alert@.service >/dev/null 2>&1 \
  || {
    install -d -m 0755 ~/.config/systemd/user
    git -C "$REPO" show "$SHA:tools/systemd/pantheon-unit-failure-alert@.service" \
      > ~/.config/systemd/user/pantheon-unit-failure-alert@.service
    systemctl --user daemon-reload
  }
systemctl --user cat pantheon-unit-failure-alert@.service   # must now print the unit
```

Do not enable or start it; `OnFailure=` activates it.

## Install disabled and supervised first fire (as `claude` unless marked root)

```sh
install -d -m 0755 ~/.config/systemd/user
git -C "$REPO" show "$SHA:tools/systemd/pantheon-credential-notify-relay.service" \
  > ~/.config/systemd/user/pantheon-credential-notify-relay.service
git -C "$REPO" show "$SHA:tools/systemd/pantheon-credential-notify-relay.timer" \
  > ~/.config/systemd/user/pantheon-credential-notify-relay.timer
systemctl --user daemon-reload
systemctl --user is-enabled pantheon-credential-notify-relay.timer  # disabled
systemctl --user start pantheon-credential-notify-relay.service
systemctl --user show pantheon-credential-notify-relay.service -p Result -p ExecMainStatus
```

The supervised fire must consume all valid pending spool records, produce the expected
batched/urgent Telegram messages, leave no credential value in the journal, and finish
`Result=success`, `ExecMainStatus=0`. A no-op second fire must send nothing.

Then, still before the timer is enabled, prove the OnFailure route with a supervised forced
failure. Tell Recovery first, because this raises one real alert. `systemd-run` applies no `%`
specifier expansion to `-p` properties, so the instance name is spelled out (the alert instance
is the failed unit's full name, `t6504-onfailure-probe.service`):

```sh
if systemd-run --user --unit=t6504-onfailure-probe --wait --collect \
  -p OnFailure=pantheon-unit-failure-alert@t6504-onfailure-probe.service.service /bin/false; then
  echo "forced failure did not fail"; exit 1
fi
journalctl --user -u 'pantheon-unit-failure-alert@t6504-onfailure-probe.service.service' -n 20 --no-pager
```

`systemd-run` must exit non-zero, and the journal must show the alert unit ran for
`t6504-onfailure-probe.service`. Only after all of those checks may the HO run:

```sh
systemctl --user enable --now pantheon-credential-notify-relay.timer
```

The tool retries a failed send on the next fire. The second consecutive ineffective fire fails
once (the only escalation of the episode, via the unit's `OnFailure` route), then suppresses
sends. While suppressed it re-probes when new spool entries or new `notify_failed` audit rows arrive, or 60 minutes after the last
attempt; a successful re-probe ends the episode and notes "relay recovered after N min
suppressed". A failed re-probe exits 0 and does not escalate again. Other failures (corrupt
state, unreadable, missing or non-directory spool, unreadable audit, lock, quarantine, state write)
escalate once per condition, then log quietly. A condition is forgotten only after 3 consecutive
clean cycles, so a flapping fault does not re-page on every flip. Exception: if the state file
cannot be written at all, no marker can be remembered, so every fire exits 1 until an operator
repairs it; audit-derived notices are held (not repeated) and spool entries still deliver once
each. A corrupt state file is moved aside as
`state.json.corrupt-<ts>` and the audit tail restarts at end of file, so removing the state file
never replays history. A spool entry the relay cannot read, validate or render is renamed
`<name>.rejected` in the spool and reported once by name and reason. Accumulated `.rejected`
files are evidence: an operator reviews them, then deletes them.

## Rollback

Disable the user timer first. Restore the exact backed-up proxy code and unit, reload and
restart the proxy, then restore the state directory to `0700` only after moving any pending
spool JSON to a root-owned `0700` recovery directory. Remove the user units and relay state,
then remove both accounts from the relay group and delete the group.

```sh
systemctl --user disable --now pantheon-credential-notify-relay.timer
rm -f ~/.config/systemd/user/pantheon-credential-notify-relay.service \
  ~/.config/systemd/user/pantheon-credential-notify-relay.timer
systemctl --user daemon-reload
# root: remove /etc/systemd/system/pantheon-credential-proxy.service.d/20-notify-relay.conf
# root: restore /root/t6504-$TS/{credential_proxy.py,pantheon-credential-proxy.service}
# root: systemctl daemon-reload && systemctl restart pantheon-credential-proxy.service
# root: gpasswd -d claude pantheon-credproxy-notify
# root: gpasswd -d pantheon-credproxy pantheon-credproxy-notify
# root: groupdel pantheon-credproxy-notify
rm -rf ~/.local/state/pantheon/credential-notify-relay
```

Rollback never deletes an undelivered spool record. Archive or replay it before restoring
the private proxy-only directory mode.
