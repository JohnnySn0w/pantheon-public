"""Recovery precheck (T-6466): is it safe to start the documented manual recovery of an engine residual?

``python3 -m tools.germinate.engine.recovery_precheck --simulated-host-root DIR [--instance sim] (--run RUN_ID | --idle)``

The manual recovery (runbook, simulated tier) writes the postboot marker by hand and then rolls the residual run back (or
reconciles it). Doing that while anything else is live on the host would race it, so this READ-ONLY gate refuses unless all hold:

  * the host root is an initialised simulated host (sentinel present; it never initialises one), and the gates root, the
    instance directory and every component leaf are listable;
  * every component claim is absent or held by ``--run``; any other run id is a foreign claim; an unreadable or malformed
    claim refuses (fail closed);
  * the claim held by ``--run`` is the germination-engine claim (the residual run);
  * every component leaf's claim lock can be taken and dropped at once (a busy lock is a live holder: refuse);
  * the residual run's record is readable through the run store and its state is residual: HALTED (a bootstrap that halted
    before the marker) or ACTIVE / PENDING (a remove killed after the marker unlink).

``--idle`` (mutually exclusive with ``--run``; exactly one is required) is the gate for the NEXT operation once no run is in flight
(e.g. before the re-bootstrap that follows an R1 rollback): it passes only when NO component claim is held by anyone and every
component leaf's claim lock can be taken and dropped at once. It refuses with ``claim-held`` on any claim, ``held-lock`` on a busy
lock, ``claim-unreadable`` / ``unlistable`` / ``sim-root`` on unreadable state. It never looks at a run record or the marker, and is as
read-only as the ``--run`` mode. Output: ``{"ok": true, "mode": "idle", ...}``.

It NEVER calls ``require_postboot``: it runs exactly while the postboot condition (C3) is unmet. It reads state only through
the coordinator API and the run store's held-fd read; the one lock it takes is acquire-and-release. It writes nothing: no claim,
no run record, no marker, no file. Exit 0 and ``{"ok": true, ...}`` when safe; exit 1 and ``{"ok": false, "reason": ..., "detail": ...}``
on a refusal; exit 2 on a usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path

from tools.germinate.engine.backend import SENTINEL_BODY, SENTINEL_NAME, SimRootRefused, SimulatedHostBackend
from tools.germinate.engine.bootstrap import ENGINE_COMPONENT
from tools.germinate.engine.run_state import RunStore
from tools.germinate.planner_sandbox.admission import coordinator

#: Run states a residual can be in: a halted bootstrap (R1), or a remove killed mid-flight (E5).
RESIDUAL_STATES = frozenset({"HALTED", "ACTIVE", "PENDING"})
SCOPE = "system"


class Refusal(Exception):
    """A precheck refusal: a stable machine ``reason`` plus a human ``detail``."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def _sim_backend(root: Path) -> SimulatedHostBackend:
    """The simulated host at ``root``, only if it already carries its sentinel (the backend never initialises it here)."""

    try:
        resolved = Path(os.path.realpath(root))
        st = resolved.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise Refusal("sim-root", f"{resolved} is not a mode-0700 directory owned by this uid")
        if (resolved / SENTINEL_NAME).read_bytes() != SENTINEL_BODY:
            raise Refusal("sim-root", f"{resolved / SENTINEL_NAME} is not a simulated-host sentinel")
        return SimulatedHostBackend(resolved)
    except Refusal:
        raise
    except (OSError, SimRootRefused, ValueError) as exc:
        raise Refusal("sim-root", f"not an initialised simulated host: {exc}") from None


def _list(path: Path, what: str) -> list[str]:
    try:
        return sorted(os.listdir(path))
    except OSError as exc:
        raise Refusal("unlistable", f"{what} {path} is not listable: {exc}") from None


def _leaves(gates_root: Path, instance: str) -> list[str]:
    _list(gates_root, "gates root")
    instance_dir = gates_root / instance
    leaves = _list(instance_dir, "instance directory")
    for name in leaves:
        leaf = instance_dir / name
        try:
            mode = leaf.lstat().st_mode
        except OSError as exc:
            raise Refusal("unlistable", f"component leaf {leaf} is not readable: {exc}") from None
        if not stat.S_ISDIR(mode):
            raise Refusal("unlistable", f"{leaf} is not a component leaf directory")
        _list(leaf, "component leaf")
    return leaves


def _claims(gates_root: Path, instance: str, leaves: list[str], run_id: str) -> str:
    """Refuse on any foreign or unreadable claim; return the one component ``run_id`` holds."""

    held = []
    for component in leaves:
        try:
            claim = coordinator.read_claim(gates_root, instance, component)
        except Exception as exc:  # noqa: BLE001 -- PrimitiveUnavailable and anything else: unreadable is a refusal
            raise Refusal("claim-unreadable", f"{component}: {exc}") from None
        if claim is None:
            continue
        holder = claim.get("run_id")
        if holder != run_id:
            raise Refusal("foreign-claim", f"{component} is claimed by run {holder!r}, not {run_id}")
        held.append(component)
    if held != [ENGINE_COMPONENT]:
        raise Refusal("not-the-engine-claim", f"run {run_id} holds {held or 'no claim'}; expected exactly [{ENGINE_COMPONENT!r}]")
    return held[0]


def _locks(gates_root: Path, instance: str, leaves: list[str]) -> None:
    for component in leaves:
        try:
            with coordinator.claim_lock(gates_root, instance, component):
                pass  # acquire-and-release only
        except Exception as exc:  # noqa: BLE001 -- busy past the wait, or unopenable: a live holder or a broken leaf
            raise Refusal("held-lock", f"{component}: claim lock not takeable: {exc}") from None


def _record(backend: SimulatedHostBackend, instance: str, run_id: str) -> str:
    store = RunStore(backend.run_state_root(SCOPE))
    try:
        tup = store.find(run_id)
        if tup is None:
            raise Refusal("run-unreadable", f"no run {run_id} under the {SCOPE} run-state root")
        with store.open(tup) as handle:
            record = handle.read_record()
    except Refusal:
        raise
    except Exception as exc:  # noqa: BLE001 -- every unreadable record refuses
        raise Refusal("run-unreadable", f"run {run_id}: {exc}") from None
    want = {"instance": instance, "component": ENGINE_COMPONENT, "scope": SCOPE}
    if {k: record["tuple"][k] for k in want} != want:
        raise Refusal("run-not-the-engines", f"run {run_id} is {record['tuple']}, not the engine's {SCOPE} run")
    if record["state"] not in RESIDUAL_STATES:
        raise Refusal("run-not-residual", f"run {run_id} is {record['state']}; residual states are {sorted(RESIDUAL_STATES)}")
    return record["state"]


def check(host_root: Path, *, instance: str, run_id: str) -> dict:
    """The precheck. Returns the ok document or raises ``Refusal``. Read-only."""

    backend = _sim_backend(Path(host_root))
    leaves = _leaves(backend.gates_root, instance)
    component = _claims(backend.gates_root, instance, leaves, run_id)
    _locks(backend.gates_root, instance, leaves)
    state = _record(backend, instance, run_id)
    return {"ok": True, "instance": instance, "run_id": run_id, "component": component, "state": state, "leaves_checked": leaves}


def check_idle(host_root: Path, *, instance: str) -> dict:
    """The idle gate: no claim held by anyone and every claim lock takeable. Read-only; never reads the marker or a run record."""

    backend = _sim_backend(Path(host_root))
    leaves = _leaves(backend.gates_root, instance)
    for component in leaves:
        try:
            claim = coordinator.read_claim(backend.gates_root, instance, component)
        except Exception as exc:  # noqa: BLE001 -- unreadable is a refusal
            raise Refusal("claim-unreadable", f"{component}: {exc}") from None
        if claim is not None:
            raise Refusal("claim-held", f"{component} is claimed by run {claim.get('run_id')!r}")
    _locks(backend.gates_root, instance, leaves)
    return {"ok": True, "mode": "idle", "instance": instance, "leaves_checked": leaves}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="recovery_precheck", description=__doc__.split("\n")[0])
    parser.add_argument("--simulated-host-root", required=True, metavar="DIR")
    parser.add_argument("--instance", default="sim")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", metavar="RUN_ID")
    mode.add_argument("--idle", action="store_true", help="no run in flight: no claim held and every claim lock takeable")
    args = parser.parse_args(argv)
    try:
        if args.idle:
            result = check_idle(Path(args.simulated_host_root), instance=args.instance)
        else:
            result = check(Path(args.simulated_host_root), instance=args.instance, run_id=args.run)
    except Refusal as exc:
        sys.stdout.write(json.dumps({"ok": False, "reason": exc.reason, "detail": exc.detail}, sort_keys=True) + "\n")
        return 1
    sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
