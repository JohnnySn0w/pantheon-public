"""T-6605 (ORG-109 B1): continuation request/record/show, record-only.

Fixtures are temp trees only; nothing here touches the live tickets/ tree.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tools import continuation_challenge as cc
from tools import ticket, ticket_continuation as tc
from tools import ticket_lineage as tl
import tools.test_ticket as _tt

NOW = "2026-11-12T12:00:00Z"
REPO = Path(__file__).resolve().parent.parent

DECISION = {
    "options": [
        {"id": "continue", "summary": "build the follow-up"},
        {"id": "stop", "kind": "stop", "summary": "stop here"},
    ],
    "dimensions": ["decision-usefulness", "strategic-fit", "reversibility",
                   "resource-cost", "risk", "opportunity-cost"],
    "ceiling": "one tool module, one test module",
}


def write_ticket(root: Path, tid: str, *, state: str = "active", parent: str | None = None,
                 depends_on=(), edges=None, appetite=None, project_id="pantheon",
                 authorized_by=None, title="Example", ask="Do the thing.",
                 log="- 2026-11-12T00:00:00Z [x] filed", extra=None, continuation=None,
                 nearest_intent_ref=None) -> Path:
    fm = [
        "---", f"id: {tid}", "created: 2026-11-12T00:00:00Z", "requester: x",
        "target: role:engineering_orchestrator", f"state: {state}",
        f"project_id: {project_id}",
        f"parent_ticket: {parent or 'null'}",
        f"depends_on: [{', '.join(depends_on)}]" if depends_on else "depends_on: []",
    ]
    if nearest_intent_ref:
        fm.append(f"nearest_intent_ref: {nearest_intent_ref}")
    for k, vals in (edges or {}).items():
        fm.append(f"{k}: [{', '.join(vals)}]")
    if appetite is not None:
        fm.append(f"appetite: {appetite}")
    if authorized_by:
        fm.append(f"authorized_by: {authorized_by}")
    if continuation:
        fm.append(f"continuation: {continuation}")
    for k, v in (extra or {}).items():
        fm.append(f"{k}: {v}")
    fm.append("---")
    body = f"\n# {title}\n\n## Ask\n\n{ask}\n\n## Context\n\nctx\n\n## Transition log\n\n{log}\n"
    p = root / state / f"{tid}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(fm) + "\n" + body, encoding="utf-8")
    return p


class _Tree(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "tickets"
        for s in ("inbox", "active", "done"):
            (self.root / s).mkdir(parents=True)

    def arc(self) -> None:
        write_ticket(self.root, "T-0001", appetite=5)
        write_ticket(self.root, "T-0002", parent="T-0001")
        write_ticket(self.root, "T-0003", parent="T-0001", depends_on=["T-0002"])

    def snap(self, root="T-0001") -> dict:
        return tc.compute_snapshot(self.root, "T-0003" if root is None else root)


class TestValidators(unittest.TestCase):
    def test_authorized_by_accepts(self) -> None:
        for ok in ("ORG-109", "ORG-109 §3", "ORG-109§3", "T-6508", "operator:tg:2385"):
            self.assertEqual(tc.validate_authorized_by(ok), ok.strip())

    def test_authorized_by_rejects(self) -> None:
        for bad in ("", "org-109", "ORG-", "T-12", "operator:tg:", "operator:tg:abc",
                    "someone said so", "ORG-109 §", "ORG-109\n"):
            with self.assertRaises(tc.ContinuationError, msg=bad):
                tc.validate_authorized_by(bad)

    def test_decision_ok(self) -> None:
        self.assertEqual(tc.validate_decision(DECISION), DECISION)

    def test_decision_rejects(self) -> None:
        for mutate in (
            lambda d: d.pop("options"),
            lambda d: d.update(options=[{"id": "a", "summary": "s"}]),
            lambda d: d.update(options=[{"id": "a", "summary": "s"}, {"id": "b", "summary": "t"}]),
            lambda d: d.update(dimensions=[]),
            lambda d: d.pop("ceiling"),
            lambda d: d.update(ceiling=""),
        ):
            d = json.loads(json.dumps(DECISION))
            mutate(d)
            with self.assertRaises(tc.ContinuationError):
                tc.validate_decision(d)
        with self.assertRaises(tc.ContinuationError):
            tc.validate_decision([1])

    def test_defer_option_counts_as_stop(self) -> None:
        d = json.loads(json.dumps(DECISION))
        d["options"][1] = {"id": "later", "kind": "defer", "summary": "defer"}
        tc.validate_decision(d)


class TestIdentity(unittest.TestCase):
    def test_real_manifest_seat(self) -> None:
        ident = tc.seat_identity(REPO / "instance.yaml", "orchestrator")
        self.assertEqual(ident["seat"], "orchestrator")
        self.assertIn(ident["harness"], ("claude", "codex"))
        self.assertTrue(ident["model"])

    def test_unknown_seat_refused(self) -> None:
        with self.assertRaises(tc.ContinuationError):
            tc.seat_identity(REPO / "instance.yaml", "no-such-seat")

    def test_no_caller_supplied_model_parameter(self) -> None:
        import inspect
        for fn in (tc.seat_identity, tc.make_request, tc.make_receipt):
            self.assertNotIn("model", inspect.signature(fn).parameters)


class TestCanonical(unittest.TestCase):
    def test_key_order_irrelevant(self) -> None:
        self.assertEqual(tc.canonical_json({"b": 1, "a": [2, {"d": 1, "c": 2}]}),
                         tc.canonical_json({"a": [2, {"c": 2, "d": 1}], "b": 1}))
        self.assertNotIn(b" ", tc.canonical_json({"a": 1, "b": [1, 2]}))


class TestSnapshot(_Tree):
    def test_traversal_edge_set_is_default_up_walk(self) -> None:
        self.assertEqual(tc.TRAVERSAL_EDGES, tl.DEFAULT_UP_FIELDS)
        self.assertEqual(
            tc.TRAVERSAL_EDGES,
            ("nearest_intent_ref", "parent_ticket", "implements", "verifies", "ratifies"),
        )
        self.assertNotIn("depends_on", tc.TRAVERSAL_EDGES)

    def test_deterministic_and_default_root(self) -> None:
        self.arc()
        a = tc.compute_snapshot(self.root, "T-0002")  # parent T-0001 is the root
        b = tc.compute_snapshot(self.root, "T-0003")
        self.assertEqual(a["root"], "T-0001")
        self.assertEqual(sorted(a["nodes"]), ["T-0001", "T-0002", "T-0003"])
        self.assertEqual(tc.snapshot_sha256(a), tc.snapshot_sha256(b))

    def test_root_override_and_self_root(self) -> None:
        self.arc()
        self.assertEqual(tc.compute_snapshot(self.root, "T-0003", root="T-0003")["root"], "T-0003")
        self.assertEqual(tc.compute_snapshot(self.root, "T-0001")["root"], "T-0001")  # no parent -> itself
        self.assertEqual(sorted(tc.compute_snapshot(self.root, "T-0001")["nodes"]),
                         ["T-0001", "T-0002", "T-0003"])

    def test_excluded_churn_does_not_change_hash(self) -> None:
        self.arc()
        base = tc.snapshot_sha256(tc.compute_snapshot(self.root, "T-0001"))
        # state move, log append, delivered_to, stamps, substate, continuation
        p = self.root / "active" / "T-0002.md"
        shutil.move(str(p), str(self.root / "done" / "T-0002.md"))
        write_ticket(self.root, "T-0003", parent="T-0001", depends_on=["T-0002"],
                     log="- 2026-11-12T00:00:00Z [x] filed\n- 2026-11-12T01:00:00Z [x] note @abc; more",
                     extra={"delivered_to": "orchestrator", "substate": "awaiting-merge",
                            "awaiting_merge_ref": "x:y", "stamped_at": "2026-11-12T02:00:00Z"},
                     continuation="CR-0123456789abcdef")
        write_ticket(self.root, "T-0001", appetite=5, continuation="CR-0123456789abcdef")
        self.assertEqual(tc.snapshot_sha256(tc.compute_snapshot(self.root, "T-0001")), base)

    def test_new_descendant(self) -> None:
        self.arc()
        old = tc.compute_snapshot(self.root, "T-0001")
        write_ticket(self.root, "T-0004", parent="T-0002", state="inbox")
        reasons = tc.diff_snapshot(old, tc.compute_snapshot(self.root, "T-0001"))
        self.assertEqual([(r["node"], r["reason"]) for r in reasons], [("T-0004", "new-descendant")])

    def test_typed_edge_child_is_descendant_but_depends_on_is_not(self) -> None:
        self.arc()
        old = tc.compute_snapshot(self.root, "T-0001")
        write_ticket(self.root, "T-0005", state="inbox", depends_on=["T-0001"])
        write_ticket(self.root, "T-0006", state="inbox", edges={"implements": ["T-0001"]})
        new = tc.compute_snapshot(self.root, "T-0001")
        self.assertNotIn("T-0005", new["nodes"])
        self.assertIn("T-0006", new["nodes"])
        self.assertEqual([r["node"] for r in tc.diff_snapshot(old, new)], ["T-0006"])

    def test_dependency_changed(self) -> None:
        self.arc()
        old = tc.compute_snapshot(self.root, "T-0001")
        write_ticket(self.root, "T-0003", parent="T-0001", depends_on=["T-0002", "T-0001"])
        r = tc.diff_snapshot(old, tc.compute_snapshot(self.root, "T-0001"))
        self.assertEqual([(x["node"], x["reason"]) for x in r], [("T-0003", "dependency-changed")])

    def test_edge_changed(self) -> None:
        self.arc()
        old = tc.compute_snapshot(self.root, "T-0001")
        write_ticket(self.root, "T-0002", parent="T-0001", edges={"informs": ["T-0003"]})
        r = tc.diff_snapshot(old, tc.compute_snapshot(self.root, "T-0001"))
        self.assertEqual([(x["node"], x["reason"]) for x in r], [("T-0002", "edge-changed")])

    def test_scope_text_changed_and_title(self) -> None:
        self.arc()
        old = tc.compute_snapshot(self.root, "T-0001")
        write_ticket(self.root, "T-0002", parent="T-0001", ask="Do a much bigger thing.")
        r = tc.diff_snapshot(old, tc.compute_snapshot(self.root, "T-0001"))
        self.assertEqual([(x["node"], x["reason"]) for x in r], [("T-0002", "scope-text-changed")])
        write_ticket(self.root, "T-0002", parent="T-0001", title="Retitled")
        r = tc.diff_snapshot(old, tc.compute_snapshot(self.root, "T-0001"))
        self.assertEqual([x["reason"] for x in r], ["scope-text-changed"])

    def test_context_edit_does_not_stale(self) -> None:
        self.arc()
        base = tc.snapshot_sha256(tc.compute_snapshot(self.root, "T-0001"))
        p = self.root / "active" / "T-0002.md"
        p.write_text(p.read_text().replace("ctx", "different context"), encoding="utf-8")
        self.assertEqual(tc.snapshot_sha256(tc.compute_snapshot(self.root, "T-0001")), base)

    def test_appetite_project_and_authority(self) -> None:
        self.arc()
        old = tc.compute_snapshot(self.root, "T-0001")
        write_ticket(self.root, "T-0001", appetite=8)
        write_ticket(self.root, "T-0002", parent="T-0001", project_id="other")
        write_ticket(self.root, "T-0003", parent="T-0001", depends_on=["T-0002"], authorized_by="ORG-109")
        r = tc.diff_snapshot(old, tc.compute_snapshot(self.root, "T-0001"))
        self.assertEqual(sorted((x["node"], x["reason"]) for x in r), [
            ("T-0001", "appetite-or-project-changed"),
            ("T-0002", "appetite-or-project-changed"),
            ("T-0003", "authority-changed"),
        ])

    def test_removed_descendant(self) -> None:
        self.arc()
        old = tc.compute_snapshot(self.root, "T-0001")
        (self.root / "active" / "T-0003.md").unlink()
        r = tc.diff_snapshot(old, tc.compute_snapshot(self.root, "T-0001"))
        self.assertEqual([(x["node"], x["reason"]) for x in r], [("T-0003", "removed-descendant")])

    def test_refuse_cycle(self) -> None:
        write_ticket(self.root, "T-0001", parent="T-0002")
        write_ticket(self.root, "T-0002", parent="T-0001")
        with self.assertRaisesRegex(tc.ContinuationError, "cycle"):
            tc.compute_snapshot(self.root, "T-0001", root="T-0001")

    def test_refuse_missing_ticket_ref_in_walk(self) -> None:
        write_ticket(self.root, "T-0001")
        write_ticket(self.root, "T-0002", parent="T-0001", edges={"implements": ["T-9999"]})
        with self.assertRaisesRegex(tc.ContinuationError, "T-9999"):
            tc.compute_snapshot(self.root, "T-0001")
        write_ticket(self.root, "T-0002", parent="T-0001")
        write_ticket(self.root, "T-0003", parent="T-0002", state="inbox")
        write_ticket(self.root, "T-0004", parent="T-8888", state="inbox")  # not in walk: fine
        tc.compute_snapshot(self.root, "T-0001")

    def test_refuse_missing_root_and_dangling_default_root(self) -> None:
        write_ticket(self.root, "T-0002", parent="T-0001")
        with self.assertRaisesRegex(tc.ContinuationError, "T-0001"):
            tc.compute_snapshot(self.root, "T-0002")  # default root = missing parent
        with self.assertRaisesRegex(tc.ContinuationError, "not found"):
            tc.compute_snapshot(self.root, "T-4242")

    def test_non_ticket_refs_are_opaque(self) -> None:
        write_ticket(self.root, "T-0001", nearest_intent_ref="project:pantheon",
                     authorized_by="ORG-109 §1",
                     edges={"implements": ["ORG-109#E1"]})
        write_ticket(self.root, "T-0002", parent="T-0001", nearest_intent_ref="goal:foo")
        snap = tc.compute_snapshot(self.root, "T-0001")
        self.assertEqual(sorted(snap["nodes"]), ["T-0001", "T-0002"])
        self.assertEqual(snap["nodes"]["T-0001"]["implements"], ["ORG-109#E1"])

    def test_refuse_ambiguous_root(self) -> None:
        write_ticket(self.root, "T-0001", state="active")
        write_ticket(self.root, "T-0001", state="inbox")
        with self.assertRaisesRegex(tc.ContinuationError, "ambiguous"):
            tc.compute_snapshot(self.root, "T-0001")

    def test_continuations_dir_does_not_disturb_ticket_readers(self) -> None:
        from tools.ticket_lint import iter_ticket_frontmatter
        self.arc()
        d = self.root / "continuations"
        d.mkdir()
        (d / ("a" * 64 + ".json")).write_text("{}", encoding="utf-8")
        ids = [tid for _s, tid, _f in iter_ticket_frontmatter(self.root)]
        self.assertEqual(sorted(ids), ["T-0001", "T-0002", "T-0003"])
        g = tl.build_graph(self.root, frozenset())
        self.assertEqual(sorted(g.nodes), ["T-0001", "T-0002", "T-0003"])
        self.assertEqual(g.unparseable, [])
        tc.compute_snapshot(self.root, "T-0001")


def fake_identity(manifest, seat):
    return {"seat": seat, "harness": "claude" if seat != "cx" else "codex",
            "model": "m-" + seat}


class TestStorage(_Tree):
    def test_write_immutable_and_lookup(self) -> None:
        d = self.root / "continuations"
        obj = {"kind": "request", "x": 1}
        ref, path = tc.write_immutable(d, obj, prefix="CQ")
        self.assertTrue(ref.startswith("CQ-") and len(ref) == 3 + 16)
        self.assertEqual(path.name, tc.sha256_hex(tc.canonical_json(obj)) + ".json")
        with self.assertRaisesRegex(tc.ContinuationError, "exists|immutable"):
            tc.write_immutable(d, obj, prefix="CQ")
        loaded, p2 = tc.load_record(d, ref)
        self.assertEqual(loaded, obj)
        self.assertEqual(p2, path)

    def test_tamper_is_malformed(self) -> None:
        d = self.root / "continuations"
        ref, path = tc.write_immutable(d, {"kind": "request", "x": 1}, prefix="CQ")
        path.write_text(json.dumps({"kind": "request", "x": 2}), encoding="utf-8")
        with self.assertRaisesRegex(tc.ContinuationError, "malformed"):
            tc.load_record(d, ref)

    def test_unknown_and_ambiguous_prefix(self) -> None:
        d = self.root / "continuations"
        d.mkdir()
        with self.assertRaisesRegex(tc.ContinuationError, "no record"):
            tc.load_record(d, "CQ-0000000000000000")
        for name in ("ab" * 8 + "0" * 48, "ab" * 8 + "1" * 48):
            (d / f"{name}.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(tc.ContinuationError, "ambiguous"):
            tc.load_record(d, "CQ-" + "ab" * 8)


class TestFlow(_Tree):
    """request -> record -> show with the ticket-writer injected (no git)."""

    def setUp(self) -> None:
        super().setUp()
        self.arc()
        self.cdir = self.root / "continuations"

    def request(self, **kw):
        args = dict(tickets_root=self.root, manifest=Path("unused"), tid="T-0003", root=None,
                    decision=DECISION, proposer_seat="orchestrator", now=NOW, resolver=fake_identity)
        args.update(kw)
        return tc.make_request(**args)

    def test_request_record_show_fresh(self) -> None:
        ref_q, path_q = self.request()
        req, _ = tc.load_record(self.cdir, ref_q)
        self.assertEqual(req["kind"], "request")
        self.assertEqual(req["proposer"], {"seat": "orchestrator", "harness": "claude", "model": "m-orchestrator"})
        self.assertEqual(req["snapshot_sha256"], tc.snapshot_sha256(req["snapshot"]))
        self.assertEqual(req["root"], "T-0001")
        self.assertEqual(req["decision"], DECISION)
        self.assertEqual(req["ts"], NOW)

        written: dict = {}
        ref_r, path_r, _ = tc.make_receipt(
            tickets_root=self.root, manifest=Path("unused"), tid="T-0003", request_ref=ref_q,
            challenger_seat="cx", disposition="assent", now=NOW, resolver=fake_identity,
            set_continuation=lambda p, ref: written.update(path=p, ref=ref),
        )
        self.assertTrue(ref_r.startswith("CR-"))
        self.assertEqual(written["ref"], ref_r)
        self.assertEqual(written["path"], self.root / "active" / "T-0003.md")
        rec, _ = tc.load_record(self.cdir, ref_r)
        self.assertEqual(rec["kind"], "receipt")
        self.assertEqual(rec["request_ref"], ref_q)
        self.assertEqual(rec["challenger"]["model"], "m-cx")
        self.assertEqual(rec["challenger"]["harness"], "codex")
        self.assertEqual(rec["disposition"], "assent")
        self.assertEqual(rec["snapshot"], req["snapshot"])
        self.assertEqual(rec["decision"], DECISION)
        self.assertIsNone(rec["supersedes"])

        report = tc.show_report(self.root, "T-0003", continuation=ref_r)
        self.assertEqual(report["status"], "FRESH")
        self.assertEqual(report["reasons"], [])
        self.assertIn("FRESH", tc.render_report(report))

    def _record(self, ref_q, *, continuation_field=None, challenger="cx", disposition="assent"):
        return tc.make_receipt(
            tickets_root=self.root, manifest=Path("unused"), tid="T-0003", request_ref=ref_q,
            challenger_seat=challenger, disposition=disposition, now=NOW, resolver=fake_identity,
            set_continuation=lambda p, ref: None, current_continuation=continuation_field,
        )

    def test_stale_after_expansion_names_reason(self) -> None:
        ref_q, _ = self.request()
        ref_r, _, _ = self._record(ref_q)
        write_ticket(self.root, "T-0009", parent="T-0003", state="inbox")
        report = tc.show_report(self.root, "T-0003", continuation=ref_r)
        self.assertEqual(report["status"], "STALE")
        self.assertEqual([(r["node"], r["reason"]) for r in report["reasons"]],
                         [("T-0009", "new-descendant")])
        self.assertIn("new-descendant", tc.render_report(report))
        self.assertIn("T-0009", tc.render_report(report))

    def test_status_churn_does_not_stale(self) -> None:
        ref_q, _ = self.request()
        ref_r, _, _ = self._record(ref_q)
        shutil.move(str(self.root / "active" / "T-0002.md"), str(self.root / "done" / "T-0002.md"))
        self.assertEqual(tc.show_report(self.root, "T-0003", continuation=ref_r)["status"], "FRESH")

    def test_supersedes_predecessor(self) -> None:
        ref_q, _ = self.request()
        first, _, _ = self._record(ref_q)
        second, _, _ = self._record(ref_q, continuation_field=first, disposition="dispute")
        rec, _ = tc.load_record(self.cdir, second)
        self.assertEqual(rec["supersedes"], first)
        self.assertEqual(tc.load_record(self.cdir, first)[0]["disposition"], "assent")

    def test_record_refuses_when_request_already_stale(self) -> None:
        ref_q, _ = self.request()
        write_ticket(self.root, "T-0009", parent="T-0003", state="inbox")
        with self.assertRaisesRegex(tc.ContinuationError, "stale"):
            self._record(ref_q)
        self.assertEqual(len(list(self.cdir.glob("*.json"))), 1)  # only the request

    def test_record_rejects_bad_inputs(self) -> None:
        ref_q, _ = self.request()
        with self.assertRaises(tc.ContinuationError):
            self._record(ref_q, disposition="maybe")
        with self.assertRaises(tc.ContinuationError):
            tc.make_receipt(
                tickets_root=self.root, manifest=Path("unused"), tid="T-0002", request_ref=ref_q,
                challenger_seat="cx", disposition="assent", now=NOW, resolver=fake_identity,
                set_continuation=lambda p, r: None)  # request belongs to T-0003
        ref_r, _, _ = self._record(ref_q)
        with self.assertRaisesRegex(tc.ContinuationError, "not a request"):
            self._record(ref_r)

    def test_authorized_by_copied_from_ticket(self) -> None:
        write_ticket(self.root, "T-0003", parent="T-0001", depends_on=["T-0002"],
                     authorized_by="operator:tg:2385")
        ref_q, _ = self.request()
        req, _ = tc.load_record(self.cdir, ref_q)
        self.assertEqual(req["authorized_by"], "operator:tg:2385")

    def test_show_malformed_and_refused(self) -> None:
        ref_q, _ = self.request()
        ref_r, _, _ = self._record(ref_q)
        _, path = tc.load_record(self.cdir, ref_r)
        path.write_text("{}", encoding="utf-8")
        self.assertEqual(tc.show_report(self.root, "T-0003", continuation=ref_r)["status"], "MALFORMED")
        ref_r2, _, _ = self._record(ref_q, disposition="defer")
        write_ticket(self.root, "T-0001", parent="T-0003")  # introduce a cycle
        rep = tc.show_report(self.root, "T-0003", continuation=ref_r2)
        self.assertEqual(rep["status"], "REFUSED")

    def test_show_without_continuation(self) -> None:
        self.assertEqual(tc.show_report(self.root, "T-0003", continuation=None)["status"], "NONE")


class TestCliWiring(unittest.TestCase):
    # Reuse the mocked-git fixture WITHOUT inheriting (and re-running) its tests.
    setUp = _tt.TestFullLifecycleGitCommands.setUp
    tearDown = _tt.TestFullLifecycleGitCommands.tearDown
    _git_kinds_after = _tt.TestFullLifecycleGitCommands._git_kinds_after

    def _args(self, **kw):
        a = MagicMock()
        for k, v in kw.items():
            setattr(a, k, v)
        return a

    def test_parser_registers_verbs(self) -> None:
        parser = ticket._build_parser()
        ns = parser.parse_args(["continuation", "show", "T-0001"])
        self.assertEqual(ns.continuation_cmd, "show")
        ns = parser.parse_args(["continuation", "request", "T-0001", "--decision", "d.json",
                                "--proposer-seat", "orchestrator", "--root", "T-0001"])
        self.assertEqual(ns.proposer_seat, "orchestrator")
        ns = parser.parse_args(["continuation", "record", "T-0001", "--request", "CQ-x",
                                "--challenger-seat", "specialist", "--disposition", "assent"])
        self.assertEqual(ns.disposition, "assent")
        ns = parser.parse_args(["continuation", "challenge", "T-0001", "--message", "mail.json",
                                "--challenger-seat", "codex"])
        self.assertEqual(ns.continuation_cmd, "challenge")
        with self.assertRaises(SystemExit):  # seat flags have no default
            with patch("sys.stderr"):
                parser.parse_args(["continuation", "request", "T-0001", "--decision", "d.json"])

    def test_file_authorized_by_validated_and_persisted(self) -> None:
        os.environ["PANTHEON_ACTOR"] = "orchestrator"
        self.addCleanup(os.environ.pop, "PANTHEON_ACTOR", None)
        base = dict(
            requester="orchestrator", target="role:engineering_orchestrator", title="T", labels="x",
            depends_on=None, stale_after=None, not_before=None, ratifiable_file=None, ask="a",
            context="c", no_push=False, spawn_impl=False, terminal=False, impl_title=None,
            impl_ask=None, appetite="5", bet_ref=None, impl_target=None, no_file=None,
            serves="persist authorized_by on a filed ticket",  # T-6105: serves + appetite
            orphan="test fixture: authorized_by", authorized_by="ORG-109 §1")
        ticket.cmd_file(self._args(**base))
        inbox = list((self.root / "tickets" / "inbox").iterdir())
        self.assertEqual(len(inbox), 1)
        fields, _ = ticket.parse_front_matter(inbox[0].read_text())
        self.assertEqual(fields["authorized_by"], "ORG-109 §1")
        with self.assertRaises(ticket.TicketRefusal):
            ticket.cmd_file(self._args(**{**base, "authorized_by": "because I said"}))
        self.assertEqual(len(list((self.root / "tickets" / "inbox").iterdir())), 1)

    def test_cli_request_record_show_end_to_end(self) -> None:
        os.environ["PANTHEON_ACTOR"] = "orchestrator"
        self.addCleanup(os.environ.pop, "PANTHEON_ACTOR", None)
        troot = self.root / "tickets"
        write_ticket(troot, "T-0001", appetite=5)
        write_ticket(troot, "T-0002", parent="T-0001", state="inbox")
        dpath = self.root / "decision.json"
        dpath.write_text(json.dumps(DECISION), encoding="utf-8")
        with patch.object(tc, "seat_identity", fake_identity), \
                patch.object(cc, "admit_request") as admission:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ticket.cmd_continuation(self._args(
                    continuation_cmd="request", ticket="T-0002", decision=str(dpath),
                    proposer_seat="orchestrator", root=None, no_push=False))
                qref = out.getvalue().split()[-1]
                self.assertTrue(qref.startswith("CQ-"))
                ticket.cmd_continuation(self._args(
                    continuation_cmd="record", ticket="T-0002", request=qref,
                    challenger_seat="cx", disposition="assent", no_push=False))
                rref = out.getvalue().split()[-2]
                ticket.cmd_continuation(self._args(continuation_cmd="show", ticket="T-0002"))
        admission.assert_called_once()
        self.assertEqual(admission.call_args.kwargs["request_ref"], qref)
        self.assertEqual(admission.call_args.kwargs["frozen_package"]["kind"], "request")
        self.assertTrue(rref.startswith("CR-"))
        text = (troot / "inbox" / "T-0002.md").read_text()
        fields, _ = ticket.parse_front_matter(text)
        self.assertEqual(fields["continuation"], rref)
        self.assertIn(f"continuation receipt {rref} recorded", text)
        self.assertIn("snapshot:    FRESH", out.getvalue())
        commits = [c.args[0] for c in self.mock_run.call_args_list
                   if c.args[0][:2] == ["git", "commit"]]
        self.assertEqual(len(commits), 2)  # one per write verb; record = ONE commit
        adds = [c.args[0] for c in self.mock_run.call_args_list if c.args[0][:2] == ["git", "add"]]
        self.assertTrue(any("tickets/inbox/T-0002.md" in a and any(
            "continuations/" in p for p in a) for a in adds))

    def test_cli_challenge_uses_internal_record_adapter(self) -> None:
        message = self.root / "challenge.json"
        message.write_text("{}", encoding="utf-8")

        def exercise(_payload, **kwargs):
            self.assertEqual(kwargs["expected_ticket"], "T-0002")
            kwargs["request_loader"]("CQ-1234567890abcdef")
            return kwargs["recorder"](
                ticket="T-0002", request_ref="CQ-1234567890abcdef",
                challenger_seat="codex",
                challenger_identity={"seat": "codex", "harness": "codex", "model": "gpt-6-astra"},
                disposition="assent", challenge_origin=True,
            )

        with patch.object(cc, "process_challenge", side_effect=exercise), \
                patch.object(tc, "load_record", return_value=({}, Path("request.json"))) as load, \
                patch.object(ticket, "_continuation_record", return_value="CR-1234567890abcdef") as record:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = ticket.cmd_continuation(self._args(
                    continuation_cmd="challenge", ticket="T-0002", message=str(message),
                    challenger_seat="codex", no_push=True))
        self.assertEqual(result, 0)
        self.assertIn("CR-1234567890abcdef", out.getvalue())
        load.assert_called_once_with(
            self.root / "tickets" / tc.CONTINUATIONS_DIRNAME, "CQ-1234567890abcdef")
        record.assert_called_once_with(
            tid="T-0002", request_ref="CQ-1234567890abcdef", challenger_seat="codex",
            challenger_identity={"seat": "codex", "harness": "codex", "model": "gpt-6-astra"},
            disposition="assent", challenge_origin=True, no_push=True)

    def _claim_kinds(self, tid: str, **ticket_kw) -> list[str]:
        write_ticket(self.root / "tickets", tid, state="inbox", **ticket_kw)
        mark = len(self.mock_run.call_args_list)
        ticket.cmd_claim(self._args(ticket=tid, no_push=False))
        self.assertTrue((self.root / "tickets" / "active" / f"{tid}.md").exists())
        return self._git_kinds_after(mark)

    def test_claim_does_not_consult_continuation_state(self) -> None:
        os.environ["PANTHEON_ACTOR"] = "orchestrator"
        self.addCleanup(os.environ.pop, "PANTHEON_ACTOR", None)
        plain = self._claim_kinds("T-0041")
        (self.root / "tickets" / "active" / "T-0041.md").unlink()  # clear the WIP slot
        # a ticket with a stale/garbage receipt and any continuation module call blowing up
        cdir = self.root / "tickets" / "continuations"
        cdir.mkdir()
        (cdir / ("f" * 64 + ".json")).write_text("{ not json", encoding="utf-8")
        boom = MagicMock(side_effect=AssertionError("claim consulted continuation state"))
        names = ("compute_snapshot", "load_record", "show_report", "diff_snapshot",
                 "make_request", "make_receipt", "seat_identity")
        with patch.multiple(tc, **{n: boom for n in names}):
            stale = self._claim_kinds("T-0042", continuation="CR-ffffffffffffffff")
        boom.assert_not_called()
        self.assertEqual(plain, stale)

    def test_file_claim_resolve_unchanged_without_new_fields(self) -> None:
        os.environ["PANTHEON_ACTOR"] = "orchestrator"
        self.addCleanup(os.environ.pop, "PANTHEON_ACTOR", None)
        tid = "T-0043"
        write_ticket(self.root / "tickets", tid, state="inbox")
        ticket.cmd_claim(self._args(ticket=tid, no_push=False))
        ticket.cmd_resolve(self._args(ticket=tid, with_summary="ok", no_push=False))
        text = (self.root / "tickets" / "done" / f"{tid}.md").read_text()
        fields, _ = ticket.parse_front_matter(text)
        self.assertEqual(fields["state"], "done")
        self.assertNotIn("continuation", fields)
        self.assertNotIn("authorized_by", fields)
        self.assertFalse((self.root / "tickets" / "continuations").exists())


if __name__ == "__main__":
    unittest.main()
