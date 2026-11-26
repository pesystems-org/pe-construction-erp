# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Accounts module manifest."""

from app.core.module_loader import ModuleManifest

manifest = ModuleManifest(
    name="oe_accounts",
    version="0.1.0",
    display_name="Accounts",
    description="Account (tenant) entity, one membership per user, platform-admin flag",
    author="OpenConstructionERP Core Team",
    category="core",
    depends=["oe_users"],
    auto_install=True,
    enabled=True,
)
