"""T-6605 (ORG-109 B1): continuation request / receipt records and the lineage
snapshot identity.  RECORD-ONLY: nothing here refuses a claim, dispatch or any
other existing verb.  The only refusals are inside the three `ticket.py
continuation` verbs (cycle, dangling in-walk ticket ref, ambiguous root, bad
input).  Enforcement is B4; challenge transport is B2.

Storage: content-addressed immutable JSON under ``tickets/continuations/``.
The filename is the sha256 of the canonical JSON; the ref is ``CQ-``/``CR-``
plus the first 16 hex.  A superseding receipt points at its predecessor.

ticket.py stays thin wiring; the ticket-text rewrite (ORG-021 registry check
and git commit) is injected as ``set_continuation`` and done by the caller.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from tools import ticket_lineage as tl

SCHEMA = "ticket-continuation/v1"
SNAPSHOT_SCHEMA = "continuation-snapshot/v1"
CONTINUATIONS_DIRNAME = "continuations"

# Descendants are found over exactly the ORG-065 default up-walk edge set
# (nearest_intent_ref ticket refs, parent_ticket, implements, verifies,
# ratifies).  depends_on / supersedes / informs are per-node MATERIAL (a change
# stales the receipt) but not traversal edges: a ticket that merely depends on
# the root is not a descendant of the arc.
TRAVERSAL_EDGES: tuple[str, ...] = tl.DEFAULT_UP_FIELDS

_EDGE_MATERIAL = ("implements", "verifies", "supersedes", "informs", "ratifies")
DISPOSITIONS = ("assent", "dispute", "defer")

_AUTH_RE = re.compile(r"(?:ORG-\d+(?: ?§[0-9A-Za-z][0-9A-Za-z._-]*)?|T-\d{4,}|operator:tg:\d+)")
_TID_RE = re.compile(r"T-\d{4,}")
_REF_RE = re.compile(r"(CQ|CR)-([0-9a-f]{16})")


class ContinuationError(Exception):
    """A continuation-verb refusal (never raised by claim or any other verb)."""


# ---------------------------------------------------------------- validation

def validate_authorized_by(value: str) -> str:
    """A ratified artifact ref (ORG-NNN, optionally with a §; T-NNNN) or
    operator:tg:<digits>.  Exact match; no trimming."""
    if not isinstance(value, str) or not _AUTH_RE.fullmatch(value):
        raise ContinuationError(
            f"authorized_by {value!r}: expected ORG-NNN[ §x], T-NNNN or operator:tg:<digits>")
    return value


def validate_decision(obj) -> dict:
    """Minimal decision-object shape: >=2 options (unique ids, at least one of
    kind stop|defer), named dimensions, a ceiling.  Extra keys are preserved."""
    if not isinstance(obj, dict):
        raise ContinuationError("decision must be a JSON object")
    options = obj.get("options")
    if not isinstance(options, list) or len(options) < 2:
        raise ContinuationError("decision.options: need a list of at least 2 options")
    ids: set[str] = set()
    for opt in options:
        if not isinstance(opt, dict) or not str(opt.get("id", "")).strip() \
                or not str(opt.get("summary", "")).strip():
            raise ContinuationError("decision.options: each option needs a non-empty id and summary")
        if opt["id"] in ids:
            raise ContinuationError(f"decision.options: duplicate id {opt['id']!r}")
        ids.add(opt["id"])
    if not any(o.get("kind") in ("stop", "defer") for o in options):
        raise ContinuationError("decision.options: one option must have kind 'stop' or 'defer'")
    dims = obj.get("dimensions")
    if not isinstance(dims, list) or not dims or not all(isinstance(d, str) and d.strip() for d in dims):
        raise ContinuationError("decision.dimensions: need a non-empty list of dimension names")
    ceiling = obj.get("ceiling")
    if not ((isinstance(ceiling, str) and ceiling.strip()) or (isinstance(ceiling, dict) and ceiling)):
        raise ContinuationError("decision.ceiling: need a non-empty string or object")
    return obj


# ------------------------------------------------------------------ identity

def seat_identity(manifest: Path, seat: str) -> dict:
    """{seat, harness, model} from the seat's instance.yaml binding.  The seat
    name is the only input; the model is never caller-supplied."""
    if not isinstance(seat, str) or not seat.strip():
        raise ContinuationError("seat must be a non-empty seat name")
    from tools import persona_bringup
    try:
        binding = persona_bringup.load_binding(Path(manifest), seat)
    except Exception as exc:  # unknown seat, unreadable manifest, ...
        raise ContinuationError(f"seat {seat!r}: cannot resolve from instance.yaml ({exc})") from exc
    model = binding.launch.model
    if not isinstance(model, str) or not model.strip():
        raise ContinuationError(f"seat {seat!r}: no model configured in instance.yaml")
    return {"seat": seat, "harness": binding.configured_harness, "model": model}


def _identity(resolver, manifest, seat) -> dict:
    return (resolver or seat_identity)(manifest, seat)


# ------------------------------------------------------------ canonical/hash

def canonical_json(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot_sha256(snapshot: dict) -> str:
    return sha256_hex(canonical_json(snapshot))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ snapshot

def _states() -> tuple[str, ...]:
    from tools.ticket_lint import STATES
    return tuple(STATES)


def _norm_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    return sorted(str(v).strip() for v in value if str(v).strip())


def _opt_str(value):
    if value is None:
        return None
    text = str(value).strip()
    return None if text in ("", "null") else text


def _scope_sha(body: str) -> str:
    title = ""
    ask: list[str] = []
    in_ask = False
    for line in body.splitlines():
        if not title and line.startswith("# "):
            title = line[2:].strip()
            continue
        if line.startswith("## "):
            in_ask = line.strip() == "## Ask"
            continue
        if in_ask:
            ask.append(line)
    text = title + "\n" + " ".join(" ".join(ask).split())
    return sha256_hex(text.encode("utf-8"))


def _find_ticket_path(tickets_root: Path, tid: str) -> Path:
    hits = [tickets_root / s / f"{tid}.md" for s in _states() if (tickets_root / s / f"{tid}.md").is_file()]
    if not hits:
        raise ContinuationError(f"ticket {tid} not found")
    if len(hits) > 1:
        raise ContinuationError(f"ticket {tid} is ambiguous: present in {len(hits)} state dirs")
    return hits[0]


def _read_ticket(tickets_root: Path, tid: str):
    from tools.ticket_lint import parse_front_matter
    path = _find_ticket_path(tickets_root, tid)
    fields, body = parse_front_matter(path.read_text(encoding="utf-8"))
    return path, fields, body


def compute_snapshot(tickets_root: Path, tid: str, root: str | None = None) -> dict:
    """Canonical lineage snapshot of the arc rooted at `root` (default: the
    ticket's parent_ticket, else the ticket itself).  Refuses on a cycle, an
    in-walk ticket ref that does not exist, or an ambiguous/missing root."""
    tickets_root = Path(tickets_root)
    if root is None:
        _p, fields, _b = _read_ticket(tickets_root, tid)
        parent = _opt_str(fields.get("parent_ticket"))
        root = parent if parent else tid
    if not _TID_RE.fullmatch(root):
        raise ContinuationError(f"root {root!r} is not a T-NNNN id")
    graph = tl.build_graph(tickets_root, frozenset(), TRAVERSAL_EDGES)
    if root not in graph.nodes:
        raise ContinuationError(f"root {root} not found")
    result = tl.walk(graph, [root], "down")
    if result["cycles"]:
        cyc = " -> ".join(result["cycles"][0])
        raise ContinuationError(f"lineage cycle under {root}: {cyc}")
    members = [n for n in result["visited"] if graph.is_ticket(n)]
    nodes: dict[str, dict] = {}
    for node in sorted(members):
        # one file per ticket across state dirs
        path = _find_ticket_path(tickets_root, node)  # ambiguous -> refuse
        # every ticket ref the walk relies on must exist (non-ticket refs are opaque)
        refs = {t for _f, t in graph.up.get(node, []) if graph.is_ticket(t)}
        parent = _opt_str(graph.nodes[node].fields.get("parent_ticket"))
        if parent and _TID_RE.fullmatch(parent):
            refs.add(parent)
        for ref in sorted(refs):
            if ref not in graph.nodes:
                raise ContinuationError(f"{node} references {ref}, which does not exist")
        from tools.ticket_lint import parse_front_matter
        fields, body = parse_front_matter(path.read_text(encoding="utf-8"))
        rec = {
            "parent_ticket": _opt_str(fields.get("parent_ticket")),
            "nearest_intent_ref": _opt_str(fields.get("nearest_intent_ref")),
            "depends_on": _norm_list(fields.get("depends_on")),
            "appetite": fields.get("appetite"),
            "project_id": _opt_str(fields.get("project_id")),
            "authorized_by": _opt_str(fields.get("authorized_by")),
            "scope_sha256": _scope_sha(body),
        }
        for name in _EDGE_MATERIAL:
            rec[name] = _norm_list(fields.get(name))
        nodes[node] = rec
    return {
        "schema": SNAPSHOT_SCHEMA,
        "root": root,
        "traversal_edges": list(TRAVERSAL_EDGES),
        "nodes": nodes,
    }


_EDGE_KEYS = ("parent_ticket", "nearest_intent_ref") + _EDGE_MATERIAL
_REASON_ORDER = ("new-descendant", "removed-descendant", "dependency-changed", "edge-changed",
                 "scope-text-changed", "appetite-or-project-changed", "authority-changed")


def diff_snapshot(old: dict, new: dict) -> list[dict]:
    """Named per-node staleness reasons between two snapshots ([] = fresh)."""
    out: list[dict] = []
    old_n, new_n = old.get("nodes", {}), new.get("nodes", {})
    for node in sorted(set(old_n) | set(new_n)):
        if node not in old_n:
            out.append({"node": node, "reason": "new-descendant"})
            continue
        if node not in new_n:
            out.append({"node": node, "reason": "removed-descendant"})
            continue
        a, b = old_n[node], new_n[node]
        reasons = []
        if a.get("depends_on") != b.get("depends_on"):
            reasons.append("dependency-changed")
        if any(a.get(k) != b.get(k) for k in _EDGE_KEYS):
            reasons.append("edge-changed")
        if a.get("scope_sha256") != b.get("scope_sha256"):
            reasons.append("scope-text-changed")
        if a.get("appetite") != b.get("appetite") or a.get("project_id") != b.get("project_id"):
            reasons.append("appetite-or-project-changed")
        if a.get("authorized_by") != b.get("authorized_by"):
            reasons.append("authority-changed")
        for r in reasons:
            out.append({"node": node, "reason": r})
    if old.get("root") != new.get("root"):
        out.insert(0, {"node": new.get("root", "?"), "reason": "root-changed"})
    return out


# ------------------------------------------------------------------- storage

def _cdir(tickets_root: Path) -> Path:
    return Path(tickets_root) / CONTINUATIONS_DIRNAME


def write_immutable(directory: Path, obj: dict, *, prefix: str) -> tuple[str, Path]:
    data = canonical_json(obj)
    digest = sha256_hex(data)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{digest}.json"
    try:
        with open(path, "xb") as fh:
            fh.write(data + b"\n")
    except FileExistsError:
        raise ContinuationError(f"{path.name} already exists; records are immutable") from None
    return f"{prefix}-{digest[:16]}", path


def load_record(directory: Path, ref: str) -> tuple[dict, Path]:
    m = _REF_RE.fullmatch(ref or "")
    if not m:
        raise ContinuationError(f"bad continuation ref {ref!r} (expected CQ-/CR- plus 16 hex)")
    directory = Path(directory)
    hits = sorted(directory.glob(f"{m.group(2)}*.json")) if directory.is_dir() else []
    if not hits:
        raise ContinuationError(f"no record for {ref}")
    if len(hits) > 1:
        raise ContinuationError(f"ref {ref} is ambiguous ({len(hits)} records)")
    path = hits[0]
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContinuationError(f"malformed record {path.name}: {exc}") from exc
    if not isinstance(obj, dict) or sha256_hex(canonical_json(obj)) != path.stem:
        raise ContinuationError(f"malformed record {path.name}: content hash does not match its name")
    return obj, path


# ------------------------------------------------------------- request/record

def _live_ticket(tickets_root: Path, tid: str):
    path, fields, _body = _read_ticket(tickets_root, tid)
    if path.parent.name == "done":
        raise ContinuationError(f"{tid} is done; continuation verbs refuse on done tickets")
    return path, fields


def make_request(*, tickets_root: Path, manifest: Path, tid: str, root: str | None, decision: dict,
                 proposer_seat: str, now: str | None = None, resolver=None) -> tuple[str, Path]:
    """Freeze the decision object, snapshot the lineage, record the proposer;
    write one immutable request record.  Returns (CQ ref, path)."""
    tickets_root = Path(tickets_root)
    validate_decision(decision)
    _path, fields = _live_ticket(tickets_root, tid)
    proposer = _identity(resolver, manifest, proposer_seat)
    snapshot = compute_snapshot(tickets_root, tid, root)
    obj = {
        "schema": SCHEMA, "kind": "request", "ticket": tid, "root": snapshot["root"],
        "decision": decision, "snapshot": snapshot, "snapshot_sha256": snapshot_sha256(snapshot),
        "proposer": proposer, "authorized_by": _opt_str(fields.get("authorized_by")),
        "ts": now or _now(),
    }
    return write_immutable(_cdir(tickets_root), obj, prefix="CQ")


def make_receipt(*, tickets_root: Path, manifest: Path, tid: str, request_ref: str,
                 challenger_seat: str, disposition: str, set_continuation: Callable[[Path, str], None],
                 now: str | None = None, resolver=None,
                 current_continuation: str | None = None) -> tuple[str, Path, Path]:
    """Bind challenger identity + disposition to a request: write the immutable
    receipt, then call ``set_continuation(ticket_path, receipt_ref)`` (the
    caller rewrites the ticket's `continuation:` and commits both in one
    commit).  Returns (CR ref, receipt path, ticket path)."""
    tickets_root = Path(tickets_root)
    if disposition not in DISPOSITIONS:
        raise ContinuationError(f"disposition must be one of {', '.join(DISPOSITIONS)}")
    ticket_path, fields = _live_ticket(tickets_root, tid)
    req, _ = load_record(_cdir(tickets_root), request_ref)
    if req.get("kind") != "request":
        raise ContinuationError(f"{request_ref} is not a request record")
    if req.get("ticket") != tid:
        raise ContinuationError(f"{request_ref} belongs to {req.get('ticket')}, not {tid}")
    live = compute_snapshot(tickets_root, tid, req["root"])
    reasons = diff_snapshot(req["snapshot"], live)
    if reasons:
        names = ", ".join(f"{r['node']}:{r['reason']}" for r in reasons)
        raise ContinuationError(f"request {request_ref} is stale ({names}); file a new request")
    challenger = _identity(resolver, manifest, challenger_seat)
    prior = current_continuation if current_continuation is not None else _opt_str(fields.get("continuation"))
    obj = {
        "schema": SCHEMA, "kind": "receipt", "ticket": tid, "root": req["root"],
        "request_ref": request_ref, "request_sha256": sha256_hex(canonical_json(req)),
        "decision": req["decision"], "snapshot": req["snapshot"],
        "snapshot_sha256": req["snapshot_sha256"],
        "proposer": req["proposer"], "challenger": challenger, "disposition": disposition,
        "authorized_by": _opt_str(fields.get("authorized_by")),
        "supersedes": prior, "ts": now or _now(),
    }
    ref, path = write_immutable(_cdir(tickets_root), obj, prefix="CR")
    try:
        set_continuation(ticket_path, ref)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return ref, path, ticket_path


# ---------------------------------------------------------------------- show

def show_report(tickets_root: Path, tid: str, *, continuation: str | None) -> dict:
    """Receipt + recomputed snapshot.  status: NONE | FRESH | STALE |
    MALFORMED | REFUSED."""
    tickets_root = Path(tickets_root)
    rep: dict = {"ticket": tid, "receipt_ref": continuation, "reasons": []}
    if not continuation:
        rep["status"] = "NONE"
        rep["detail"] = "ticket carries no continuation receipt"
        return rep
    try:
        rec, path = load_record(_cdir(tickets_root), continuation)
        if rec.get("kind") != "receipt" or rec.get("ticket") != tid:
            raise ContinuationError(f"malformed record {path.name}: not a receipt for {tid}")
        for key in ("snapshot", "snapshot_sha256", "proposer", "challenger", "disposition", "root"):
            if key not in rec:
                raise ContinuationError(f"malformed record {path.name}: missing {key}")
        if snapshot_sha256(rec["snapshot"]) != rec["snapshot_sha256"]:
            raise ContinuationError(f"malformed record {path.name}: snapshot hash mismatch")
    except ContinuationError as exc:
        rep["status"] = "MALFORMED"
        rep["detail"] = str(exc)
        return rep
    rep.update({
        "receipt_sha256": path.stem, "request_ref": rec.get("request_ref"),
        "proposer": rec["proposer"], "challenger": rec["challenger"],
        "disposition": rec["disposition"], "authorized_by": rec.get("authorized_by"),
        "supersedes": rec.get("supersedes"), "root": rec["root"],
        "nodes": len(rec["snapshot"].get("nodes", {})), "snapshot_sha256": rec["snapshot_sha256"],
        "ts": rec.get("ts"),
    })
    try:
        live = compute_snapshot(tickets_root, tid, rec["root"])
    except ContinuationError as exc:
        rep["status"] = "REFUSED"
        rep["detail"] = str(exc)
        return rep
    rep["reasons"] = diff_snapshot(rec["snapshot"], live)
    rep["status"] = "STALE" if rep["reasons"] else "FRESH"
    return rep


def render_report(rep: dict) -> str:
    lines = [f"ticket:      {rep['ticket']}", f"receipt:     {rep.get('receipt_ref') or '-'}"]
    if rep["status"] in ("NONE", "MALFORMED"):
        lines.append(f"status:      {rep['status']} ({rep['detail']})")
        return "\n".join(lines)
    ident = lambda i: f"{i['seat']} ({i['harness']}/{i['model']})"  # noqa: E731
    lines += [
        f"sha256:      {rep['receipt_sha256']}",
        f"request:     {rep.get('request_ref')}",
        f"proposer:    {ident(rep['proposer'])}",
        f"challenger:  {ident(rep['challenger'])}",
        f"disposition: {rep['disposition']}",
        f"authority:   {rep.get('authorized_by') or '-'}",
        f"supersedes:  {rep.get('supersedes') or '-'}",
        f"recorded:    {rep.get('ts')}",
        f"root:        {rep['root']}  ({rep['nodes']} nodes, snapshot {rep['snapshot_sha256'][:16]})",
    ]
    if rep["status"] == "REFUSED":
        lines.append(f"snapshot:    REFUSED ({rep['detail']})")
    elif rep["status"] == "FRESH":
        lines.append("snapshot:    FRESH")
    else:
        lines.append("snapshot:    STALE")
        lines += [f"  {r['node']}: {r['reason']}" for r in rep["reasons"]]
    return "\n".join(lines)
