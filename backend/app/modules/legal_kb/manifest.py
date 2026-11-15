# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Legal-kb module manifest."""

from app.core.module_loader import ModuleManifest

manifest = ModuleManifest(
    name="oe_legal_kb",
    version="0.1.0",
    display_name="Legal Knowledge Base",
    description=(
        "Authoritative legal-text store (statutes, regulations) with "
        "article-level provenance: source URL, consolidation/amendment trail, "
        "retrieval time, content hash, parser version. Lets the ERP AI answer "
        "legal questions with citable articles instead of memory. Read-only "
        "analysis; ingest is an explicit sanctioned lane."
    ),
    author="OpenConstructionERP Core Team",
    category="core",
    depends=["oe_users"],
    optional_depends=["oe_ai"],
    auto_install=True,
    enabled=True,
)
