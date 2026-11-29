#!/usr/bin/env python3
"""PreToolUse entry shim for worker-guard v2 (T-5695 step 2). The guard body is worker_guard_v2.py.
Wired as the PreToolUse worker-guard hook on every seat (T-5695 step 5 swap).

Contract (v1 shim contract of T-4177, amended by T-6614 for rulebook/policies/hook-failure-direction.md
rules 1/3/4: a security-gating hook fails CLOSED on input it cannot read):
  * stdin is read once. A read failure, blank stdin, invalid JSON or a non-object payload is a
    DENY: exit 2 with one BLOCKED stderr line, produced by _failclosed.run (no break-glass:
    worker-guard is excluded there on purpose).
  * `_definitely_main_thread`: neither the text `agent_type` nor any `\\u` escape appears in the
    payload, so no top-level key can be `agent_type`. For a payload that parsed as a JSON object
    that case exits 0 with no output and imports neither the guard body nor _failclosed (the main
    thread is never restricted; this hook fires on every tool call of every seat).
  * otherwise worker_guard_v2 is imported and given the SAME text plus the start stamp, and its
    main() applies its 5s deadline and the size cap, exactly as before.
This runs at module level, not inside a function, so v2 sees the same stack depth v1's shim gives.
"""

import sys


def _definitely_main_thread(raw):
    return "agent_type" not in raw and "\\u" not in raw


class _ScanContext:
    """The attributes the C scanner reads (the same ones json.JSONDecoder sets)."""

    strict = True
    object_hook = None
    object_pairs_hook = None
    parse_float = float
    parse_int = int
    memo = None

    @staticmethod
    def parse_constant(name):
        return {"NaN": float("nan"), "Infinity": float("inf"), "-Infinity": float("-inf")}[name]


def _is_json_object(raw):
    """True only for text that parses as one JSON object (no other top-level value, no trailing
    junk). Any failure (RecursionError included) is False, which sends the payload to the
    fail-closed runner.

    The C scanner (`_json`) does the parse: `import json` drags in `re` and costs ~12ms on every
    tool call of every seat, and this runs on the main-thread path. If `_json` is unavailable the
    stdlib json module does the same job."""
    try:
        try:
            from _json import make_scanner
        except ImportError:
            import json

            return isinstance(json.loads(raw), dict)
        ws = " \t\n\r"
        start = len(raw) - len(raw.lstrip(ws))
        obj, end = make_scanner(_ScanContext())(raw, start)
        return isinstance(obj, dict) and not raw[end:].strip(ws)
    except Exception:  # StopIteration (no value), ValueError (bad JSON), RecursionError, ...
        return False


def _fail_closed(here, source, started):
    """Deny through the shared runner; never returns. `source` is the file-like it reads."""
    try:
        sys.path.insert(0, here)
        import _failclosed
    except BaseException as exc:  # noqa: BLE001 - an ImportError would exit 1, which fails open
        sys.stderr.write("BLOCKED (worker-guard, fail-closed, T-6614): cannot import _failclosed "
                         f"({exc!r}). Run the hook from the pantheon-config clone, or unwire it "
                         "via the Edit tool.\n")
        sys.exit(2)

    def _reject(_data):
        # run() hands blank stdin over as {}; a payload that reaches here carries no tool call.
        raise _failclosed.Ambiguous("blank or unreadable hook payload")

    _failclosed.run("worker-guard", _reject, stdin=source, started_monotonic=started)


class _Unreadable:
    def __init__(self, exc):
        self.exc = exc

    def read(self):
        raise self.exc


if __name__ == "__main__":
    # `time` is a builtin already loaded at startup: a sys.modules lookup, not an import.
    import time

    started = time.monotonic()
    import os

    here = os.path.dirname(os.path.realpath(__file__))
    try:
        raw = sys.stdin.read()
    except BaseException as exc:  # noqa: BLE001
        _fail_closed(here, _Unreadable(exc), started)
    if not _is_json_object(raw):
        import io

        _fail_closed(here, io.StringIO(raw), started)  # run() re-reads it, names the cause, exits 2
    if _definitely_main_thread(raw):
        sys.exit(0)  # main thread: silent allow, nothing else imported
    # Unconditional and FIRST, as in v1's shim: a decoy earlier on sys.path must not win.
    sys.path.insert(0, here)
    import worker_guard_v2

    worker_guard_v2.main(raw, started_monotonic=started)
