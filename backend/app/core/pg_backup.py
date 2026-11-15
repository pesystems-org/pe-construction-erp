# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Scheduled logical backups of the embedded PostgreSQL cluster.

Until now the only database copy was a one-off ``pg_dump.backup`` taken by
hand: an install that ran for months had no scheduled dump at all, so a
corrupt pgdata or a bad migration meant losing every project, BOQ, match
run and learned operator price since the last manual copy.

This job runs ``pg_dump -Fc`` once a day at 09:00 local into
``<data-dir>/backups`` and keeps the newest ``_KEEP_DUMPS`` files.
``pg_dump`` against a live server is MVCC-consistent - the dump is a
single point-in-time snapshot taken without stopping writes, so the
schedule needs no downtime window. Wall-clock scheduling (not a boot-
relative interval) keeps the dump at a predictable hour across app
restarts; if the app is down over the 09:00 slot the scheduler fires a
short catch-up tick after boot instead of skipping the day entirely.

The dump binary is resolved from ``pixeltable_pgserver``'s bundled
``pginstall/bin`` (the same place :func:`embedded_pg._pg_ctl_path` finds
``pg_ctl``), so it is present wherever the embedded cluster is - including
the frozen desktop bundle. When the binary or the cluster cannot be
resolved the job logs once and no-ops; a missed backup is a gap, not an
outage.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from app.config import _jwt_secret_persist_dir as _data_dir

logger = logging.getLogger(__name__)

#: How many daily dumps to keep. Two weeks of history fits the
#: "oops, that import ran yesterday" recovery window without letting
#: ``backups/`` grow unbounded on a drive the operator never opens.
_KEEP_DUMPS = 14

#: A dump that takes longer than this is abandoned; the next tick retries.
_DUMP_TIMEOUT_SECONDS = 30 * 60

#: Daily dump wall-clock time (local). The scheduler sleeps until the next
#: occurrence of this time instead of a fixed interval, so app restarts
#: cannot drift the dump hour.
_BACKUP_HOUR = 9
_BACKUP_MINUTE = 0

#: When the 09:00 slot was missed (app down), the first tick after boot is
#: delayed by this much rather than skipped - keeps daily coverage without
#: dumping in the middle of startup I/O.
_CATCHUP_DELAY_SECONDS = 10 * 60

_ACTIVE_TASK: asyncio.Task[None] | None = None


def _pg_dump_path() -> Path | None:
    """The bundled ``pg_dump`` executable, or ``None`` when unavailable."""
    try:
        from pixeltable_pgserver.utils import POSTGRES_BIN_PATH
    except Exception:  # noqa: BLE001 - pixeltable not installed
        return None
    exe = Path(POSTGRES_BIN_PATH) / ("pg_dump.exe" if os.name == "nt" else "pg_dump")
    return exe if exe.is_file() else None


def _conn_parts() -> dict[str, Any] | None:
    """Host/port/db/user for the live engine, or ``None`` when not PG."""
    try:
        from app.database import engine

        url = make_url(str(engine.url))
    except Exception:  # noqa: BLE001 - engine not bound yet
        return None
    if not url.drivername.startswith("postgresql"):
        return None
    return {
        "host": url.host or "127.0.0.1",
        "port": url.port or 5432,
        "dbname": url.database or "postgres",
        "user": url.username or "postgres",
        "password": url.password,
    }


def _next_dump_path(backup_dir: Path, now: datetime | None = None) -> Path:
    """``oe-YYYYMMDD-HHMMSS.dump`` inside ``backup_dir`` (created if needed)."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return backup_dir / f"oe-{stamp}.dump"


def prune_old_dumps(backup_dir: Path, keep: int = _KEEP_DUMPS) -> int:
    """Delete all but the newest ``keep`` ``oe-*.dump`` files.

    Returns the number deleted. Sorting is by filename: the timestamped
    names sort chronologically, which is more robust than mtime on a
    filesystem a robocopy mirror may have re-stamped.
    """
    dumps = sorted(backup_dir.glob("oe-*.dump"))
    removable = dumps[:-keep] if len(dumps) > keep else []
    removed = 0
    for path in removable:
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            logger.warning("pg_backup: could not remove old dump %s: %s", path, exc)
    return removed


async def run_backup_once(backup_dir: Path | None = None, *, keep: int = _KEEP_DUMPS) -> Path | None:
    """Take one ``pg_dump -Fc`` and prune old dumps. Returns the dump path.

    Never raises: a failed dump (binary missing, server unreachable,
    non-zero exit) logs a warning and returns ``None`` so the scheduler
    loop survives it and tries again next tick.
    """
    pg_dump = _pg_dump_path()
    if pg_dump is None:
        logger.warning("pg_backup: pg_dump binary not found; skipping backup")
        return None
    conn = _conn_parts()
    if conn is None:
        logger.warning("pg_backup: engine is not a PostgreSQL URL; skipping backup")
        return None

    target_dir = backup_dir or (_data_dir() / "backups")
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("pg_backup: cannot create %s: %s", target_dir, exc)
        return None
    out_path = _next_dump_path(target_dir)

    env = dict(os.environ)
    if conn["password"]:
        # PGPASSWORD keeps the credential off the command line, where it
        # would be visible to any process listing on the machine.
        env["PGPASSWORD"] = str(conn["password"])
    argv = [
        str(pg_dump),
        "-Fc",
        "-f",
        str(out_path),
        "-h",
        str(conn["host"]),
        "-p",
        str(conn["port"]),
        "-U",
        str(conn["user"]),
        "--no-password",
        str(conn["dbname"]),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=_DUMP_TIMEOUT_SECONDS)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("pg_backup: dump exceeded %ds; killed", _DUMP_TIMEOUT_SECONDS)
            out_path.unlink(missing_ok=True)
            return None
        if proc.returncode != 0:
            logger.warning(
                "pg_backup: pg_dump exited %s: %s",
                proc.returncode,
                (err or b"").decode(errors="replace").strip()[:500],
            )
            out_path.unlink(missing_ok=True)
            return None
    except OSError as exc:
        logger.warning("pg_backup: could not launch pg_dump: %s", exc)
        return None

    size_mb = out_path.stat().st_size / (1024 * 1024) if out_path.is_file() else 0
    removed = prune_old_dumps(target_dir, keep=keep)
    logger.info(
        "pg_backup: wrote %s (%.1f MB)%s",
        out_path,
        size_mb,
        f"; pruned {removed} old dump(s)" if removed else "",
    )
    return out_path


def _has_dump_today(backup_dir: Path, now: datetime) -> bool:
    """Whether an ``oe-<today>-*.dump`` already exists in ``backup_dir``."""
    return any(backup_dir.glob(f"oe-{now:%Y%m%d}-*.dump"))


def _next_tick_delay(backup_dir: Path, hour: int, minute: int, now: datetime | None = None) -> float:
    """Seconds until the next dump tick.

    Next occurrence of ``hour:minute`` local; if that slot already passed
    today, tomorrow's slot - unless no dump exists for today yet, in which
    case a short catch-up delay keeps the daily cadence after downtime.
    """
    now = now or datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now <= target:
        return (target - now).total_seconds()
    if not _has_dump_today(backup_dir, now):
        return float(_CATCHUP_DELAY_SECONDS)
    return (target + timedelta(days=1) - now).total_seconds()


async def _scheduler_loop(hour: int, minute: int) -> None:
    """Forever loop: sleep until next 09:00 (or catch-up) → dump → repeat."""
    backup_dir = _data_dir() / "backups"
    while True:
        await asyncio.sleep(_next_tick_delay(backup_dir, hour, minute))
        try:
            await run_backup_once()
        except asyncio.CancelledError:  # pragma: no cover - process shutdown
            raise
        except Exception:  # noqa: BLE001 - scheduler must never crash the loop
            logger.exception("pg_backup scheduler tick failed")


def register_jobs(
    *,
    hour: int = _BACKUP_HOUR,
    minute: int = _BACKUP_MINUTE,
) -> asyncio.Task[None] | None:
    """Schedule the daily 09:00 backup job. Idempotent - a live task is left alone.

    Follows the same contract as ``file_trash.jobs.register_jobs``: returns
    the created task so tests can cancel it, ``None`` when a live task
    already runs or no event loop is bound.
    """
    global _ACTIVE_TASK
    if _ACTIVE_TASK is not None and not _ACTIVE_TASK.done():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("pg_backup.register_jobs: no running event loop; scheduler not started")
        return None
    task = loop.create_task(_scheduler_loop(hour, minute))
    _ACTIVE_TASK = task
    first_delay = _next_tick_delay(_data_dir() / "backups", hour, minute)
    logger.info(
        "pg_backup scheduler registered (daily at %02d:%02d local; first tick in %.0f s)",
        hour,
        minute,
        first_delay,
    )
    return task
