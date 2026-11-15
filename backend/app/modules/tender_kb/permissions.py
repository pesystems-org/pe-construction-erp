# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Tender-kb module permission definitions."""

from app.core.permissions import Role, permission_registry


def register_tender_kb_permissions() -> None:
    """Register permissions for the tender-kb module."""
    permission_registry.register_module_permissions(
        "tender_kb",
        {
            "tender_kb.read": Role.VIEWER,
            "tender_kb.run": Role.EDITOR,
        },
    )
