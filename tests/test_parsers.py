from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.parsers.csv_parser import parse_csv
from app.parsers.pdf_parser import extract_pdf, items_from_text, parse_pdf
from app.parsers.types import ParserError, parse_date, parse_decimal

# --------------------------------------------------------------------------- utils


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("1.234,56", Decimal("1234.56")),
        ("R$ 6.890,00", Decimal("6890.00")),
        ("1234.56", Decimal("1234.56")),
        ("1,234.56", Decimal("1234.56")),
        ("0,4200", Decimal("0.4200")),
        ("12", Decimal("12")),
    ],
)
def test_parse_decimal_formats(raw, expected):
    assert parse_decimal(raw) == expected


def test_parse_decimal_invalid():
    with pytest.raises(ParserError):
        parse_decimal("abc")


def test_parse_date_formats():
    assert parse_date("2026-03-15") == date(2026, 3, 15)
    assert parse_date("15/03/2026") == date(2026, 3, 15)
    with pytest.raises(ParserError):
        parse_date("2026/15/03")


# --------------------------------------------------------------------------- CSV


def test_csv_parses_full_sample(sample_dir, manifest):
    invoices = parse_csv((sample_dir / "invoices.csv").read_bytes())

    assert len(invoices) == manifest["csv_invoices"] == 50
    assert sum(len(i.items) for i in invoices) == manifest["csv_items"]
    assert {i.supplier_tax_id for i in invoices} == {s["tax_id"] for s in manifest["suppliers"]}
    assert all(i.currency == "BRL" and i.items for i in invoices)

    mismatches = {a["invoice_number"] for a in manifest["anomalies"] if a["type"] == "total_mismatch"}
    for inv in invoices:
        if inv.invoice_number in mismatches:
            assert inv.total_amount != inv.items_total
        else:
            assert inv.total_amount == inv.items_total


def test_csv_semicolon_and_computed_line_total():
    content = (
        "invoice_number;supplier_name;supplier_tax_id;issue_date;invoice_total;item_description;quantity;unit_price\n"
        "NF-1;Fornecedor X;00.000.000/0001-00;15/03/2026;1.050,00;Servico A;2;500,00\n"
        "NF-1;Fornecedor X;00.000.000/0001-00;15/03/2026;1.050,00;Servico B;1;50,00\n"
    ).encode("utf-8-sig")
    [inv] = parse_csv(content)
    assert inv.invoice_number == "NF-1"
    assert inv.issue_date == date(2026, 3, 15)
    assert inv.total_amount == Decimal("1050.00")
    assert [i.line_total for i in inv.items] == [Decimal("1000.00"), Decimal("50.00")]
    assert [i.line_number for i in inv.items] == [1, 2]


def test_csv_missing_columns():
    with pytest.raises(ParserError, match="colunas obrigatórias ausentes"):
        parse_csv(b"invoice_number,supplier_name\nNF-1,X\n")


def test_csv_inconsistent_total_for_same_invoice():
    content = (
        "invoice_number,supplier_name,supplier_tax_id,issue_date,invoice_total,item_description,quantity,unit_price\n"
        "NF-1,X,1,2026-01-01,100.00,A,1,50\n"
        "NF-1,X,1,2026-01-01,999.00,B,1,50\n"
    ).encode()
    with pytest.raises(ParserError, match="inconsistente"):
        parse_csv(content)


def test_csv_empty():
    with pytest.raises(ParserError):
        parse_csv(b"")


# --------------------------------------------------------------------------- PDF


def test_pdf_parses_all_samples(sample_dir, manifest):
    assert len(manifest["pdf_invoices"]) == 3
    for expected in manifest["pdf_invoices"]:
        [inv] = parse_pdf((sample_dir / expected["file"]).read_bytes())
        assert inv.invoice_number == expected["invoice_number"]
        assert inv.supplier_name == expected["supplier_name"]
        assert inv.supplier_tax_id == expected["supplier_tax_id"]
        assert inv.issue_date.isoformat() == expected["issue_date"]
        assert inv.total_amount == Decimal(expected["total_amount"])
        assert len(inv.items) == expected["items_count"]
        assert inv.items_total == inv.total_amount
        assert inv.category and inv.currency == "BRL"
        for item in inv.items:
            assert (item.quantity * item.unit_price).quantize(Decimal("0.01")) == item.line_total


def test_pdf_text_fallback_matches_table_extraction(sample_dir, manifest):
    content = (sample_dir / manifest["pdf_invoices"][0]["file"]).read_bytes()
    text, _tables = extract_pdf(content)
    [from_table] = parse_pdf(content)
    assert items_from_text(text) == from_table.items


def test_pdf_invalid_content():
    with pytest.raises(ParserError):
        parse_pdf(b"%PDF-1.4 definitivamente nao e um pdf valido")
