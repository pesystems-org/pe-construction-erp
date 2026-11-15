"""Operation vocabulary - operation ids, scope classes, op-class matrix.

The 24 operation id->pattern entries live in ``work_definitions_bg.json``.
What this module adds is the CLASSIFICATION data: which operations are
ancillary (they never split a cell), how the parsed scope maps onto the
v2 op-class, and which op-classes may share a voter cell.
"""

from __future__ import annotations

from functools import lru_cache

# ── Op classes (the signature's ``op_class`` field) ─────────────────────
# The class answers "does this line buy an object or only labour on one":
#   EXIST  - labour on an object the site already owns ("монтаж на
#            съществуващ", "почистване", "корекция височината")
#   SUPPLY - a bare delivery with no work verb ("доставка на кабел")
#   BOTH   - supply-and-install ("доставка и монтаж", "с нов вместо стар")
#   None   - the parser found neither supply nor work evidence - neutral,
#            never a veto reason on its own.
OP_CLASSES = frozenset({"EXIST", "SUPPLY", "BOTH"})

# parsed ``scope`` -> ``op_class``. ``labour`` is work-on-existing;
# ``supply_install`` buys and mounts; ``material`` is delivery only.
SCOPE_TO_OP_CLASS: dict[str | None, str | None] = {
    "labour": "EXIST",
    "supply_install": "BOTH",
    "material": "SUPPLY",
    None: None,  # resolved from the operations set at sign time
}

# Which op-classes may share a voter cell. Scope is price COMPOSITION: a
# labour-only rate cannot price a supply+install line (the material part
# is invisible), and a supply+install rate cannot price a labour line
# (it carries the material inside). So classes vote within themselves;
# ``None`` is neutral: no op evidence is never a veto.
_OP_CLASS_COMPAT: dict[str, frozenset[str]] = {
    "EXIST": frozenset({"EXIST"}),
    "SUPPLY": frozenset({"SUPPLY"}),
    "BOTH": frozenset({"BOTH"}),
}


def op_classes_compatible(a: str | None, b: str | None) -> bool:
    """True when two op-classes may vote in one cell.

    Unknown (``None``) is compatible with everything - absence of evidence
    is not evidence of difference. The matrix is symmetric by construction.
    """
    if a is None or b is None:
        return True
    return b in _OP_CLASS_COMPAT[a]


# ── Ancillary operations ────────────────────────────────────────────────
# Ops that ride inside a bigger work line without changing its identity:
# "монтаж на тръба" and "изкоп, монтаж и засипване на тръба" are the same
# priced work - the dig/fill/haul/clean family is bundled, not different.
# They are stripped before the operations-disjoint veto runs.
ANCILLARY_OPS = frozenset(
    {"excavate", "backfill", "fill", "haul", "drain", "compact", "clean",
     "transport", "load", "unload", "level", "prepare", "pull"}
)

# Removal ops are ONE operation family wherever disjointness or identity
# is judged: ``разваляне`` signs ``dismantle`` while ``отстраняване`` /
# ``къртене`` sign ``demolish`` - same "unmake the object" work family,
# split only by how careful the verb is. Treating the pair as disjoint
# starves retrieval cohorts and splits price-conflict fingerprints for
# wordings that mean the same work. The gate/scorer still sees the
# precise op ids for judgment.
OP_FAMILY = {
    "demolish": "unmake",
    "dismantle": "unmake",
}


def op_families(ops) -> set:
    """Project precise op ids onto their families."""
    return {OP_FAMILY.get(op, op) for op in ops}


@lru_cache(maxsize=1)
def operation_concepts() -> tuple[tuple[str, str], ...]:
    """``(operation_id, pattern)`` pairs from the catalogue."""
    from app.modules.cost_match.work_catalog import concept_patterns

    return concept_patterns("operations")
