# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Legal knowledge-base module — authoritative legal text with citations.

Mirrors tender_kb's evidence discipline for statutes/regulations instead of
tender dossiers: every chunk carries article/chapter/part provenance back to
a fetched source document with consolidation metadata. Knowledge is citable
evidence, never a guess — and NEVER corpus (no price evidence lives here).
"""

from app.modules.legal_kb.permissions import register_legal_kb_permissions

register_legal_kb_permissions()
