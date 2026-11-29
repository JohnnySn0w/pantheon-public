# Check the installed state before building standing infra: the repo is not the whole system

**Date authored:** 2026-11-24 (T-6557: promoted from a private memory pin that `bugs/` cited by name but no other seat could open)
**Author:** Orchestrator (Orchestrator)
**Status:** Authored (lessons/ is an Authored, non-ratifiable class per ORG-015)
**Re-evaluate when:** installed per-host units become visible to a repo-side search (an inventory or version control), which narrows this lesson to a pointer; or a third instance lands.

## Observation

Before building a watchdog, daemon, systemd unit or cron script, an agent searches the repo and tickets for prior art, finds nothing, and builds. But installed units are per-host and, by convention, not version-controlled: scripts live in `~/.local/bin/` and units in `~/.config/systemd/user/`. A repo grep cannot see them. The running system is the ground truth for "does this already exist" and for "is this deployed".

## Grounding

- **T-1885 (2026-07-27).** An implementer was dispatched to build a Python HTTP-liveness watchdog for `agent-monitor.service`. It duplicated a working bash watchdog for the same ticket, installed a week earlier (07-20): script at `~/.local/bin/agent-monitor-liveness.sh`, units in `~/.config/systemd/user/`. The implementer researched the `tools/systemd/` templates, the running service and the bug doc correctly and found nothing, because the prior implementation was installed-only. The 07-27 audit caught the two-timer overlap; nobody in the build chain did. The duplicate was retired under T-2070 (`lessons/2026-07-27-audit-findings-need-a-load-bearing-check.md` §Local evidence).
- **Deploy/cutover instance (T-2590, 2026-08-06):** `bugs/cutover-precondition-verifies-config-not-installed-units.md`. The precondition checked that Recovery's config resolved, but never that the consume units were installed on that account. The destructive step ran first and Recovery was down about 30s until rollback.

## Design implications

- Before building standing infra, the dispatcher runs the installed-state checks as pre-dispatch scope work and puts the results in the brief:
  - `systemctl --user list-timers --all | grep -i <thing>` and `systemctl --user list-units --all | grep -i <thing>`
  - `ls ~/.config/systemd/user/ ~/.local/bin/ | grep -i <thing>`
  - `grep -rl <thing> tickets/done/` (an installed script's header often names its ticket)
- This extends the "grep tickets/done + tools/ for landed prior art" rule (`pinned-rules/orchestrator.md` §Information-inflow bubble-up) with the installed-only blind spot: `tools/` and tickets are necessary, not sufficient.
- A cutover or deploy precondition is a deployment check (`systemctl --user cat <unit>` succeeds), not a config-resolution check, and it runs before any destructive step.

## Open questions

- Would a per-account inventory of installed units, readable from the repo side, retire this check, and who would keep it current?

## Cross-references

- `bugs/cutover-precondition-verifies-config-not-installed-units.md`: the deploy instance.
- `lessons/2026-07-27-audit-findings-need-a-load-bearing-check.md`: the audit that found the T-1885 duplicate.
- `lessons/2026-08-10-apply-recently-landed-adrs-when-authoring.md`: the prior-art precedent.
- `lessons/2026-07-23-proxy-vs-defining-surface-synthesis.md`: the repo is a proxy; the live host is the defining surface.
- Tickets: T-1885, T-2070, T-2590, T-6557.
