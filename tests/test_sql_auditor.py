"""Testes das 3 regras SQL determinísticas."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models import AuditAlert, Document, Invoice, InvoiceItem
from app.rules.sql_auditor import (
    ALERT_DUPLICATE,
    ALERT_PRICE_INCREASE,
    ALERT_TOTAL_MISMATCH,
    RESOLUTION_SOURCE,
    run_audit,
)
from app.services.ingestion import ingest_document

ORG = "org_test"
SUPPLIER = ("Fornecedor Teste Ltda", "99.999.999/0001-99")


# --------------------------------------------------------------------------- helpers


class Builder:
    """Cria faturas mínimas diretamente no banco para cenários de borda."""

    def __init__(self, db, org=ORG):
        self.db, self.org, self.seq = db, org, 0
        self.doc = Document(
            organization_id=org, filename="manual", source_type="csv",
            content_hash=f"hash-{org}", size_bytes=1,
        )
        db.add(self.doc)
        db.flush()

    def invoice(self, day: date, items, total=None, supplier=SUPPLIER) -> Invoice:
        self.seq += 1
        items_obj = [
            InvoiceItem(
                organization_id=self.org, line_number=n, description=desc,
                quantity=Decimal(str(qty)), unit_price=Decimal(str(price)),
                line_total=(Decimal(str(qty)) * Decimal(str(price))).quantize(Decimal("0.01")),
            )
            for n, (desc, qty, price) in enumerate(items, start=1)
        ]
        computed = sum((i.line_total for i in items_obj), Decimal("0"))
        inv = Invoice(
            organization_id=self.org, document_id=self.doc.id, invoice_number=f"NF-{self.seq:03d}",
            supplier_name=supplier[0], supplier_tax_id=supplier[1], issue_date=day,
            total_amount=Decimal(str(total)) if total is not None else computed, items=items_obj,
        )
        self.db.add(inv)
        self.db.commit()
        return inv


def _alerts(db, alert_type=None, org=ORG):
    stmt = select(AuditAlert).where(AuditAlert.organization_id == org)
    if alert_type:
        stmt = stmt.where(AuditAlert.alert_type == alert_type)
    return list(db.scalars(stmt.order_by(AuditAlert.id)))


def _flagged_numbers(db, alert_type, org=ORG):
    return {
        db.get(Invoice, a.invoice_id).invoice_number for a in _alerts(db, alert_type, org)
    }


# --------------------------------------------------------------------------- dataset completo


@pytest.fixture
def loaded_db(db, sample_dir, manifest):
    ingest_document(db, ORG, "invoices.csv", (sample_dir / "invoices.csv").read_bytes())
    for pdf in manifest["pdf_invoices"]:
        ingest_document(db, ORG, pdf["file"], (sample_dir / pdf["file"]).read_bytes())
    return db


def test_full_dataset_summary_matches_manifest(loaded_db, manifest):
    summary = run_audit(loaded_db, ORG)
    assert summary.alerts_by_type == manifest["expected_alert_counts"]
    assert summary.alerts_by_type == {ALERT_DUPLICATE: 4, ALERT_PRICE_INCREASE: 5, ALERT_TOTAL_MISMATCH: 3}
    assert summary.total_alerts == 12
    assert summary.invoices_scanned == 53
    assert summary.total_potential_savings == sum(summary.potential_savings_by_type.values())
    assert summary.total_potential_savings > 0

    alerts = _alerts(loaded_db)
    assert len(alerts) == 12
    assert all(a.resolution_source == RESOLUTION_SOURCE for a in alerts)
    assert all(a.severity in {"low", "medium", "high"} for a in alerts)
    assert all(a.organization_id == ORG for a in alerts)


def test_duplicate_charges_flag_exactly_planted_copies(loaded_db, manifest):
    run_audit(loaded_db, ORG)
    planted = {a["invoice_number"]: a for a in manifest["anomalies"] if a["type"] == "duplicate_charge"}
    assert _flagged_numbers(loaded_db, ALERT_DUPLICATE) == set(planted)

    for alert in _alerts(loaded_db, ALERT_DUPLICATE):
        expected = planted[alert.details["invoice_number"]]
        original = loaded_db.get(Invoice, alert.related_invoice_id)
        assert original.invoice_number == expected["duplicate_of"]
        assert alert.details["days_apart"] == expected["days_apart"] <= 7
        assert alert.potential_savings == Decimal(expected["amount"])
        assert alert.severity == ("high" if alert.potential_savings >= 5000 else "medium")


def test_price_increases_flag_exactly_planted_items(loaded_db, manifest):
    run_audit(loaded_db, ORG)
    planted = {a["invoice_number"]: a for a in manifest["anomalies"] if a["type"] == "price_increase"}
    assert _flagged_numbers(loaded_db, ALERT_PRICE_INCREASE) == set(planted)

    for alert in _alerts(loaded_db, ALERT_PRICE_INCREASE):
        expected = planted[alert.details["invoice_number"]]
        item = loaded_db.get(InvoiceItem, alert.invoice_item_id)
        assert item.description == expected["item_description"]
        assert alert.details["pct_increase"] > 0.20
        assert alert.details["history_size"] >= 2
        assert alert.potential_savings > 0


def test_total_mismatches_flag_exactly_planted_invoices(loaded_db, manifest):
    run_audit(loaded_db, ORG)
    planted = {a["invoice_number"]: a for a in manifest["anomalies"] if a["type"] == "total_mismatch"}
    assert _flagged_numbers(loaded_db, ALERT_TOTAL_MISMATCH) == set(planted)

    for alert in _alerts(loaded_db, ALERT_TOTAL_MISMATCH):
        expected = planted[alert.details["invoice_number"]]
        diff = Decimal(expected["difference"])
        assert Decimal(str(alert.details["difference"])) == diff
        assert alert.potential_savings == max(diff, Decimal("0"))
        if diff < 0:
            assert alert.severity == "low"


def test_audit_rerun_is_idempotent(loaded_db):
    first = run_audit(loaded_db, ORG)
    second = run_audit(loaded_db, ORG)
    assert first.alerts_by_type == second.alerts_by_type
    assert loaded_db.scalar(select(func.count(AuditAlert.id))) == first.total_alerts


def test_audit_is_isolated_per_organization(loaded_db, sample_dir):
    ingest_document(loaded_db, "org_other", "invoices.csv", (sample_dir / "invoices.csv").read_bytes())
    empty = run_audit(loaded_db, "org_empty")
    assert empty.total_alerts == 0 and empty.invoices_scanned == 0

    a = run_audit(loaded_db, ORG)
    b = run_audit(loaded_db, "org_other")
    assert a.alerts_by_type == b.alerts_by_type  # mesmo CSV => mesmos achados, sem vazamento
    assert len(_alerts(loaded_db, org=ORG)) == a.total_alerts
    assert len(_alerts(loaded_db, org="org_other")) == b.total_alerts


# --------------------------------------------------------------------------- cenários de borda


def test_duplicate_window_boundary(db):
    b = Builder(db)
    item = [("Servico mensal", 1, "1500.00")]
    b.invoice(date(2026, 1, 1), item)
    b.invoice(date(2026, 1, 8), item)    # 7 dias depois -> duplicada
    b.invoice(date(2026, 3, 1), item)    # 52 dias depois -> não
    b.invoice(date(2026, 3, 9), item)    # 8 dias depois -> não
    other_supplier = ("Outro Fornecedor", "11.111.111/0001-11")
    b.invoice(date(2026, 3, 10), item, supplier=other_supplier)  # outro fornecedor -> não

    run_audit(db, ORG)
    assert _flagged_numbers(db, ALERT_DUPLICATE) == {"NF-002"}
    [alert] = _alerts(db, ALERT_DUPLICATE)
    assert alert.severity == "medium"
    assert alert.potential_savings == Decimal("1500.00")


def test_price_increase_threshold_and_minimum_history(db):
    b = Builder(db)
    b.invoice(date(2026, 1, 5), [("Licenca", 10, "100.00")])
    b.invoice(date(2026, 2, 5), [("Licenca", 10, "150.00")])  # só 1 compra no histórico -> não
    b.invoice(date(2026, 3, 5), [("Licenca", 10, "130.00")])  # média 125 -> +4% -> não
    b.invoice(date(2026, 4, 5), [("Licenca", 10, "151.00")])  # média 126,67 -> +19,2% -> não
    b.invoice(date(2026, 5, 5), [("Licenca", 10, "200.00")])  # média 132,75 -> +50,7% -> high

    run_audit(db, ORG)
    [alert] = _alerts(db, ALERT_PRICE_INCREASE)
    assert db.get(Invoice, alert.invoice_id).invoice_number == "NF-005"
    assert alert.severity == "high"
    assert alert.details["history_size"] == 4
    assert alert.details["historical_avg"] == pytest.approx(132.75, abs=0.01)
    assert alert.potential_savings == Decimal("672.50")  # (200 - 132,75) * 10


def test_price_history_is_per_supplier_and_item(db):
    b = Builder(db)
    other = ("Outro Fornecedor", "11.111.111/0001-11")
    for month in (1, 2, 3):
        b.invoice(date(2026, month, 5), [("Item A", 1, "100.00"), ("Item B", 1, "500.00")])
    b.invoice(date(2026, 4, 5), [("Item A", 1, "500.00")], supplier=other)  # sem histórico no outro
    b.invoice(date(2026, 4, 6), [("Item B", 1, "520.00")])                  # +4% no próprio histórico
    run_audit(db, ORG)
    assert _alerts(db, ALERT_PRICE_INCREASE) == []


def test_total_mismatch_tolerance_and_severity(db):
    b = Builder(db)
    b.invoice(date(2026, 1, 5), [("A", 1, "1000.00")], total="1000.01")   # dentro da tolerância
    b.invoice(date(2026, 1, 6), [("A", 1, "1000.00")], total="1020.00")   # +20 (2%) -> medium
    b.invoice(date(2026, 1, 7), [("A", 1, "2000.00")], total="3500.00")   # +1500 -> high
    b.invoice(date(2026, 1, 8), [("A", 1, "3000.00")], total="2900.00")   # abaixo -> low, sem economia

    run_audit(db, ORG)
    by_number = {
        db.get(Invoice, a.invoice_id).invoice_number: a for a in _alerts(db, ALERT_TOTAL_MISMATCH)
    }
    assert set(by_number) == {"NF-002", "NF-003", "NF-004"}
    assert (by_number["NF-002"].severity, by_number["NF-002"].potential_savings) == ("medium", Decimal("20.00"))
    assert (by_number["NF-003"].severity, by_number["NF-003"].potential_savings) == ("high", Decimal("1500.00"))
    assert (by_number["NF-004"].severity, by_number["NF-004"].potential_savings) == ("low", Decimal("0.00"))
