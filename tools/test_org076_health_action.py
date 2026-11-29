"""T-6611: the health-collector detector's repair-ticket action resolver (RFC-004 section 3/4)."""

from __future__ import annotations

import functools
import re
import shutil
import tempfile
import unittest
from pathlib import Path

import yaml

from tools import episode_store as es
from tools import org076_health_action as oha
from tools import org076_health_collector as ohc

REPO = Path(__file__).resolve().parent.parent
GERMINATE_FORM = re.compile(r"^germinate repair --system ([a-z][a-z0-9.-]*)$")
FAULTS = (
    ("health-collector", "collector-unavailable"),
    ("persona-controller.orchestrator", "persona-controller.orchestrator:owner-mismatch:unbound"),
    ("persona-controller.orchestrator", "session-bus-down:orchestrator"),
    ("persona-controller.orchestrator", "persona-controller.orchestrator:collector-read-unreachable"),
    ("persona-controller.orchestrator", "persona-controller.orchestrator:status-unreadable"),
    ("persona-controller.orchestrator", "persona-controller.orchestrator:degraded:unbound"),
    ("persona-controller.orchestrator", "persona-controller.orchestrator:not_configured:unbound"),
    ("persona-controller.orchestrator", "persona-controller.orchestrator:some-reason:unbound"),
    ("kino", "kino:degraded:abc"), ("kino", "kino:some-reason:abc"), ("mailbox", "mailbox:degraded:abc"),
    ("health-collector", "health-collector:degraded:abc"), ("host-approval", "host-approval:collector-read-denied"),
)


def _fake_repo(root: Path, *, repair: bool, live: bool, cid: str = "demo") -> Path:
    """A tmp checkout with ONE registry component (repair leg and live tier each toggled)."""
    comp = root / "tools" / "germinate" / "components"
    comp.mkdir(parents=True)
    (root / "registry").mkdir()
    (root / "registry" / "systems.yaml").write_text(
        f"systems:\n  - kind: component\n    id: {cid}\n    contract: {{module: tools/germinate/components/{cid}.yaml}}\n",
        encoding="utf-8")
    legs = "{install: plan_install" + (", repair: plan_repair" if repair else "") + "}"
    (comp / f"{cid}.yaml").write_text(f"component:\n  id: {cid}\n  legs: {legs}\n", encoding="utf-8")
    tier = '    tier = "live-seat"\n' if live else ""
    (comp / f"{cid}_handlers.py").write_text(f"class H:\n{tier}    name = 'h'\n\nHANDLERS = [H()]\n", encoding="utf-8")
    return root


def _handlers_repo(root: Path, handlers_src: str, extra: "dict[str, str] | None" = None) -> Path:
    """A tmp checkout whose component 'demo' declares a repair leg and the given handlers module source."""
    repo = _fake_repo(root, repair=True, live=False)
    comp = repo / "tools" / "germinate" / "components"
    (comp / "demo_handlers.py").write_text(handlers_src, encoding="utf-8")
    for rel, src in (extra or {}).items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(src, encoding="utf-8")
    return repo


class HandlerShapes(unittest.TestCase):
    """Review MED-2: decide from what the engine would dispatch: HANDLERS entries, tier literal or constant."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _live(self, name, src, extra=None):
        return oha.live_repair_executable("demo", _handlers_repo(self.tmp / name, src, extra))

    def test_literal_tier_registered_is_live(self):
        self.assertTrue(self._live("a", 'class H:\n    tier = "live-seat"\nHANDLERS = [H()]\n'))

    def test_module_level_constant_tier_registered_is_live(self):
        src = 'from typing import Final\nHANDLER_TIER: Final = "live-operator"\nclass H:\n    tier = HANDLER_TIER\nHANDLERS = [H()]\n'
        self.assertTrue(self._live("b", src))

    def test_relative_imported_constant_tier_registered_is_live(self):
        """The repo convention: ``from .backend import HANDLER_TIER`` (seat_backend/*_handlers.py)."""
        src = "from .backend import HANDLER_TIER\nclass H:\n    tier = HANDLER_TIER\nHANDLERS = [H()]\n"
        extra = {"tools/germinate/components/backend.py": 'from typing import Final\nHANDLER_TIER: Final = "live-seat"\n'}
        self.assertTrue(self._live("c", src, extra))

    def test_absolute_imported_constant_tier_registered_is_live(self):
        src = ("from tools.germinate.seat_backend.backend import HANDLER_TIER\n"
               "class H:\n    tier = HANDLER_TIER\nHANDLERS = [H()]\n")
        extra = {"tools/germinate/seat_backend/backend.py": 'HANDLER_TIER = "live-seat"\n'}
        self.assertTrue(self._live("d", src, extra))

    def test_registered_through_a_module_level_instance_is_live(self):
        self.assertTrue(self._live("e", 'class H:\n    tier = "live-seat"\n_I = H()\nHANDLERS = [_I]\n'))

    def test_live_class_not_registered_is_not_live(self):
        src = 'class L:\n    tier = "live-seat"\nclass S:\n    name = "s"\nHANDLERS = [S()]\n'
        self.assertFalse(self._live("f", src))

    def test_simulated_only_is_not_live(self):
        self.assertFalse(self._live("g", 'class S:\n    name = "s"\nHANDLERS = [S()]\n'))
        self.assertFalse(self._live("g2", 'class S:\n    tier = "simulated"\nHANDLERS = [S()]\n'))

    def test_last_tier_assignment_in_a_class_body_wins(self):
        """Python binds the LAST assignment: live then simulated is not live; simulated then live is."""
        self.assertFalse(self._live("l1", 'class H:\n    tier = "live-seat"\n    tier = "simulated"\nHANDLERS = [H()]\n'))
        self.assertTrue(self._live("l2", 'class H:\n    tier = "simulated"\n    tier = "live-seat"\nHANDLERS = [H()]\n'))

    def test_last_class_definition_of_a_name_wins(self):
        live = 'class H:\n    tier = "live-seat"\n'
        sim = 'class H:\n    tier = "simulated"\n'
        self.assertFalse(self._live("m1", live + sim + "HANDLERS = [H()]\n"))
        self.assertTrue(self._live("m2", sim + live + "HANDLERS = [H()]\n"))

    def test_a_constant_assigned_twice_takes_the_last_binding(self):
        cls = "class H:\n    tier = T\nHANDLERS = [H()]\n"
        self.assertFalse(self._live("n1", 'T = "live-seat"\nT = "simulated"\n' + cls))
        self.assertTrue(self._live("n2", 'T = "simulated"\nT = "live-seat"\n' + cls))

    def test_an_imported_constant_assigned_twice_takes_the_last_binding(self):
        src = "from .backend import HANDLER_TIER\nclass H:\n    tier = HANDLER_TIER\nHANDLERS = [H()]\n"
        extra = {"tools/germinate/components/backend.py": 'HANDLER_TIER = "live-seat"\nHANDLER_TIER = "simulated"\n'}
        self.assertFalse(self._live("o", src, extra))

    def test_unresolvable_tier_name_is_not_live(self):
        self.assertFalse(self._live("h", "class H:\n    tier = SOMETHING_ELSE\nHANDLERS = [H()]\n"))
        self.assertFalse(self._live("h2", "from .nowhere import HANDLER_TIER\nclass H:\n    tier = HANDLER_TIER\nHANDLERS = [H()]\n"))

    def test_malformed_or_missing_handlers_module_is_not_live(self):
        self.assertFalse(self._live("i", "class H(:\n"))
        repo = _handlers_repo(self.tmp / "j", "HANDLERS = []\n")
        (repo / "tools/germinate/components/demo_handlers.py").unlink()
        self.assertFalse(oha.live_repair_executable("demo", repo))
        self.assertFalse(self._live("k", 'class H:\n    tier = "live-seat"\nHANDLERS = H\n'))   # not a list


class Predicate(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_both_sides_of_live_repair_executable(self):
        for repair, live, want in ((True, True, True), (True, False, False), (False, True, False), (False, False, False)):
            with self.subTest(repair=repair, live=live):
                repo = _fake_repo(self.tmp / f"r{int(repair)}{int(live)}", repair=repair, live=live)
                self.assertEqual(oha.live_repair_executable("demo", repo), want)

    def test_unknown_component_and_unreadable_repo_fail_closed(self):
        repo = _fake_repo(self.tmp / "r", repair=True, live=True)
        self.assertFalse(oha.live_repair_executable("nope", repo))
        self.assertFalse(oha.live_repair_executable("demo", self.tmp / "missing"))

    def test_a_live_handler_flips_the_action_on_without_editing_the_resolver(self):
        off = _fake_repo(self.tmp / "off", repair=True, live=False)
        on = _fake_repo(self.tmp / "on", repair=True, live=True)
        self.assertIsNone(oha.action_for("demo", "demo:degraded:x", off))
        self.assertEqual(oha.action_for("demo", "demo:degraded:x", on), "germinate repair --system demo")
        self.assertEqual(oha.action_for("demo", "demo:some-reason:x", on), "germinate repair --system demo")

    def test_fault_kinds_that_are_never_automated_stay_none_even_when_live(self):
        on = _fake_repo(self.tmp / "on", repair=True, live=True)
        for fault in ("demo:owner-mismatch:x", "session-bus-down:orchestrator", "demo:collector-read-unreachable",
                      "demo:status-unreadable", "collector-unavailable"):
            with self.subTest(fault=fault):
                self.assertIsNone(oha.action_for("demo", fault, on))

    def test_source_fault_takes_the_collector_repair_when_live(self):
        on = _fake_repo(self.tmp / "on", repair=True, live=True, cid="health-collector")
        self.assertEqual(oha.action_for("health-collector", "collector-unavailable", on),
                         "germinate repair --system health-collector")
        off = _fake_repo(self.tmp / "off", repair=True, live=False, cid="health-collector")
        self.assertIsNone(oha.action_for("health-collector", "collector-unavailable", off))


class RealRepoToday(unittest.TestCase):
    def test_every_value_is_valid_and_today_all_are_none(self):
        """Invariant: a non-None value is the germinate form for a contract that declares a repair leg, or an
        existing sop/remediation file. Today (no live handler anywhere) the whole set is None."""
        for cid, fault in FAULTS:
            v = oha.action_for(cid, fault)
            if v is None:
                continue
            m = GERMINATE_FORM.match(v)
            if m:
                row = oha._row(REPO, m.group(1))
                self.assertIsNotNone(row, v)
                legs = yaml.safe_load((REPO / row["contract"]["module"]).read_text())["component"]["legs"]
                self.assertIn("repair", legs, v)
            else:
                self.assertTrue(v.startswith("sop/remediation/") and (REPO / v).is_file(), v)
        self.assertTrue(all(oha.action_for(c, f) is None for c, f in FAULTS))

    def test_health_collector_declares_repair_but_has_no_live_handler(self):
        legs = yaml.safe_load((REPO / "tools/germinate/components/health-collector.yaml").read_text())["component"]["legs"]
        self.assertEqual(legs["repair"], "plan_repair")
        self.assertFalse(oha.live_repair_executable("health-collector"))

    def test_session_bus_down_is_none_no_sop_covers_a_dead_user_manager(self):
        self.assertIsNone(oha.action_for("persona-controller.orchestrator", "session-bus-down:orchestrator"))


class SpecWiring(unittest.TestCase):
    def test_specs_carry_a_partial_keyed_by_component(self):
        info = {"kind": "persona_controller", "persona": "orchestrator", "harness": "claude",
                "invariant_list_id": None, "invariant_list_digest": None}
        s = ohc.spec_for("persona-controller.orchestrator", info, "agent-recovery")
        self.assertIsInstance(s.action, functools.partial)
        self.assertEqual(s.action.args, ("persona-controller.orchestrator",))
        self.assertEqual(ohc.source_spec("agent-recovery").action.args, (oha.SOURCE_CID,))


class StoreResolution(unittest.TestCase):
    def _fields(self, action, fault="f:1"):
        spec = es.DetectorSpec(detector="d", domain_key="k", subsystem="s", requester="recovery", action=action)
        ep = {"evidence": "e\n", "fault_id": fault, "episode_id": "ep-1", "verdict_kind": "broken"}
        return es._repair_fields(ep, spec, {"kind": "page", "target": None, "harness": None})

    def test_string_none_and_callable_behaviour(self):
        self.assertEqual(self._fields("germinate repair --system x")["action"], "germinate repair --system x")
        self.assertNotIn("action", self._fields(None))
        self.assertEqual(self._fields(lambda f: f"a-{f}", "f:9")["action"], "a-f:9")
        self.assertNotIn("action", self._fields(lambda f: None))

    def test_collector_detector_ticket_fields_follow_the_resolver(self):
        """An episode filed by the collector detector's spec carries the resolver's answer (None today: omitted)."""
        spec = ohc.source_spec("agent-recovery")
        ep = {"evidence": "collector_status: stale\n", "fault_id": "collector-unavailable", "episode_id": "ep-1",
              "verdict_kind": "unknown"}
        fields = es._repair_fields(ep, spec, {"kind": "page", "target": None, "harness": None})
        self.assertNotIn("action", fields)
        import unittest.mock as m
        with m.patch.object(oha, "live_repair_executable", return_value=True):
            fields = es._repair_fields(ep, spec, {"kind": "page", "target": None, "harness": None})
        self.assertEqual(fields["action"], "germinate repair --system health-collector")


if __name__ == "__main__":
    unittest.main()
