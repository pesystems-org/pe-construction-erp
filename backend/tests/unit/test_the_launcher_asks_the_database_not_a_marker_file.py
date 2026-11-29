"""After a machine restart the local stack must come up with one launcher command (2026-11-28).

The machine restarted at 05:39. PostgreSQL died with it and left its
``postmaster.pid`` behind. The launcher asked "does that file exist" to decide
whether the database runs, so it took a dead cluster for a running one:
``stack`` did not start PostgreSQL, the migration check tried to connect, got
"connection refused", and ``start`` refused to start the app. The live stack
stayed down until someone looked.

A marker file is not liveness. The launcher asks the port.
"""
import importlib.util
import socket
import types
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).resolve().parents[4] / "ops" / "erp_lifecycle.py"


@pytest.fixture()
def lc():
    spec = importlib.util.spec_from_file_location("erp_lifecycle_under_test", str(LAUNCHER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env_with_stale_marker(tmp_path: Path, port: int) -> dict:
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    (pgdata / "postmaster.pid").write_text("41584\n" + str(pgdata) + "\n", encoding="utf-8")   # left by a dead postmaster
    return {"OE_DATA_DIR": str(tmp_path), "OE_PG_PORT": str(port)}


def test_a_marker_file_left_by_a_restart_is_not_a_running_database(lc, tmp_path):
    env = _env_with_stale_marker(tmp_path, _closed_port())
    assert lc._pg_up(env) is False


def test_a_cold_start_is_not_blocked_by_the_migration_check(lc, tmp_path, monkeypatch, capsys):
    env = _env_with_stale_marker(tmp_path, _closed_port())

    def never(*_a, **_k):
        raise AssertionError("the migration check must not try to connect to a database that is down")

    monkeypatch.setattr(lc.subprocess, "run", never)
    assert lc._migrate_if_pending(env) == 0
    assert "PostgreSQL is not up" in capsys.readouterr().out


def test_with_the_database_answering_the_migration_check_runs(lc, tmp_path, monkeypatch):
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)   # two probes connect and nobody accepts
        env = {"OE_DATA_DIR": str(tmp_path), "OE_PG_PORT": str(srv.getsockname()[1])}
        assert lc._pg_up(env) is True
        calls = []

        def fake_run(cmd, **_k):
            calls.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout="[migrate] nothing pending\n", stderr="")

        monkeypatch.setattr(lc.subprocess, "run", fake_run)
        assert lc._migrate_if_pending(env) == 0
    assert len(calls) == 1 and any("migrate_if_pending.py" in str(c) for c in calls[0])
    assert any(str(c).endswith(":%s/postgres" % env["OE_PG_PORT"]) for c in calls[0])


def test_no_liveness_decision_reads_the_marker_file():
    src = LAUNCHER.read_text(encoding="utf-8")
    assert '"postmaster.pid").exists()' not in src


def test_a_restart_brings_the_database_back_before_the_app(lc, monkeypatch):
    """2026-11-29: the app did not stop gracefully, so the stop path shut PostgreSQL down cleanly -
    and `restart` then started the app against a closed port. The stack stayed down."""
    order = []
    monkeypatch.setattr(lc, "_contract", lambda: {})
    monkeypatch.setattr(lc, "_bake_v2_index", lambda env: None)
    monkeypatch.setattr(lc, "_migrate_if_pending", lambda env: 0)
    monkeypatch.setattr(lc, "cmd_stop", lambda: order.append("stop") or 0)
    monkeypatch.setattr(lc, "_start_pg_if_down", lambda: order.append("database"))
    monkeypatch.setattr(lc, "cmd_start", lambda: order.append("app") or 0)
    assert lc.cmd_restart() == 0
    assert order == ["stop", "database", "app"]
