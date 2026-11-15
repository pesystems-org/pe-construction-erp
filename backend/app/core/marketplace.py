# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Marketplace registry - static catalog of installable OpenConstructionERP modules.

Provides a browsable catalog of add-ons: cost databases, vector indices,
language packs, CAD converters, analytics, and integrations. Each entry
carries metadata for the frontend marketplace UI.

The ``installed`` field is computed at runtime by checking which modules
the :class:`~app.core.module_loader.ModuleLoader` has already loaded.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from app.core.module_loader import module_loader
from app.core.self_upgrade import repair_hint

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MarketplaceModule:
    """Metadata for a single marketplace entry."""

    id: str  # e.g. "cwicr-de-berlin"
    name: str  # "CWICR Germany (Berlin)"
    description: str  # Detailed blurb
    category: str  # cost_database | vector_index | language | converter | analytics | integration
    icon: str  # lucide-react icon name
    version: str  # SemVer
    size_mb: float  # Estimated download size
    author: str  # Publisher
    tags: list[str] = field(default_factory=list)
    requires: list[str] = field(default_factory=list)  # Module dependencies
    price: str = "Free"  # "Free" | "Pro" | "$9.99/mo"

    def to_dict(self, *, installed: bool, coming_soon: bool = False) -> dict:
        """Serialize to a JSON-friendly dict with runtime ``installed`` flag."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "icon": self.icon,
            "version": self.version,
            "size_mb": self.size_mb,
            "author": self.author,
            "tags": list(self.tags),
            "requires": list(self.requires),
            "installed": installed,
            "price": self.price,
            "coming_soon": coming_soon,
        }


# ---------------------------------------------------------------------------
# Registry - all available marketplace modules
# ---------------------------------------------------------------------------

_DDC = "Data Driven Construction"
_OE = "OpenConstructionERP Core Team"

#: What a vector-index card says about the encoder it needs. sentence-transformers
#: is in requirements-desktop.lock, reaching the bundle through the
#: [semantic-encoder] extra, so a desktop reader already has the encoder and must
#: not be sent after a pip that is not there. DESKTOP_REPAIR and not
#: DESKTOP_NO_EXTRA for that same reason: the bundle does carry this one. The pip
#: advice stays right where pip exists, because a plain install does not pull it.
_VECTOR_INDEX_ENCODER = repair_hint("Requires: pip install sentence-transformers.")

MARKETPLACE_MODULES: list[MarketplaceModule] = [
    # -- Cost Databases (1) ------------------------------------------------
    MarketplaceModule(
        id="cwicr-bg-sofia",
        name="CWICR Bulgaria - Sofia (BGN)",
        description=(
            "55,719 construction cost items for the Bulgarian market - Sofia "
            "national rates in BGN with full resource decomposition "
            "(labour, machines, materials, transport) per item."
        ),
        category="cost_database",
        icon="Database",
        version="1.0.0",
        size_mb=23.7,
        author=_DDC,
        tags=["Bulgaria", "BGN", "MasterFormat"],
        requires=["oe_costs"],
        price="Free",
    ),
    # ── Converters (4) ───────────────────────────────────────────────────
    MarketplaceModule(
        id="converter-dwg",
        name="DWG/DXF Converter",
        description="Import DWG and DXF files. Extracts geometry, layers, blocks, and properties into structured element tables for cost estimation.",
        category="converter",
        icon="FileInput",
        version="1.0.0",
        size_mb=245.0,
        author=_DDC,
        tags=["CAD", "DWG", "DXF"],
        requires=["oe_projects"],
        price="Free",
    ),
    MarketplaceModule(
        id="converter-rvt",
        name="RVT Parser",
        description="Native RVT file parser. No proprietary CAD vendor license required. Extracts families, parameters, quantities, and spatial structure.",
        category="converter",
        icon="FileInput",
        version="0.5.0",
        size_mb=128.0,
        author=_DDC,
        tags=["BIM", "RVT"],
        requires=["oe_projects"],
        price="Free",
    ),
    MarketplaceModule(
        id="converter-ifc",
        name="IFC Import",
        description="Import IFC 2x3 and IFC4 files. Maps IFC entities to structured element tables with full property set extraction and spatial decomposition.",
        category="converter",
        icon="FileInput",
        version="1.0.0",
        size_mb=195.0,
        author=_DDC,
        tags=["BIM", "IFC", "buildingSMART"],
        requires=["oe_projects"],
        price="Free",
    ),
    MarketplaceModule(
        id="converter-dgn",
        name="DGN Converter",
        description="Import DGN files. Extracts elements, levels, properties, and 3D geometry into structured tables.",
        category="converter",
        icon="FileInput",
        version="1.0.0",
        size_mb=180.0,
        author=_DDC,
        tags=["CAD", "DGN"],
        requires=["oe_projects"],
        price="Free",
    ),
    MarketplaceModule(
        id="converter-pdf-ocr",
        name="PDF Takeoff Engine",
        description="AI-powered PDF takeoff with symbol detection, dimension extraction, and area measurement. Recognizes construction drawings and extracts quantities automatically.",
        category="converter",
        icon="FileInput",
        version="0.8.0",
        size_mb=512.0,
        author=_DDC,
        tags=["AI", "PDF", "OCR", "Takeoff"],
        requires=["oe_projects"],
        price="Free",
    ),
    # ── Analytics (3) ────────────────────────────────────────────────────
    MarketplaceModule(
        id="analytics-co2",
        name="Carbon Calculator (CO2)",
        description="Calculate embodied carbon (CO2e) for BOQ positions using EPD databases. Supports EN 15978 lifecycle stages A1-A5, B, C, D. Generate sustainability reports.",
        category="analytics",
        icon="BarChart3",
        version="1.0.0",
        size_mb=15.8,
        author=_OE,
        tags=["Sustainability", "CO2", "EPD", "EN 15978"],
        requires=["oe_boq", "oe_costs"],
        price="Free",
    ),
    MarketplaceModule(
        id="analytics-benchmarks",
        name="Cost Benchmarks",
        description="Compare your estimates against regional benchmarks. Regional cost-per-m2 data (including UK construction cost index) with building type normalization.",
        category="analytics",
        icon="BarChart3",
        version="1.0.0",
        size_mb=42.5,
        author=_DDC,
        tags=["Benchmarks", "Cost Index"],
        requires=["oe_boq", "oe_costs"],
        price="Free",
    ),
    # Risk Analysis and GAEB Exchange are now real frontend plugins
    # (installable via Modules page → Installable Plugins section).
]

# ── Demo Projects ──────────────────────────────────────────────────────────


# Index by id for fast lookup
_MODULES_BY_ID: dict[str, MarketplaceModule] = {m.id: m for m in MARKETPLACE_MODULES}


def get_marketplace_catalog(
    loaded_catalog_regions: set[str] | None = None,
) -> list[dict]:
    """Return the full marketplace catalog with runtime ``installed`` status.

    Installed status is determined by:
    - Languages: all 20 bundled, always installed
    - Converters: built-in, always installed
    - Analytics: built-in, always installed
    - Integrations: not yet implemented, marked ``coming_soon=True``
    - Cost databases: checked on frontend via /costs/regions
    - Resource catalogs: checked against loaded catalog regions
    - Vector indices: checked on frontend
    - Demo projects: always available to install

    Args:
        loaded_catalog_regions: Set of catalog region keys that have been imported
            (e.g. {"AR_DUBAI", "DE_BERLIN"}). When provided, the corresponding
            ``resource_catalog`` marketplace entries are marked as installed.
    """
    loaded_names = {name for name in module_loader.loaded_modules}

    # Map catalog module IDs to their corresponding region keys
    _CATALOG_ID_TO_REGION: dict[str, str] = {
        "catalog-ar-dubai": "AR_DUBAI",
        "catalog-de-berlin": "DE_BERLIN",
        "catalog-en-toronto": "ENG_TORONTO",
        "catalog-sp-barcelona": "SP_BARCELONA",
        "catalog-fr-paris": "FR_PARIS",
        "catalog-hi-mumbai": "HI_MUMBAI",
        "catalog-pt-saopaulo": "PT_SAOPAULO",
        "catalog-ru-stpetersburg": "RU_STPETERSBURG",
        "catalog-uk-gbp": "UK_GBP",
        "catalog-usa-usd": "USA_USD",
        "catalog-zh-shanghai": "ZH_SHANGHAI",
    }

    _loaded_regions = loaded_catalog_regions or set()

    result: list[dict] = []
    for mod in MARKETPLACE_MODULES:
        installed = False
        coming_soon = False

        if mod.category == "language":
            # All 24 languages are bundled with the app
            installed = True
        elif mod.category == "converter":
            # All converters are built-in
            installed = True
        elif mod.category == "analytics":
            # All analytics modules are built-in
            installed = True
        elif mod.category == "integration":
            # Integrations are not yet implemented
            installed = False
            coming_soon = True
        elif mod.category == "demo_project":
            installed = False  # Always installable
        elif mod.category == "cost_database":
            # Will be checked on frontend via /costs/regions
            installed = False
        elif mod.category == "resource_catalog":
            region_key = _CATALOG_ID_TO_REGION.get(mod.id, "")
            installed = region_key in _loaded_regions
        elif mod.category == "vector_index":
            installed = False  # Checked on frontend
        else:
            installed = mod.id in loaded_names

        result.append(mod.to_dict(installed=installed, coming_soon=coming_soon))

    return result


def get_marketplace_module(module_id: str) -> MarketplaceModule | None:
    """Look up a single marketplace module by id."""
    return _MODULES_BY_ID.get(module_id)
