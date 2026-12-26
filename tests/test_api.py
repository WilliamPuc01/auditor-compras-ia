"""Testes de API: idempotência de upload, isolamento por tenant e endpoints."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select

from app.models import Document, Invoice
from app.services.ingestion import compute_sha256, ingest_document


def _upload(client, path, org):
    with path.open("rb") as fh:
        return client.post("/upload", files={"file": (path.name, fh)}, data={"organization_id": org})


def test_upload_csv_is_idempotent_per_organization(client, sample_dir, manifest):
    csv_path = sample_dir / "invoices.csv"

    first = _upload(client, csv_path, "org_a")
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["duplicate"] is False
    assert body["invoices_created"] == manifest["csv_invoices"]
    assert body["items_created"] == manifest["csv_items"]
    assert body["document"]["content_hash"] == compute_sha256(csv_path.read_bytes())

    second = _upload(client, csv_path, "org_a")
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["document"]["id"] == body["document"]["id"]
    assert second.json()["invoices_created"] == 0

    metrics = client.get("/metrics", params={"organization_id": "org_a"}).json()
    assert metrics["documents"] == 1
    assert metrics["invoices"] == manifest["csv_invoices"]

    # Mesmo arquivo em outra organização é ingerido normalmente (hash único por tenant).
    other = _upload(client, csv_path, "org_b")
    assert other.status_code == 201
    assert other.json()["duplicate"] is False
    assert other.json()["invoices_created"] == manifest["csv_invoices"]


def test_upload_pdf_is_idempotent(client, sample_dir, manifest):
    pdf_path = sample_dir / manifest["pdf_invoices"][0]["file"]
    assert _upload(client, pdf_path, "org_a").status_code == 201
    again = _upload(client, pdf_path, "org_a")
    assert again.status_code == 200 and again.json()["duplicate"] is True
    assert client.get("/metrics", params={"organization_id": "org_a"}).json()["invoices"] == 1


def test_ingest_service_skips_known_invoices_from_different_file(db, sample_dir):
    content = (sample_dir / "invoices.csv").read_bytes()
    ingest_document(db, "org_a", "invoices.csv", content)
    # Conteúdo diferente (hash diferente), mesmas faturas: não duplica faturas.
    result = ingest_document(db, "org_a", "invoices_copy.csv", content + b"\n")
    assert result.duplicate is False
    assert result.invoices_created == 0
    assert result.invoices_skipped == 50
    assert db.scalar(select(func.count(Invoice.id))) == 50
    assert db.scalar(select(func.count(Document.id))) == 2


def test_upload_rejects_invalid_files(client):
    empty = client.post("/upload", files={"file": ("a.csv", b"")}, data={"organization_id": "org_a"})
    assert empty.status_code == 400
    bad_type = client.post("/upload", files={"file": ("a.xlsx", b"PK\x03\x04")}, data={"organization_id": "org_a"})
    assert bad_type.status_code == 422
    bad_csv = client.post("/upload", files={"file": ("a.csv", b"foo,bar\n1,2\n")}, data={"organization_id": "org_a"})
    assert bad_csv.status_code == 422
    bad_org = client.post("/upload", files={"file": ("a.csv", b"x")}, data={"organization_id": "org a!"})
    assert bad_org.status_code == 422


def test_audit_metrics_and_alerts_endpoints(client, sample_dir, manifest):
    _upload(client, sample_dir / "invoices.csv", "org_a")
    for pdf in manifest["pdf_invoices"]:
        _upload(client, sample_dir / pdf["file"], "org_a")

    audit = client.post("/audit", json={"organization_id": "org_a"})
    assert audit.status_code == 200, audit.text
    summary = audit.json()
    assert summary["resolution_source"] == "sql_deterministic"
    assert summary["invoices_scanned"] == 53
    assert summary["alerts_by_type"] == manifest["expected_alert_counts"]
    assert summary["total_alerts"] == 12
    assert Decimal(summary["total_potential_savings"]) > 0

    alerts = client.get("/alerts", params={"organization_id": "org_a"}).json()
    assert len(alerts) == 12
    savings = [Decimal(a["potential_savings"]) for a in alerts]
    assert savings == sorted(savings, reverse=True)

    dups = client.get("/alerts", params={"organization_id": "org_a", "alert_type": "duplicate_charge"}).json()
    assert len(dups) == 4 and all(a["related_invoice_id"] for a in dups)

    metrics = client.get("/metrics", params={"organization_id": "org_a"}).json()
    assert metrics["documents"] == 4
    assert metrics["invoices"] == 53
    assert metrics["suppliers"] == 7
    assert metrics["total_alerts"] == 12
    assert {t: m["count"] for t, m in metrics["alerts_by_type"].items()} == manifest["expected_alert_counts"]
    assert Decimal(metrics["total_potential_savings"]) == Decimal(summary["total_potential_savings"])
    assert 0 < metrics["potential_savings_pct_of_spend"] < 1

    # Isolamento: outro tenant não enxerga nada.
    assert client.get("/alerts", params={"organization_id": "org_b"}).json() == []
    empty = client.get("/metrics", params={"organization_id": "org_b"}).json()
    assert empty["invoices"] == 0 and empty["total_alerts"] == 0


def test_organization_id_is_validated_on_query_and_form_params(client):
    # Regressão: Field(pattern=...) em Annotated era ignorado quando o default era Query()/Form().
    for path in ("/metrics", "/alerts", "/export/excel"):
        assert client.get(path, params={"organization_id": "org b!"}).status_code == 422
        assert client.get(path, params={"organization_id": "x" * 65}).status_code == 422
    valid_csv = (
        b"invoice_number,supplier_name,supplier_tax_id,issue_date,invoice_total,item_description,quantity,unit_price\n"
        b"N1,Fornecedor,00.000.000/0001-00,2026-01-01,10.00,Item,1,10.00\n"
    )
    resp = client.post("/upload", files={"file": ("a.csv", valid_csv)}, data={"organization_id": "org a!"})
    assert resp.status_code == 422
    assert client.post("/classify", json={"organization_id": "org a!"}).status_code == 422
