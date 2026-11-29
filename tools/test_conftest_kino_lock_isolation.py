"""T-6587: the suite-wide conftest autouse fixture keeps every test off the real kino autodeploy lock.

Deliberately NO per-file fixture here: what this observes is what conftest alone provides.
"""

from __future__ import annotations

import os

from tools import kino_pwa_autodeploy as ad


def test_lockfile_is_not_the_default_without_any_per_file_fixture():
    assert ad._lockfile() != ad._DEFAULT_LOCKFILE
    assert os.environ["PANTHEON_PWA_AUTODEPLOY_LOCKFILE"] == ad._lockfile()


def test_state_dir_is_not_the_default_without_any_per_file_fixture():
    assert ad._state_dir() != ad._DEFAULT_STATE_DIR
    assert ad._hold_file().parent == ad._state_dir()


def test_acquiring_the_lock_with_no_arguments_takes_a_tmp_file_not_tmp_kino_lock():
    with ad.deploy_lock() as fd:
        assert fd.name == ad._lockfile() != ad._DEFAULT_LOCKFILE
