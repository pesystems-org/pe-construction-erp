# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Legal-kb module permission definitions."""

from app.core.permissions import Role, permission_registry


def register_legal_kb_permissions() -> None:
    """Register permissions for the legal-kb module."""
    permission_registry.register_module_permissions(
        "legal_kb",
        {
            "legal_kb.read": Role.VIEWER,
            "legal_kb.ingest": Role.EDITOR,
        },
    )
