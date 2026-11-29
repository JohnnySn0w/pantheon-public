"""Read-only observation and blocker views for the simulated germination-engine handler."""

from __future__ import annotations

import datetime as _dt
import os
import stat

from tools.germinate.components.germination_engine_model import (
    NAME,
    _BLOCKING_CAP,
    _PROBLEM_STATES,
    _RUNS_CAP,
)
from tools.germinate.engine.run_state import RunStore
from tools.germinate.planner_sandbox.admission import coordinator as _coordinator


def run_state_modes(root, cap):
    """The real on-disk run-state tree's modes, aggregated; lstat only, no follow, no chmod. Never raises."""

    facts = {"root": {"exists": False, "mode": None, "uid": None}, "expected_uid": os.getuid(), "dirs": {}, "files": {},
             "other": [], "foreign_uid": {"count": 0, "first": None}, "truncated": False, "error": None}
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return facts
    except OSError as exc:
        facts["error"] = type(exc).__name__
        return facts
    facts["root"] = {"exists": True, "mode": oct(stat.S_IMODE(st.st_mode)) if stat.S_ISDIR(st.st_mode) else "not-a-directory", "uid": st.st_uid}
    if st.st_uid != facts["expected_uid"]:
        facts["foreign_uid"] = {"count": 1, "first": "."}
    seen, stack = 0, [(str(root), "")]
    try:
        while stack:
            path, rel = stack.pop()
            with os.scandir(path) as it:
                entries = sorted(it, key=lambda e: e.name)
            for entry in reversed(entries):
                seen += 1
                if seen > cap:
                    facts["truncated"] = True
                    return facts
                erel = f"{rel}/{entry.name}" if rel else entry.name
                est = entry.stat(follow_symlinks=False)
                kind = "dirs" if stat.S_ISDIR(est.st_mode) else "files" if stat.S_ISREG(est.st_mode) else None
                if kind is None:
                    if len(facts["other"]) < 8:
                        facts["other"].append(erel)
                    continue
                bucket = facts[kind].setdefault(oct(stat.S_IMODE(est.st_mode)), {"count": 0, "first": erel})
                bucket["count"] += 1
                if est.st_uid != facts["expected_uid"]:
                    facts["foreign_uid"]["count"] += 1
                    facts["foreign_uid"]["first"] = facts["foreign_uid"]["first"] or erel
                if kind == "dirs":
                    stack.append((entry.path, erel))
    except OSError as exc:
        facts["error"] = type(exc).__name__
    return facts


class ObservationMixin:
    def _live_locks(self, boot_id):
        locks = self._locks
        if locks is None or boot_id is None or locks["boot_id"] != boot_id:
            return None
        return {"dir": locks["dir"], "components": sorted(locks["components"])}

    def _engine_runs(self, backend):
        """READ-ONLY view of the engine's own system-scope runs (T3: GE-9..GE-12). Never raises.

        Returns (runs, unreadable_runs, run_store_error, bootstrap_digest, bootstrap_digest_error). Each record is read
        through the store's fd-held ``read_record`` (mode, owner and tuple checked); nothing is written or chmod-ed."""

        try:
            store = RunStore(backend.run_state_root("system"), uid=os.getuid())
            tuples = [t for t in store.all_tuples() if t.component == NAME]
        except Exception as exc:  # noqa: BLE001 -- an unlistable store is a fact, reported by class name
            return [], [], type(exc).__name__, None, None
        runs, unreadable = [], []
        for tup in tuples:
            try:
                with store.open(tup) as handle:
                    record = handle.read_record()
                runs.append({"run_id": tup.run_id, "leg": tup.leg, "state": record["state"], "updated_at": record["updated_at"]})
            except Exception:  # noqa: BLE001 -- one unreadable record never hides the others; it is named in unreadable_runs
                unreadable.append(tup.run_id)
        satisfied = sorted(r["run_id"] for r in runs if r["leg"] == "install" and r["state"] == "SATISFIED")
        digest, digest_error = None, None
        if satisfied:
            tup = next(t for t in tuples if t.run_id == satisfied[-1])
            try:
                with store.open(tup) as handle:
                    value = handle.read_plan().get("op_registry_digest")
                digest = value if isinstance(value, str) and value else None
                digest_error = None if digest else "plan.json has no op_registry_digest"
            except Exception as exc:  # noqa: BLE001 -- read_plan raises the authority layer's own error types; named, never a pass
                digest_error = type(exc).__name__
        runs.sort(key=lambda r: r["run_id"])
        problem = [r for r in runs if r["state"] in _PROBLEM_STATES]
        rest = [r for r in runs if r["state"] not in _PROBLEM_STATES][-_RUNS_CAP:]
        return sorted(problem + rest, key=lambda r: r["run_id"]), sorted(unreadable), None, digest, digest_error

    def _holds(self, backend):
        """READ-ONLY D-Y view (T4, T5): ``(component_holds, rollback_incomplete, error, others)``. Never raises, never writes.

        A claim is any component-gate claim readable via ``coordinator.read_claim`` under the gates root except the engine's own; an unreadable
        or malformed claim counts as a hold (fail closed). A rollback_incomplete run is any ROLLBACK_INCOMPLETE run in
        the system or a seat run store that is not fenced by ``superseded_by`` (mirrors the executor's own reading).

        ``others`` (T5) is the remove blocker view over every OTHER component's runs: for each run-state tuple
        (instance, component, scope) the LATEST run, ordered by the store-minted monotonic ULID run_id (the run dir name; ORG-080 §4); never by a record-body field such as created_at (Recovery D15 condition 2026-11-10).
        The key is the dir name, validated by ``validate_ulid`` when the tuple is read from the path; ``read_record`` then refuses a
        record whose body ``tuple`` disagrees with that path (run_state.validate_record, a tampering signal), and that refusal lands in
        ``errors`` (an unreadable record is a hold). ``blocking`` lists those whose latest run is not a SATISFIED remove plus
        every orphan run directory (state ``orphan``). It is capped; ``blocking_count`` is the true total."""

        holds, stuck, errors = [], [], []
        latest, orphans = {}, []
        gates_root = backend.gates_root
        try:
            instances = sorted(e.name for e in os.scandir(gates_root) if e.is_dir(follow_symlinks=False)) if gates_root.is_dir() else []
        except OSError as exc:
            instances = []
            errors.append(f"gates root unlistable: {type(exc).__name__}")
        for instance in instances:
            try:
                leaves = sorted(e.name for e in os.scandir(gates_root / instance) if e.name != NAME and not e.is_file(follow_symlinks=False))
            except OSError as exc:
                errors.append(f"gates instance {instance} unlistable: {type(exc).__name__}")
                continue
            for leaf in leaves:
                try:
                    claim = _coordinator.read_claim(gates_root, instance, leaf) if (gates_root / instance / leaf).is_dir() else None
                except Exception:  # noqa: BLE001 -- unreadable or malformed is a hold, never "no claim"
                    holds.append({"component": leaf, "run_id": None, "unreadable": True})
                    continue
                if claim is not None:
                    run_id = claim.get("run_id")
                    holds.append({"component": leaf, "run_id": run_id if isinstance(run_id, str) else None, "unreadable": False})
        scopes = ["system"]
        seat_state = backend.root / "seat-state"
        try:
            scopes += sorted(e.name for e in os.scandir(seat_state) if e.is_dir(follow_symlinks=False)) if seat_state.is_dir() else []
        except OSError as exc:
            errors.append(f"seat-state unlistable: {type(exc).__name__}")
        for scope in scopes:
            try:
                store = RunStore(backend.run_state_root(scope), uid=os.getuid())
                tuples = store.all_tuples()
                orphans += [t for t in store.orphan_tuples() if t.component != NAME]
            except Exception as exc:  # noqa: BLE001 -- an unlistable store is a fact, named
                errors.append(f"run store {scope} unlistable: {type(exc).__name__}")
                continue
            for tup in tuples:
                try:
                    with store.open(tup) as handle:
                        record = handle.read_record()
                except Exception:  # noqa: BLE001 -- an unreadable record might be a stuck run: fail closed
                    errors.append(f"run record {tup.run_id} unreadable")
                    continue
                marker = record.get("rollback_incomplete")
                if record.get("state") == "ROLLBACK_INCOMPLETE" and not (isinstance(marker, dict) and "superseded_by" in marker):
                    stuck.append({"component": tup.component, "run_id": tup.run_id, "scope": tup.scope})
                if tup.component != NAME:  # the engine's own history is the tombstone, never a blocker
                    key = (tup.instance, tup.component, tup.scope)
                    order = tup.run_id  # the store-minted ULID (dir name); no record-body field takes part in the ordering
                    if key not in latest or order > latest[key][0]:
                        latest[key] = (order, {"component": tup.component, "scope": tup.scope, "instance": tup.instance,
                                               "run_id": tup.run_id, "leg": tup.leg, "state": record["state"]})
        holds.sort(key=lambda h: (h["component"], h["run_id"] or ""))
        stuck.sort(key=lambda r: r["run_id"])
        blocking = [run for _order, run in latest.values() if not (run["leg"] == "remove" and run["state"] == "SATISFIED")]
        blocking += [{"component": t.component, "scope": t.scope, "instance": t.instance, "run_id": t.run_id, "leg": t.leg, "state": "orphan"}
                     for t in orphans]
        blocking.sort(key=lambda r: (r["component"], r["scope"], r["instance"], r["run_id"]))
        others = {"blocking": blocking[:_BLOCKING_CAP], "blocking_count": len(blocking), "cleared_count": len(latest) - (len(blocking) - len(orphans))}
        return holds, stuck, ("; ".join(errors) if errors else None), others

    def observe(self, component, scope):
        boot_id = self._boot_id()
        runs, unreadable, store_error, boot_digest, boot_digest_error = [], [], None, None, None
        modes = None
        holds, stuck, holds_error = [], [], "handler not bound"
        others = {"blocking": [], "blocking_count": 0, "cleared_count": 0}
        try:
            backend = self._bound()
            holds, stuck, holds_error, others = self._holds(backend)
            runs, unreadable, store_error, boot_digest, boot_digest_error = self._engine_runs(backend)
            modes = self._run_state_modes(backend.run_state_root("system"))
        except Exception as exc:  # noqa: BLE001 -- observe never raises; the evaluators read a missing fact as degraded
            store_error = type(exc).__name__
        return {
            "boot_id": boot_id,
            "locks": self._live_locks(boot_id),
            "gates_tree": self._gates_tree,
            "gates_subtrees": {name: sorted(sub["components"]) for name, sub in sorted(self._subtrees.items())},
            "gates_subtree_instances": {name: sub["instance"] for name, sub in sorted(self._subtrees.items())},
            "config": self._config,
            "marker": self._marker_state(boot_id),
            "observed_at": self._clock().astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "engine_runs": runs,
            "unreadable_runs": unreadable,
            "run_store_error": store_error,
            "loaded_op_registry_digest": getattr(self._backend, "loaded_op_registry_digest", None),
            "bootstrap_op_registry_digest": boot_digest,
            "bootstrap_op_registry_digest_error": boot_digest_error,
            "run_state_modes": modes,
            "revision": self._revision,
            "component_holds": holds,
            "rollback_incomplete": stuck,
            "holds_error": holds_error,
            "other_runs_blocking": others["blocking"],
            "other_runs_blocking_count": others["blocking_count"],
            "other_runs_cleared_count": others["cleared_count"],
        }
