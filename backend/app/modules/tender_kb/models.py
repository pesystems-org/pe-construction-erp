# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Tender knowledge-base ORM models.

Tables:
    oe_kb_doc    - one file inside a tender archive/folder and its parse verdict
    oe_kb_chunk  - one text chunk with provenance back to file/page/sheet/row

Why two tables: ``oe_kb_doc`` is the audit ledger - every file inside a tender
archive lands a row with a status (parsed/skipped/failed + reason), so nothing
is ever silently dropped (DB_SOURCES ground rule). ``oe_kb_chunk`` is the
retrievable unit: the LanceDB ``tender_kb`` collection embeds each chunk's
text and points back here by chunk id.

NOT corpus: these tables are knowledge, not price evidence. The corpus
write-fence (oe_costs_item/oe_norm_*) is untouched - nothing here mints prices.
"""

from __future__ import annotations

import uuid

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import GUID, Base


class KBDoc(Base):
    """One member file of a tender archive — parse verdict ledger."""

    __tablename__ = "oe_kb_doc"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    tender_ref: Mapped[str] = mapped_column(String(512), index=True)
    source_zip: Mapped[str] = mapped_column(String(1024))
    member: Mapped[str] = mapped_column(String(1024))
    ext: Mapped[str] = mapped_column(String(16), index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)  # parsed|skipped|failed
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    n_chunks: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KBChunk(Base):
    """One retrievable text chunk with file/page/sheet/row provenance."""

    __tablename__ = "oe_kb_chunk"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    doc_id: Mapped[uuid.UUID] = mapped_column(GUID, index=True)
    tender_ref: Mapped[str] = mapped_column(String(512), index=True)
    member: Mapped[str] = mapped_column(String(1024))
    kind: Mapped[str] = mapped_column(String(32), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sheet: Mapped[str | None] = mapped_column(String(255), nullable=True)
    row_lo: Mapped[int | None] = mapped_column(Integer, nullable=True)
    row_hi: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now())
