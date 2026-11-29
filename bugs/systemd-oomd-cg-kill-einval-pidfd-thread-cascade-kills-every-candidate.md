---
symptom: "one systemd-oomd trigger kills a process on EVERY candidate cgroup above threshold (a Claude pane on each seat account within ~1s), journal shows 'Failed to kill control group ..., ignoring: Invalid argument' and 'Failed to kill any cgroups based on swap: Invalid argument' even though the kills landed"
fix: "never give oomd a kill target that pools several accounts (user.slice stays auto). Shed with a single-process killer instead (Pantheon now uses pantheon-oom-killer, ORG-104; T-5157's interim was a per-account user-.slice.d pressure kill plus earlyoom). Pool accounts under an oomd kill only on a systemd build carrying the upstream 'Don't use pidfds for pids from cgroup.threads' fix."
domain: systemd
---

## Symptom

With `ManagedOOMSwap=kill` (or a pressure kill) set on `user.slice`, one oomd trigger kills a Claude pane on every seat account at once. Seen twice on 2026-10-18: at 21:04:37Z it hit six seat accounts (claude, agent-specialist, agent-recovery, codex, agent_sub1, agent_sub2); at 22:34:39Z it logged "killed some process(es)" on four scopes (orchestrator, specialist, recovery, mason) within one second, then `Failed to kill any cgroups based on swap: Invalid argument`. Recovery's user manager logged `Failed to kill control group ..., ignoring: Invalid argument`. The processes did die; oomd still recorded each kill as a failure.

## Cause

Seen on systemd **255.4-1ubuntu8.18** (newest build for Ubuntu noble as of 2026-11) with kernel **6.8**:

1. `cg_kill` sends SIGKILL to the cgroup's processes, then makes a `cgroup.threads` pass that calls `pidfd_open()` on every TID. On this kernel `pidfd_open()` on a **non-leader thread ID** returns `EINVAL` (26 of 32 TIDs in a recovery pane). `cg_kill_recursive` returns that error **after** the signals were already sent: the kill landed, but the call reports failure.
2. In upstream v255 `src/oom/oomd-util.c`, both oomd kill loops (`oomd_kill_by_swap_usage` and the pressure path) record any negative return other than `-ENOMEM` and **continue to the next candidate**.
3. Result: one false failure per candidate, so every cgroup above threshold gets killed. With `user.slice` as the target, the candidates are every seat's scopes, so the blast radius is the whole fleet.

The upstream fix ("Don't use pidfds for pids from cgroup.threads") is not in noble's systemd.

## Fix

You cannot patch oomd's loop, so never give oomd a kill target that pools several accounts.

- **Surgical fix (T-5157, #1056, `5b14f1bfc`, deployed 2026-10-18 23:18Z):** set `user.slice` `ManagedOOMSwap`/`ManagedOOMMemoryPressure` to `auto` and use a root-owned `/etc/systemd/system/user-.slice.d/` drop-in for a per-account pressure kill (blast radius one account). Back it with `earlyoom`, which kills one process with `kill(2)` and never calls `cg_kill`.
- **Current Pantheon state (superseded by ORG-104 / T-5227 after the 2026-10-19 global OOM):** `pantheon-oom-killer.service` (`tools/oom/install.sh`) is the shedder. The installer disabled earlyoom and moved the Pantheon oomd drop-ins aside, so `systemd-oomd` runs with no Pantheon kill policy. Because no oomd kill target exists now, this bug cannot fire here. It comes back only if someone re-adds an oomd kill target that covers more than one account.
- Design note with the superseded parts bannered: `notes/2026-09-01-systemd-oomd-fleet-shed-design.md`.

Before you re-add **any** oomd kill target, and after any `systemd` upgrade, run the repro below. `OK` means the kernel side is fixed. Even then, confirm the installed systemd carries the upstream fix ("Don't use pidfds for pids from cgroup.threads") before you pool accounts under one target.

## Keywords

oomd, systemd-oomd, cg_kill, pidfd_open, EINVAL, cgroup.threads, ManagedOOMSwap, ManagedOOMMemoryPressure, user.slice, cascade, noble, systemd 255

## Verification

Kernel side, re-runnable as any user (re-checked 2026-11-12 on 6.8.0-149-generic: `Invalid argument`):

```
python3 -c "import os,threading,time; t=threading.Thread(target=time.sleep,args=(2,)); t.start(); time.sleep(0.2)
try: os.pidfd_open(t.native_id); print('OK: bug absent')
except OSError as e: print('pidfd_open on non-leader TID ->', e.strerror)"
```

Live state (2026-11-12): `systemctl show user.slice -p ManagedOOMSwap -p ManagedOOMMemoryPressure` prints `auto` for both, and `ls /etc/systemd/system/user-.slice.d/` is absent. `systemctl is-active pantheon-oom-killer` prints `active`, and earlyoom is disabled. Installed version: `dpkg -l systemd` gives `255.4-1ubuntu8.18`.

Field evidence: the T-5157 transition log has the 10-18 journal lines, the source read of v255 `oomd-util.c`, and the 26/32 TID measurement.
