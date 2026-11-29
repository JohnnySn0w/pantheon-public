"""Narrow mailbox_onboard adapter shared by simulated and live-shaped handlers.

The lifecycle semantics stay in :mod:`tools.mailbox_onboard`.  In particular,
the teardown adapter fixes both destructive opt-ins off; callers cannot supply
different values.
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from tools import mailbox_onboard as MO
from tools._organ_lifecycle import CommandRunner
from tools.persona_installer import PersonaBinding


def load_context(manifest_path: Path, repo_root: Path):
    ctx = MO.load_mailbox_context(manifest_path, repo_root)
    return ctx, MO._all_persona_bindings(ctx.manifest)


def provision_binding(
    ctx,
    binding: PersonaBinding,
    runner: CommandRunner,
    *,
    execute: bool,
    current_account: str,
    home: Path,
):
    return MO.provision(
        ctx,
        (binding,),
        runner,
        execute=execute,
        current_account=current_account,
        home=home,
    )


def teardown_binding(
    ctx,
    binding: PersonaBinding,
    runner: CommandRunner,
    *,
    execute: bool,
    current_account: str,
):
    return MO.teardown(
        ctx,
        binding,
        runner,
        execute=execute,
        purge_hub=False,
        remove_hub_root=False,
        current_account=current_account,
    )


def verify_bindings(ctx, bindings: Sequence[PersonaBinding], runner: CommandRunner, host_identity):
    return MO.verify(ctx, bindings, runner, host_identity)
