# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""norm_expansion: УСН (Gaudi) reference-norm library tables.

Mirrors the exported GaudyProject7 tables 1:1 — oe_norm_book / _taskgroup /
_task (шифър -> наименование + мярка) / _resgroup + _res (resource catalog,
grouped труд/материали/механизация) / _resrec (recipe: шифър -> resource qty
+ koef, the себестойност consumption norms) / _kom (composition notes).
Reference data loaded by scripts/import_norms_gaudi.py; nothing in the live
app reads these yet — the себестойност feature is the consumer.

House schema contract: every table carries the Base mixin's ``id`` uuid PK
plus created_at/updated_at; the source keys are UNIQUE constraints. The
importer fills ``id`` with deterministic uuid5s so COPY bulk-loads and
re-runs stay byte-stable.

Revision ID: v54_norm_gaudi_library
Revises: v53_regionless_label_cleanup
Create Date: 2026-10-15
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v54_norm_gaudi_library"
down_revision: Union[str, Sequence[str], None] = "v53_regionless_label_cleanup"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ID = sa.Column("id", sa.String(36), primary_key=True)
_TS = [
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
]


def upgrade() -> None:
    op.create_table(
        "oe_norm_book",
        _ID, *_TS,
        sa.Column("book_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(255), nullable=False, server_default=""),
        sa.UniqueConstraint("book_id"),
    )
    op.create_table(
        "oe_norm_taskgroup",
        _ID, *_TS,
        sa.Column("book_id", sa.Integer(), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("name", sa.String(255), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["book_id"], ["oe_norm_book.book_id"], ondelete="CASCADE"),
        sa.UniqueConstraint("book_id", "group_id"),
    )
    op.create_index("ix_oe_norm_taskgroup_book_id", "oe_norm_taskgroup", ["book_id"])
    op.create_table(
        "oe_norm_task",
        _ID, *_TS,
        sa.Column("jifwr", sa.String(20), nullable=False),
        sa.Column("book_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("group_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("name", sa.Text(), nullable=False, server_default=""),
        sa.Column("unit", sa.String(30), nullable=False, server_default=""),
        sa.UniqueConstraint("jifwr"),
    )
    op.create_index("ix_oe_norm_task_book_id", "oe_norm_task", ["book_id"])
    op.create_table(
        "oe_norm_resgroup",
        _ID, *_TS,
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(255), nullable=False, server_default=""),
        sa.UniqueConstraint("group_id"),
    )
    # The source reuses Kod across groups (покр03 = labour "ПОКРИВДЖИЯ III"
    # vs material "ПОКРИТИЕ КОМБИНИРАНО") — identity is (Kod, GroupID).
    op.create_table(
        "oe_norm_res",
        _ID, *_TS,
        sa.Column("kod", sa.String(30), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("name", sa.Text(), nullable=False, server_default=""),
        sa.Column("unit", sa.String(30), nullable=False, server_default=""),
        sa.Column("price", sa.Numeric(18, 6), nullable=True),
        sa.Column("price_currency", sa.String(8), nullable=True),
        sa.UniqueConstraint("kod", "group_id"),
    )
    op.create_index("ix_oe_norm_res_group_id", "oe_norm_res", ["group_id"])
    op.create_index("ix_oe_norm_res_kod", "oe_norm_res", ["kod"])
    op.create_table(
        "oe_norm_resrec",
        _ID, *_TS,
        sa.Column("jifwr", sa.String(20), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("kod", sa.String(30), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("qty", sa.Numeric(18, 6), nullable=False, server_default="0"),
        sa.Column("koef", sa.Numeric(18, 6), nullable=False, server_default="1"),
        sa.ForeignKeyConstraint(["jifwr"], ["oe_norm_task.jifwr"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["kod", "group_id"], ["oe_norm_res.kod", "oe_norm_res.group_id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("jifwr", "ordinal"),
    )
    op.create_index("ix_oe_norm_resrec_jifwr", "oe_norm_resrec", ["jifwr"])
    op.create_index("ix_oe_norm_resrec_kod", "oe_norm_resrec", ["kod"])
    op.create_table(
        "oe_norm_kom",
        _ID, *_TS,
        sa.Column("shif", sa.String(20), nullable=False),
        sa.Column("name", sa.Text(), nullable=False, server_default=""),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.UniqueConstraint("shif"),
    )


def downgrade() -> None:
    op.drop_table("oe_norm_kom")
    op.drop_table("oe_norm_resrec")
    op.drop_table("oe_norm_res")
    op.drop_table("oe_norm_resgroup")
    op.drop_table("oe_norm_task")
    op.drop_table("oe_norm_taskgroup")
    op.drop_table("oe_norm_book")
