# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Legal knowledge-base ORM models.

Tables:
    oe_legal_doc    - one fetched legal document version (source identity +
                      provenance: URL, consolidation label, retrieval time,
                      content hash, parser version, status)
    oe_legal_chunk  - one retrievable unit: an article (or annex) with
                      part/chapter/section/article-number provenance

Why two tables: ``oe_legal_doc`` is the provenance ledger — every ingest
lands a row recording exactly which consolidation was fetched when, so a
superseded version is history, not silent overwrite. ``oe_legal_chunk`` is
the citation unit: an article IS the citeable span, so chunks never split
mid-article.

NOT corpus: legal text is authoritative reference knowledge, not price
evidence. The corpus write-fence (oe_costs_item/oe_norm_*) is untouched.
"""

from __future__ import annotations

import uuid

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import GUID, Base


class LegalDoc(Base):
    """One fetched version of a legal document — provenance ledger."""

    __tablename__ = "oe_legal_doc"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    law_key: Mapped[str] = mapped_column(String(128), index=True)  # e.g. "zop-bg"
    title: Mapped[str] = mapped_column(String(512))
    jurisdiction: Mapped[str] = mapped_column(String(16), default="BG")
    document_type: Mapped[str] = mapped_column(String(64), default="statute")
    source_url: Mapped[str] = mapped_column(String(1024))
    consolidation_label: Mapped[str | None] = mapped_column(String(512), nullable=True)
    effective_from: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retrieved_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now())
    content_hash: Mapped[str] = mapped_column(String(64), index=True)  # sha256 raw bytes
    parser_version: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), index=True)  # indexed|superseded|failed
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    n_articles: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LegalChunk(Base):
    """One citeable unit — an article (or annex) with structural provenance."""

    __tablename__ = "oe_legal_chunk"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    doc_id: Mapped[uuid.UUID] = mapped_column(GUID, index=True)
    law_key: Mapped[str] = mapped_column(String(128), index=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)  # article|annex
    article_no: Mapped[str | None] = mapped_column(String(32), index=True)
    annex_no: Mapped[str | None] = mapped_column(String(32), nullable=True)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    part: Mapped[str | None] = mapped_column(String(255), nullable=True)
    chapter: Mapped[str | None] = mapped_column(String(255), nullable=True)
    section: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seq: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now())
