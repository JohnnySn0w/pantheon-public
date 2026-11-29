"""The operator-only entry for the live kino leg (T-6587 PR-2, Recovery D15 Q1/Q4, K2). DARK.

    python3 -I -c 'import sys; sys.path.insert(0, "<repo root>"); from tools.germinate.kino_operator import main; \
raise SystemExit(main(sys.argv[1:]))' <leg> --live [...]

(``-I -m tools.germinate.kino_operator`` cannot work as typed: isolated mode drops the working directory from
``sys.path``, so ``-m`` finds no ``tools`` package. Running this file as ``__main__`` therefore REFUSES unless the
interpreter is isolated; the ``-c`` form above is the isolated one, like ``seat_child``'s.)

Legs: ``observe`` (read-only, prints the live observation), ``attest`` (the engine ``install`` leg: one
``kino.adopt-attest`` op, operator store only), ``update`` (``--from-rev`` and ``--to-rev``), and ``rollback``
(``--run RUN_ID``: the engine's receipt-anchored undo of a halted run).

Two steps (L10). ``attest`` and ``update`` first PRINT a plan (no mutation) and its digest. Applying needs
``--confirm-plan <sha256:digest>``, passed through to the engine's ``--plan-digest`` check (it re-plans and refuses a
different plan), and an explicit ``--accept-gates`` (bare: every operator-class gate; or ``id,id``). ``rollback`` needs
``--run`` and ``--accept-gates`` (the operator's explicit acknowledgement that a rollback redeploys over the live
deployment). Without ``--live`` every leg refuses as a usage error before anything is built.

The engine route is kept (WAL, receipts, ``rollback --run``): the engine is driven with
``Engine.from_checkout(None, ..., backend_factory=kino_operator_factory(runner))``. The factory's backend is the dark
gate (``kino_live.KINO_LIVE_ENABLED`` is False in this change), so every leg except the argument checks refuses
with ``refused: kino-pin-disabled`` until a separate reviewed one-line flip at the first supervised fire.

Hold release stays AD's own ``--clear-hold --confirm <sha>`` (K2); remove has no path here (L3: no disable token).
Nothing under ``tools/systemd/``, no cron file and no engine or component module names this module (lint test).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

LEGS = ("observe", "attest", "update", "rollback")
_ENGINE_LEG = {"attest": "install", "update": "update"}
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
RUN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
INSTANCE = "kino-live"


def framework_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_runner() -> Any:
    from tools._organ_lifecycle import SubprocessCommandRunner

    return SubprocessCommandRunner()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kino_operator", description="operator-only live kino leg (dark)")
    parser.add_argument("leg", choices=LEGS)
    parser.add_argument("--live", action="store_true", help="required: this entry has no simulated mode")
    parser.add_argument("--from-rev", help="update: the revision being left (40 hex)")
    parser.add_argument("--to-rev", help="update: the revision being adopted (40 hex)")
    parser.add_argument("--run", metavar="RUN_ID", help="rollback: the halted run to undo")
    parser.add_argument("--confirm-plan", metavar="DIGEST", help="apply: the sha256 digest the plan step printed")
    parser.add_argument("--accept-gates", nargs="?", const="", default=None, metavar="ID,...", help="answer operator-class gates (all, or the named ids)")
    parser.add_argument("--repo-root", help="checkout root holding registry/ and the component contracts (default: this repo)")
    return parser


def _usage(message: str) -> int:
    print(f"usage error: {message}", file=sys.stderr)
    return 2


def _check(args: argparse.Namespace) -> str | None:
    """The argument rules, with no I/O. Returns the usage-error text, or None."""

    leg = args.leg
    if not args.live:
        return "--live is required (this entry has no simulated mode)"
    if args.confirm_plan is not None and not DIGEST_RE.fullmatch(args.confirm_plan):
        return "--confirm-plan must be sha256:<64 hex>"
    if leg == "observe":
        extras = [n for n in ("from_rev", "to_rev", "run", "confirm_plan", "accept_gates") if getattr(args, n) is not None]
        return f"observe takes no {', '.join('--' + n.replace('_', '-') for n in extras)}" if extras else None
    if leg == "rollback":
        if not args.run or not RUN_RE.fullmatch(args.run):
            return "rollback needs --run RUN_ID"
        if args.accept_gates is None:
            return "rollback needs an explicit --accept-gates"
        extras = [n for n in ("from_rev", "to_rev", "confirm_plan") if getattr(args, n) is not None]
        return f"rollback takes no {', '.join('--' + n.replace('_', '-') for n in extras)}" if extras else None
    if args.run is not None:
        return f"{leg} takes no --run"
    if leg == "update":
        if not (args.from_rev and args.to_rev and SHA_RE.fullmatch(args.from_rev) and SHA_RE.fullmatch(args.to_rev)):
            return "update needs --from-rev and --to-rev as full 40-hex SHAs"
    elif args.from_rev is not None or args.to_rev is not None:
        return "attest takes no --from-rev/--to-rev"
    if args.confirm_plan is None and args.accept_gates is not None:
        return "--accept-gates only applies with --confirm-plan (the apply step)"
    if args.confirm_plan is not None and args.accept_gates is None:
        return "applying needs an explicit --accept-gates"
    return None


def _accepted(raw: str) -> frozenset[str]:
    return frozenset(g for g in raw.split(",") if g)  # "" -> frozenset(): every operator-class gate


def _default_engine(args: argparse.Namespace, runner: Any, out: TextIO) -> Any:
    from tools.germinate.engine.context import InvocationContext
    from tools.germinate.engine.executor import Engine
    from tools.germinate.kino_live import ACCOUNT, kino_operator_factory

    return Engine.from_checkout(
        None,
        repo_root=Path(args.repo_root).resolve() if args.repo_root else framework_root(),
        instance=INSTANCE,
        echo=out,
        backend_factory=kino_operator_factory(runner),
        context=InvocationContext(kind="operator", account=ACCOUNT),
    )


def _emit(out: TextIO, result: object) -> None:
    out.write(json.dumps({"result": result}, sort_keys=True) + "\n")


def _refuse(code: str, message: str) -> int:
    print(f"refused: {code}: {message}", file=sys.stderr)
    return 1


def main(
    argv: list[str],
    *,
    out: TextIO | None = None,
    runner_factory: Callable[[], Any] = _default_runner,
    engine_factory: Callable[[argparse.Namespace, Any, TextIO], Any] = _default_engine,
) -> int:
    out = out if out is not None else sys.stdout
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:  # argparse already printed its usage error
        return int(exc.code or 0)
    problem = _check(args)
    if problem is not None:
        return _usage(problem)

    from tools.germinate.engine.backend import BackendRefused
    from tools.germinate.engine.executor import EngineRefusal
    from tools.germinate.engine.run_state import RunStateError
    from tools.germinate.kino_live import KinoLiveDisabled

    try:
        engine = engine_factory(args, runner_factory(), out)
        revs = (args.from_rev, args.to_rev) if args.leg == "update" else None
        if args.leg == "observe":
            from tools.germinate.kino_live import COMPONENT, SCOPE, KinoOrganLive

            _emit(out, engine.backend.observe(COMPONENT, SCOPE, KinoOrganLive.kinds))  # the live handler's own four kinds
            return 0
        if args.leg == "rollback":
            _emit(out, engine.rollback(args.run).__dict__)
            return 0
        leg = _ENGINE_LEG[args.leg]
        if args.confirm_plan is None:
            merged = engine.plan(leg, "system", "kino", source_revs=revs)
            ops = [{"id": op.operation_id, "kind": op.kind, "gate": op.gate} for node in merged.nodes for op in node.operations]
            _emit(out, {"plan_digest": merged.digest, "operations": ops, "next": "re-run with --confirm-plan <digest> --accept-gates"})
            return 0
        outcomes = engine.apply(leg, "system", "kino", plan_digest=args.confirm_plan, accept_gates=_accepted(args.accept_gates), source_revs=revs)
        _emit(out, [o.__dict__ for o in outcomes])
        return 0
    except EngineRefusal as exc:
        cause = exc.__cause__
        if exc.code == "backend-refused" and isinstance(cause, KinoLiveDisabled):
            return _refuse("kino-pin-disabled", str(cause))
        if exc.code == "backend-refused" and isinstance(cause, BackendRefused):
            return _refuse("kino-backend-refused", f"{type(cause).__name__}: {cause}")
        return _refuse(exc.code, exc.message)
    except KinoLiveDisabled as exc:
        return _refuse("kino-pin-disabled", str(exc))
    except BackendRefused as exc:
        return _refuse("kino-backend-refused", f"{type(exc).__name__}: {exc}")
    except RunStateError as exc:
        return _refuse("run-state-refused", str(exc))


if __name__ == "__main__":
    if not sys.flags.isolated:
        print("refused: not-isolated: run this entry with python3 -I (see the module docstring)", file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1:]))
