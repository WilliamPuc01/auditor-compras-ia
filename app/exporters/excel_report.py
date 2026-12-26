"""Relatório Excel (.xlsx) para o time de Compras, por organization_id.

Abas:
    Resumo   - KPIs: total faturado, total de alertas, economia potencial estimada,
               % de faturas resolvidas sem custo de IA (+ quebra por tipo de alerta)
    Faturas  - lista completa: número, fornecedor, data, categoria, valor e status
    Alertas  - tipo, severidade, fornecedor, economia potencial e explicação

Formatação: cabeçalho em negrito, largura automática, filtro/congelamento do cabeçalho,
formato monetário BRL e datas dd/mm/aaaa.
"""

from __future__ import annotations

import io
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai.classifier import is_ambiguous_category
from app.models import AIUsageLog, AuditAlert, Invoice, InvoiceClassification

BRL_FORMAT = '"R$" #,##0.00;[Red]-"R$" #,##0.00'
DATE_FORMAT = "DD/MM/YYYY"
PCT_FORMAT = "0.0%"
INT_FORMAT = "#,##0"

HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor="1F3B5C")
TITLE_FONT = Font(bold=True, size=14)

ALERT_TYPE_LABELS = {
    "duplicate_charge": "Cobrança duplicada",
    "price_increase": "Aumento de preço",
    "total_mismatch": "Divergência de total",
}
SEVERITY_LABELS = {"high": "Alta", "medium": "Média", "low": "Baixa"}
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
SOURCE_LABELS = {
    "source": "Origem (SQL)",
    "sql_supplier_history": "Histórico do fornecedor (SQL)",
    "ai_llm": "IA (LLM)",
    "fallback_rules": "Fallback por regras",
    "pending": "Pendente",
}


@dataclass
class ReportKPIs:
    invoices: int
    suppliers: int
    total_spend: Decimal
    total_alerts: int
    total_potential_savings: Decimal
    savings_pct_of_spend: float
    invoices_with_alerts: int
    resolved_without_ai_cost_pct: float
    resolved_by_llm: int
    resolved_by_fallback: int
    pending_classification: int
    needs_human_review: int
    ai_executions: int
    prompt_tokens: int
    completion_tokens: int
    avg_latency_ms: float


def _money(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _load(db: Session, org: str):
    invoices = list(
        db.scalars(
            select(Invoice).where(Invoice.organization_id == org).order_by(Invoice.issue_date, Invoice.id)
        )
    )
    alerts = list(
        db.scalars(
            select(AuditAlert)
            .where(AuditAlert.organization_id == org)
            .order_by(AuditAlert.potential_savings.desc(), AuditAlert.id)
        )
    )
    classifications = {
        c.invoice_id: c
        for c in db.scalars(select(InvoiceClassification).where(InvoiceClassification.organization_id == org))
    }
    tokens_by_invoice: dict[int, int] = defaultdict(int)
    for invoice_id, tokens in db.execute(
        select(AIUsageLog.invoice_id, func.sum(AIUsageLog.prompt_tokens + AIUsageLog.completion_tokens))
        .where(AIUsageLog.organization_id == org)
        .group_by(AIUsageLog.invoice_id)
    ):
        tokens_by_invoice[invoice_id] = int(tokens or 0)
    usage = db.execute(
        select(
            func.count(AIUsageLog.id),
            func.coalesce(func.sum(AIUsageLog.prompt_tokens), 0),
            func.coalesce(func.sum(AIUsageLog.completion_tokens), 0),
            func.avg(AIUsageLog.latency_ms),
        ).where(AIUsageLog.organization_id == org)
    ).one()
    return invoices, alerts, classifications, tokens_by_invoice, usage


def _category_and_source(invoice: Invoice, classification: InvoiceClassification | None) -> tuple[str, str]:
    if classification is not None:
        return classification.category, classification.resolution_source
    if is_ambiguous_category(invoice.category):
        return (invoice.category or "").strip() or "—", "pending"
    return invoice.category, "source"  # type: ignore[return-value]


def compute_kpis(db: Session, org: str) -> ReportKPIs:
    invoices, alerts, classifications, tokens_by_invoice, usage = _load(db, org)
    return _kpis(invoices, alerts, classifications, tokens_by_invoice, usage)


def _kpis(invoices, alerts, classifications, tokens_by_invoice, usage) -> ReportKPIs:
    total_spend = sum((_money(i.total_amount) for i in invoices), Decimal("0.00"))
    savings = sum((_money(a.potential_savings) for a in alerts), Decimal("0.00"))
    sources = [_category_and_source(i, classifications.get(i.id))[1] for i in invoices]
    # "Sem custo de IA" = fatura resolvida sem consumir nenhum token de LLM
    # (categoria na origem, histórico SQL ou fallback determinístico) e não pendente.
    no_cost = sum(
        1 for inv, src in zip(invoices, sources) if src != "pending" and tokens_by_invoice.get(inv.id, 0) == 0
    )
    n_exec, prompt_tokens, completion_tokens, avg_latency = usage
    return ReportKPIs(
        invoices=len(invoices),
        suppliers=len({i.supplier_tax_id for i in invoices}),
        total_spend=total_spend,
        total_alerts=len(alerts),
        total_potential_savings=savings,
        savings_pct_of_spend=float(savings / total_spend) if total_spend else 0.0,
        invoices_with_alerts=len({a.invoice_id for a in alerts}),
        resolved_without_ai_cost_pct=(no_cost / len(invoices)) if invoices else 0.0,
        resolved_by_llm=sources.count("ai_llm"),
        resolved_by_fallback=sources.count("fallback_rules"),
        pending_classification=sources.count("pending"),
        needs_human_review=sum(1 for c in classifications.values() if c.needs_human_review),
        ai_executions=int(n_exec or 0),
        prompt_tokens=int(prompt_tokens or 0),
        completion_tokens=int(completion_tokens or 0),
        avg_latency_ms=round(float(avg_latency or 0), 1),
    )


# --------------------------------------------------------------------------------------
# Formatação
# --------------------------------------------------------------------------------------


def _display_len(value: Any, number_format: str) -> int:
    if value is None:
        return 0
    if isinstance(value, (datetime, date)):
        return 10
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        if number_format == BRL_FORMAT:
            return len(f"R$ {float(value):,.2f}")
        if number_format == PCT_FORMAT:
            return len(f"{float(value) * 100:.1f}%")
        return len(f"{value:,}") if isinstance(value, int) else len(f"{float(value):,.2f}")
    return max((len(line) for line in str(value).splitlines()), default=0)


def autofit_columns(ws: Worksheet, min_width: int = 8, max_width: int = 80) -> None:
    widths: dict[int, int] = defaultdict(int)
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is None:
                continue
            widths[cell.column] = max(widths[cell.column], _display_len(cell.value, cell.number_format))
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = max(min_width, min(max_width, width + 2))


def _write_table(ws: Worksheet, headers: list[str], rows: list[list[Any]], formats: dict[int, str], start_row: int = 1):
    for col, header in enumerate(headers, start=1):
        cell = ws.cell(row=start_row, column=col, value=header)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(vertical="center")
    for r, values in enumerate(rows, start=start_row + 1):
        for col, value in enumerate(values, start=1):
            cell = ws.cell(row=r, column=col, value=value)
            if col in formats:
                cell.number_format = formats[col]
    last_col = get_column_letter(len(headers))
    ws.auto_filter.ref = f"A{start_row}:{last_col}{max(start_row, start_row + len(rows))}"
    ws.freeze_panes = ws.cell(row=start_row + 1, column=1)


# --------------------------------------------------------------------------------------
# Abas
# --------------------------------------------------------------------------------------


def _sheet_summary(ws: Worksheet, org: str, k: ReportKPIs, alerts: list[AuditAlert]) -> None:
    ws["A1"] = "Auditor de Compras IA — Resumo executivo"
    ws["A1"].font = TITLE_FONT
    ws["A2"] = f"Organização: {org} · gerado em {datetime.now(timezone.utc):%d/%m/%Y %H:%M} UTC"

    kpis: list[tuple[str, Any, str]] = [
        ("Total faturado", float(k.total_spend), BRL_FORMAT),
        ("Total de alertas", k.total_alerts, INT_FORMAT),
        ("Economia potencial estimada", float(k.total_potential_savings), BRL_FORMAT),
        ("Economia potencial / gasto", k.savings_pct_of_spend, PCT_FORMAT),
        ("% resolvido sem custo de IA", k.resolved_without_ai_cost_pct, PCT_FORMAT),
        ("Faturas", k.invoices, INT_FORMAT),
        ("Fornecedores", k.suppliers, INT_FORMAT),
        ("Faturas com alerta", k.invoices_with_alerts, INT_FORMAT),
        ("Classificadas por IA (LLM)", k.resolved_by_llm, INT_FORMAT),
        ("Classificadas por fallback de regras", k.resolved_by_fallback, INT_FORMAT),
        ("Pendentes de classificação", k.pending_classification, INT_FORMAT),
        ("Requerem revisão humana", k.needs_human_review, INT_FORMAT),
        ("Execuções da camada de IA", k.ai_executions, INT_FORMAT),
        ("Tokens consumidos (prompt + completion)", k.prompt_tokens + k.completion_tokens, INT_FORMAT),
        ("Latência média da camada de IA (ms)", k.avg_latency_ms, "#,##0.0"),
    ]
    _write_table(ws, ["Indicador", "Valor"], [[n, v] for n, v, _ in kpis], {}, start_row=4)
    for offset, (_, _, fmt) in enumerate(kpis, start=5):
        ws.cell(row=offset, column=2).number_format = fmt
    ws.auto_filter.ref = None
    ws.freeze_panes = None

    by_type: dict[str, list[AuditAlert]] = defaultdict(list)
    for a in alerts:
        by_type[a.alert_type].append(a)
    start = 5 + len(kpis) + 1
    rows = [
        [ALERT_TYPE_LABELS.get(t, t), len(items), float(sum((_money(a.potential_savings) for a in items), Decimal("0")))]
        for t, items in sorted(by_type.items(), key=lambda kv: -sum(float(a.potential_savings) for a in kv[1]))
    ]
    _write_table(ws, ["Tipo de alerta", "Quantidade", "Economia potencial"], rows, {2: INT_FORMAT, 3: BRL_FORMAT}, start)
    ws.auto_filter.ref = None
    ws.freeze_panes = None
    autofit_columns(ws)
    ws.column_dimensions["A"].width = 42


def _sheet_invoices(ws, invoices, alerts, classifications) -> None:
    alerts_by_invoice: dict[int, list[AuditAlert]] = defaultdict(list)
    for a in alerts:
        alerts_by_invoice[a.invoice_id].append(a)

    rows = []
    for inv in invoices:
        clf = classifications.get(inv.id)
        category, source = _category_and_source(inv, clf)
        inv_alerts = alerts_by_invoice.get(inv.id, [])
        if inv_alerts:
            status = f"Com alerta ({len(inv_alerts)})"
        elif source == "pending":
            status = "Pendente de classificação"
        elif clf is not None and clf.needs_human_review:
            status = "Revisão humana"
        else:
            status = "OK"
        rows.append([
            inv.invoice_number,
            inv.supplier_name,
            inv.supplier_tax_id,
            inv.issue_date,
            category,
            SOURCE_LABELS.get(source, source),
            float(inv.total_amount),
            len(inv_alerts),
            float(sum((_money(a.potential_savings) for a in inv_alerts), Decimal("0"))),
            status,
        ])
    headers = [
        "Fatura", "Fornecedor", "CNPJ", "Data", "Categoria", "Origem da categoria",
        "Valor", "Alertas", "Economia potencial", "Status",
    ]
    _write_table(ws, headers, rows, {4: DATE_FORMAT, 7: BRL_FORMAT, 8: INT_FORMAT, 9: BRL_FORMAT})
    autofit_columns(ws)


def _sheet_alerts(ws, alerts, invoices_by_id) -> None:
    ordered = sorted(alerts, key=lambda a: (SEVERITY_ORDER.get(a.severity, 9), -float(a.potential_savings), a.id))
    rows = []
    for a in ordered:
        inv = invoices_by_id.get(a.invoice_id)
        rows.append([
            ALERT_TYPE_LABELS.get(a.alert_type, a.alert_type),
            SEVERITY_LABELS.get(a.severity, a.severity),
            inv.supplier_name if inv else "",
            inv.invoice_number if inv else "",
            inv.issue_date if inv else None,
            float(a.potential_savings),
            a.description,
        ])
    headers = ["Tipo", "Severidade", "Fornecedor", "Fatura", "Data", "Economia potencial", "Explicação"]
    _write_table(ws, headers, rows, {5: DATE_FORMAT, 6: BRL_FORMAT})
    autofit_columns(ws, max_width=110)
    for row in ws.iter_rows(min_row=2, min_col=7, max_col=7):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")


def build_excel_report(db: Session, organization_id: str) -> bytes:
    """Gera o .xlsx em memória e devolve os bytes."""
    invoices, alerts, classifications, tokens_by_invoice, usage = _load(db, organization_id)
    kpis = _kpis(invoices, alerts, classifications, tokens_by_invoice, usage)

    wb = Workbook()
    ws_summary = wb.active
    ws_summary.title = "Resumo"
    _sheet_summary(ws_summary, organization_id, kpis, alerts)
    _sheet_invoices(wb.create_sheet("Faturas"), invoices, alerts, classifications)
    _sheet_alerts(wb.create_sheet("Alertas"), alerts, {i.id: i for i in invoices})

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
