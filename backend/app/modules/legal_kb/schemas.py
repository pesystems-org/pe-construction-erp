# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Legal-kb request/response schemas."""

from __future__ import annotations

from pydantic import BaseModel, Field


class IngestRequest(BaseModel):
    url: str = Field(description="Absolute URL of the legal document to ingest")
    law_key: str = Field(description="Stable key for the law, e.g. 'zop-bg'")
    title: str | None = Field(default=None, description="Document title override")
    jurisdiction: str = Field(default="BG")
    document_type: str = Field(default="statute")


class ArticleRequest(BaseModel):
    law_key: str
    article_no: str = Field(description="Article number as printed, e.g. '56' or '196'")
    doc_id: str | None = Field(default=None, description="Pin a specific doc version; default = latest indexed")


class AskRequest(BaseModel):
    question: str
    law_key: str | None = None
    limit: int = 8


class TocRequest(BaseModel):
    law_key: str
