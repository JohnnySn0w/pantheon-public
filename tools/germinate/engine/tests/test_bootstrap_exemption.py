"""T-5106 T1: the dark C3 bootstrap exemption (engine/bootstrap.py), pinned from both sides.

The exemption is DARK and NARROW (Orchestrator ruling Q1): exactly one (leg, scope, component, context)
tuple, simulated backend only, forgiving only "postboot marker absent or stale". The matrix below
proves everything else still refuses; the ``test_mutant_*`` tests widen one conjunct at a time and
show the out-of-scope case is then admitted, i.e. the matrix would turn red. There is no live flag.
"""

from __future__ import annotations

import json

import pytest

from tools.germinate.cli import main
from tools.germinate.components.tests import test_germination_engine_component as GE
from tools.germinate.engine import bootstrap as B
from tools.germinate.engine import dag
from tools.germinate.engine.context import InvocationContext
from tools.germinate.engine.executor import Engine, EngineRefusal
from tools.germinate.engine.tests import helpers as H

CID = GE.CID
OTHER = GE.OTHER


class ProxyBackend:
    """Delegates everything to a real simulated backend but is NOT a SimulatedHostBackend (a stand-in 'live' backend)."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)


def _with_context(tmp_path, repo, kind):
    return Engine.from_checkout(tmp_path / "sim", repo_root=repo, context=InvocationContext(kind))


def _cold(tmp_path, kind="operator"):
    repo = GE.fixture_repo(tmp_path)
    eng = _with_context(tmp_path, repo, kind)
    eng.backend.simulate_boot(GE.BOOT_A)
    return eng


def _proxied(tmp_path):
    eng = _cold(tmp_path)
    return Engine(ProxyBackend(eng.backend), repo_root=eng.repo_root, registry_path=eng.registry_path)


def _marker_text(eng, text):
    path = eng.backend.postboot_marker_path
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- the constant --------------------------------------------------------------------


def test_exemption_constant_is_exactly_one_tuple():
    assert B.BOOTSTRAP_EXEMPTIONS == frozenset({("install", "system", "germination-engine", "operator")})
    assert isinstance(B.BOOTSTRAP_EXEMPTIONS, frozenset)  # immutable: nothing adds a tuple at runtime
    assert B.ENGINE_COMPONENT == "germination-engine"


def test_no_live_flag_constant_or_handler_exists():
    assert not [name for name in dir(B) if "live" in name.lower()]
    import inspect

    assert "live" not in inspect.signature(B.refusal).parameters
    assert "live" not in inspect.signature(Engine.plan).parameters and "live" not in inspect.signature(Engine.apply).parameters


# --- the refusal matrix ---------------------------------------------------------------


def _case_other_component(tmp_path):
    return _cold(tmp_path), ("install", "system", OTHER), "bootstrap-refused"


def _leg_case(leg):
    def make(tmp_path):
        return _cold(tmp_path), (leg, "system", CID), "bootstrap-refused"

    return make


def _case_seat_scope(tmp_path):
    return _cold(tmp_path), ("install", "seat-alice", CID), "bootstrap-refused"


def _case_all(tmp_path):
    return _cold(tmp_path), ("install", "system", None), "bootstrap-refused"


def _case_scheduled(tmp_path):
    return _cold(tmp_path, "scheduled"), ("install", "system", CID), "bootstrap-refused"


def _case_daemon(tmp_path):
    return _cold(tmp_path, "daemon"), ("install", "system", CID), "bootstrap-refused"


def _case_non_sim_backend(tmp_path):
    return _proxied(tmp_path), ("install", "system", CID), "bootstrap-refused"


def _case_malformed_marker(tmp_path):
    eng = _cold(tmp_path)
    _marker_text(eng, "not json")
    return eng, ("install", "system", CID), "primitive-unavailable"


def _case_compat_warning_marker(tmp_path):
    eng = _cold(tmp_path)
    _marker_text(eng, json.dumps({"marker_version": 2, "boot_id": GE.BOOT_A}))
    return eng, ("install", "system", CID), "primitive-unavailable"


def _case_unreadable_boot_id_marker_present(tmp_path):
    eng = _cold(tmp_path)
    _marker_text(eng, json.dumps({"marker_version": 1, "boot_id": GE.BOOT_A}))
    eng.backend.boot_id_path.unlink()
    return eng, ("install", "system", CID), "primitive-unavailable"


def _case_unreadable_boot_id_marker_absent(tmp_path):
    eng = _cold(tmp_path)
    eng.backend.boot_id_path.unlink()
    return eng, ("install", "system", CID), "plan-refused"  # C3 is forgiven; the planner refuses to bind to an unreadable boot


CASES = {
    "other component": _case_other_component,
    "configure leg": _leg_case("configure"),
    "update leg": _leg_case("update"),
    "remove leg": _leg_case("remove"),
    "repair leg": _leg_case("repair"),
    "seat scope": _case_seat_scope,
    "--all": _case_all,
    "scheduled context": _case_scheduled,
    "daemon context": _case_daemon,
    "non-simulated backend": _case_non_sim_backend,
    "malformed marker": _case_malformed_marker,
    "compat-warning marker": _case_compat_warning_marker,
    "unreadable boot_id, marker present": _case_unreadable_boot_id_marker_present,
    "unreadable boot_id, marker absent": _case_unreadable_boot_id_marker_absent,
}


@pytest.mark.parametrize("name", sorted(CASES))
@pytest.mark.parametrize("verb", ["plan", "apply"])
def test_refusal_matrix(tmp_path, name, verb):
    eng, (leg, scope, system), code = CASES[name](tmp_path)
    root = eng.backend._real.root if isinstance(eng.backend, ProxyBackend) else eng.backend.root
    before = H.tree_snapshot(root)
    with pytest.raises(EngineRefusal) as info:
        if verb == "plan":
            eng.plan(leg, scope, system, bootstrap=True)
        else:
            eng.apply(leg, scope, system, plan_digest="sha256:" + "0" * 64, bootstrap=True)
    assert info.value.code == code, info.value
    assert H.tree_snapshot(root) == before  # a refusal writes nothing: no claim, no run, no marker


def test_live_is_a_usage_error_never_a_bootstrap(capsys):
    for argv in (
        ["apply", "install", "--live", "--seat", "alice", "--bootstrap", "--plan-digest", "sha256:" + "0" * 64],
        ["apply", "install", "--live", "--system", CID, "--bootstrap", "--plan-digest", "sha256:" + "0" * 64],
    ):
        assert main(argv) == 2, argv
    assert "bootstrap" in capsys.readouterr().err


def test_refusal_function_reports_why():
    sim = object()  # not a SimulatedHostBackend
    why = B.refusal(leg="install", scope="system", system=CID, context=InvocationContext(), backend=sim)
    assert why and "simulated backend" in why


# --- mutations: widening any one conjunct admits the out-of-scope case ---------------------------


def _admitted_past_the_exemption(eng, leg, scope, system):
    """True when the call got PAST the bootstrap check (it may still refuse later, for other reasons)."""

    try:
        eng.plan(leg, scope, system, bootstrap=True)
    except EngineRefusal as exc:
        return exc.code != "bootstrap-refused"
    return True


def test_mutant_component_widening_admits_the_out_of_scope_case(tmp_path, monkeypatch):
    eng = _cold(tmp_path)
    assert not _admitted_past_the_exemption(eng, "install", "system", OTHER)
    monkeypatch.setattr(B, "BOOTSTRAP_EXEMPTIONS", B.BOOTSTRAP_EXEMPTIONS | {("install", "system", OTHER, "operator")})
    assert _admitted_past_the_exemption(eng, "install", "system", OTHER)  # C3 was bypassed for another component
    assert eng.plan("install", "system", OTHER, bootstrap=True)


def test_mutant_leg_widening_admits_the_out_of_scope_case(tmp_path, monkeypatch):
    eng = _cold(tmp_path)
    assert not _admitted_past_the_exemption(eng, "remove", "system", CID)
    monkeypatch.setattr(B, "BOOTSTRAP_EXEMPTIONS", B.BOOTSTRAP_EXEMPTIONS | {("remove", "system", CID, "operator")})
    assert _admitted_past_the_exemption(eng, "remove", "system", CID)


def test_mutant_scope_widening_admits_the_out_of_scope_case(tmp_path, monkeypatch):
    eng = _cold(tmp_path)
    assert not _admitted_past_the_exemption(eng, "install", "seat-alice", CID)
    monkeypatch.setattr(B, "BOOTSTRAP_EXEMPTIONS", B.BOOTSTRAP_EXEMPTIONS | {("install", "seat-alice", CID, "operator")})
    assert _admitted_past_the_exemption(eng, "install", "seat-alice", CID)


@pytest.mark.parametrize("kind", ["scheduled", "daemon"])
def test_mutant_context_widening_admits_the_out_of_scope_case(tmp_path, monkeypatch, kind):
    eng = _cold(tmp_path, kind)
    assert not _admitted_past_the_exemption(eng, "install", "system", CID)
    monkeypatch.setattr(B, "BOOTSTRAP_EXEMPTIONS", B.BOOTSTRAP_EXEMPTIONS | {("install", "system", CID, kind)})
    # C3 is bypassed for an unattended context; the A-3 context check (root ops are operator-only) is the second wall
    with pytest.raises(EngineRefusal) as info:
        eng.plan("install", "system", CID, bootstrap=True)
    assert info.value.code == "context-refused"


def test_mutant_backend_widening_admits_the_out_of_scope_case(tmp_path, monkeypatch):
    eng = _proxied(tmp_path)
    assert not _admitted_past_the_exemption(eng, "install", "system", CID)
    monkeypatch.setattr(B, "backend_is_simulated", lambda backend: True)
    assert _admitted_past_the_exemption(eng, "install", "system", CID)


def test_exempt_unmet_swallows_only_unmet(tmp_path, monkeypatch):
    """The exemption forgives "marker absent or stale" and nothing else: a C4 primitive failure still refuses."""

    import inspect

    from tools.germinate.engine import executor as X
    from tools.germinate.planner_sandbox.postboot import PrimitiveUnavailable

    eng = _cold(tmp_path)
    param = inspect.signature(eng.require_postboot).parameters["exempt_unmet"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default is False

    def broken(**kwargs):
        raise PrimitiveUnavailable("postboot-marker", "simulated C4 fault")

    monkeypatch.setattr(X, "require_or_refuse", broken)
    with pytest.raises(EngineRefusal) as info:
        eng.require_postboot(exempt_unmet=True)
    assert info.value.code == "primitive-unavailable"


# --- everything that is not --bootstrap is unchanged -----------------------------------------------------


def test_non_bootstrap_paths_unchanged(tmp_path):
    eng = _cold(tmp_path)
    for call in (
        lambda: eng.plan("install", "system", CID),
        lambda: eng.verify("system", CID),
        lambda: eng.status(),
        lambda: eng.rollback("01M70YT2SGZD2BWGFB7G73RDY2"),
        lambda: eng.reconcile_run("01M70YT2SGZD2BWGFB7G73RDY2", executor_dead=True),
        lambda: eng.apply("install", "system", CID, plan_digest="sha256:" + "0" * 64),
    ):
        with pytest.raises(EngineRefusal) as info:
            call()
        assert info.value.code == "postboot-unmet"
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.require_postboot()
    assert eng.require_postboot(exempt_unmet=True) is True  # the exemption was used
    eng.backend.simulate_postboot()
    assert eng.require_postboot() is False and eng.require_postboot(exempt_unmet=True) is False
    # with C3 met a bootstrap flag changes nothing but the digest: no exemption is "used"
    assert B.is_exempt("install", "system", CID, "operator") and not B.is_exempt("install", "system", CID, "scheduled")


def test_plan_digest_is_byte_identical_without_the_flag(tmp_path):
    eng = _cold(tmp_path)
    eng.backend.simulate_postboot()
    plan = eng.plan("install", "system", OTHER)
    nodes = list(plan.nodes)
    assert plan.bootstrap is False
    assert dag.plan_digest("install", "system", nodes, plan.op_registry_digest) == plan.digest
    assert dag.plan_digest("install", "system", nodes, plan.op_registry_digest, bootstrap=False) == plan.digest
    assert dag.plan_digest("install", "system", nodes, plan.op_registry_digest, bootstrap=True) != plan.digest


def test_digest_binds_bootstrap_mode(tmp_path):
    repo = GE.fixture_repo(tmp_path)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    eng.backend.simulate_postboot()  # C3 met, nothing laid down: both modes plan the same ops
    plain = eng.plan("install", "system", CID)
    boot = eng.plan("install", "system", CID, bootstrap=True)
    assert plain.nodes == boot.nodes and plain.bootstrap is False and boot.bootstrap is True
    assert plain.digest != boot.digest  # the mode is part of what was approved
    with pytest.raises(EngineRefusal, match="plan-digest-mismatch"):
        eng.apply("install", "system", CID, plan_digest=boot.digest)  # a bootstrap approval cannot run plain
    with pytest.raises(EngineRefusal, match="plan-digest-mismatch"):
        eng.apply("install", "system", CID, plan_digest=plain.digest, bootstrap=True)  # nor the reverse
    [outcome] = eng.apply("install", "system", CID, plan_digest=boot.digest, bootstrap=True)
    assert outcome.state == "SATISFIED"


def test_bootstrap_plus_preflight_is_usage_error(tmp_path, capsys):
    root = tmp_path / "sim"
    assert main(["sim", "init", "--simulated-host-root", str(root), "--no-postboot"]) == 0
    capsys.readouterr()
    assert main(["plan", "install", "--system", CID, "--simulated-host-root", str(root), "--bootstrap", "--preflight"]) == 2
    captured = capsys.readouterr()
    assert "--bootstrap" in captured.err and captured.out == ""


def test_transcript_emits_bootstrap_exempted_only_when_the_exemption_was_used(tmp_path):
    import io

    out = io.StringIO()
    repo = GE.fixture_repo(tmp_path)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo, echo=out)
    eng.backend.simulate_boot(GE.BOOT_A)
    eng.plan("install", "system", CID, bootstrap=True)
    events = [json.loads(line)["event"] for line in out.getvalue().splitlines()]
    assert "bootstrap.exempted" in events
    out.truncate(0), out.seek(0)
    eng.backend.simulate_postboot()
    eng.plan("install", "system", CID, bootstrap=True)  # C3 already met: flag passed, exemption not used
    assert "bootstrap.exempted" not in [json.loads(line)["event"] for line in out.getvalue().splitlines()]
