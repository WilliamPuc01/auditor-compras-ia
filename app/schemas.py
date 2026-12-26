"""Schemas Pydantic v2 de request/response."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import Form, Query
from pydantic import BaseModel, ConfigDict, Field

ORG_ID_PATTERN = r"^[A-Za-z0-9_\-]+$"
# Corpo JSON (modelos Pydantic)
OrganizationId = Annotated[str, Field(min_length=1, max_length=64, pattern=ORG_ID_PATTERN)]
# Parâmetros de rota: Field() dentro de Annotated é ignorado quando o default é Query()/Form(),
# por isso as restrições precisam estar no próprio Query/Form.
OrganizationIdQuery = Annotated[str, Query(min_length=1, max_length=64, pattern=ORG_ID_PATTERN)]
OrganizationIdForm = Annotated[str, Form(min_length=1, max_length=64, pattern=ORG_ID_PATTERN)]


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    organization_id: str
    filename: str
    source_type: str
    content_hash: str
    size_bytes: int
    status: str
    invoices_count: int
    uploaded_at: datetime


class UploadResponse(BaseModel):
    duplicate: bool = Field(description="True quando o mesmo arquivo já havia sido ingerido neste tenant")
    document: DocumentOut
    invoices_created: int
    invoices_skipped: int
    items_created: int
    message: str


class AuditRequest(BaseModel):
    organization_id: OrganizationId


class AuditSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    organization_id: str
    resolution_source: str
    invoices_scanned: int
    total_alerts: int
    alerts_by_type: dict[str, int]
    potential_savings_by_type: dict[str, Decimal]
    total_potential_savings: Decimal
    executed_at: datetime


class AlertOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    organization_id: str
    invoice_id: int
    related_invoice_id: int | None
    invoice_item_id: int | None
    alert_type: str
    severity: str
    description: str
    potential_savings: Decimal
    resolution_source: str
    status: str
    details: dict[str, Any] | None
    created_at: datetime


class ClassifyRequest(BaseModel):
    organization_id: OrganizationId


class ClassificationOutcomeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    invoice_id: int
    invoice_number: str
    category: str
    confidence: float
    executive_summary: str
    needs_human_review: bool
    resolution_source: str
    used_fallback: bool
    fallback_reason: str | None
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int


class ClassificationRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    organization_id: str
    candidates: int = Field(description="Faturas ambíguas/sem categoria ainda não classificadas")
    resolved_by_sql_history: int
    resolved_by_llm: int
    resolved_by_fallback: int
    needs_human_review: int
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    results: list[ClassificationOutcomeOut]


class AlertTypeMetrics(BaseModel):
    count: int
    potential_savings: Decimal


class MetricsOut(BaseModel):
    organization_id: str
    documents: int
    invoices: int
    invoice_items: int
    suppliers: int
    total_spend: Decimal
    total_alerts: int
    alerts_by_type: dict[str, AlertTypeMetrics]
    alerts_by_severity: dict[str, int]
    total_potential_savings: Decimal
    potential_savings_pct_of_spend: float
