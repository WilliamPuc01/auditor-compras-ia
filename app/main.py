"""API FastAPI do Auditor de Compras IA.

Endpoints:
    POST /upload   - ingestão idempotente de CSV/PDF (multipart: file + organization_id)
    POST /audit    - executa as regras SQL determinísticas para o tenant
    GET  /metrics  - indicadores de gasto e de alertas do tenant
    GET  /alerts   - lista alertas do tenant (filtros por tipo/severidade)
    POST /classify - classifica só faturas ambíguas/sem categoria (SQL -> LLM -> fallback)
    GET  /export/excel - relatório .xlsx (Resumo, Faturas, Alertas) para Compras
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from decimal import Decimal

from fastapi import Depends, FastAPI, File, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import __version__
from app.ai.classifier import LLMClient, classify_pending, get_default_llm_client
from app.database import get_db, init_db
from app.exporters.excel_report import build_excel_report
from app.models import AuditAlert, Document, Invoice, InvoiceItem
from app.parsers.types import ParserError
from app.rules.sql_auditor import ALERT_TYPES, run_audit
from app.schemas import (
    AlertOut,
    AlertTypeMetrics,
    AuditRequest,
    AuditSummaryOut,
    ClassificationRunOut,
    ClassifyRequest,
    DocumentOut,
    MetricsOut,
    OrganizationIdForm,
    OrganizationIdQuery,
    UploadResponse,
)
from app.services.ingestion import ingest_document

MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Auditor de Compras IA",
    version=__version__,
    description="Auditoria de faturas de Procurement com regras SQL determinísticas (multi-tenant).",
    lifespan=lifespan,
)


@app.get("/health", include_in_schema=False)
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/upload", response_model=UploadResponse)
async def upload(
    response: Response,
    organization_id: OrganizationIdForm,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> UploadResponse:
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if not content:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Arquivo vazio")
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Arquivo excede o limite permitido")

    try:
        result = ingest_document(
            db,
            organization_id=organization_id,
            filename=file.filename or "upload",
            content=content,
            content_type=file.content_type,
        )
    except ParserError as exc:
        raise HTTPException(422, str(exc)) from exc

    response.status_code = status.HTTP_200_OK if result.duplicate else status.HTTP_201_CREATED
    message = (
        "Documento já ingerido para esta organização (hash SHA-256 idêntico); nada foi reprocessado."
        if result.duplicate
        else "Documento ingerido com sucesso."
    )
    return UploadResponse(
        duplicate=result.duplicate,
        document=DocumentOut.model_validate(result.document),
        invoices_created=result.invoices_created,
        invoices_skipped=result.invoices_skipped,
        items_created=result.items_created,
        message=message,
    )


@app.post("/audit", response_model=AuditSummaryOut)
def audit(payload: AuditRequest, db: Session = Depends(get_db)) -> AuditSummaryOut:
    summary = run_audit(db, payload.organization_id)
    return AuditSummaryOut.model_validate(summary)


@app.get("/metrics", response_model=MetricsOut)
def metrics(organization_id: OrganizationIdQuery, db: Session = Depends(get_db)) -> MetricsOut:
    org = organization_id

    def count(model) -> int:
        return int(db.scalar(select(func.count(model.id)).where(model.organization_id == org)) or 0)

    total_spend = db.scalar(
        select(func.coalesce(func.sum(Invoice.total_amount), 0)).where(Invoice.organization_id == org)
    )
    suppliers = db.scalar(
        select(func.count(func.distinct(Invoice.supplier_tax_id))).where(Invoice.organization_id == org)
    )

    by_type = {t: AlertTypeMetrics(count=0, potential_savings=Decimal("0.00")) for t in ALERT_TYPES}
    for alert_type, n, savings in db.execute(
        select(AuditAlert.alert_type, func.count(AuditAlert.id), func.sum(AuditAlert.potential_savings))
        .where(AuditAlert.organization_id == org)
        .group_by(AuditAlert.alert_type)
    ):
        by_type[alert_type] = AlertTypeMetrics(count=n, potential_savings=_money(savings))

    by_severity = {
        sev: n
        for sev, n in db.execute(
            select(AuditAlert.severity, func.count(AuditAlert.id))
            .where(AuditAlert.organization_id == org)
            .group_by(AuditAlert.severity)
        )
    }

    spend = _money(total_spend)
    total_savings = sum((m.potential_savings for m in by_type.values()), Decimal("0.00"))
    return MetricsOut(
        organization_id=org,
        documents=count(Document),
        invoices=count(Invoice),
        invoice_items=count(InvoiceItem),
        suppliers=int(suppliers or 0),
        total_spend=spend,
        total_alerts=sum(m.count for m in by_type.values()),
        alerts_by_type=by_type,
        alerts_by_severity=by_severity,
        total_potential_savings=total_savings,
        potential_savings_pct_of_spend=round(float(total_savings / spend), 4) if spend else 0.0,
    )


@app.get("/alerts", response_model=list[AlertOut])
def alerts(
    organization_id: OrganizationIdQuery,
    alert_type: str | None = Query(None),
    severity: str | None = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> list[AuditAlert]:
    stmt = select(AuditAlert).where(AuditAlert.organization_id == organization_id)
    if alert_type:
        stmt = stmt.where(AuditAlert.alert_type == alert_type)
    if severity:
        stmt = stmt.where(AuditAlert.severity == severity)
    stmt = stmt.order_by(AuditAlert.potential_savings.desc(), AuditAlert.id).limit(limit).offset(offset)
    return list(db.scalars(stmt))


def get_llm_client() -> LLMClient | None:
    """Dependência: cliente LLM real só com ANTHROPIC_API_KEY; senão None (fallback determinístico)."""
    return get_default_llm_client()


@app.post("/classify", response_model=ClassificationRunOut)
def classify(
    payload: ClassifyRequest,
    db: Session = Depends(get_db),
    llm: LLMClient | None = Depends(get_llm_client),
) -> ClassificationRunOut:
    run = classify_pending(db, payload.organization_id, llm)
    return ClassificationRunOut.model_validate(run)


XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@app.get("/export/excel", response_class=Response, responses={200: {"content": {XLSX_MEDIA_TYPE: {}}}})
def export_excel(organization_id: OrganizationIdQuery, db: Session = Depends(get_db)) -> Response:
    content = build_excel_report(db, organization_id)
    filename = f"auditoria_compras_{organization_id}.xlsx"
    return Response(
        content=content,
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))
