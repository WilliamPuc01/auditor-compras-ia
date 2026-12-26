"""Auditoria determinística em SQL real.

Três regras, todas filtradas por organization_id:

1. duplicate_charge  - mesmo fornecedor + mesmo valor total em até 7 dias.
                       LAG() OVER (PARTITION BY fornecedor, valor ORDER BY data).
2. price_increase    - preço unitário > 20% acima da média histórica do mesmo item
                       no mesmo fornecedor. AVG() OVER (PARTITION BY fornecedor, item
                       ORDER BY data ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING).
3. total_mismatch    - soma de invoice_items.line_total diferente de invoices.total_amount.

Os alertas são gravados em audit_alerts com resolution_source="sql_deterministic".
A execução é idempotente: alertas anteriores dessa fonte, para o tenant, são
substituídos na mesma transação.

As queries rodam em SQLite (dev) e PostgreSQL; a única diferença de dialeto é a
diferença entre datas (julianday() no SQLite, subtração de DATE no PostgreSQL).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.models import AuditAlert, Invoice

RESOLUTION_SOURCE = "sql_deterministic"

ALERT_DUPLICATE = "duplicate_charge"
ALERT_PRICE_INCREASE = "price_increase"
ALERT_TOTAL_MISMATCH = "total_mismatch"
ALERT_TYPES = (ALERT_DUPLICATE, ALERT_PRICE_INCREASE, ALERT_TOTAL_MISMATCH)

DUPLICATE_WINDOW_DAYS = 7
DUPLICATE_HIGH_AMOUNT = 5000.0
PRICE_INCREASE_THRESHOLD = 0.20
PRICE_MIN_HISTORY = 2
PRICE_MEDIUM_THRESHOLD = 0.30
PRICE_HIGH_THRESHOLD = 0.50
MISMATCH_TOLERANCE = 0.01
MISMATCH_HIGH_ABS = 1000.0
MISMATCH_HIGH_PCT = 0.05

_CENTS = Decimal("0.01")


def _days_between(dialect: str, later: str, earlier: str) -> str:
    if dialect == "sqlite":
        return f"(julianday({later}) - julianday({earlier}))"
    if dialect == "postgresql":
        return f"({later} - {earlier})"
    raise NotImplementedError(f"Dialeto não suportado pelo auditor: {dialect}")


def duplicate_charges_sql(dialect: str) -> str:
    days = _days_between(dialect, "o.issue_date", "o.prev_issue_date")
    return f"""
WITH ordered AS (
    SELECT
        i.id              AS invoice_id,
        i.invoice_number,
        i.supplier_name,
        i.supplier_tax_id,
        i.issue_date,
        i.total_amount,
        LAG(i.id) OVER (
            PARTITION BY i.supplier_tax_id, i.total_amount ORDER BY i.issue_date, i.id
        ) AS prev_invoice_id,
        LAG(i.invoice_number) OVER (
            PARTITION BY i.supplier_tax_id, i.total_amount ORDER BY i.issue_date, i.id
        ) AS prev_invoice_number,
        LAG(i.issue_date) OVER (
            PARTITION BY i.supplier_tax_id, i.total_amount ORDER BY i.issue_date, i.id
        ) AS prev_issue_date
    FROM invoices i
    WHERE i.organization_id = :org
)
SELECT
    o.invoice_id,
    o.invoice_number,
    o.supplier_name,
    o.supplier_tax_id,
    o.issue_date,
    o.total_amount,
    o.prev_invoice_id,
    o.prev_invoice_number,
    o.prev_issue_date,
    {days} AS days_apart,
    CASE WHEN o.total_amount >= :dup_high_amount THEN 'high' ELSE 'medium' END AS severity,
    o.total_amount AS potential_savings
FROM ordered o
WHERE o.prev_invoice_id IS NOT NULL
  AND {days} <= :window_days
ORDER BY o.issue_date, o.invoice_id
"""


PRICE_INCREASE_SQL = """
WITH item_history AS (
    SELECT
        ii.id            AS item_id,
        ii.invoice_id,
        i.invoice_number,
        i.supplier_name,
        i.supplier_tax_id,
        i.issue_date,
        ii.description,
        ii.quantity,
        ii.unit_price,
        AVG(ii.unit_price) OVER (
            PARTITION BY i.supplier_tax_id, ii.description
            ORDER BY i.issue_date, ii.id
            ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
        ) AS historical_avg,
        COUNT(ii.id) OVER (
            PARTITION BY i.supplier_tax_id, ii.description
            ORDER BY i.issue_date, ii.id
            ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
        ) AS history_size
    FROM invoice_items ii
    JOIN invoices i
      ON i.id = ii.invoice_id
     AND i.organization_id = ii.organization_id
    WHERE ii.organization_id = :org
)
SELECT
    h.item_id,
    h.invoice_id,
    h.invoice_number,
    h.supplier_name,
    h.supplier_tax_id,
    h.issue_date,
    h.description,
    h.quantity,
    h.unit_price,
    h.historical_avg,
    h.history_size,
    (h.unit_price - h.historical_avg) / h.historical_avg AS pct_increase,
    ROUND((h.unit_price - h.historical_avg) * h.quantity, 2) AS potential_savings,
    CASE
        WHEN h.unit_price >= h.historical_avg * (1 + :price_high) THEN 'high'
        WHEN h.unit_price >= h.historical_avg * (1 + :price_medium) THEN 'medium'
        ELSE 'low'
    END AS severity
FROM item_history h
WHERE h.history_size >= :min_history
  AND h.historical_avg > 0
  AND h.unit_price > h.historical_avg * (1 + :threshold)
ORDER BY h.issue_date, h.item_id
"""


TOTAL_MISMATCH_SQL = """
WITH item_totals AS (
    SELECT
        ii.invoice_id,
        SUM(ii.line_total) AS items_total,
        COUNT(*)           AS items_count
    FROM invoice_items ii
    WHERE ii.organization_id = :org
    GROUP BY ii.invoice_id
)
SELECT
    i.id AS invoice_id,
    i.invoice_number,
    i.supplier_name,
    i.supplier_tax_id,
    i.issue_date,
    i.total_amount,
    t.items_total,
    t.items_count,
    ROUND(i.total_amount - t.items_total, 2) AS difference,
    CASE
        WHEN i.total_amount > t.items_total THEN ROUND(i.total_amount - t.items_total, 2)
        ELSE 0
    END AS potential_savings,
    CASE
        WHEN i.total_amount < t.items_total THEN 'low'
        WHEN (i.total_amount - t.items_total) >= :mismatch_high_abs
          OR (i.total_amount - t.items_total) >= i.total_amount * :mismatch_high_pct THEN 'high'
        ELSE 'medium'
    END AS severity
FROM invoices i
JOIN item_totals t ON t.invoice_id = i.id
WHERE i.organization_id = :org
  AND ABS(i.total_amount - t.items_total) > :tolerance
ORDER BY i.issue_date, i.id
"""


@dataclass
class AuditSummary:
    organization_id: str
    invoices_scanned: int
    total_alerts: int
    alerts_by_type: dict[str, int]
    potential_savings_by_type: dict[str, Decimal]
    total_potential_savings: Decimal
    executed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    resolution_source: str = RESOLUTION_SOURCE


def _money(value: Any) -> Decimal:
    return Decimal(str(value if value is not None else 0)).quantize(_CENTS, rounding=ROUND_HALF_UP)


def _num(value: Any) -> float:
    return float(value) if value is not None else 0.0


def _fmt_brl(value: Any) -> str:
    s = f"{_money(value):,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def detect_duplicate_charges(db: Session, organization_id: str) -> list[AuditAlert]:
    rows = db.execute(
        text(duplicate_charges_sql(db.get_bind().dialect.name)),
        {
            "org": organization_id,
            "window_days": DUPLICATE_WINDOW_DAYS,
            "dup_high_amount": DUPLICATE_HIGH_AMOUNT,
        },
    ).mappings()
    alerts = []
    for r in rows:
        days = int(round(_num(r["days_apart"])))
        alerts.append(
            AuditAlert(
                organization_id=organization_id,
                invoice_id=r["invoice_id"],
                related_invoice_id=r["prev_invoice_id"],
                alert_type=ALERT_DUPLICATE,
                severity=r["severity"],
                potential_savings=_money(r["potential_savings"]),
                resolution_source=RESOLUTION_SOURCE,
                description=(
                    f"Possível cobrança duplicada: fatura {r['invoice_number']} de "
                    f"{r['supplier_name']} tem o mesmo valor ({_fmt_brl(r['total_amount'])}) "
                    f"da fatura {r['prev_invoice_number']}, emitida {days} dia(s) antes."
                ),
                details={
                    "invoice_number": r["invoice_number"],
                    "duplicate_of": r["prev_invoice_number"],
                    "supplier_tax_id": r["supplier_tax_id"],
                    "amount": _num(r["total_amount"]),
                    "days_apart": days,
                    "window_days": DUPLICATE_WINDOW_DAYS,
                },
            )
        )
    return alerts


def detect_price_increases(db: Session, organization_id: str) -> list[AuditAlert]:
    rows = db.execute(
        text(PRICE_INCREASE_SQL),
        {
            "org": organization_id,
            "threshold": PRICE_INCREASE_THRESHOLD,
            "price_medium": PRICE_MEDIUM_THRESHOLD,
            "price_high": PRICE_HIGH_THRESHOLD,
            "min_history": PRICE_MIN_HISTORY,
        },
    ).mappings()
    alerts = []
    for r in rows:
        pct = _num(r["pct_increase"])
        alerts.append(
            AuditAlert(
                organization_id=organization_id,
                invoice_id=r["invoice_id"],
                invoice_item_id=r["item_id"],
                alert_type=ALERT_PRICE_INCREASE,
                severity=r["severity"],
                potential_savings=_money(r["potential_savings"]),
                resolution_source=RESOLUTION_SOURCE,
                description=(
                    f"Aumento de preço de {pct:.1%} em '{r['description']}' na fatura "
                    f"{r['invoice_number']} de {r['supplier_name']}: unitário "
                    f"{_fmt_brl(r['unit_price'])} vs média histórica {_fmt_brl(r['historical_avg'])} "
                    f"({r['history_size']} compras anteriores)."
                ),
                details={
                    "invoice_number": r["invoice_number"],
                    "supplier_tax_id": r["supplier_tax_id"],
                    "item_description": r["description"],
                    "unit_price": _num(r["unit_price"]),
                    "historical_avg": round(_num(r["historical_avg"]), 4),
                    "history_size": int(r["history_size"]),
                    "pct_increase": round(pct, 4),
                    "quantity": _num(r["quantity"]),
                    "threshold": PRICE_INCREASE_THRESHOLD,
                },
            )
        )
    return alerts


def detect_total_mismatches(db: Session, organization_id: str) -> list[AuditAlert]:
    rows = db.execute(
        text(TOTAL_MISMATCH_SQL),
        {
            "org": organization_id,
            "tolerance": MISMATCH_TOLERANCE,
            "mismatch_high_abs": MISMATCH_HIGH_ABS,
            "mismatch_high_pct": MISMATCH_HIGH_PCT,
        },
    ).mappings()
    alerts = []
    for r in rows:
        diff = _money(r["difference"])
        direction = "acima" if diff > 0 else "abaixo"
        alerts.append(
            AuditAlert(
                organization_id=organization_id,
                invoice_id=r["invoice_id"],
                alert_type=ALERT_TOTAL_MISMATCH,
                severity=r["severity"],
                potential_savings=_money(r["potential_savings"]),
                resolution_source=RESOLUTION_SOURCE,
                description=(
                    f"Divergência de total na fatura {r['invoice_number']} de {r['supplier_name']}: "
                    f"total faturado {_fmt_brl(r['total_amount'])} está {_fmt_brl(abs(diff))} "
                    f"{direction} da soma dos {r['items_count']} itens ({_fmt_brl(r['items_total'])})."
                ),
                details={
                    "invoice_number": r["invoice_number"],
                    "supplier_tax_id": r["supplier_tax_id"],
                    "invoice_total": _num(r["total_amount"]),
                    "items_total": round(_num(r["items_total"]), 2),
                    "difference": float(diff),
                    "items_count": int(r["items_count"]),
                },
            )
        )
    return alerts


def run_audit(db: Session, organization_id: str) -> AuditSummary:
    """Executa as 3 regras, substitui os alertas SQL anteriores do tenant e retorna o resumo."""
    try:
        db.execute(
            delete(AuditAlert).where(
                AuditAlert.organization_id == organization_id,
                AuditAlert.resolution_source == RESOLUTION_SOURCE,
            )
        )
        by_type = {
            ALERT_DUPLICATE: detect_duplicate_charges(db, organization_id),
            ALERT_PRICE_INCREASE: detect_price_increases(db, organization_id),
            ALERT_TOTAL_MISMATCH: detect_total_mismatches(db, organization_id),
        }
        all_alerts = [a for alerts in by_type.values() for a in alerts]
        db.add_all(all_alerts)
        invoices_scanned = db.scalar(
            select(func.count(Invoice.id)).where(Invoice.organization_id == organization_id)
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    savings_by_type = {
        t: sum((a.potential_savings for a in alerts), Decimal("0.00")) for t, alerts in by_type.items()
    }
    return AuditSummary(
        organization_id=organization_id,
        invoices_scanned=int(invoices_scanned or 0),
        total_alerts=len(all_alerts),
        alerts_by_type={t: len(alerts) for t, alerts in by_type.items()},
        potential_savings_by_type=savings_by_type,
        total_potential_savings=sum(savings_by_type.values(), Decimal("0.00")),
    )
