"""Regression tests for Slice 3: canonical AST/JSON dict_hash and parallel v2 bake parity."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from app.modules.cost_match import v2_adapter, vocab


def test_canonical_py_bytes_ignores_comments_whitespace_and_line_endings(tmp_path: Path):
    p_lf = tmp_path / "sample_lf.py"
    p_crlf = tmp_path / "sample_crlf.py"
    p_changed = tmp_path / "sample_changed.py"

    src_lf = (
        "# comment\n"
        "MAPPING = {\n"
        '    "тръба": "pipe",\n'
        "}\n"
        "def f(x):\n"
        "    return x + 1\n"
    )
    src_crlf = (
        "# top comment\r\n"
        "MAPPING = {\r\n"
        '    "тръба": "pipe",  # inline comment\r\n'
        "\r\n"
        "}\r\n"
        "def f(x):\r\n"
        "    return x + 1\r\n"
    )
    src_changed = (
        "MAPPING = {\n"
        '    "тръба": "valve",\n'
        "}\n"
        "def f(x):\n"
        "    return x + 1\n"
    )

    p_lf.write_bytes(src_lf.encode("utf-8"))
    p_crlf.write_bytes(src_crlf.encode("utf-8"))
    p_changed.write_bytes(src_changed.encode("utf-8"))

    assert vocab._canonical_py_bytes(p_lf) == vocab._canonical_py_bytes(p_crlf)
    assert vocab._canonical_py_bytes(p_lf) != vocab._canonical_py_bytes(p_changed)


def test_canonical_json_bytes_ignores_formatting_and_detects_value_change(tmp_path: Path):
    j1 = tmp_path / "a.json"
    j2 = tmp_path / "b.json"
    j3 = tmp_path / "c.json"

    j1.write_bytes(json.dumps({"b": [1, 2], "a": "кран"}, indent=2, ensure_ascii=False).encode("utf-8"))
    j2.write_bytes('{"a":"кран","b":[1,2]}\r\n'.encode("utf-8"))
    j3.write_bytes('{"a":"муфа","b":[1,2]}'.encode("utf-8"))

    assert vocab._canonical_json_bytes(j1) == vocab._canonical_json_bytes(j2)
    assert vocab._canonical_json_bytes(j1) != vocab._canonical_json_bytes(j3)


def test_parallel_build_index_matches_single_core_byte_for_byte():
    samples = [
        ("Доставка и монтаж на PVC тръба ф110 мм", "м", "12.50", "EUR"),
        ("Спирателен кран ф50 муфа", "бр", "45.00", "EUR"),
        ("Бетон C25/30 за фундамент", "м3", "195.58", "BGN"),
        ("Топлоизолация от XPS 5 см", "м2", "18.00", "EUR"),
    ]
    rows = [
        {
            "id": uuid.UUID(int=i + 1),
            "code": f"CODE-{i}",
            "description": samples[i % len(samples)][0],
            "unit": samples[i % len(samples)][1],
            "rate": samples[i % len(samples)][2],
            "currency": samples[i % len(samples)][3],
            "source": "won_or_filed_tender",
            "catalog_id": None,
            "source_record": None,
            "origin_ref": None,
            "origin_note": None,
        }
        for i in range(40)
    ]

    idx_serial = v2_adapter._build_index(rows, workers=1, min_parallel_rows=10)
    idx_parallel = v2_adapter._build_index(rows, workers=2, min_parallel_rows=10)

    serial_rows = idx_serial.rows()
    parallel_rows = idx_parallel.rows()
    assert len(serial_rows) == len(parallel_rows) == 40
    assert [(r.ref, r.sig, r.rate, r.meta) for r in serial_rows] == [
        (r.ref, r.sig, r.rate, r.meta) for r in parallel_rows
    ]
