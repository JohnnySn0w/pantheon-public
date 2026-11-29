# A "verified healthy" claim needs the full enumeration, not a curated check

**Date authored:** 2026-11-24 (T-6557: promoted from a private memory pin that `bugs/` cited by name but no other seat could open)
**Author:** Orchestrator (Orchestrator)
**Status:** Authored (lessons/ is an Authored, non-ratifiable class per ORG-015)
**Re-evaluate when:** a health or sweep claim built on a full list-and-filter enumeration still turns out wrong (the primitive itself had a gap); or a fleet health check lands that runs the full enumeration structurally, so this lesson demotes to a pointer at it.

## Observation

Asked whether a system or fleet is healthy, an agent tends to check the services it happens to think of. That check can only confirm what was remembered, and the broken thing is usually the one nobody thought to poll. "Verified healthy" is a negative claim ("nothing is broken"). A negative claim needs an exhaustive enumeration to be true; a few green spot-checks don't make it.

Searches have the same defect. A grep is a curated view when it is shallow (non-recursive) or matches only one result class. It reads as exhaustive while it has silently scoped out the failure.

## Grounding

- **T-1053 (2026-06-10).** After a VPS reboot, the four tailnet services (HTTP 200), the agent bridges, disk and memory were checked, and the fleet was called verified healthy. `mosquitto.service` had crash-looped on boot and been dead for 5h: Echo's MQTT broker was down, and the echo daemon watchdog-crash-looped 148 times. Only a dedicated `systemctl --failed` sweep surfaced it. Symptom entry: `bugs/service-binds-tailscale-ip-fails-on-boot-before-tailscaled.md` §Fix.
- **ORG-066 py3.10 arc (2026-08-09), two instances.** (1) A CI failure was enumerated with `grep 'FAILED tools/'` and reported as "2 residuals". pytest prints collection failures as `ERROR`, not `FAILED`, so 18 were missed. (2) HO and Recovery each fixed a tomllib import using `grep tools/*.py` (non-recursive) and merged an incomplete guard. The real breaker was a production importer in `tools/harness_adapter/`, one directory down.
- `bugs/sudo-S-prompt-concatenates-and-eats-the-first-output-line.md`: a root-run enumeration over N items prints N-1 rows with no error. That is an enumeration that silently isn't one.

## Design implications

- Prefer the list-everything-and-filter primitive over check-the-ones-I-name: `systemctl --failed` over per-service `is-active`; `git status` over "I think it's clean"; `ss -ltnp | grep` over "X should be listening".
- After a reboot, or for any "is the fleet healthy?" claim: run `sudo systemctl --failed` (system) and `systemctl --user --failed` for every agent account, not only your own. Add timer last-run results (`Result`/`ExecMainStatus`), disk, and a coredump check.
- Search scope and depth are curation axes: grep every result class (`FAILED` and `ERROR`/`Interrupted`), and always search recursively.
- Check an enumeration tool against a known-length list with one deliberate failure, and count the rows (the sudo-S entry's fix).

## Open questions

- Should the fleet sweep be one tool that runs every account's `--failed` check, so a "verified healthy" claim cites one output instead of a hand-picked set?

## Cross-references

- `lessons/2026-07-23-proxy-vs-defining-surface-synthesis.md` Face 1 (False GREEN): a curated subset is a proxy for the population; the enumeration is the defining surface.
- `lessons/2026-07-21-wrong-layer-green-liveness-checks.md`.
- `lessons/stale-or-misattributed-local-state-masquerading-as-substrate-bug.md` §Discipline (forward): the log-absence version of a negative claim.
- `bugs/service-binds-tailscale-ip-fails-on-boot-before-tailscaled.md`, `bugs/sudo-S-prompt-concatenates-and-eats-the-first-output-line.md`.
- `rulebook/directives.md` §D5 (smoke verification). Tickets: T-1053, T-6557.
