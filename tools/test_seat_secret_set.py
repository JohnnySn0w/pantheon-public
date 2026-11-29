"""Security and lifecycle contract for T-6221's no-echo credential helper."""

from __future__ import annotations

import io
import os
import stat
from pathlib import Path

import pytest

from tools import seat_secret_set as s


ACCOUNT = "deepseek-fallback"
KEY = "DEEPSEEK_API_KEY"


def _prompt(*values: str):
    pending = iter(values)
    return lambda _label: next(pending)


def test_set_prompts_twice_writes_only_exact_root_owned_target_and_repeats(tmp_path: Path):
    secret = "sk-test-value-that-must-never-print"
    old = os.umask(0o077)
    try:
        first = s.set_secret(tmp_path, ACCOUNT, KEY, prompt=_prompt(secret, secret))
        target = tmp_path / s.SECRET_PATH
        inode = target.stat().st_ino
        second = s.set_secret(tmp_path, ACCOUNT, KEY, prompt=_prompt(secret, secret))
    finally:
        os.umask(old)
    assert first == "SECRET_INSTALLED"
    assert second == "SECRET_UNCHANGED"
    assert target.read_bytes() == secret.encode() + b"\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o400
    assert target.stat().st_ino == inode
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == [target]


@pytest.mark.parametrize("account,key", [("other", KEY), (ACCOUNT, "OTHER_KEY"), ("", KEY)])
def test_exact_account_and_key_are_the_only_accepted_scope(tmp_path: Path, account: str, key: str):
    with pytest.raises(s.SecretError, match="scope"):
        s.set_secret(tmp_path, account, key, prompt=_prompt("x", "x"))
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


@pytest.mark.parametrize("values", [('', ''), ('one', 'two'), ('line\nbreak', 'line\nbreak'), ('x' * 8193, 'x' * 8193)])
def test_empty_mismatch_newline_and_oversize_refuse_without_value_leak(tmp_path: Path, values):
    with pytest.raises(s.SecretError) as raised:
        s.set_secret(tmp_path, ACCOUNT, KEY, prompt=_prompt(*values))
    assert values[0] not in str(raised.value) if values[0] else True
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


def test_symlink_fifo_and_intermediate_symlink_refuse_without_escape(tmp_path: Path):
    outside = tmp_path / "outside"; outside.mkdir()
    etc = tmp_path / "etc"; etc.symlink_to(outside, target_is_directory=True)
    with pytest.raises(s.SecretError):
        s.set_secret(tmp_path, ACCOUNT, KEY, prompt=_prompt("x", "x"))
    assert list(outside.iterdir()) == []

    etc.unlink()
    target = tmp_path / s.SECRET_PATH
    target.parent.mkdir(parents=True)
    os.mkfifo(target)
    with pytest.raises(s.SecretError):
        s.set_secret(tmp_path, ACCOUNT, KEY, prompt=_prompt("x", "x"))
    target.unlink()
    target.symlink_to(outside / "stolen")
    with pytest.raises(s.SecretError):
        s.set_secret(tmp_path, ACCOUNT, KEY, prompt=_prompt("x", "x"))
    assert not (outside / "stolen").exists()


def test_injected_pre_replace_failure_preserves_existing_bytes(tmp_path: Path):
    assert s.set_secret(tmp_path, ACCOUNT, KEY, prompt=_prompt("old", "old")) == "SECRET_INSTALLED"
    target = tmp_path / s.SECRET_PATH
    before = target.read_bytes(), target.stat().st_ino
    with pytest.raises(s.SecretError, match="transaction"):
        s.set_secret(tmp_path, ACCOUNT, KEY, prompt=_prompt("new", "new"), fail_before_replace=True)
    assert (target.read_bytes(), target.stat().st_ino) == before
    assert not list(target.parent.glob(".*.tmp"))


def test_failed_first_write_removes_transaction_created_parents(tmp_path: Path):
    with pytest.raises(s.SecretError, match="transaction"):
        s.set_secret(tmp_path, ACCOUNT, KEY, prompt=_prompt("new", "new"),
                     fail_before_replace=True)
    assert list(tmp_path.iterdir()) == []


def test_remove_is_deterministic_and_refuses_metadata_drift(tmp_path: Path):
    assert s.remove_secret(tmp_path, ACCOUNT, KEY) == "SECRET_ABSENT"
    s.set_secret(tmp_path, ACCOUNT, KEY, prompt=_prompt("value", "value"))
    target = tmp_path / s.SECRET_PATH
    os.chmod(target, 0o600)
    with pytest.raises(s.SecretError, match="metadata"):
        s.remove_secret(tmp_path, ACCOUNT, KEY)
    assert target.exists()
    os.chmod(target, 0o400)
    assert s.remove_secret(tmp_path, ACCOUNT, KEY) == "SECRET_REMOVED"
    assert s.remove_secret(tmp_path, ACCOUNT, KEY) == "SECRET_ABSENT"


def test_cli_is_value_free_and_live_root_requires_root_or_tty(monkeypatch, tmp_path: Path):
    secret = "never-echo-this-value"
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(s.getpass, "getpass", _prompt(secret, secret))
    rc = s.main([ACCOUNT, KEY, "--target-root", str(tmp_path)], stdout=out, stderr=err)
    assert rc == 0
    assert out.getvalue() == "SECRET_INSTALLED\n"
    assert err.getvalue() == ""
    assert secret not in out.getvalue() + err.getvalue()

    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    rc = s.main([ACCOUNT, KEY, "--target-root", "/"], stdout=out, stderr=err)
    assert rc == 2
    assert out.getvalue() == ""
    assert err.getvalue() == "SECRET_REFUSED\n"
    assert "/etc/" not in err.getvalue()

    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(s.getpass, "getpass", lambda _label: (_ for _ in ()).throw(
        AssertionError("non-tty live mode must not prompt")))
    rc = s.main([ACCOUNT, KEY, "--target-root", "/"], stdin=io.StringIO(),
                stdout=out, stderr=err)
    assert rc == 2
    assert err.getvalue() == "SECRET_REFUSED\n"


def test_flagless_cli_refuses_without_prompt(capsys):
    assert s.main([]) == 64
    assert capsys.readouterr().out == ""
