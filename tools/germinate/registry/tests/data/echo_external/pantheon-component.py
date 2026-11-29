"""Echo ORG-080 component planner: DECLARATION-ONLY (T-5965 B / T-6575).

Stdlib-only; it must not import pantheon-config tools.*. The echo organ is
installed, updated and removed by its legacy deploy scripts, not by the
germination engine. This contract only declares them (P1). Every plan_*
function REFUSES with PlanRefused and never returns a plan: an empty plan would
run SATISFIED with zero ops and write an install record that T-5954 would count
as "echo installed" (Recovery D15, no empty plans).

PlanRefused mirrors the exception the internal planners define locally
(tools/germinate/components/action-broker.py); this module cannot import the
engine's, so it declares the equivalent.
"""

from __future__ import annotations


class PlanRefused(RuntimeError):
    """The component refuses to plan: declaration-only, external-deferred."""


_WHY = (
    "echo is declaration-only / external-deferred: the engine does not plan the {leg} leg; "
    "use the legacy path ({legacy}), run by the head role (T-5965)"
)


def _refuse(leg: str, legacy: str):
    raise PlanRefused(_WHY.format(leg=leg, legacy=legacy))


def plan_install(request):
    _refuse("install", "deploy/systemd/install-echo-unit.sh")


def plan_configure(request):
    _refuse("configure", "crates/echo/src/config.rs")


def plan_update(request):
    _refuse("update", "deploy/systemd/upgrade-echo.sh")


def plan_remove(request):
    _refuse("remove", "deploy/systemd/uninstall-echo.sh, never --purge-data")
