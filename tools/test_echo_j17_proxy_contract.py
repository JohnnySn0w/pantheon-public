"""T-6724: contract test, every J17 URL shape echo emits passes the real credential-proxy policy.

Echo's J17 adapter (echo-prismatic crates/echo-adapter-j17/src/store.rs, erasure.rs) builds five
path shapes from spec.aggregate_types in crates/echo-adapter-j17/spec/echo.json, percent-encoding
each segment with `encode_segment` (store.rs:25-50). The live proxy entry for cred:j17/echo-test
(tools/credential_proxy.credentials.t2870.json) must admit every one of them, or echo fails live
while its own tests (which use a proxy double) stay green: the 2026-11-16 enrollment outage, where
every enrollment/* append was refused for its %2F (T-6716, T-6720 audit gap G3).

tools/fixtures/echo_j17/spec_events.json is a snapshot of the spec's aggregate -> event map, so the
test runs where no echo checkout exists (CI). When one does exist (ECHO_PRISMATIC_DIR, default
/home/claude/echo-prismatic), the snapshot is checked against it. Refresh after an echo spec change:

    python3 tools/test_echo_j17_proxy_contract.py --refresh
"""
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import credential_proxy as cp  # noqa: E402

CREDS = ROOT / "tools" / "credential_proxy.credentials.t2870.json"
SNAPSHOT = ROOT / "tools" / "fixtures" / "echo_j17" / "spec_events.json"
SPEC_REL = "crates/echo-adapter-j17/spec/echo.json"
J17_REF = "cred:j17/echo-test"
CONV = "8702d027-3c93-405b-b800-ed16901280ec"  # a real conversation-id shape (uuid v4)

# Mirror of echo's PATH_SEGMENT set (store.rs): controls, space, " # < > ? ` { } % and /.
_ENCODE = {c: f"%{ord(c):02X}" for c in ' "#<>?`{}%/'}


def encode_segment(segment: str) -> str:
    out = []
    for ch in segment:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"%{ord(ch):02X}")
        elif ord(ch) > 0x7F:
            out.extend(f"%{b:02X}" for b in ch.encode("utf-8"))
        else:
            out.append(_ENCODE.get(ch, ch))
    return "".join(out)


def _spec_from_checkout(echo_dir: Path) -> dict:
    spec = json.loads((echo_dir / SPEC_REL).read_text())["spec"]["aggregate_types"]
    return {a: sorted(v.get("events", {})) for a, v in sorted(spec.items())}


def _snapshot() -> dict:
    return json.loads(SNAPSHOT.read_text())["aggregates"]


def echo_requests(aggregates: dict):
    """(method, path) for every shape echo's J17 adapter builds."""
    yield "POST", "/_projections/query"                                   # store.rs:344
    for agg, events in aggregates.items():
        a, i = encode_segment(agg), encode_segment(CONV)
        yield "GET", f"/{a}"                                              # erasure.rs:1003 discovery
        yield "GET", f"/{a}/{i}"                                          # store.rs:261
        yield "GET", f"/{a}/{i}/events"                                   # store.rs:197, erasure.rs:1036
        for ev in events:
            yield "POST", f"/{a}/{i}/{encode_segment(ev)}"                # store.rs:132 append


class EchoJ17ProxyContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cred = cp.load_credentials(str(CREDS)).get(J17_REF)
        (cls.dest,) = cred.destinations
        cls.aggregates = _snapshot()

    def test_snapshot_is_nonempty_and_has_the_enrollment_events(self):
        self.assertGreaterEqual(len(self.aggregates), 12)
        self.assertIn("enrollment/did_capture_consent", self.aggregates["enrollment"])

    def test_every_echo_request_shape_is_admitted(self):
        refused = [(m, p) for m, p in echo_requests(self.aggregates)
                   if m not in self.dest.methods or not cp._request_path_ok(self.dest, p)]
        self.assertEqual(refused, [], "echo J17 request shapes the live proxy policy would refuse")

    def test_policy_prefixes_cover_exactly_the_spec_aggregates(self):
        # A new aggregate in echo's spec without a proxy prefix fails live; a stale prefix is surface.
        want = sorted(["/" + a for a in self.aggregates] + ["/_projections/query"])
        self.assertEqual(sorted(self.dest.path_prefixes), want)

    def test_namespaced_event_types_need_the_encoded_slash_opt_in(self):
        # Pins WHY the j17 destination opts in: without it, every namespaced append is refused.
        namespaced = [ev for evs in self.aggregates.values() for ev in evs if "/" in ev]
        self.assertTrue(namespaced)
        self.assertTrue(self.dest.allow_encoded_slash)
        plain = cp.Destination(self.dest.host, self.dest.port, self.dest.methods, self.dest.path_prefixes,
                               self.dest.allow_private, False)
        agg = namespaced[0].split("/", 1)[0]
        self.assertFalse(cp._request_path_ok(plain, f"/{agg}/{CONV}/{encode_segment(namespaced[0])}"))

    def test_encode_segment_matches_echo(self):
        self.assertEqual(encode_segment("enrollment/did_offer"), "enrollment%2Fdid_offer")
        self.assertEqual(encode_segment("a b%c"), "a%20b%25c")
        self.assertEqual(encode_segment("x?#"), "x%3F%23")

    def test_snapshot_matches_echo_checkout_when_present(self):
        echo_dir = Path(os.environ.get("ECHO_PRISMATIC_DIR", "/home/claude/echo-prismatic"))
        try:
            current = _spec_from_checkout(echo_dir)
        except OSError as e:  # absent, or present but unreadable (CI runners see /home/claude, no access)
            self.skipTest(f"no readable echo checkout at {echo_dir}: {type(e).__name__}")
        self.assertEqual(current, self.aggregates,
                         "echo's J17 spec changed: refresh with "
                         "python3 tools/test_echo_j17_proxy_contract.py --refresh, then re-run")


def _refresh() -> None:
    echo_dir = Path(os.environ.get("ECHO_PRISMATIC_DIR", "/home/claude/echo-prismatic"))
    doc = json.loads(SNAPSHOT.read_text())
    doc["aggregates"] = _spec_from_checkout(echo_dir)
    SNAPSHOT.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
    print(f"refreshed {SNAPSHOT} from {echo_dir / SPEC_REL}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--refresh"]:
        _refresh()
    else:
        unittest.main()
