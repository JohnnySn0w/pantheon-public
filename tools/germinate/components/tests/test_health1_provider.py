"""T-6645: authoritative read-only Health1 provider chain."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tools import mailbox_onboard
from tools._organ_lifecycle import CommandResult
from tools.germinate.components import germination_engine_health as GH
from tools.germinate.components import health1_dbus as D
from tools.germinate.components import health1_observers as O
from tools.germinate.components import health1_provider as H
from tools.germinate.components import germination_engine_health_exporter as GE
from tools.germinate.components.watch_live_reader import WatchLiveReader
from tools.germinate.components import watch_live_reader
from tools.germinate.engine import components
from tools.germinate.engine.backend import ObservationContext
from tools.germinate.engine import invariant_digest
from tools.germinate.host_substrate import families


REPO = Path(__file__).resolve().parents[4]
_DEFAULT = object()


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class SequenceAdapter:
    def __init__(self, values):
        self.values = list(values)
        self.calls = []

    def observe(self, deadline):
        self.calls.append(deadline)
        value = self.values.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value


def contract(tmp_path: Path, ids=("A", "B"), *, ref_override=None):
    path = tmp_path / "fixture.yaml"
    list_doc = {
        "schema": invariant_digest.FLAT_SCHEMA,
        "id": "org.pantheon.fixture/v1",
        "invariants": [{"id": iid, "check": f"check {iid}"} for iid in ids],
    }
    list_path = invariant_digest.list_path_for(path)
    list_path.write_text(yaml.safe_dump(list_doc, sort_keys=False), encoding="utf-8")
    digest = invariant_digest.digest_of(list_doc)
    ref = ref_override or f"{list_doc['id']}@{digest}"
    path.write_text(yaml.safe_dump({"component": {
        "id": "fixture", "invariant_list_id": list_doc["id"],
        "invariant_list_digest": digest,
        "legs": {"verify": {"invariant_list_ref": ref}},
    }}, sort_keys=False), encoding="utf-8")
    return path, ref


def verifying(calls, result=_DEFAULT):
    def verify(list_doc, observed, scope):
        calls.append((list_doc, observed, scope))
        if result is not _DEFAULT:
            return result
        return {"results": [
            {"id": row["id"], "status": "pass", "detail": "ok"}
            for row in list_doc["invariants"]
        ], "state": "ready"}
    return verify


class FixtureTimedRunner:
    def __init__(self):
        self.calls = []

    def run(self, argv, *, timeout):
        self.calls.append((tuple(argv), timeout))
        call = tuple(argv)
        if call[:3] == ("systemctl", "--user", "is-enabled"):
            return CommandResult(1, "disabled\n", "")
        if call and call[0] == "getfacl":
            return CommandResult(1, "", "No such file or directory")
        return CommandResult(1, "", "No such file or directory")


class FixtureIdentity:
    def user_exists(self, _account): return True
    def group_exists(self, _group): return True
    def user_in_group(self, _account, _group): return True, "present"
    def group_members(self, _group): return ("fixture-owner", "fixture-account")


@cache
def real_registrations():
    return {
        registration.component: registration
        for registration in components.discover(REPO, REPO / "registry/systems.yaml")
    }


def host_provider(events):
    manifest = families.load_manifest({
        "schema": families.MANIFEST_SCHEMA,
        "groups": {}, "accounts": {}, "installer_roots": [], "paths": {},
        "mailbox_dirs": {}, "units": {}, "dbus_policies": {},
        "sudoers_templates": {}, "legacy_requirements": [],
    }, repo_root=REPO)
    adapter = O.HostSubstrateObservationAdapter(manifest, FixtureTimedRunner())
    canonical = real_registrations()["host-substrate"].verify

    def verify(list_doc, observed, scope):
        events.append((observed, scope))
        return canonical(list_doc, observed, scope)

    return H.ComponentHealthProvider(
        "host-substrate", REPO / "tools/germinate/components/host-substrate.yaml", adapter, verify
    ), adapter


def mailbox_provider(tmp_path, events):
    hub = tmp_path / "mailbox"
    hub.mkdir()
    state = tmp_path / "mailbox-state.json"
    state.write_text(json.dumps({"schema": 1, "installed": [], "managed_wake": [], "attestation": None}), encoding="utf-8")
    ctx = mailbox_onboard.MailboxContext(
        manifest=SimpleNamespace(), repo_root=REPO, mailbox_hub=hub,
        mailbox_group="fixture-group", hub_owner="fixture-owner",
        wake_timer_personas=frozenset(), wake_timer_secondary_personas=frozenset(),
        service_template=tmp_path / "service", timer_template=tmp_path / "timer", revision="fixture",
    )
    binding = SimpleNamespace(persona="fixture", account="fixture-account")
    adapter = O.MailboxObservationAdapter(
        ctx, (binding,), FixtureTimedRunner(), FixtureIdentity(),
        O.JsonMailboxObservationStateReader(state), euid=os.geteuid,
    )
    canonical = real_registrations()["mailbox"].verify

    def verify(list_doc, observed, scope):
        events.append((observed, scope))
        return canonical(list_doc, observed, scope)

    return H.ComponentHealthProvider(
        "mailbox", REPO / "tools/germinate/components/mailbox.yaml", adapter, verify
    ), adapter


def fixture_watch_repo(root: Path) -> Path:
    source = Path(__file__).parent / "fixtures/watch"
    repo = root / "watch-repo"
    (repo / "tools/systemd").mkdir(parents=True)
    for path in (source / "systemd").iterdir():
        shutil.copy(path, repo / "tools/systemd" / path.name)
    (repo / "knowledge/watch").mkdir(parents=True)
    shutil.copy(source / "topics.md", repo / "knowledge/watch/topics.md")
    shutil.copytree(source / "reports", repo / "knowledge/watch/reports")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, timeout=10)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, timeout=10)
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="agent-specialist",
        GIT_AUTHOR_EMAIL="research@localhost",
        GIT_COMMITTER_NAME="agent-specialist",
        GIT_COMMITTER_EMAIL="research@localhost",
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "research fixture"],
        check=True,
        env=env,
        timeout=10,
    )
    return repo


def watch_provider(tmp_path, events):
    repo = fixture_watch_repo(tmp_path)
    run_state = tmp_path / "run-state"
    run_state.mkdir()

    class RecordingWatchReader(WatchLiveReader):
        def observe_with_deadline(self, context, scope, deadline):
            events.append(("reader", scope))
            return super().observe_with_deadline(context, scope, deadline)

    adapter = O.WatchObservationAdapter(
        RecordingWatchReader(),
        lambda _expires: ObservationContext(
            repo_root=repo, run_state_root=run_state, instance="fixture",
            observed_at="2026-11-13T00:00:00Z",
        ),
    )
    canonical = real_registrations()["watch"].verify

    def verify(list_doc, observed, scope):
        events.append(("verify", observed, scope))
        return canonical(list_doc, observed, scope)

    return H.ComponentHealthProvider(
        "watch", REPO / "tools/germinate/components/watch.yaml", adapter, verify
    ), adapter


def provider(tmp_path, adapter, *, verify=None, clock=None, ref_override=None):
    path, ref = contract(tmp_path, ref_override=ref_override)
    calls = []
    obj = H.ComponentHealthProvider(
        "fixture", path, adapter, verify or verifying(calls), timeout_s=2.0,
        clock=clock or Clock(),
    )
    return obj, calls, ref


def assert_closed_unhealthy(props, ref):
    assert tuple(props) == H.HEALTH1_PROPERTIES
    assert props == {
        "ContractRevision": "pantheon-health/v1",
        "Status": "unhealthy",
        "Subcomponents": {"evaluation": "unhealthy"},
        "Reasons": {"evaluation": "invariant evaluation unavailable"},
        "Revisions": {"evaluation": ref},
        "InvariantListRef": ref,
    }


class LocalConnection:
    def get_unix_user(self, _sender):
        return 123


def local_health_core(provider):
    connection = LocalConnection()
    return D.ComponentHealth1Core(
        provider=provider,
        monitor_uids=frozenset({123}),
        unix_user=connection.get_unix_user,
    )


def test_host_substrate_getall_observes_then_calls_canonical_verify(tmp_path):
    events = []
    obj, _adapter = host_provider(events)
    got = obj.properties()
    assert len(events) == 1 and events[0][1] == "system"
    assert events[0][0] == {"host-substrate": {"subjects": {}}}
    assert got["Status"] in {"ready", "degraded", "unhealthy"}


def test_mailbox_getall_observes_then_calls_canonical_verify(tmp_path):
    events = []
    obj, _adapter = mailbox_provider(tmp_path, events)
    obj.properties()
    assert len(events) == 1 and events[0][1] == "system"
    assert set(events[0][0]) == {"mailbox-organ"}
    assert "verify" in events[0][0]["mailbox-organ"]


def test_watch_getall_reuses_live_reader_then_calls_canonical_verify(tmp_path):
    events = []
    obj, adapter = watch_provider(tmp_path, events)
    props = obj.properties()
    assert isinstance(adapter._reader, WatchLiveReader)
    assert events[0] == ("reader", "system")
    assert events[1][0] == "verify" and events[1][2] == "system"
    assert set(events[1][1]) == {"watch-legacy", "watch-live-reader"}
    assert events[1][1]["watch-legacy"] is not events[1][1]["watch-live-reader"]
    expected = {entry["id"] for entry in invariant_digest.load_list(
        REPO / "tools/germinate/components/watch.invariants.yaml"
    )["invariants"]}
    assert set(props["Subcomponents"]) == expected
    assert "evaluation" not in props["Subcomponents"]


def test_each_provider_invariant_ref_equals_contract_verify_ref(tmp_path):
    objects = [host_provider([])[0], mailbox_provider(tmp_path, [])[0], watch_provider(tmp_path, [])[0]]
    for obj, component in zip(objects, ("host-substrate", "mailbox", "watch")):
        body = yaml.safe_load((REPO / "tools/germinate/components" / f"{component}.yaml").read_text())
        ref = body["component"]["legs"]["verify"]["invariant_list_ref"]
        assert obj.invariant_list_ref == ref
        assert obj.properties()["InvariantListRef"] == ref


def test_provider_timeout_returns_valid_unhealthy_without_stale_ready(tmp_path):
    clock = Clock()
    adapter = SequenceAdapter([{"x": 1}, H.ObservationTimedOut("late")])
    obj, _calls, ref = provider(tmp_path, adapter, clock=clock)
    assert obj.properties()["Status"] == "ready"
    assert_closed_unhealthy(obj.properties(), ref)


def test_provider_ttl_expiry_reobserves_and_cannot_republish_ready(tmp_path):
    clock = Clock()
    adapter = SequenceAdapter([{"state": "green"}, {"state": "red"}])
    path, _ref = contract(tmp_path)

    def verify(list_doc, observed, _scope):
        status = "pass" if observed["state"] == "green" else "fail"
        return {"results": [{"id": row["id"], "status": status, "detail": observed["state"]}
                            for row in list_doc["invariants"]], "state": "ready" if status == "pass" else "unhealthy"}

    obj = H.ComponentHealthProvider("fixture", path, adapter, verify, clock=clock)
    assert obj.properties()["Status"] == "ready"
    clock.now += 100
    assert obj.properties()["Status"] == "unhealthy"
    assert len(adapter.calls) == 2


@pytest.mark.parametrize("bad", [
    None,
    {},
    {"results": []},
    {"results": [{"id": "A", "status": "pass", "detail": "ok"}]},
    {"results": [{"id": "A", "status": "pass", "detail": "ok"}, {"id": "A", "status": "pass", "detail": "ok"}]},
    {"results": [{"id": "A", "status": "pass", "detail": "ok"}, {"id": "Z", "status": "pass", "detail": "ok"}]},
    {"results": [{"id": "A", "status": "ready", "detail": "ok"}, {"id": "B", "status": "pass", "detail": "ok"}]},
])
def test_malformed_unknown_duplicate_incomplete_evidence_closes_deterministically(tmp_path, bad):
    obj, _calls, ref = provider(tmp_path, SequenceAdapter([{"x": 1}]), verify=verifying([], bad))
    assert_closed_unhealthy(obj.properties(), ref)


def test_provider_surface_has_no_effect_capability():
    public = lambda cls: {name for name in vars(cls) if not name.startswith("_")}
    forbidden = {"preflight", "execute", "verify_operation", "rollback_intent", "can_rollback", "rollback_mutation", "put", "save"}
    for cls in (H.ComponentHealthProvider, O.HostSubstrateObservationAdapter,
                O.MailboxObservationAdapter, O.WatchObservationAdapter,
                O.JsonMailboxObservationStateReader):
        assert not public(cls) & forbidden
    sources = "\n".join(Path(mod.__file__).read_text(encoding="utf-8") for mod in (H, O))
    tree = ast.parse(sources)
    imports = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert "tools.germinate.seat_backend.mailbox_handlers" not in imports
    assert "HostSubstratePort" not in sources


def test_same_process_contract_to_observer_to_verify_to_collector_shaped_getall(tmp_path):
    mailbox_root = tmp_path / "mailbox-case"
    mailbox_root.mkdir()
    watch_root = tmp_path / "watch-case"
    watch_root.mkdir()
    cases = [host_provider([])[0], mailbox_provider(mailbox_root, [])[0], watch_provider(watch_root, [])[0]]
    for provider_obj in cases:
        props = local_health_core(provider_obj).GetAll(D.HEALTH_INTERFACE, sender="fixture")
        assert tuple(props) == H.HEALTH1_PROPERTIES
        assert {name: H.HEALTH1_PROPERTY_SIGNATURES[name] for name in props} == H.HEALTH1_PROPERTY_SIGNATURES
        assert str(props["InvariantListRef"]) == provider_obj.invariant_list_ref


def test_germination_engine_exporter_uses_simulated_observation_and_exact_ref(tmp_path):
    class Backend:
        def observe(self, component, scope, kinds):
            assert (component, scope) == ("germination-engine", "system")
            return {component: {"marker": {}}}

    rows = [{"id": row["id"], "status": "pass", "detail": "ok"}
            for row in yaml.safe_load(GE.health.CONTRACT_PATH.with_name("germination-engine.invariants.yaml").read_text())["invariants"]]
    provider = GE.provider(Backend(), lambda _list, _observed, _scope: {"results": rows, "state": "ready"})
    props = provider.properties()
    assert props["Status"] == "ready"
    assert props["InvariantListRef"] == provider.invariant_list_ref


def test_get_and_getall_each_trigger_provider_observation(tmp_path):
    adapter = SequenceAdapter([{"n": 1}, {"n": 2}])
    provider_obj, _calls, _ref = provider(tmp_path, adapter)
    obj = local_health_core(provider_obj)
    obj.Get(D.HEALTH_INTERFACE, "Status", sender="fixture")
    obj.GetAll(D.HEALTH_INTERFACE, sender="fixture")
    assert len(adapter.calls) == 2 and adapter.calls[0] is not adapter.calls[1]


def test_health1_core_import_and_get_getall_semantics_when_dbus_is_forced_absent():
    script = r'''
import importlib.abc
import sys

class BlockDBus(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "dbus" or fullname.startswith("dbus."):
            raise ModuleNotFoundError("forced absent", name=fullname)
        return None

sys.meta_path.insert(0, BlockDBus())
from tools.germinate.components import health1_dbus as D
from tools.germinate.components import health1_provider as H

class Provider:
    def __init__(self):
        self.calls = 0

    def properties(self):
        self.calls += 1
        return {
            "ContractRevision": "pantheon-health/v1",
            "Status": "ready",
            "Subcomponents": {"fixture": "ready"},
            "Reasons": {"fixture": "ok"},
            "Revisions": {"fixture": "fixture-ref"},
            "InvariantListRef": "fixture-ref",
        }

provider = Provider()
core = D.ComponentHealth1Core(
    provider=provider,
    monitor_uids=frozenset({123}),
    unix_user=lambda sender: 123,
)
assert core.Get(D.HEALTH_INTERFACE, "Status", sender="fixture") == "ready"
assert tuple(core.GetAll(D.HEALTH_INTERFACE, sender="fixture")) == H.HEALTH1_PROPERTIES
assert provider.calls == 2
assert D.DBUS_AVAILABLE is False
'''
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_health1_core_owns_authorization_payload_interface_and_property_validation():
    valid = {
        "ContractRevision": "pantheon-health/v1",
        "Status": "ready",
        "Subcomponents": {"fixture": "ready"},
        "Reasons": {"fixture": "ok"},
        "Revisions": {"fixture": "fixture-ref"},
        "InvariantListRef": "fixture-ref",
    }

    class Provider:
        def __init__(self, payload):
            self.payload = payload

        def properties(self):
            return self.payload

    core = D.ComponentHealth1Core(
        provider=Provider(valid),
        monitor_uids=frozenset({123}),
        unix_user=lambda sender: 123 if sender == "allowed" else 456,
    )
    assert core.Get(D.HEALTH_INTERFACE, "Status", sender="allowed") == "ready"
    assert core.GetAll(D.HEALTH_INTERFACE, sender="allowed") == valid

    for sender in (None, "denied"):
        with pytest.raises(D.Health1DispatchError) as caught:
            core.GetAll(D.HEALTH_INTERFACE, sender=sender)
        assert caught.value.name == "org.freedesktop.DBus.Error.AccessDenied"

    with pytest.raises(D.Health1DispatchError) as caught:
        core.Get("org.pantheon.Unknown", "Status", sender="allowed")
    assert caught.value.name == "org.freedesktop.DBus.Error.InvalidArgs"

    with pytest.raises(D.Health1DispatchError) as caught:
        core.Get(D.HEALTH_INTERFACE, "Unknown", sender="allowed")
    assert caught.value.name == "org.freedesktop.DBus.Error.InvalidArgs"

    incomplete = dict(valid)
    incomplete.pop("InvariantListRef")
    invalid_core = D.ComponentHealth1Core(
        provider=Provider(incomplete),
        monitor_uids=frozenset({123}),
        unix_user=lambda sender: 123,
    )
    with pytest.raises(D.Health1DispatchError) as caught:
        invalid_core.GetAll(D.HEALTH_INTERFACE, sender="allowed")
    assert caught.value.name == "org.freedesktop.DBus.Error.Failed"


def test_component_id_parameter_preserves_germination_engine_defaults():
    ref = "org.pantheon.fixture/v1@sha256:" + "a" * 64
    raw = {"results": [{"id": "A", "status": "pass", "detail": "ok"}]}
    assert GH.snapshot_from_verify(raw, ref).service == GH.COMPONENT_ID
    assert GH.snapshot_from_verify(raw, ref, component_id="fixture").service == "fixture"


def test_canonical_degraded_state_is_preserved_by_shared_mapping():
    ref = "org.pantheon.fixture/v1@sha256:" + "a" * 64
    raw = {"results": [{"id": "A", "status": "fail", "detail": "drift"}], "state": "degraded"}
    snapshot = GH.snapshot_from_verify(raw, ref, component_id="fixture", canonical_state=raw["state"])
    assert snapshot.status == "degraded" and snapshot.subcomponents[0].status == "degraded"


def test_provider_uses_canonical_health_mapping(tmp_path, monkeypatch):
    obj, _calls, ref = provider(tmp_path, SequenceAdapter([{"x": 1}]))
    sentinel = {
        "ContractRevision": "mapping-sentinel",
        "Status": "degraded",
        "Subcomponents": {"mapped": "degraded"},
        "Reasons": {"mapped": "mapping called"},
        "Revisions": {"mapped": ref},
        "InvariantListRef": ref,
    }
    calls = []

    def mapped(snapshot, invariant_ref):
        calls.append((snapshot.service, invariant_ref))
        return sentinel

    monkeypatch.setattr(GH, "health1_properties", mapped)
    assert obj.properties() == sentinel
    assert calls == [("fixture", ref)]


def test_observation_deadline_remaining_and_expiry():
    clock = Clock()
    deadline = H.ObservationDeadline(2.0, clock=clock)
    assert deadline.remaining() == pytest.approx(2.0)
    clock.now += 2.1
    with pytest.raises(H.ObservationTimedOut):
        deadline.checkpoint()


def test_deadline_command_runner_passes_remaining_time_and_checkpoints():
    clock = Clock()

    class Runner:
        def run(self, argv, *, timeout):
            assert tuple(argv) == ("probe",) and timeout == pytest.approx(2.0)
            clock.now += 0.5
            return CommandResult(0, "ok", "")

    deadline = H.ObservationDeadline(2.0, clock=clock)
    result = O.DeadlineCommandRunner(Runner(), deadline).run(("probe",))
    assert result.stdout == "ok" and deadline.remaining() == pytest.approx(1.5)


def test_watch_git_subprocess_receives_deadline_remaining(monkeypatch):
    clock = Clock()
    seen = []

    def run(argv, **kwargs):
        seen.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=b"abc\n", stderr=b"")

    monkeypatch.setattr(watch_live_reader.subprocess, "run", run)
    deadline = H.ObservationDeadline(2.0, clock=clock)
    assert watch_live_reader._git(REPO, "rev-parse", "HEAD", deadline=deadline) == "abc"
    assert seen[0][1]["timeout"] == pytest.approx(2.0)


def test_invariant_ref_drift_refuses_provider_construction(tmp_path):
    path, _ref = contract(tmp_path, ref_override="org.pantheon.fixture/v1@sha256:" + "0" * 64)
    with pytest.raises(ValueError, match="verify binding"):
        H.ComponentHealthProvider("fixture", path, SequenceAdapter([]), verifying([]))
