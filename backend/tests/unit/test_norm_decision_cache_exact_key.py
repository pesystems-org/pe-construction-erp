"""Decision cache key is exact (Batch A W2, 2026-11-24).

The signature-only key let paraphrases share one cached verdict, so a hit replayed a decision made
for ANOTHER line: 12 of 2,787 lines differed from a fresh search and two identical runs differed on
4 lines. The key now carries the line's own normalized text, unit, section and min_score.
"""

from __future__ import annotations

from app.modules.cost_match.sign import sign
from app.modules.norm_expansion.norm_decision_cache import decision_key

A = "Изкоп ръчен в земни почви"
B = "Ръчен изкоп в земни почви"  # same work, other word order


def _sig(d: str) -> tuple:
    s = sign(d, "м3")
    return (s.dict_hash, s.object_family, s.op_class, s.unit_class, repr(s.specs), repr(s.materials),
            repr(sorted(s.word_roots)), s.chapter, repr(s.locations))


def test_paraphrases_with_one_signature_no_longer_share_a_verdict() -> None:
    assert _sig(A) == _sig(B)  # the old signature-only key collapsed these two lines
    assert decision_key(A, "м3", None, 0.8) != decision_key(B, "м3", None, 0.8)


def test_whitespace_and_case_do_not_split_the_key() -> None:
    assert decision_key(A, "м3", "Земни работи", 0.8) == decision_key(
        "  изкоп  РЪЧЕН в земни   почви ", " М3 ", "земни  работи", 0.8
    )


def test_min_score_and_section_are_part_of_the_key() -> None:
    assert decision_key(A, "м3", None, 0.8) != decision_key(A, "м3", None, 0.9)
    assert decision_key(A, "м3", "Земни работи", 0.8) != decision_key(A, "м3", "Пътни работи", 0.8)
