"""The КСС <-> analysis pairing tool is part of the repository (2026-11-28).

It was written on 2026-11-22 in a scratch folder of one workstation, with that
workstation's folders written into its code. So it was in no commit, in no
snapshot and not on the VM - the tool that tells which bill line an analysis
prices could not be run anywhere else, and nobody looking at HEAD could know
it existed. These tests hold the three things that must stay true:

* no file of the tool names a fixed machine path;
* a file of the EOP harvest (eop_prices/<tender>/offers/<offer>/<file>) is
  known to belong to its tender and its offer - without that an analysis is
  never compared with the bill of the same offer;
* the pairing and the count from the bill's side work end to end.
"""
import json
import re
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "scripts" / "pairing"
sys.path.insert(0, str(TOOL))

TOOL_FILES = ("paths.py", "extract.py", "pair.py", "conflict_check.py", "report.py", "unzip_sources.py", "split.py", "kss_side.py")


def test_every_file_of_the_tool_is_there():
    assert [n for n in TOOL_FILES if not (TOOL / n).is_file()] == []


def test_no_file_of_the_tool_names_a_machine_path():
    bad = []
    for path in sorted(TOOL.glob("*.py")):
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"[A-Za-z]:\\+lab|/c/lab|/opt/idiot|\\Users\\", line):
                bad.append(f"{path.name}:{no}: {line.strip()[:90]}")
    assert bad == []


def test_paths_come_from_the_repository_and_the_work_dir_is_outside_it(monkeypatch, tmp_path):
    import paths

    assert (paths.BACKEND / "app" / "modules" / "norm_expansion" / "precedents.py").is_file()
    assert paths.HARVEST == paths.REPO / "tenderops" / "data" / "eop_prices"
    monkeypatch.delenv("OE_PAIRING_WORK", raising=False)
    assert paths.REPO not in paths.work_dir().parents and paths.work_dir() != paths.REPO
    monkeypatch.setenv("OE_PAIRING_WORK", str(tmp_path))
    assert paths.work_dir() == tmp_path
    # a source root that does not exist on this machine is simply not read
    monkeypatch.setenv("OE_PAIRING_TREES", f"gone={tmp_path / 'nowhere'};here={tmp_path}")
    trees = paths.default_trees()
    assert "gone" not in trees and trees["here"] == tmp_path
    monkeypatch.delenv("OE_PAIRING_SEK", raising=False)
    assert paths.sek_root() is None


def _clues(folder: str) -> dict:
    return {"proc": [], "offer": [], "docids": [], "prefix": None, "tid": [], "folder": folder}


@pytest.mark.parametrize("sep", ["\\", "/"])
def test_a_harvest_file_belongs_to_its_tender_and_its_offer(sep):
    import pair

    path = sep.join(["X:", "any", "eop_prices", "321580", "offers", "27321358", "27321358_КСС(1).xlsx"])
    tender, offer = pair.file_keys(path, _clues("27321358"), {}, {})
    assert "T321580" in tender and "F27321358" in offer
    # an offer folder shorter than seven digits had no key at all before
    path = sep.join(["X:", "any", "eop_prices", "80463", "offers", "224299", "224299_КСС.xls"])
    tender, offer = pair.file_keys(path, _clues("224299"), {}, {})
    assert "T80463" in tender and "F224299" in offer


def test_a_file_outside_the_harvest_keeps_the_old_keys():
    import pair

    clues = {"proc": ["00226-2026-0003"], "offer": ["OF2713648"], "docids": [], "prefix": None, "tid": [], "folder": "x"}
    tender, offer = pair.file_keys(r"X:\archive\00226-2026-0003_Цена_(OF2713648)__КСС.xlsx", clues, {}, {})
    assert tender == {"P00226-2026-0003"} and offer == {"O2713648"}


def _write(path: Path, records: list[dict]) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")


def test_pairing_and_the_count_from_the_bills_side(tmp_path, monkeypatch):
    import kss_side
    import pair

    def f(h, kind, tender, offer, name):
        p = "\\".join(["X:", "data", "eop_prices", tender, "offers", offer, f"{offer}_{name}"])
        return {"src": "excel", "tree": "to_prices", "path": p, "h": h, "size": 1, "kind": kind, "clues": _clues(offer)}

    def line(h, no, name, unit, rate):
        return {"h": h, "sheet": "КСС", "no": no, "name": name, "unit": unit, "qty": 10.0, "rate": rate, "total": None,
                "code": None, "section": "", "parser": "canonical"}

    def ana(name, unit, total):
        return {"h": "aa02", "sheet": "Анализи", "name": name, "unit": unit, "jifwr": None, "total": total,
                "direct_total": None, "n_res": 4, "pos_hint": None, "refs": [], "parser": "canonical"}

    _write(tmp_path / "files.jsonl", [
        f("aa01", "kcc", "100001", "1111111", "КСС.xlsx"),
        f("aa02", "analysis", "100001", "1111111", "Анализи.xlsx"),
        f("aa03", "kcc", "100002", "2222222", "КСС.xlsx"),
    ])
    _write(tmp_path / "kcc_lines.jsonl", [
        line("aa01", "1", "Изкоп с багер на транспорт, земни почви", "м3", 3.3),
        line("aa01", "2", "Доставка и монтаж на PVC тръба ф110", "м", 12.5),
        line("aa01", "3", "Кофраж за стени", "м2", 20.0),
        line("aa01", "4", "ОБЩО", "", 1000.0),                       # a summary row is not a work line
        line("aa03", "1", "Мазилка вароциментова по стени", "м2", 8.0),
    ])
    _write(tmp_path / "analyses.jsonl", [
        ana("Изкоп с багер на транспорт, земни почви", "м3", 3.3),    # the same text, the same price
        ana("Доставка и монтаж на PVC тръба ф110 (за 1 м)", "м", 12.5),  # the same work and price, other wording
        ana("Заготовка и монтаж на армировка от стомана", "кг", 99.0),  # no such line in the bill
    ])
    monkeypatch.setattr(sys, "argv", ["pair.py", "--dir", str(tmp_path)])
    pair.main()

    pairs = [json.loads(x) for x in (tmp_path / "pairs.jsonl").read_text(encoding="utf-8").splitlines()]
    unhooked = [json.loads(x) for x in (tmp_path / "unhooked.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sorted(p["k_no"] for p in pairs) == ["1", "2"]
    assert all(p["k_h"] == "aa01" and p["price"] for p in pairs)
    assert [u["a_name"] for u in unhooked] == ["Заготовка и монтаж на армировка от стомана"]

    r = kss_side.count(tmp_path)
    assert (r["lines"], r["lines_paired"], r["lines_same_price"]) == (4, 2, 2)
    assert (r["offers_priced"], r["offers_with_analyses"], r["offers_paired"]) == (2, 1, 1)
    assert (r["offers_half_paired"], r["offers_nine_in_ten_paired"]) == (1, 0)
    assert (r["tenders_priced"], r["tenders_paired"]) == (2, 1)


def test_the_split_keeps_a_tender_in_one_part(tmp_path):
    import split

    src, dst = tmp_path / "src", tmp_path / "parts"
    src.mkdir()
    files, lines, anas = [], [], []
    for t in range(40):
        for o in range(2):
            h = f"{t:02x}{o:02x}"
            p = "/".join(["x", "eop_prices", str(100000 + t), "offers", str(7000000 + t * 10 + o), "f.xlsx"])
            files.append({"h": h, "path": p, "kind": "kcc", "tree": "to_prices"})
            lines.append({"h": h, "name": "Изкоп", "rate": 1.0})
            anas.append({"h": h, "name": "Изкоп", "total": 1.0})
    files.append({"h": "ffff", "path": "x/other/place/f.xlsx", "kind": "kcc", "tree": "sek"})   # not the harvest
    _write(src / "files.jsonl", files)
    _write(src / "kcc_lines.jsonl", lines + [{"h": "ffff", "name": "Друго", "rate": 2.0}])
    _write(src / "analyses.jsonl", anas)
    stats = split.split(src, dst, 5)
    assert stats == {"files": 80, "tenders": 40, "kcc_lines": 80, "analyses": 80}
    where = {}
    for d in sorted(dst.glob("s??")):
        for rec in (json.loads(x) for x in (d / "files.jsonl").read_text(encoding="utf-8").splitlines()):
            where.setdefault(split.tender_of(rec["path"]), set()).add(d.name)
    assert len(where) == 40 and all(len(v) == 1 for v in where.values())


@pytest.mark.parametrize("form_first", [True, False])
def test_between_the_blank_form_and_the_filled_bill_the_filled_bill_is_the_pair(tmp_path, monkeypatch, form_first):
    # An offer holds the buyer's blank form and the bidder's filled bill - the same line twice.
    # The analysis has no readable total, so nothing but the text tells them apart and both fit.
    # The recorded pair used to be whichever copy came out of a set first; it must be the priced
    # line, whatever the order of the input.
    import kss_side
    import pair

    def f(h, name):
        p = "\\".join(["X:", "data", "eop_prices", "100001", "offers", "1111111", f"1111111_{name}"])
        return {"src": "excel", "tree": "to_prices", "path": p, "h": h, "size": 1, "kind": "kcc", "clues": _clues("1111111")}

    def line(h, rate):
        return {"h": h, "sheet": "КСС", "no": "1", "name": "Доставка и полагане на бетон клас C20/25 за основи", "unit": "м3",
                "qty": 5.0, "rate": rate, "total": None, "code": None, "section": "", "parser": "canonical"}

    form, filled = ("0a01", None), ("ff02", 187.4)        # the form's hash sorts first on purpose
    order = [form, filled] if form_first else [filled, form]
    _write(tmp_path / "files.jsonl", [f(h, f"КСС_{h}.xlsx") for h, _ in order] + [dict(f("aa03", "Анализи.xlsx"), kind="analysis")])
    _write(tmp_path / "kcc_lines.jsonl", [line(h, r) for h, r in order])
    _write(tmp_path / "analyses.jsonl", [{"h": "aa03", "sheet": "Анализи", "name": "Доставка и полагане на бетон клас C20/25 за основи",
                                          "unit": "м3", "jifwr": None, "total": None, "direct_total": None, "n_res": 5,
                                          "pos_hint": None, "refs": [], "parser": "canonical"}])
    monkeypatch.setattr(sys, "argv", ["pair.py", "--dir", str(tmp_path)])
    pair.main()
    pairs = [json.loads(x) for x in (tmp_path / "pairs.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(p["k_h"], p["k_rate"]) for p in pairs] == [("ff02", 187.4)]
    r = kss_side.count(tmp_path)
    assert (r["lines"], r["lines_paired"], r["lines_analysis_without_total"]) == (1, 1, 1)


def test_the_order_among_copies_is_fixed():
    import pair

    priced, blank = ("ff02", "1", "x", "м3", 187.4, set(), False), ("0a01", "1", "x", "м3", None, set(), False)
    assert pair.copy_rank(priced, 9) < pair.copy_rank(blank, 0)
    assert pair.copy_rank(("0a01", "1", "x", "м3", 5.0, set(), False), 3) < pair.copy_rank(priced, 0)
    assert pair.copy_rank(priced, 2) < pair.copy_rank(priced, 7)
