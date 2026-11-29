"""pantheon-config component planner (ORG-080 §2; T-5081, germination tranche GC).

An ADAPTER over tools/repo_reconciler.py, which it does not change. Every leg
runs the reconciler's own public planning call, ``RepoReconciler.reconcile_plan()``
(classification, action choice, refusal mapping, brokered-intent emission), with
the reconciler's seams injected:

* ``probe``: ``_ObservedProbe`` rebuilds each ``CheckoutObservation`` from
  ``request["observed"]``, which the executor-side handler's ``observe()``
  produced. The planner never runs git (the planner guard refuses subprocess).
* ``remote_resolver`` / ``health_probe``: the remote url and health result the
  handler observed.

The spec is the declarative ``checkouts/`` surface, read (never written) through
``checkout_spec.load_checkout_spec`` and narrowed to logical repo pantheon-config.

Returns typed operation data only. Reconciler refusals are plan refusals.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import fields
from pathlib import Path

from tools.checkout_spec import CheckoutSpec, load_checkout_spec
from tools.repo_reconciler import ACTION_CLONE, ACTION_FF_ADVANCE, CheckoutObservation, RepoReconciler

LOGICAL_REPO = "pantheon-config"
HANDLER = "pantheon-config-repo"
LOCAL_HANDLER = "pantheon-config-local"
HOOKS_PATH = ".githooks"
HOOK_NAMES = ("pre-commit", "commit-msg", "pre-push")  # the handlers module's tuple (pinned equal); only these decide hook health
STABLE_EVIDENCE = ("checkout_id", "origin", "hooks_path", "hook_modes")
CHECKOUTS_DIR = Path(__file__).resolve().parents[3] / "checkouts"
_OBS_FIELDS = tuple(f.name for f in fields(CheckoutObservation))


class PlanRefused(RuntimeError):
    """The reconciler (or the adapter's input checks) refuses this plan."""


def _probe_failure(raw):
    """The observation's probe failure (T-6765): None only when the key is present and None.

    A handler whose read-only git probe failed zeroes dirty/ahead/behind, so those facts read as converged.
    The failure is carried beside them; a missing or mistyped fact fails closed (never read as clean).
    Mirrored by the handlers module's ``_probe_failure_of`` (pinned equal by a test)."""

    if "probe_failure" not in raw:
        return "probe_failure fact missing or malformed"
    value = raw["probe_failure"]
    if value is None:
        return None
    return value if type(value) is str and value else "probe_failure fact missing or malformed"


class _ObservedProbe:
    """CheckoutProbe over the handler's observation data.

    ``last_probe_failure`` is the reconciler's own seam: set from the raw dict on every ``observe()``
    so ``reconcile_plan()`` classifies a failed probe as probe-failed and refuses, never as converged."""

    def __init__(self, checkouts):
        self._checkouts = checkouts
        self.last_probe_failure = None

    def observe(self, entry, remote_url):
        self.last_probe_failure = None
        raw = self._checkouts.get(entry.checkout_id)
        if raw is None:
            raise PlanRefused(f"no observation for checkout {entry.checkout_id!r}")
        obs = CheckoutObservation(**{name: raw[name] for name in _OBS_FIELDS})
        self.last_probe_failure = _probe_failure(raw)
        return obs


def _reconcile(request):
    observed = (request.get("observed") or {}).get(HANDLER)
    if not isinstance(observed, dict):
        raise PlanRefused(f"request carries no {HANDLER} observation")
    spec = CheckoutSpec({e.checkout_id: e for e in load_checkout_spec(CHECKOUTS_DIR).by_logical_repo(LOGICAL_REPO)})
    checkouts = observed.get("checkouts") or {}
    reconciler = RepoReconciler(
        spec,
        probe=_ObservedProbe(checkouts),
        remote_resolver=lambda _logical_repo: observed.get("remote_url") or "",
        health_probe=lambda entry: bool(checkouts.get(entry.checkout_id, {}).get("health_ok", False)),
    )
    return spec, checkouts, reconciler.reconcile_plan()


def _require_ok(plan):
    if not plan.ok:
        raise PlanRefused("repo_reconciler refuses: " + "; ".join(sorted(r.as_text() for r in plan.refusals())))


def _op(prefix, kind, entry, item, plan, precondition, desired, inverse):
    provenance = {
        "planner": "tools.repo_reconciler.RepoReconciler.reconcile_plan",
        "reconciler_state": item.state if item else "n/a",
        "reconciler_action": item.action if item else "n/a",
        "reconcile_report_sha256": hashlib.sha256(plan.to_report_bytes()).hexdigest(),
    }
    if item is not None and item.brokered_intent is not None:
        intent = item.brokered_intent
        provenance["brokered_intent"] = f"{intent.operation_family}:{intent.target_unit} (inert, never dispatched)"
    return {
        "operation_id": f"{prefix}-{entry.checkout_id}"[:64],
        "layer": 1,
        "kind": kind,
        "target": entry.checkout_id,
        "precondition": precondition,
        "desired": dict(desired, target_path=entry.target_path, update_policy=entry.update_policy),
        "inverse": inverse,
        "privilege": "seat",
        "owner": entry.target_account,
        "provenance": provenance,
        "crash_contract": "write-ahead-inverse-durable",
        "side_effect_free": False,
    }


def _advance_ops(request, from_rev, to_rev, *, leg):
    spec, checkouts, plan = _reconcile(request)
    _require_ok(plan)
    ops = []
    for item in sorted(plan.items, key=lambda i: i.checkout_id):
        entry = spec.checkouts[item.checkout_id]
        if item.action == ACTION_CLONE:
            raise PlanRefused(f"{item.checkout_id} is absent; the {leg} leg never clones (run install)")
        if item.action != ACTION_FF_ADVANCE:
            continue
        raw = checkouts[item.checkout_id]
        frm = raw["head_sha"] if from_rev is None else from_rev
        to = raw["desired_target"] if to_rev is None else to_rev
        if raw["head_sha"] != frm:
            raise PlanRefused(f"{item.checkout_id}: --from-rev {frm} is not the observed HEAD {raw['head_sha']}")
        if raw["desired_target"] != to:
            raise PlanRefused(f"{item.checkout_id}: --to-rev {to} is not the observed desired target {raw['desired_target']}")
        ops.append(
            _op("ff-advance", "repo.ff-advance", entry, item, plan, {"head": frm, "reconciler_state": item.state}, {"head": to}, {"head": frm})
        )
    return ops


def _local_observed(request):
    observed = (request.get("observed") or {}).get(LOCAL_HANDLER)
    if not isinstance(observed, dict):
        raise PlanRefused(f"request carries no {LOCAL_HANDLER} observation")
    return observed.get("checkouts") or {}


def _canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _hooks_op(entry, item, plan, prior="unset"):
    return _op(
        "hooks-activate", "repo.hooks-activate", entry, item, plan,
        {"hooks_path": prior}, {"hooks_path": HOOKS_PATH}, {"hooks_path": prior},
    )


def _attest_op(entry, item, plan, local, *, re_attest):
    stable = {k: local["evidence"][k] for k in STABLE_EVIDENCE}
    desired = {"evidence": _canon(stable), "observed_head": str(local["evidence"].get("observed_head")), "basis": "observed-legacy"}
    if re_attest:
        desired["re_attest"] = "true"
    prior = local.get("attestation")
    op = _op(
        "adopt-attest", "pantheon-config.adopt-attest", entry, item, plan,
        {"attestation": "present" if prior else "none"}, desired, {"attestation": _canon(prior) if prior else "none"},
    )
    op["provenance"]["basis"] = "observed-legacy"
    return op


def _plan_present_install(cid, entry, item, plan, raw, local):
    """A present checkout at install. Engine-installed ones plan nothing (drift is
    configure's and verify's); a hand-installed one is adopted by attestation when
    healthy, and refused when not (the hand-run tools/install_hooks.sh is the fix)."""

    if raw.get("installed_sha"):
        return []
    hooks_path = local.get("hooks_path")
    if hooks_path is not None and local.get("hooks_path_own") is not True:  # the handler resolved it; a missing fact fails closed
        raise PlanRefused(f"{cid}: hooksPath set to {hooks_path}; refusing to overwrite")
    if not local.get("hooks_active"):
        modes = local.get("hook_modes") or {}
        bad = sorted(n for n in HOOK_NAMES if n in modes and modes[n] != "exec")
        raise PlanRefused(
            f"{cid}: hand-installed checkout has inactive hooks (hooksPath {hooks_path}, not executable: {bad}); "
            "run tools/install_hooks.sh, then re-plan"
        )
    attested = local.get("attestation")
    if attested is None:
        return [_attest_op(entry, item, plan, local, re_attest=False)]
    if all(attested.get(k) == local["evidence"].get(k) for k in STABLE_EVIDENCE):
        return []
    return [_attest_op(entry, item, plan, local, re_attest=True)]


def plan_install(request):
    spec, checkouts, plan = _reconcile(request)
    _require_ok(plan)
    local_all = _local_observed(request)
    ops = []
    for item in sorted(plan.items, key=lambda i: i.checkout_id):
        cid = item.checkout_id
        entry = spec.checkouts[cid]
        if item.action == ACTION_CLONE:
            to = checkouts[cid]["desired_target"]
            ops.append(_op("clone", "repo.clone", entry, item, plan, {"exists": "false"}, {"head": to}, {"exists": "false"}))
            ops.append(_hooks_op(entry, item, plan))  # adjacent: the engine applies in list order, rolls back reversed
            continue
        local = local_all.get(cid)
        if local is None:
            raise PlanRefused(f"no {LOCAL_HANDLER} observation for checkout {cid!r}")
        ops.extend(_plan_present_install(cid, entry, item, plan, checkouts[cid], local))
    return ops


def _manifest_op(entry, item, plan, digest, prior):
    return _op(
        "manifest-attest", "pantheon-config.manifest-attest", entry, item, plan,
        {"attestation": prior, "manifest_digest": digest}, {"digest": digest}, {"attestation": prior},
    )


def _configure_hooks(cid, entry, item, plan, local):
    """Hooks convergence for an engine-recorded checkout. The only repair is the
    activation PR1 owns (hooksPath unset; an own absolute path is healthy and is never
    converged to the relative form); everything else is the hand-run
    tools/install_hooks.sh's, so it is refused, never guessed at."""

    hooks_path = local.get("hooks_path")
    if hooks_path is not None and local.get("hooks_path_own") is not True:
        raise PlanRefused(f"{cid}: hooksPath set to {hooks_path}; refusing to overwrite")
    modes = local.get("hook_modes") or {}
    missing = sorted(n for n in HOOK_NAMES if modes.get(n) == "missing")
    if missing:
        raise PlanRefused(f"{cid}: hooks missing: {missing}; run tools/install_hooks.sh, then re-plan")
    if hooks_path is None:
        return [_hooks_op(entry, item, plan, "unset")]
    noexec = sorted(n for n in HOOK_NAMES if n in modes and modes[n] != "exec")
    if noexec:
        raise PlanRefused(f"{cid}: hooks not executable under {hooks_path}: {noexec}; run tools/install_hooks.sh, then re-plan")
    return []


def _configure_manifest(cid, entry, item, plan, local):
    """Check-and-record the instance.yaml manifest: attest its digest when it is valid
    and the recorded one is absent or stale. Never plans a write to the manifest."""

    manifest = local.get("manifest")
    if manifest is None:
        raise PlanRefused(f"{cid}: no instance.yaml manifest observed; nothing to attest")
    if not manifest.get("valid"):
        raise PlanRefused(f"{cid}: instance.yaml manifest is invalid: {manifest.get('detail')}")
    recorded = local.get("manifest_attestation")
    if recorded is not None and recorded.get("digest") == manifest["digest"]:
        return []
    prior = recorded["digest"] if recorded is not None else "none"
    return [_manifest_op(entry, item, plan, manifest["digest"], prior)]


def plan_configure(request):
    """Converge hooks and attest the instance.yaml manifest on engine-recorded checkouts.

    Every refusal is fail-closed: a checkout configure cannot positively classify is
    never touched (the hand-run tools/install_hooks.sh and hand-authored instance.yaml
    PRs remain the repairs)."""

    spec, checkouts, plan = _reconcile(request)
    _require_ok(plan)
    local_all = _local_observed(request)
    ops = []
    for item in sorted(plan.items, key=lambda i: i.checkout_id):
        cid = item.checkout_id
        entry = spec.checkouts[cid]
        if item.action == ACTION_CLONE:
            raise PlanRefused(f"{cid} is absent; the configure leg never clones (run install)")
        local = local_all.get(cid)
        if local is None:
            raise PlanRefused(f"no {LOCAL_HANDLER} observation for checkout {cid!r}")
        if not checkouts[cid].get("installed_sha") and local.get("attestation") is None:
            raise PlanRefused(f"{cid}: no engine record; run germinate install first")
        ops.extend(_configure_hooks(cid, entry, item, plan, local))
        ops.extend(_configure_manifest(cid, entry, item, plan, local))
    return ops


def plan_update(request):
    from_rev, to_rev = request.get("source_rev_from"), request.get("source_rev_to")
    if not from_rev or not to_rev:
        raise PlanRefused("the update leg needs --from-rev and --to-rev")
    return _advance_ops(request, from_rev, to_rev, leg="update")


def plan_repair(request):
    """Converge a drifted checkout: the same ff-advance, to the observed desired target."""

    return _advance_ops(request, None, None, leg="repair")


def plan_remove(request):
    """Reclaim ONLY engine-installed, pristine checkouts (repo_reconciler ``_reclaim``'s
    checks, re-stated over observation data: that method is fused with git I/O).
    Anything not engine-installed is unknown data and is never planned for removal."""

    spec, checkouts, plan = _reconcile(request)
    ops = []
    for cid in sorted(spec.checkouts):
        raw = checkouts.get(cid) or {}
        installed = raw.get("installed_sha")
        if not installed or not raw.get("exists"):
            continue
        pf = _probe_failure(raw)
        if pf:  # a failed status reads dirty=False: the hand-restated checks below would plan a reclaim on a guess
            raise PlanRefused(f"{cid}: checkout state unknown ({pf}); refusing to reap")
        if not raw.get("is_managed"):
            raise PlanRefused(f"{cid}: no longer the managed repo; refusing to reap")
        if raw.get("dirty"):
            raise PlanRefused(f"{cid}: working tree is dirty; refusing to reap")
        if raw.get("head_sha") != installed:
            raise PlanRefused(f"{cid}: HEAD {raw.get('head_sha')} != installed {installed}; refusing to reap")
        ops.append(_op("reclaim", "repo.reclaim", spec.checkouts[cid], None, plan, {"head": installed}, {"exists": "false"}, {"head": installed}))
    return ops
