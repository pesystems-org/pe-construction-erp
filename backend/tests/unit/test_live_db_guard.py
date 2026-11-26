"""The suite must refuse the live cluster - audit F13 (2026-11-26).

Pins the guard in ``tests/_live_db_guard.py``: identity is the server's
``data_directory``, never the port or the URL; a live data dir (from the ops
contract, the environment, or the tree's ``erp-data*`` dirs) is refused with
no override; a scratch dir anywhere else is allowed; an unreachable server
warns and does not refuse (it cannot be written to either).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import _live_db_guard as guard


def test_contained_or_equal_is_live(tmp_path):
    live = tmp_path / "erp-data-fresh"
    live.mkdir()
    assert guard.is_live_data_dir(live, [live]) is True
    assert guard.is_live_data_dir(live / "pgdata", [live]) is True


def test_sibling_and_scratch_are_not_live(tmp_path):
    live = tmp_path / "erp-data-fresh"
    live.mkdir()
    scratch = tmp_path / "oe-tests-pg-abc" / "pgdata"
    assert guard.is_live_data_dir(scratch, [live]) is False
    # A path that merely starts with the same characters is not inside it.
    assert guard.is_live_data_dir(tmp_path / "erp-data-fresh2" / "pgdata", [live]) is False


def test_live_dirs_come_from_contract_env_and_tree(monkeypatch, tmp_path):
    root = tmp_path / "rel1"
    (root / "ops").mkdir(parents=True)
    (root / "erp-data").mkdir()
    (root / "ops" / "erp.env").write_text("X=1\nOE_DATA_DIR=" + str(root / "erp-data-fresh") + "\n", encoding="utf-8")
    (root / "erp-data-fresh").mkdir()
    env_dir = tmp_path / "elsewhere"
    env_dir.mkdir()
    monkeypatch.setattr(guard, "_repo_root", lambda: root)
    monkeypatch.setenv(guard.DATA_DIR_VAR, str(env_dir))
    roots = guard.live_data_dirs()
    assert (root / "erp-data-fresh").resolve() in roots
    assert env_dir.resolve() in roots
    assert (root / "erp-data").resolve() in roots


def test_refuses_when_server_reports_a_live_data_dir(monkeypatch, tmp_path):
    live = tmp_path / "erp-data-fresh"
    (live / "pgdata").mkdir(parents=True)
    monkeypatch.setattr(guard, "live_data_dirs", lambda: [live.resolve()])
    monkeypatch.setattr(guard, "server_data_directory", lambda dsn: str(live / "pgdata"))
    with pytest.raises(RuntimeError, match="REFUSING TO RUN TESTS AGAINST THE LIVE DATABASE"):
        guard.refuse_live_database("postgresql://postgres:postgres@127.0.0.1:25432/postgres")


def test_allows_a_scratch_cluster_on_any_port(monkeypatch, tmp_path):
    live = tmp_path / "erp-data-fresh"
    live.mkdir()
    scratch = tmp_path / "oe-tests-pg-0" / "pgdata"
    monkeypatch.setattr(guard, "live_data_dirs", lambda: [live.resolve()])
    monkeypatch.setattr(guard, "server_data_directory", lambda dsn: str(scratch))
    # Same port as the live contract - the port is not the identity.
    assert guard.refuse_live_database("postgresql://postgres:postgres@127.0.0.1:25432/postgres") == str(scratch)


def test_unreachable_server_does_not_refuse(monkeypatch):
    monkeypatch.setattr(guard, "server_data_directory", lambda dsn: None)
    assert guard.refuse_live_database("postgresql://x:y@127.0.0.1:1/none") is None


def test_no_dsn_is_a_no_op(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_SYNC_URL", raising=False)
    assert guard.refuse_live_database() is None


def test_no_override_variable_exists():
    """The refusal has no escape hatch: no env var can turn the guard off."""
    src = Path(guard.__file__).read_text(encoding="utf-8")
    assert "ALLOW_LIVE" not in src
    assert "no override" in src
