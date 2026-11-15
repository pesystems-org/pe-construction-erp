"""Deterministic text lint for BOQ positions.

Bulgarian KSS files arrive with keyboard-script pollution the matcher pays
for twice: a Latin ``а`` inside a Cyrillic word stems to a different root
(the line lands in a different signature cell and misses work it should
find), and ``m2`` vs ``м2`` splits the spec window. The folds already exist
at matcher level; this module surfaces them as an auditable report +
confirmed apply so an imported bill gets the same cleanup, with the
original text preserved under ``metadata.text_normalization``.

Issue classes:

  fixable (auto-fix offered):
    mixed_script    - Latin lookalikes inside Cyrillic words, zero-width
                      chars, keyboard-split tech acronyms (РVC -> PVC).
                      Delegated to ``clean_latin_cyrillic`` (repo scripts/).
    duplicate_word  - consecutive identical word tokens ("на на" -> "на").
    dangling_punct  - space before , ; : and trailing , ; stripped.
    unit_variant    - unit spelling folds to a known key (mm -> мм,
                      m2 -> м2, kg -> кг, кв.м -> м2, бр/брой -> бр. ...).

  flag-only (reported, never auto-fixed - placement is ambiguous):
    unclosed_quote  - odd count of " / mismatched „ “.
    unclosed_bracket- unbalanced ( ) or [ ].
    unknown_unit    - unit folds to no known key; left for the operator.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

# The canonical script fold lives in the repo-level sanitizer the corpus
# feed lanes already use (feed_tender_prices). Import it the same way
# those scripts do; degrade gracefully if the layout ever moves.
_REPO_SCRIPTS = Path(__file__).resolve().parents[5] / "scripts"
if _REPO_SCRIPTS.is_dir() and str(_REPO_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_REPO_SCRIPTS))
try:
    from fix_latin_cyrillic import clean_latin_cyrillic
except Exception:  # pragma: no cover - sanitizer file absent
    clean_latin_cyrillic = None  # type: ignore[assignment]

from app.modules.cost_match.vocab.units_bg import canonical_unit

FIXABLE_CLASSES = ("mixed_script", "duplicate_word", "dangling_punct", "unit_variant")
FLAG_CLASSES = ("unclosed_quote", "unclosed_bracket", "unknown_unit")

_DUP_WORD_RE = re.compile(r"\b([^\W\d_]{2,})\b(?:\s+\1\b)+", re.IGNORECASE)
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,;:])")
_TRAILING_PUNCT_RE = re.compile(r"[,;\s]+$")


def _fold_display(unit: str | None) -> str | None:
    """Canonical display form for a unit, or None when it folds to nothing known."""
    return canonical_unit(unit)


def _lint_description(desc: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []

    if clean_latin_cyrillic is not None:
        cleaned = clean_latin_cyrillic(desc)
        if cleaned != desc:
            issues.append(
                {"kind": "mixed_script", "fixable": True, "before": desc, "after": cleaned}
            )
            desc = cleaned

    deduped = _DUP_WORD_RE.sub(lambda m: m.group(1), desc)
    if deduped != desc:
        issues.append(
            {"kind": "duplicate_word", "fixable": True, "before": desc, "after": deduped}
        )
        desc = deduped

    tightened = _TRAILING_PUNCT_RE.sub("", _SPACE_BEFORE_PUNCT_RE.sub(r"\1", desc))
    if tightened != desc:
        issues.append(
            {"kind": "dangling_punct", "fixable": True, "before": desc, "after": tightened}
        )
        desc = tightened

    if desc.count('"') % 2 or desc.count("„") != desc.count("“"):
        issues.append({"kind": "unclosed_quote", "fixable": False, "before": desc, "after": None})
    if desc.count("(") != desc.count(")") or desc.count("[") != desc.count("]"):
        issues.append({"kind": "unclosed_bracket", "fixable": False, "before": desc, "after": None})
    return issues


def lint_positions(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Scan ``[{id, ordinal, description, unit}]`` and group issues by class."""
    classes: dict[str, dict[str, Any]] = {
        k: {"count": 0, "fixable": k in FIXABLE_CLASSES, "examples": []}
        for k in FIXABLE_CLASSES + FLAG_CLASSES
    }
    for row in rows:
        for issue in _lint_description(str(row.get("description") or "")):
            cls = classes[issue["kind"]]
            cls["count"] += 1
            if len(cls["examples"]) < 25:
                cls["examples"].append(
                    {
                        "position_id": row.get("id"),
                        "ordinal": row.get("ordinal"),
                        "before": issue["before"],
                        "after": issue["after"],
                    }
                )
        unit = row.get("unit")
        canon = _fold_display(unit)
        if unit and str(unit).strip():
            if canon is None:
                cls = classes["unknown_unit"]
                cls["count"] += 1
                if len(cls["examples"]) < 25:
                    cls["examples"].append(
                        {"position_id": row.get("id"), "ordinal": row.get("ordinal"),
                         "before": unit, "after": None}
                    )
            elif canon != str(unit).strip():
                cls = classes["unit_variant"]
                cls["count"] += 1
                if len(cls["examples"]) < 25:
                    cls["examples"].append(
                        {"position_id": row.get("id"), "ordinal": row.get("ordinal"),
                         "before": unit, "after": canon}
                    )
    return {
        "position_count": len(rows),
        "classes": classes,
        "total_fixable": sum(classes[k]["count"] for k in FIXABLE_CLASSES),
        "total_flags": sum(classes[k]["count"] for k in FLAG_CLASSES),
        "sanitizer_available": clean_latin_cyrillic is not None,
    }


def fix_description(desc: str, classes: set[str]) -> str:
    """Apply the selected description classes in a fixed, safe order."""
    if "mixed_script" in classes and clean_latin_cyrillic is not None:
        desc = clean_latin_cyrillic(desc)
    if "duplicate_word" in classes:
        desc = _DUP_WORD_RE.sub(lambda m: m.group(1), desc)
    if "dangling_punct" in classes:
        desc = _TRAILING_PUNCT_RE.sub("", _SPACE_BEFORE_PUNCT_RE.sub(r"\1", desc))
    return desc


def fix_unit(unit: str | None, classes: set[str]) -> str | None:
    if "unit_variant" not in classes or not unit:
        return unit
    return _fold_display(unit) or unit
