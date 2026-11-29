"""T-5106 T1: the CLI surface of ``install --bootstrap`` and ``sim init --no-postboot``, end to end.

Runs the REAL checkout's registry and germination-engine component over a tmp simulated host
(never the repo, never a live host).
"""

from __future__ import annotations

import json

import pytest

from tools.germinate.cli import main

CID = "germination-engine"


def _result(out: str):
    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    return [line["result"] for line in lines if "result" in line][-1]


def _events(out: str):
    return [json.loads(line)["event"] for line in out.splitlines() if line.startswith("{") and '"event"' in line]


@pytest.fixture
def cold(tmp_path, capsys):
    root = tmp_path / "sim"
    assert main(["sim", "init", "--simulated-host-root", str(root), "--no-postboot"]) == 0
    assert _result(capsys.readouterr().out)["postboot"] == "unmet"
    return ["--simulated-host-root", str(root)]


def test_sim_init_without_flag_still_simulates_postboot(tmp_path, capsys):
    root = tmp_path / "sim"
    assert main(["sim", "init", "--simulated-host-root", str(root)]) == 0
    assert _result(capsys.readouterr().out)["postboot"] == "simulated"
    assert main(["plan", "install", "--system", CID, "--simulated-host-root", str(root)]) == 0  # C3 met without --bootstrap


def test_cold_host_plain_plan_is_postboot_unmet(cold, capsys):
    assert main(["plan", "install", "--system", CID, *cold]) == 1
    assert "postboot-unmet" in capsys.readouterr().err


def test_bootstrap_plan_apply_rerun_status_then_plain_plan(cold, capsys):
    assert main(["plan", "install", "--bootstrap", "--system", CID, *cold]) == 0
    out = capsys.readouterr().out
    digest = _result(out)["plan_digest"]
    assert "bootstrap.exempted" in _events(out)
    assert main(["apply", "install", "--bootstrap", "--system", CID, "--plan-digest", digest, *cold]) == 0
    [outcome] = _result(capsys.readouterr().out)
    assert outcome["component"] == CID and outcome["state"] == "SATISFIED"
    # a second bootstrap plan has nothing to do, and no exemption is used any more
    assert main(["plan", "install", "--bootstrap", "--system", CID, *cold]) == 0
    out = capsys.readouterr().out
    plan_events = [json.loads(line) for line in out.splitlines() if '"event": "plan.computed"' in line]
    assert plan_events[0]["nodes"] == [{"component": CID, "operations": []}]
    assert "bootstrap.exempted" not in _events(out)
    assert main(["status", *cold]) == 0
    status = {row["component"]: row for row in _result(capsys.readouterr().out)}
    assert status[CID]["runs"]["system/install"]["run_id"] == outcome["run_id"]
    # C3 is met now: the plain plan works and is empty
    assert main(["plan", "install", "--system", CID, *cold]) == 0
    out = capsys.readouterr().out
    assert [json.loads(line) for line in out.splitlines() if '"event": "plan.computed"' in line][0]["nodes"][0]["operations"] == []


def test_bootstrap_apply_with_a_non_bootstrap_digest_is_refused(cold, capsys):
    assert main(["plan", "install", "--bootstrap", "--system", CID, *cold]) == 0
    digest = _result(capsys.readouterr().out)["plan_digest"]
    # without the flag the host is still cold: refused at C3 before the digest is even compared
    assert main(["apply", "install", "--system", CID, "--plan-digest", digest, *cold]) == 1
    assert "postboot-unmet" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv, code",
    [
        (["plan", "install", "--bootstrap", "--system", "host-substrate"], "bootstrap-refused"),
        (["plan", "configure", "--bootstrap", "--system", CID], "bootstrap-refused"),
        (["plan", "install", "--bootstrap", "--all"], "bootstrap-refused"),
        (["plan", "install", "--bootstrap", "--seat", "alice"], "bootstrap-refused"),
        (["plan", "install", "--bootstrap", "--system", CID, "--context", "scheduled"], "bootstrap-refused"),
        (["plan", "install", "--bootstrap", "--system", CID, "--context", "daemon"], "bootstrap-refused"),
    ],
)
def test_bootstrap_refusals_exit_1(cold, capsys, argv, code):
    assert main([*argv, *cold]) == 1
    assert code in capsys.readouterr().err


def test_live_with_bootstrap_is_a_usage_error(capsys):
    argv = ["apply", "install", "--live", "--seat", "alice", "--bootstrap", "--plan-digest", "sha256:" + "0" * 64]
    assert main(argv) == 2
    assert "--bootstrap cannot be combined with --live" in capsys.readouterr().err


@pytest.mark.parametrize("verb", [["verify"], ["status"], ["rollback", "--run", "X"]])
def test_other_verbs_have_no_bootstrap_flag(cold, verb):
    with pytest.raises(SystemExit) as info:
        main([*verb, "--bootstrap", *cold])
    assert info.value.code == 2


# --- T2: the configure leg over the CLI ------------------------------------------------


def _plan_ops(out: str):
    [plan] = [json.loads(line) for line in out.splitlines() if '"event": "plan.computed"' in line]
    return plan["nodes"][0]["operations"]  # operation ids: "<kind with dashes>-<tag>"


def _kinds(ops):
    return [op.rsplit("-", 1)[0] for op in ops]


def test_configure_smoke_converge_set_manual_then_refusals(cold, capsys):
    assert main(["plan", "install", "--bootstrap", "--system", CID, *cold]) == 0
    digest = _result(capsys.readouterr().out)["plan_digest"]
    assert main(["apply", "install", "--bootstrap", "--system", CID, "--plan-digest", digest, *cold]) == 0
    capsys.readouterr()
    assert main(["plan", "configure", "--system", CID, *cold]) == 0
    out = capsys.readouterr().out
    digest = _result(out)["plan_digest"]
    kinds = _kinds(_plan_ops(out))
    assert kinds[-1] == "engine-config-record-write" and "engine-postboot-marker-write" not in kinds
    assert main(["apply", "configure", "--system", CID, "--plan-digest", digest, *cold]) == 0
    [outcome] = _result(capsys.readouterr().out)
    assert outcome["state"] == "SATISFIED"
    assert main(["plan", "configure", "--system", CID, *cold]) == 0
    assert _plan_ops(capsys.readouterr().out) == []
    assert main(["plan", "configure", "--system", CID, "--set", "update_policy=manual", *cold]) == 0
    out = capsys.readouterr().out
    assert _kinds(_plan_ops(out)) == ["engine-config-record-write"]
    digest = _result(out)["plan_digest"]
    assert main(["apply", "configure", "--system", CID, "--set", "update_policy=manual", "--plan-digest", digest, *cold]) == 0
    capsys.readouterr()
    assert main(["plan", "configure", "--system", CID, "--set", "update_policy=manual", *cold]) == 0
    assert _plan_ops(capsys.readouterr().out) == []
    assert main(["plan", "configure", "--system", CID, "--set", "update_policy=never", *cold]) == 1
    assert "inputs-refused" in capsys.readouterr().err
    assert main(["plan", "configure", "--bootstrap", "--system", CID, *cold]) == 1
    assert "bootstrap-refused" in capsys.readouterr().err
    assert main(["plan", "configure", "--system", CID, "--context", "scheduled", *cold]) == 1
    assert "context-refused" in capsys.readouterr().err


def test_configure_on_a_cold_host_is_postboot_unmet(cold, capsys):
    assert main(["plan", "configure", "--system", CID, *cold]) == 1
    assert "postboot-unmet" in capsys.readouterr().err
