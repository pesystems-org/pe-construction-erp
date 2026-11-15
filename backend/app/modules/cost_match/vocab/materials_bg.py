"""Material vocabulary - the materonym cover graph and material patterns.

``MATERIAL_COVERS`` is the subtype->constituent graph: a compound material
covers what it legitimately prices (lime-cement plaster covers lime AND
cement; the reverse is never true). The 45 material id->pattern entries
live in ``work_definitions_bg.json`` and are surfaced here verbatim.
"""

from __future__ import annotations

from functools import lru_cache

# Compound materials cover their constituents: a вароциментова мазилка
# (lime_cement) is a lime-cement plaster - it legitimately prices a line
# asking for варова (lime) or циментова (cement). Coverage is one-way, not
# equality: a lime-cement ask is never satisfied by a plain lime row.
MATERIAL_COVERS: dict[str, frozenset[str]] = {
    "lime_cement": frozenset({"lime", "cement"}),
    "ceramic_granite": frozenset({"ceramic"}),
    "asphalt": frozenset({"bitumen"}),
    "gravel": frozenset({"stone"}),
    "stone": frozenset({"gravel"}),
    "foam": frozenset({"eps", "xps", "polyurethane"}),
    "eps": frozenset({"foam"}),
    "xps": frozenset({"foam"}),
    "polyurethane": frozenset({"foam", "rope"}),
    "rope": frozenset({"polyurethane", "pe"}),
    "pe": frozenset({"rope"}),
    # ``metal`` is a real genus, not family vocabulary: "метален парапет"
    # prices the same work as "стоманен парапет" (metal railings are steel
    # in practice). The hub is symmetric - genus covers its species, each
    # species covers the genus - but species never cover each other:
    # a brass ask is still uncovered by a steel row.
    "metal": frozenset({"steel", "galvanized", "aluminium", "stainless",
                        "brass", "copper", "sheet_metal"}),
    "steel": frozenset({"metal"}),
    "galvanized": frozenset({"metal"}),
    "aluminium": frozenset({"metal"}),
    "stainless": frozenset({"metal"}),
    "brass": frozenset({"metal"}),
    "copper": frozenset({"metal"}),
    "sheet_metal": frozenset({"metal"}),
}


@lru_cache(maxsize=1)
def material_concepts() -> tuple[tuple[str, str], ...]:
    """``(material_id, pattern)`` pairs from the catalogue."""
    from app.modules.cost_match.work_catalog import concept_patterns

    return concept_patterns("materials")


def material_covers(materials) -> set[str]:
    """Declared materials plus every constituent the compounds cover."""
    out = set(materials or ())
    for m in list(out):
        out |= set(MATERIAL_COVERS.get(m, ()))
    return out


def material_queries(wanted) -> frozenset[str]:
    """Asking for ``lime`` also admits rows declaring a compound that
    covers it (``lime_cement``) - the cover graph read backwards."""
    wanted = frozenset(wanted or ())
    return wanted | {c for c, covers in MATERIAL_COVERS.items() if covers & wanted}
