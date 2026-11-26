"""The Latin/Cyrillic corpus sanitizer is dry-run first (BUGHUNT F19, 2026-11-24).

It rewrites corpus price-evidence text and norm-library names; it used to do so row by row with no
dry-run and no arm. Now a plain run only reports, and --apply needs an explicit operator flag.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "fix_latin_cyrillic.py"


def _load():
    spec = importlib.util.spec_from_file_location("fix_latin_cyrillic_t", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_apply_without_operator_flag_is_refused_before_any_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load()
    monkeypatch.setattr(sys, "argv", ["fix_latin_cyrillic.py", "--apply", "--dsn", "postgresql://nobody@127.0.0.1:1/none"])
    with pytest.raises(SystemExit) as ei:
        asyncio.run(mod.main())
    assert ei.value.code == 2


def test_seed_scan_reports_without_writing(tmp_path: Path) -> None:
    mod = _load()
    f = tmp_path / "costdb_seed_t.json"
    original = json.dumps([{"description": "обща дебелинa 10 см"}], ensure_ascii=False)
    f.write_text(original, encoding="utf-8")
    changed, fields, samples = mod._scan_seeds(tmp_path)
    assert fields == 1 and len(changed) == 1 and samples
    assert f.read_text(encoding="utf-8") == original  # the scan never writes


def test_importing_the_cleaner_has_no_stdout_side_effect() -> None:
    # pythonw (matcher pool workers import this via vocab/units_bg) has sys.stdout = None; an
    # import-time sys.stdout.reconfigure would crash them.
    src = _SCRIPT.read_text(encoding="utf-8")
    top = src.split("async def main", 1)[0]
    assert "sys.stdout.reconfigure" not in top
