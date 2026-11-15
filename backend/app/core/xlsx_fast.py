# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Fast .xlsx reader — python_calamine (Rust) with an openpyxl-shaped surface.

openpyxl materializes multi-MB workbooks in pure Python (measured: 57.6s vs
2.1s on a 5 MB bill workbook) — every importer that reads user uploads
inherits that timeout class. ``python_calamine`` reads the same cells ~25x
faster but exposes a different API, so this adapter presents the small
openpyxl surface the importers actually use::

    wb.sheetnames            -> list[str]
    wb.active                -> first worksheet (calamine has no active-tab)
    wb[name]                 -> worksheet adapter
    wb.close()               -> no-op (Rust workbook drops itself)
    ws.title                 -> str
    ws.iter_rows(min_row=1, max_row=None, values_only=True)
                             -> iterator of row tuples (typed values)

``open_workbook_fast`` returns ``None`` when calamine is absent or rejects
the file — callers keep their openpyxl path as the crash-fallback, exactly
the loader contract in ``costs/kcc_universal.parse_workbook``.
"""

from __future__ import annotations

import io
from typing import Any, Iterator


class _CalamineSheet:
    """openpyxl-shaped worksheet over a calamine sheet (grid loads lazily)."""

    def __init__(self, wb: Any, name: str):
        self._wb = wb
        self.title = name
        self._grid: list[list[Any]] | None = None

    def _rows(self) -> list[list[Any]]:
        if self._grid is None:
            self._grid = self._wb.get_sheet_by_name(self.title).to_python()
        return self._grid

    def iter_rows(
        self,
        min_row: int = 1,
        max_row: int | None = None,
        values_only: bool = True,
    ) -> Iterator[tuple[Any, ...]]:
        del values_only  # calamine always yields values
        for i, row in enumerate(self._rows(), start=1):
            if i < min_row:
                continue
            if max_row is not None and i > max_row:
                break
            # calamine emits '' for empty cells where openpyxl emits None,
            # and f64 for every number where openpyxl keeps ints integral;
            # normalize both so `is None`/`str()` gates downstream see parity.
            yield tuple(
                None if v == "" else int(v) if isinstance(v, float) and v.is_integer() else v
                for v in row
            )


class _CalamineBook:
    """openpyxl-shaped workbook; sheet adapters are cached so ``is`` holds."""

    def __init__(self, source: Any):
        from python_calamine import load_workbook

        self._wb = load_workbook(source)
        self._sheets: dict[str, _CalamineSheet] = {}

    @property
    def sheetnames(self) -> list[str]:
        return list(self._wb.sheet_names)

    @property
    def active(self) -> _CalamineSheet | None:
        names = self.sheetnames
        return self[names[0]] if names else None

    def __getitem__(self, name: str) -> _CalamineSheet:
        if name not in self._sheets:
            self._sheets[name] = _CalamineSheet(self._wb, name)
        return self._sheets[name]

    def close(self) -> None:  # parity with openpyxl; nothing to release
        return None


def open_workbook_fast(source: str | bytes | io.BytesIO) -> _CalamineBook | None:
    """Open a workbook through calamine; ``None`` means "use openpyxl"."""
    try:
        import python_calamine  # noqa: F401
    except ImportError:
        return None
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    try:
        return _CalamineBook(source)
    except Exception:  # noqa: BLE001 - caller falls back to openpyxl
        return None
