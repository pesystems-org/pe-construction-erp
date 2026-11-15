# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Tender-kb module manifest."""

from app.core.module_loader import ModuleManifest

manifest = ModuleManifest(
    name="oe_tender_kb",
    version="1.0.0",
    display_name="Tender Knowledge Base",
    description=(
        "Parse every document inside a public-tender archive (specs, bills, "
        "analyses, contracts, forms, drawings) into cited chunks and let the "
        "ERP AI answer questions about the tender with file/page-level "
        "citations. Knowledge is retrievable evidence, never a guess."
    ),
    author="OpenConstructionERP Core Team",
    category="core",
    depends=["oe_users"],
    optional_depends=["oe_ai"],
    auto_install=True,
    enabled=True,
)
