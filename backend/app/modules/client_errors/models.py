# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Client-error journal ORM model.

Table:
    oe_client_errors_issue — every red message / error the SPA captured,
    one row per occurrence. Powers the «дневник» inbox in the header so an
    operator (or the agent) can review exact messages, sessions, and
    descriptors instead of relying on screenshots.

The table is created automatically: the module loader imports this file
which registers the model on ``Base.metadata``, and the boot heal runs
``create_all`` for missing tables.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Index,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import GUID, Base


class ClientErrorIssue(Base):
    """One captured frontend issue (a red toast, JS error, API failure...).

    ``fingerprint`` groups repeat occurrences of the same defect
    (category + message + path) so the inbox can flag "seen before"
    without collapsing distinct events.
    """

    __tablename__ = "oe_client_errors_issue"
    __table_args__ = (
        Index("ix_client_error_issue_created", "created_at"),
        Index("ix_client_error_issue_read", "is_read"),
        Index("ix_client_error_issue_fingerprint", "fingerprint"),
        Index("ix_client_error_issue_session", "session_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        GUID(), primary_key=True, default=uuid.uuid4
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # When the browser captured the error (ISO string, kept verbatim).
    client_timestamp: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # Client-side short id (``err_001``) — stable within a page session.
    error_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # Per-tab browsing session id so occurrences group by visit.
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="error")
    # js_error / api_error / react_error / network / ui_toast / validation / user_report
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="js_error")
    # The exact message the user/UI produced (already anonymized client-side).
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    stack_lines: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    path: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    user_agent: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    locale: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    app_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # Anonymized key/value metadata the client attached (endpoint, status...).
    context: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Server-computed quick-scan chips: ["category:api_error", "status:500", ...].
    descriptors: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # sha256(category + message + path)[:16] — dedupe/grouping key.
    fingerprint: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    client_ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
