"""T-6254: the planner's ``files`` observation IS this handler's ``observe()`` (the planner reads
observed["harness-manager-decommission"]["seat"]["files"], harness-manager.py:1669/1706), so a secret's
metadata-only digest is self-consistent between plan time and apply time."""

from __future__ import annotations

import builtins
import os
from pathlib import Path

from tools.germinate.components import harness_manager_remove as R
from tools.germinate.seat_backend.tests.test_decommission_support import (  # noqa: F401
    ACCOUNT, BINDING, Env, Handler, no_subprocess,
)


def test_plan_time_digest_over_observe_equals_the_apply_time_digest_for_a_tree_with_secrets(tmp_path, monkeypatch):
    env = Env(tmp_path, with_state_secret=True)  # auth.json: a secret by name pattern
    custom = f"{env.state_dir}/custom-token"  # a secret only the exact-path set knows
    Path(custom).write_text("SECRET-BYTES")
    env.port._secret_paths = frozenset({custom})
    handler = Handler(env.port, BINDING, lambda: env.host, lambda: env.peer, lambda: env.now,
                      observe_paths=[env.unit_file, env.state_dir])
    seat = handler.observe("harness-manager", f"seat-{ACCOUNT}")["seat"]
    files = seat["files"]  # what the planner digests
    for name in ("auth.json", "custom-token"):
        assert files[f"{env.state_dir}/{name}"]["digest"] == "metadata-only"
    moves = []
    for source in (env.unit_file, env.state_dir):
        moves.append({"source": source, "destination": f"{env.root}/tree/{source[len(env.home) + 1:]}",
                      "kind": files[source]["kind"], "sha256": R.tree_digest(files, source),
                      "bytes": R.tree_bytes(files, source)})
    env.moves = moves
    opened, real_os_open, real_open = [], os.open, builtins.open
    monkeypatch.setattr(os, "open", lambda p, f, *a, **k: (opened.append(str(p)), real_os_open(p, f, *a, **k))[1])
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: (opened.append(str(p)), real_open(p, *a, **k))[1])
    ops = env.plan()
    env.run_all(ops[:-1])  # every move's apply-time digest check must pass against the plan-time digest
    manifest = env.read_manifest()
    for m in moves:
        dest = handler._tree(m["destination"], manifest)
        assert R.tree_digest(dest, m["destination"]) == m["sha256"]
    assert not {"auth.json", "custom-token"} & {os.path.basename(p) for p in opened}
