"""Object vocabulary - work-object families and their head patterns.

The 151 families live in ``work_definitions_bg.json`` (the enumerated
knowledge); this module surfaces them as Python structures for the signer
and gate. ``object_family`` is the cell concept; ``object_head`` is the
finer head inside the family - a ranking tiebreak, never a voter key.
"""

from __future__ import annotations

from functools import lru_cache


@lru_cache(maxsize=1)
def object_families() -> frozenset[str]:
    """Every object-family id the catalogue declares."""
    from app.modules.cost_match.work_catalog import definitions

    return frozenset(definitions())


@lru_cache(maxsize=1)
def object_patterns() -> tuple[tuple[str, str], ...]:
    """``(family_id, pattern)`` pairs in catalogue order - longest-match
    selection is the parser's job; this is just the data."""
    from app.modules.cost_match.work_catalog import extra_object_patterns

    return extra_object_patterns()


# Residual roots that head ACCESSORY work lines: "Оформяне на ъгли ...
# ръбохранители" is corner-bead scope, not the wall putty it rode in on.
# A candidate carrying these as extra residual is narrower priced work,
# not the same work described richer - unlike descriptive context roots
# (пласт, покритиет) which never name a separate priced object.
ACCESSORY_SCOPE_ROOTS = frozenset({
    "ъгли", "ъгъл", "ръбохранител", "стопер",
    # Door/window hardware fittings - "панта за PVC врата" is hinge scope
    # riding the door's genitive, not door work. Same class for handles,
    # locks and locksets.
    "пант", "дръжк", "брав", "ключалк",
})
