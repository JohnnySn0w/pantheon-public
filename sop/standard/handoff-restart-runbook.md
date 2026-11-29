# Handoff-and-restart runbook

**Status:** Ratified 2026-05-10 (T-0197 #1 of 4; the operator msg_1220 — "green on both"). Authoritative for operator/HO citation.

This is the operator-facing surface for the `tools/handoff_and_restart.sh` wrapper — the structural mechanism for draining one HO session cleanly and bringing up a fresh one with state continuity. For the orthogonal cap-hit auto-resume mechanism (different trigger; different code path), see [`auto-resume-operator-runbook.md`](auto-resume-operator-runbook.md).

## When to use this

Three trigger shapes invoke this wrapper:

1. **Planned operator-fired restart.** Operator (the operator, Recovery) wants HO to drain + restart cleanly — typically before a scheduled config change, after a substantive deploy, or when HO's context has accumulated enough cruft that a fresh session would think more clearly. Manual invocation: resolve the seat's supervisor, unit and pane with `python3 tools/agent_role_map.py restart-target <persona>`, then pass them through. Every Telegram seat is on the control plane (T-5116), e.g. Orchestrator: `tools/handoff_and_restart.sh --supervisor control-plane --service pantheon-persona-consume@orchestrator.service --mode user --target-pane agent-telegram-bot:0`.

2. **Auto-restart-on-decay (T-0184 monitor).** Recovery's `context_fill_monitor` polls Orchestrator's transcript JSONL every 5min and fires `handoff_and_restart.sh` automatically when Orchestrator crosses 60% context-fill (with a 30min cooldown). Same wrapper, same pipeline; just operator-replaced-by-cron. Per-agent extension landed via T-0189: monitor templates exist for Orchestrator + Specialist (Recovery self-monitors with the cooldown pattern).

3. **Recovery from a wedged session** that didn't cap-hit but is otherwise stuck (long-running tool that won't terminate, MCP eviction with no clean recovery, etc.). Operator-fired with the same mechanics; the wrapper handles the wedge case the same way it handles a clean working session.

**Do NOT use this for** Max-window cap-hits. On control-plane seats the runtime controller owns them (`pantheon-runtime-controller@<persona>` records a `subscription_cap` cooldown and selects the next viable runtime); `tools/ho_resumer.py` is retired (T-5435).

## Procedure

Invocation contract (`tools/handoff_and_restart.sh --help` for full flag list):

```
tools/handoff_and_restart.sh \
  --supervisor <bespoke|control-plane> \  # control-plane for every Telegram seat (T-5116)
  --service <unit-name> \      # control-plane: pantheon-persona-consume@<persona>.service
  --mode <user|system> \       # systemctl scope
  --target-pane <pane>         # tmux pane, e.g. agent-telegram-bot:0
# `python3 tools/agent_role_map.py restart-target <persona>` prints all four.
```

The wrapper executes 7 steps (each is also the script's exit code on failure — `exit 4` = ACK timeout, `exit 7` = sentinel mismatch, etc.):

1. **Acquire flock** on `/tmp/handoff_and_restart.lock` (non-blocking; second concurrent fire bails immediately).
2. **Read pre-prompt mtime** of `HANDOFF.md` (default `/home/claude/HANDOFF.md`).
3. **Inject the prompt** into the target tmux pane. Default prompt asks HO to write a fresh HANDOFF.md + say "handoff written" and stop.
4. **Poll mtime until it changes** (HO ack-via-write — the structural witness, not a flag-file). Default ACK timeout: 600s (10min — wide enough for a substantive HANDOFF write).
5. **Restart.** `--supervisor control-plane`: tmux-kill the target pane's session (abort if it survives), then start the `pantheon-persona-consume@<persona>` unit so the runtime controller relaunches the seat. `bespoke` (legacy seats only): `systemctl restart <unit>`. **Never** `systemctl restart pantheon-runtime-controller@<persona>` as the cycle (T-3995 split-brain; `sop/remediation/control-plane-seat-dead-or-wedged.md` Path C).
6. **Liveness fast-fail.** Control-plane: poll runtime scope and session liveness (the consume unit is a oneshot, never `is-active`). Bespoke: poll `systemctl is-active`. Timeout default 60s.
7. **Capture target pane + grep for steady-state sentinel.** A three-way conjunction (T-0528): the prompt frame `(╭(─)+╮|(─){20,})` AND the `❯` cursor match, AND `DIALOG_EXCLUDE` does NOT (the confirm footers, plus the auto-mode startup prompt's option line since T-4646). All three must hold for steady-state.

**Post-step-7 kick (T-0172, default-on):** A canned directive is injected into the fresh pane to trigger first-turn action — read HANDOFF.md and continue the queued work. The operator is messaged only if something needs him, and only from a seat with a Telegram channel (no routine restart snapshots, 2026-11-03). Disable via `--no-kick`. Since T-4646 the kick refuses to paste or press Enter into a pane that is not at a composer (`send_keys_submit` exit 3) and does not re-fire; the restart then reports a failed kick.

## Common failure modes

- **ACK timeout (exit 4).** HO didn't write the handoff within 10min. Causes: (a) HO genuinely busy with a deep dispatch chain; (b) MCP or tool eviction silenced HO; (c) HO acknowledged but didn't actually write the file. Diagnostic: `tmux capture-pane -t <pane>` to see what HO is doing. Fix per cause: extend `--ack-timeout`; restart MCP; or just retry.

- **`systemctl restart` failed (exit 5/6).** Service unit broken — check `journalctl -u <unit> --since '5 min ago'`. Often: a misconfigured hook in `~/.claude/settings.json`, a missing dependency, or an environment-file path that disappeared. Fix the unit, re-run.

- **Sentinel mismatch (exit 7).** Restart succeeded but the fresh pane never reached the steady-state shape. Common causes: (a) Claude Code at a confirmation dialog (e.g., "trust this folder?"), or the footerless "Make auto mode your default permission mode?" startup prompt (answer **No** by hand, not Esc; a user-settings `permissions.defaultMode` pin is what arms it, see `bugs/claude-code-auto-mode-default-nudge-restart-kick-enter-accepts-yes.md`); (b) startup hook printing un-bordered output that shifts the prompt frame; (c) MCP eviction during startup. Diagnostic: capture the pane manually + visually inspect. Fix the underlying state, re-run from step 5.

- **HO mid-cycle when T-0184 monitor fires.** Auto-restart fires regardless of HO's current work; the in-progress dispatch chain is interrupted. The HANDOFF.md HO writes captures what was inflight, but a worker dispatch may need re-issuing in the fresh session. Fresh-HO reads the latest ledger entry first to confirm state.

- **Substrate-shift wedge.** If the systemd unit, the tmux pane, or the wrapper itself is fundamentally broken (e.g., post-OS-upgrade config drift, stale lockfile, tmux server died), the wrapper can't recover. **Escape hatch:** Recovery (or the operator) follows `sop/remediation/control-plane-seat-dead-or-wedged.md` (Path C: let the controller relaunch; never restart the controller unit or a retired bespoke unit), and the fresh HO reads HANDOFF.md cold from disk on session start (the auto-load hook handles this). The wrapper is the smooth path; the manual path is the fallback.

## Boundary

- **Cap-hit handling** (separate mechanism): the runtime controller (`pantheon-runtime-controller@<persona>`) records the cooldown and swaps runtimes; `ho_resumer.py` and its timer are retired (T-5435). History: [`auto-resume-operator-runbook.md`](auto-resume-operator-runbook.md).
- **Agent-initiated self-restart.** Originally "no such mechanism" — superseded 2026-05-21: an agent CAN now restart its own session on demand and land the kick, via a detached `systemd-run --user` transient unit that survives its own death. See [`agent-self-restart-with-kick.md`](agent-self-restart-with-kick.md). (External triggers — operator, cron, systemd — remain the other restart sources.)
- **Cross-instance ops discipline** (when Recovery is acting cross-account on Orchestrator or Specialist): see [`cross-account-ops-discipline.md`](cross-account-ops-discipline.md) once authored (T-0197 #3).
- **Subagent dispatch resumption** (figuring out whether to re-issue a worker dispatch interrupted by restart): not in scope; HO judges per-cycle from the ledger entry + dispatch transcript.

## Cross-references

- **Source / scripts:** `tools/handoff_and_restart.sh` (the wrapper — primary source; `--help` for full flag list); `tools/context_fill_monitor.py` (T-0184 — fires this wrapper on context decay); systemd unit templates per T-0189 (per-agent monitors).
- **Principles + directives:** P1 (architecture over policy — the wrapper exists to replace ~5min of manual broker dance per restart with one structural command); D1 (the operator's bandwidth — the load-bearing why); D8 (HO self-discipline — fresh-HO reads latest ledger entry post-restart per the discipline).
- **CLAUDE.md sections:** §Cap-hits on the control plane (ho_resumer retired; the runtime controller owns cap-hits, which defines the boundary against which this runbook sits); §Recovery context (Recovery's role in restart-firing); §Auto-restart-on-decay (T-0184 LIVE rule pinned at HO-level).
- **ADRs:** ORG-009 (kino PWA — long-term home for some operator triggers; some restart shapes will eventually surface there).
- **Tickets:** T-0008 (the wrapper's original deliverable, 2026-04-XX); T-0172 (post-step-7 kick + sentinel-regex tightening — currently retargeted to Recovery); T-0184 (auto-restart-on-decay monitor — Orchestrator-target initial); T-0179 (multi-agent extension — Orchestrator + Recovery + Specialist); T-0189 (per-agent monitor systemd template); T-0197 (this SOP's authoring ticket).
- **Telegram refs:** msg_876 (T-0160 ratification of the standard-bucket extension scope); msg_1169 (autonomy expansion + work-indefinitely posture context — auto-restart-on-decay is what makes "work indefinitely" structurally safe); msg_1174 (work-indefinitely posture activation explicit).
