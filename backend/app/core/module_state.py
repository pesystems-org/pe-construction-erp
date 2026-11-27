# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Persistent module state -- tracks enabled/disabled status across restarts.

Stores state in a JSON file alongside the database.  Core modules cannot be disabled.

File location resolution:
1. Explicit ``data_dir`` argument
2. Directory containing the SQLite database (from ``DATABASE_URL``)
3. ``~/.openestimate/``
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

STATE_FILENAME = "module_states.json"


@dataclass
class ModuleState:
    """Persisted state for a single module."""

    name: str
    enabled: bool = True
    installed_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    disabled_at: str | None = None


def _resolve_data_dir(data_dir: Path | None = None) -> Path:
    """Determine the directory where ``module_states.json`` should live."""
    if data_dir is not None:
        return data_dir

    # Try to derive from DATABASE_URL (SQLite path)
    import os

    db_url = os.environ.get("DATABASE_URL", "")
    if "sqlite" in db_url:
        # sqlite+aiosqlite:///./openestimate.db  or  sqlite+aiosqlite:////abs/path.db
        parts = db_url.split("///", 1)
        if len(parts) == 2:
            db_path = Path(parts[1]).resolve()
            if db_path.parent.exists():
                return db_path.parent

    # Fallback
    fallback = Path.home() / ".openestimate"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


#: Explicit location of ``module_states.json`` - the test suite sets it so a
#: run never reads (or writes) the operator's own module switches.
STATE_DIR_ENV = "OE_MODULE_STATE_DIR"


def _state_dir(data_dir: Path | None = None) -> tuple[Path, Path | None]:
    """Where the state file lives, and the legacy file to read when it is absent.

    The file follows the same data-dir rule as every other settings file
    (``demo_seed.resolve_data_dir``: ``OE_DATA_DIR`` / ``DATA_DIR`` /
    ``OE_CLI_DATA_DIR``, then ``~/.openestimate``). It used to ignore that
    rule and always sit in the home directory, so two instances on one
    machine - and the test suite - shared one set of switches. An explicit
    ``data_dir`` argument or ``OE_MODULE_STATE_DIR`` is authoritative and has
    no fallback. Otherwise the pre-existing home file is still READ while the
    data dir has none yet, so an install keeps the switches it already had;
    the first write lands in the data dir.
    """
    import os

    if data_dir is not None:
        return Path(data_dir), None
    explicit = os.environ.get(STATE_DIR_ENV, "").strip()
    if explicit:
        return Path(explicit).expanduser(), None
    from app.core.demo_seed import DEFAULT_DATA_DIR, resolve_data_dir

    resolved = resolve_data_dir()
    legacy = DEFAULT_DATA_DIR / STATE_FILENAME
    return resolved, (legacy if legacy.parent != resolved else None)


def load_module_states(data_dir: Path | None = None) -> dict[str, ModuleState]:
    """Load persisted module states from disk.

    Returns an empty dict if the file does not exist yet.
    """
    resolved, legacy = _state_dir(data_dir)
    path = resolved / STATE_FILENAME

    if not path.exists():
        if legacy is None or not legacy.exists():
            return {}
        path = legacy

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        states: dict[str, ModuleState] = {}
        for name, data in raw.items():
            if isinstance(data, dict):
                states[name] = ModuleState(
                    name=data.get("name", name),
                    enabled=data.get("enabled", True),
                    installed_at=data.get("installed_at", ""),
                    disabled_at=data.get("disabled_at"),
                )
            else:
                # Legacy format: simple bool
                states[name] = ModuleState(name=name, enabled=bool(data))
        return states
    except Exception:
        logger.exception("Failed to read %s - starting with empty state", path)
        return {}


def save_module_states(
    states: dict[str, ModuleState],
    data_dir: Path | None = None,
) -> None:
    """Persist module states to disk as JSON."""
    resolved, _legacy = _state_dir(data_dir)
    resolved.mkdir(parents=True, exist_ok=True)
    path = resolved / STATE_FILENAME

    payload = {name: asdict(state) for name, state in states.items()}
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        logger.debug("Module states saved to %s (%d entries)", path, len(states))
    except Exception:
        logger.exception("Failed to save module states to %s", path)
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def get_module_state(
    module_name: str,
    data_dir: Path | None = None,
) -> ModuleState:
    """Return persisted state for a single module, defaulting to enabled."""
    states = load_module_states(data_dir)
    return states.get(module_name, ModuleState(name=module_name, enabled=True))


def set_module_enabled(
    module_name: str,
    enabled: bool,
    *,
    core_modules: set[str] | None = None,
    data_dir: Path | None = None,
) -> ModuleState:
    """Enable or disable a module and persist the change.

    Raises:
        ValueError: If ``module_name`` is a core module and ``enabled`` is
            false. Turning a core module on is always allowed: the rule is that
            core cannot be switched off, and applying it in both directions
            made enabling one fail with a message about disabling it. Nothing
            asked to enable a loaded core module until modules started being
            installed while the server runs, at which point loading a generated
            module's dependencies walks straight into it.
    """
    if core_modules and module_name in core_modules and not enabled:
        raise ValueError(f"Module '{module_name}' is a core module and cannot be disabled.")

    states = load_module_states(data_dir)
    now = datetime.now(UTC).isoformat()

    if module_name in states:
        state = states[module_name]
        state.enabled = enabled
        if not enabled:
            state.disabled_at = now
        else:
            state.disabled_at = None
    else:
        state = ModuleState(
            name=module_name,
            enabled=enabled,
            installed_at=now,
            disabled_at=now if not enabled else None,
        )
        states[module_name] = state

    save_module_states(states, data_dir)
    return state
