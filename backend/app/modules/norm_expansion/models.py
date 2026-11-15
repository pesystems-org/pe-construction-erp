# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Production-norm ORM models.

Tables:
    oe_norm_expansion_norm     - one work item's per-unit productivity
        coefficients (labor-hours, machine-hours) keyed by ``work_key``
    oe_norm_expansion_material - a material this norm consumes per unit

The library is unpriced on purpose: it stores hours and material quantities
per unit, never rates or money, so it never duplicates the priced recipes the
assemblies module already owns.

Coefficient columns use ``Numeric(18, 6)`` (real ``Decimal`` round-trips) and
carry an explicit ``server_default`` of ``"0"``. Without the server default a
fresh install built by ``Base.metadata.create_all`` (which ignores Python-side
defaults) would emit NOT NULL columns with no default and reject the seed.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Column,
    Computed,
    ForeignKey,
    Table as SATable,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.types import JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import GUID, Base


class _PGOnlyComputed(Computed):
    """``Computed`` whose clause is emitted only on PostgreSQL.

    On every other dialect the column is created as a plain nullable
    column (the ORM already excludes computed columns from INSERT/UPDATE,
    so it simply stays unwritten) instead of failing ``create_all`` on a
    function the dialect does not have.
    """


from sqlalchemy.ext.compiler import compiles  # noqa: E402


@compiles(_PGOnlyComputed, "sqlite")
def _pg_only_computed_sqlite(_element, _compiler, **_kw):
    return ""


class ProductionNorm(Base):
    """Per-unit productivity coefficients for one work item.

    A norm answers "how much labour, machine time and material does one unit
    of this work consume". Multiplying the coefficients by a work quantity
    (see :mod:`app.modules.norm_expansion.expand_math`) yields the unpriced
    resource demand behind a rate.
    """

    __tablename__ = "oe_norm_expansion_norm"

    work_key: Mapped[str] = mapped_column(
        String(120),
        unique=True,
        index=True,
        nullable=False,
        doc="Stable lookup key for the work item, e.g. 'plastering_internal'.",
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")
    unit: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="",
        server_default="",
        doc="Unit the work item is measured in (m2, m3, m, kg, pcs, ...).",
    )
    category: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        default="",
        server_default="",
        index=True,
    )
    labor_hours_per_unit: Mapped[Decimal] = mapped_column(
        Numeric(18, 6),
        nullable=False,
        default=Decimal("0"),
        server_default="0",
        doc="Labour-hours consumed per unit of the work item.",
    )
    machine_hours_per_unit: Mapped[Decimal] = mapped_column(
        Numeric(18, 6),
        nullable=False,
        default=Decimal("0"),
        server_default="0",
        doc="Machine-hours consumed per unit of the work item.",
    )
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="1",
    )

    materials: Mapped[list[NormMaterial]] = relationship(
        back_populates="norm",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="NormMaterial.sort_order",
    )

    def __repr__(self) -> str:
        return f"<ProductionNorm {self.work_key} ({self.unit})>"


class NormMaterial(Base):
    """A single material a production norm consumes per unit of work.

    The quantity is unpriced - a takeoff figure, not a cost. Pricing happens
    elsewhere (assemblies / cost matching) once the estimator has confirmed the
    demand.
    """

    __tablename__ = "oe_norm_expansion_material"

    norm_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("oe_norm_expansion_norm.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")
    unit: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    qty_per_unit: Mapped[Decimal] = mapped_column(
        Numeric(18, 6),
        nullable=False,
        default=Decimal("0"),
        server_default="0",
        doc="Quantity of the material consumed per unit of the work item.",
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    norm: Mapped[ProductionNorm] = relationship(back_populates="materials")

    def __repr__(self) -> str:
        return f"<NormMaterial {self.name} {self.qty_per_unit}/{self.unit}>"


# --------------------------------------------------------------------------
# Gaudi УСН reference library (imported read-only, see
# scripts/import_norms_gaudi.py). Faithful mirror of the source tables —
# this layer keeps per-resource-class recipe rows (the себестойност
# analysis needs each labour class's own чч rate, not an aggregate) and
# the УСН book/group/шифър hierarchy. Prices are NOT stored here beyond
# the source's own (currently empty) Ed_Cena columns — rates resolve at
# analysis time from the cost corpus / operator rate card.
#
# Base supplies the uuid ``id`` PK + timestamps on every table; the source
# keys (book_id, jifwr, kod+group_id, shif) are UNIQUE constraints. The
# importer synthesises deterministic uuid5 ids from those keys so bulk
# COPY can fill the column and re-runs stay byte-stable.
# --------------------------------------------------------------------------


class NormBook(Base):
    """УСН norm book (УСН 01 Земни работи … УСН 15+)."""

    __tablename__ = "oe_norm_book"

    book_id: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")


class NormTaskGroup(Base):
    """Chapter grouping inside a book (TaskGroup; empty in the source today)."""

    __tablename__ = "oe_norm_taskgroup"
    __table_args__ = (UniqueConstraint("book_id", "group_id"),)

    book_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("oe_norm_book.book_id", ondelete="CASCADE"), nullable=False, index=True
    )
    group_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")


class NormTask(Base):
    """One УСН norm item — шифър -> наименование + мярка.

    ``jifwr`` is the source's 9–14 char шифър (e.g. '8102082050' or the
    'G000…' user-group codes); it is the join key into the recipe table.
    """

    __tablename__ = "oe_norm_task"

    jifwr: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    book_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0", index=True)
    group_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    name: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    unit: Mapped[str] = mapped_column(String(30), nullable=False, default="", server_default="")
    # normalize_text(name), written by the importer — the shingle table and
    # the candidate matcher both read this, never the raw name.
    name_norm: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    # 'library' = the Gaudy export authored it; 'operator' = the hub did.
    # The importer's wipe+reload preserves origin='operator' rows and
    # edited library rows — operator work is never silently wiped.
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="library", server_default="library")
    edited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    recipe: Mapped[list["NormRecipe"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", lazy="selectin",
        primaryjoin="NormTask.jifwr == NormRecipe.jifwr",
    )


class NormResGroup(Base):
    """Resource groups — the себестойност sections: 0 Труд, 1 Материали,
    2 Механизация."""

    __tablename__ = "oe_norm_resgroup"

    group_id: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")


class NormResource(Base):
    """Resource catalog — (Kod, GroupID) -> наименование, мярка.

    ``group_id`` maps ResGroup: 0 = Труд, 1 = Материали, 2 = Механизация.
    ``price``/``price_currency`` mirror the source's Ed_Cena/Ed_CenaVAL
    (empty in the current export — live rates come from the corpus).
    The source reuses Kod across groups (покр03 = labour "ПОКРИВДЖИЯ III"
    vs material "ПОКРИТИЕ КОМБИНИРАНО") — identity is the pair.
    """

    __tablename__ = "oe_norm_res"
    __table_args__ = (
        UniqueConstraint("kod", "group_id"),
        Index("ix_oe_norm_res_group_id", "group_id"),
    )

    kod: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    group_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    name: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    unit: Mapped[str] = mapped_column(String(30), nullable=False, default="", server_default="")
    price: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    price_currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # 'operator' rows are authored in the hub; 'edited' marks a library
    # row the operator corrected. The importer preserves both across
    # library reloads.
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="library", server_default="library")
    edited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")


class NormRecipe(Base):
    """One recipe line — norm consumes resource ``kod`` in ``qty`` per unit.

    ``group_id`` is the recipe row's section (0 труд / 1 материали /
    2 механизация) and part of the resource's composite key; ``ordinal``
    keeps the source row order inside a recipe; ``koef`` is the norm
    coefficient multiplier applied to the quantity.
    """

    __tablename__ = "oe_norm_resrec"
    __table_args__ = (
        ForeignKeyConstraint(
            ["kod", "group_id"], ["oe_norm_res.kod", "oe_norm_res.group_id"], ondelete="CASCADE"
        ),
        UniqueConstraint("jifwr", "ordinal"),
    )

    jifwr: Mapped[str] = mapped_column(
        String(20), ForeignKey("oe_norm_task.jifwr", ondelete="CASCADE"), nullable=False, index=True
    )
    group_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    kod: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    qty: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False, default=Decimal("0"), server_default="0")
    koef: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False, default=Decimal("1"), server_default="1")

    task: Mapped[NormTask] = relationship(
        back_populates="recipe", primaryjoin="NormTask.jifwr == NormRecipe.jifwr"
    )


class NormResMap(Base):
    """Derived link: gaudi resource -> priced corpus row (buildly card).

    Written by ``scripts/map_norm_resources.py`` (``method='auto_v1'``) and
    by the review UI (``method='operator'`` — operator picks are never
    overwritten by a re-run). ``status``:

    * ``resolved``   — unique strong hit; the себестойност may price it
    * ``ambiguous``  — close candidates; operator picks from ``candidates``
    * ``unresolved`` — no honest candidate; stays unpriced, never fabricated

    ``costs_code``/``matched`` snapshot the winning corpus row (code + rate
    at map time) so a corpus rebuild can never silently re-point the link —
    a rebuild that drops the code is detected by the next map run.
    """

    __tablename__ = "oe_norm_res_map"
    __table_args__ = (
        ForeignKeyConstraint(
            ["kod", "group_id"], ["oe_norm_res.kod", "oe_norm_res.group_id"], ondelete="CASCADE"
        ),
        UniqueConstraint("kod", "group_id"),
    )

    kod: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    group_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="unresolved", server_default="unresolved", index=True)
    method: Mapped[str] = mapped_column(String(16), nullable=False, default="auto_v1", server_default="auto_v1")
    costs_code: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    score: Mapped[Decimal | None] = mapped_column(Numeric(6, 4), nullable=True)
    margin: Mapped[Decimal | None] = mapped_column(Numeric(6, 4), nullable=True)
    matched: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    candidates: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")


class NormKom(Base):
    """Композиционен ред — work-content description + adjustment notes.

    Kom шифри are an 8-digit scheme distinct from Task.jifwr; kept as a
    reference table (its Забележка fields carry norm-adjustment rules such
    as 'за всеки нови 10м Нвсе +10%').
    """

    __tablename__ = "oe_norm_kom"

    shif: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")


# Shingle index over NormTask.name_norm — a pure index structure, not an
# ORM row: no uuid PK, no timestamps, one row per (jifwr, 3-char gram).
# Populated by the importer; queried by gaudi_analysis.norm_candidates.
NormTaskGram = SATable(
    "oe_norm_task_gram",
    Base.metadata,
    Column(
        "jifwr",
        String(20),
        ForeignKey("oe_norm_task.jifwr", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("gram", String(3), nullable=False),
    Index("ix_norm_task_gram_gram", "gram", "jifwr"),
    Index("ix_norm_task_gram_jifwr", "jifwr"),
)


class NormPrecedent(Base):
    """Аналог — a real priced analysis observed on a delivered object.

    Extracted from contractor analysis books (the BM21/Гауди print format
    and the paired xlsx layout). ``jifwr`` is the stated шифър — nullable:
    фирмени анализи price work the library doesn't cover. ``resources``
    keeps the bidder's real recipe (name/unit/qty/koef/rate per row, free
    text — precedent resource names are not catalog refs), ``charges``
    the начисления ladder as printed, ``bill_refs`` the bill positions
    the analysis reconciled to (name + rate agreement verified).

    Evidence, never authority: a precedent is what a real bid charged —
    it prices nothing until an operator picks it.
    """

    __tablename__ = "oe_norm_precedent"
    __table_args__ = (
        UniqueConstraint("content_hash", name="uq_oe_norm_precedent_hash"),
        Index("ix_oe_norm_precedent_jifwr", "jifwr"),
        Index("ix_oe_norm_precedent_resolved", "resolved_jifwr"),
    )

    jifwr: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # The УСН anchor: name+unit resolved through norm_candidates onto a
    # real oe_norm_task row. Distinct from ``jifwr`` - that one is what
    # the document printed, this one is what the library thinks it is.
    # Submitter phrasing varies ('монтаж на уличен стълб' vs 'направа на
    # уличен стълб'); the anchor is what lets the recipe canon-price a
    # KCC line without byte-identical text.
    resolved_jifwr: Mapped[str | None] = mapped_column(String(20), nullable=True)
    resolve_score: Mapped[Decimal | None] = mapped_column(Numeric(10, 4), nullable=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    unit: Mapped[str] = mapped_column(String(30), nullable=False, default="", server_default="")
    resources: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")
    charges: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict, server_default="{}")
    direct_total: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    total: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    source_doc: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")
    source_obj: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    instance_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    bill_refs: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # v61: stored Cyrillic case-fold of ``name`` — the recall LIKEs in
    # gaudi_analysis run against this instead of per-row translate()
    # (~95% of the old scan cost was the fold itself). Mirrors the
    # v61_precedent_name_fold migration so create_all test databases
    # get the same generated column. ``translate()`` is PostgreSQL-only:
    # ``_PGOnlyComputed`` compiles to nothing on SQLite so create_all
    # still builds the (plain, unwritten) column there.
    name_fold: Mapped[str | None] = mapped_column(
        Text,
        _PGOnlyComputed(
            "translate(name, 'АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯЁЫЭ', "
            "'абвгдежзийклмнопрстуфхцчшщъьюяёыэ')",
            persisted=True,
        ),
        nullable=True,
    )
