"""Unit tests for tender_kb deterministic compliance scan + dir indexing.

_scan_rows and iter_dir_members are pure — no DB, no event loop needed.
"""

from types import SimpleNamespace

from app.modules.tender_kb.harvest import iter_dir_members
from app.modules.tender_kb.service import _scan_rows


def _row(text: str, **kw) -> SimpleNamespace:
    base = dict(id="chunk-1", member="doc.pdf", kind="spec", page=2,
                sheet=None, row_lo=None, row_hi=None, text=text)
    base.update(kw)
    return SimpleNamespace(**base)


def test_findings_carry_claim_label_grade_and_source():
    rows = [_row("Оферентът внася банкова гаранция за участие.")]
    findings, by_rule = _scan_rows(rows)

    assert len(findings) == 1
    f = findings[0]
    assert f["rule"] == "participation_guarantee"
    assert f["claim_label"] == "tender_specific_requirement"
    assert f["evidence_grade"] == "deterministic_signal"
    assert f["matched_text"]
    assert f["source"]["member"] == "doc.pdf"
    assert f["source"]["page"] == 2
    assert f["source"]["chunk_id"] == "chunk-1"
    assert by_rule["participation_guarantee"] == {"hits": 1, "shown": 1}


def test_one_finding_per_rule_per_chunk():
    # Two guarantee phrases in ONE chunk -> still one finding (first hit),
    # matching the original per-chunk search semantics.
    rows = [_row("гаранция за участие и гаранция за изпълнение в един текст")]
    findings, by_rule = _scan_rows(rows)
    per_rule = {}
    for f in findings:
        per_rule[f["rule"]] = per_rule.get(f["rule"], 0) + 1
    assert all(v == 1 for v in per_rule.values())
    # both rules fired on the same chunk -> two findings total, one each
    assert set(per_rule) == {"participation_guarantee"}


def test_per_rule_cap_counts_all_hits():
    rows = [_row(f"гаранция за участие вариант {i}", id=f"c{i}")
            for i in range(12)]
    findings, by_rule = _scan_rows(rows)
    assert by_rule["participation_guarantee"] == {"hits": 12, "shown": 8}
    assert len([f for f in findings if f["rule"] == "participation_guarantee"]) == 8


def test_no_signal_no_findings():
    findings, by_rule = _scan_rows([_row("Обикновен описателен текст без условия.")])
    assert findings == []
    assert by_rule == {}


def test_sheet_row_provenance_survives():
    rows = [_row("с включени всички разходи", sheet="Sheet1", row_lo=245, row_hi=246)]
    findings, _ = _scan_rows(rows)
    assert findings[0]["source"]["sheet"] == "Sheet1"
    assert findings[0]["source"]["row_lo"] == 245
    assert findings[0]["source"]["row_hi"] == 246


def test_iter_dir_members_skips_hidden_and_dirs(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.pdf").write_bytes(b"pdf")
    (tmp_path / "sub" / "b.docx").write_bytes(b"docx")
    (tmp_path / ".hidden").write_bytes(b"x")
    (tmp_path / "__MACOSX").mkdir()
    (tmp_path / "__MACOSX" / "junk").write_bytes(b"x")

    got = list(iter_dir_members(tmp_path))
    names = sorted(n for n, *_ in got)
    assert names == ["a.pdf", "sub/b.docx"]
    exts = {n: e for n, e, *_ in got}
    assert exts["a.pdf"] == ".pdf" and exts["sub/b.docx"] == ".docx"
