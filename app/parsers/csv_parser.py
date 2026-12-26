"""Ingestão de CSV de faturas / pedidos de compra.

Layout esperado: uma linha por item, com os campos do cabeçalho da fatura
repetidos em cada linha. Colunas obrigatórias:

    invoice_number, supplier_name, supplier_tax_id, issue_date,
    invoice_total, item_description, quantity, unit_price

Opcionais: category, currency, line_number, line_total
(quando line_total não vem, é calculado como quantity * unit_price).

Delimitador "," ou ";" é detectado automaticamente; encoding UTF-8 (com ou sem BOM).
"""

from __future__ import annotations

import csv
import io
from decimal import ROUND_HALF_UP, Decimal

from app.parsers.types import ParsedInvoice, ParsedItem, ParserError, parse_date, parse_decimal

REQUIRED_COLUMNS = {
    "invoice_number",
    "supplier_name",
    "supplier_tax_id",
    "issue_date",
    "invoice_total",
    "item_description",
    "quantity",
    "unit_price",
}

_CENTS = Decimal("0.01")


def _decode(content: bytes) -> str:
    for encoding in ("utf-8-sig", "latin-1"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ParserError("CSV: encoding não suportado")  # pragma: no cover - latin-1 nunca falha


def _detect_delimiter(text: str) -> str:
    header = text.splitlines()[0] if text else ""
    return ";" if header.count(";") > header.count(",") else ","


def parse_csv(content: bytes) -> list[ParsedInvoice]:
    text = _decode(content)
    if not text.strip():
        raise ParserError("CSV vazio")

    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))
    columns = {(c or "").strip() for c in (reader.fieldnames or [])}
    missing = REQUIRED_COLUMNS - columns
    if missing:
        raise ParserError(f"CSV: colunas obrigatórias ausentes: {', '.join(sorted(missing))}")

    invoices: dict[tuple[str, str], ParsedInvoice] = {}
    for row_no, raw_row in enumerate(reader, start=2):  # linha 1 = cabeçalho
        row = {(k or "").strip(): (v or "").strip() for k, v in raw_row.items()}
        if not any(row.values()):
            continue

        number = row["invoice_number"]
        tax_id = row["supplier_tax_id"]
        if not number or not tax_id or not row["supplier_name"]:
            raise ParserError(f"CSV linha {row_no}: invoice_number/supplier obrigatórios")

        total = parse_decimal(row["invoice_total"], f"linha {row_no} invoice_total")
        key = (tax_id, number)
        invoice = invoices.get(key)
        if invoice is None:
            invoice = ParsedInvoice(
                invoice_number=number,
                supplier_name=row["supplier_name"],
                supplier_tax_id=tax_id,
                issue_date=parse_date(row["issue_date"], f"linha {row_no} issue_date"),
                total_amount=total,
                category=row.get("category") or None,
                currency=(row.get("currency") or "BRL").upper(),
            )
            invoices[key] = invoice
        elif invoice.total_amount != total:
            raise ParserError(
                f"CSV linha {row_no}: invoice_total inconsistente para a fatura {number}"
            )

        quantity = parse_decimal(row["quantity"], f"linha {row_no} quantity")
        unit_price = parse_decimal(row["unit_price"], f"linha {row_no} unit_price")
        if row.get("line_total"):
            line_total = parse_decimal(row["line_total"], f"linha {row_no} line_total")
        else:
            line_total = (quantity * unit_price).quantize(_CENTS, rounding=ROUND_HALF_UP)

        line_number = int(row["line_number"]) if row.get("line_number") else len(invoice.items) + 1
        invoice.items.append(
            ParsedItem(
                line_number=line_number,
                description=row["item_description"],
                quantity=quantity,
                unit_price=unit_price,
                line_total=line_total,
            )
        )

    if not invoices:
        raise ParserError("CSV sem linhas de dados")
    return list(invoices.values())
