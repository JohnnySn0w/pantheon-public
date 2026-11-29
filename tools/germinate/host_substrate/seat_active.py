"""T-6622: the per-seat ``active:<account>`` observation seam (read-only; Recovery D15 ruling E).

``plan_remove`` (per-seat retire) and the T-6565 un-retire branch read ``active:<account>`` from the
observed subjects. This module builds the callable the handler installs as ``seat_observer``:

* ``observer(runner, account)`` performs a FRESH, read-only observation on EVERY call (never a stored
  value, or the actuation guard would be a no-op). Any exception it raises means "could not ask".
* ``describe_survivors(runner, account)`` is the best-effort, bounded, read-only detail a LIVE refusal
  quotes (pid, comm, cgroup/unit). It never raises and never decides anything.

Nothing here mutates: no stop, no linger change. The retire's own ``linger.disable`` step is what makes
logind stop the user manager (see the handler docstring). The runner is injected; this module has no
default runner and imports no subprocess.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from tools._organ_lifecycle import CommandRunner
from tools.germinate.host_substrate import ports as P

ACTIVE_PREFIX = "active:"


def observe_active(runner: CommandRunner, account: str) -> bool:
    """One fresh read-only observation. True = LIVE, False = QUIET; raises on any failure."""

    return P.observe(runner, ACTIVE_PREFIX + account)


def observer(runner: CommandRunner, account: str) -> Callable[[], Mapping[str, bool]]:
    """``{active:<account>: bool}``, re-read on every call, for exactly this one account."""

    P.observe_argv(ACTIVE_PREFIX + account)  # shape-checks the account operand now (ObservationError)

    def read() -> Mapping[str, bool]:
        return {ACTIVE_PREFIX + account: observe_active(runner, account)}

    return read


def describe_survivors(runner: CommandRunner, account: str) -> str:
    """Best-effort survivor detail for a refusal message. Never raises; empty/failed reads say so."""

    try:
        rows = P.parse_survivors(runner.run(P.survivors_argv(account)))
    except Exception:  # noqa: BLE001 -- detail must never mask or flip the refusal it decorates
        return "survivors: could not be listed"
    return "survivors (pid comm cgroup): " + "; ".join(rows) if rows else "survivors: none listed"


def install(handler, runner: CommandRunner, account: str) -> None:
    """Install the fresh-read observer and the survivor detail on a ``HostSubstrateSim`` for ONE account."""

    handler.seat_observer = observer(runner, account)
    handler.seat_survivors = lambda acct: describe_survivors(runner, acct)
