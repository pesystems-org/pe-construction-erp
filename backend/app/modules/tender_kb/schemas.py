# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Tender-kb request/response schemas."""

from __future__ import annotations

from pydantic import BaseModel, Field


class IndexRequest(BaseModel):
    path: str = Field(description=(
        "Absolute path to a tender .zip, a folder of zips, or an unpacked "
        "dossier directory (indexed recursively when no top-level .zip exists)"))
    tender_ref: str | None = None


class AskRequest(BaseModel):
    question: str
    tender_ref: str | None = None
    limit: int = 8


class AnalyzeRequest(BaseModel):
    tender_ref: str
    digest: bool = True
