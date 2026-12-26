"""Extração estruturada de faturas em PDF via pdfplumber.

Estratégia:
1. Cabeçalho (número, fornecedor, CNPJ, data, categoria, total) por regex sobre o texto.
2. Itens a partir da tabela detectada por pdfplumber (linhas de grade);
   fallback para regex linha-a-linha quando o PDF não tem grade.
"""

from __future__ import annotations

import io
import re
import unicodedata

import pdfplumber

from app.parsers.types import ParsedInvoice, ParsedItem, ParserError, parse_date, parse_decimal

_HEADER_PATTERNS = {
    "invoice_number": re.compile(r"N[úu]mero da Fatura:\s*(\S+)", re.IGNORECASE),
    "supplier_name": re.compile(r"Fornecedor:\s*(.+)", re.IGNORECASE),
    "supplier_tax_id": re.compile(r"CNPJ:\s*([\d./-]+)", re.IGNORECASE),
    "issue_date": re.compile(r"Data de Emiss[ãa]o:\s*(\S+)", re.IGNORECASE),
    "category": re.compile(r"Categoria:\s*(.+)", re.IGNORECASE),
    "currency": re.compile(r"Moeda:\s*([A-Z]{3})"),
    "total_amount": re.compile(r"VALOR TOTAL:\s*R\$\s*([\d.,]+)", re.IGNORECASE),
}
_REQUIRED_HEADER = ("invoice_number", "supplier_name", "supplier_tax_id", "issue_date", "total_amount")

# "1 Notebook corporativo 3 R$ 6.890,00 R$ 20.670,00"
_ITEM_LINE = re.compile(
    r"^\s*(?P<line>\d+)\s+(?P<desc>.+?)\s+(?P<qty>\d+(?:[.,]\d+)?)\s+"
    r"R\$\s*(?P<unit>[\d.]+,\d{2,4})\s+R\$\s*(?P<total>[\d.]+,\d{2})\s*$",
    re.MULTILINE,
)


def _normalize(text: str) -> str:
    stripped = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in stripped if not unicodedata.combining(c)).lower().strip()


def _parse_header(text: str) -> dict[str, str]:
    header: dict[str, str] = {}
    for name, pattern in _HEADER_PATTERNS.items():
        match = pattern.search(text)
        if match:
            header[name] = match.group(1).strip()
    missing = [f for f in _REQUIRED_HEADER if f not in header]
    if missing:
        raise ParserError(f"PDF: campos de cabeçalho não encontrados: {', '.join(missing)}")
    return header


def _column_index(header_row: list[str], *keywords: str) -> int | None:
    for idx, cell in enumerate(header_row):
        if any(k in cell for k in keywords):
            return idx
    return None


def items_from_tables(tables: list[list[list[str | None]]]) -> list[ParsedItem]:
    """Lê itens da primeira tabela cujo cabeçalho contém Descrição/Qtd/Unitário/Total."""
    for table in tables:
        if not table or len(table) < 2:
            continue
        header = [_normalize(c or "") for c in table[0]]
        desc_i = _column_index(header, "descri")
        qty_i = _column_index(header, "qtd", "quant")
        unit_i = _column_index(header, "unit")
        total_i = _column_index(header, "total")
        if None in (desc_i, qty_i, unit_i, total_i):
            continue
        line_i = _column_index(header, "#", "item")

        items: list[ParsedItem] = []
        for row in table[1:]:
            cells = [(c or "").replace("\n", " ").strip() for c in row]
            if not cells[desc_i]:
                continue
            line_number = (
                int(cells[line_i]) if line_i is not None and cells[line_i].isdigit() else len(items) + 1
            )
            items.append(
                ParsedItem(
                    line_number=line_number,
                    description=cells[desc_i],
                    quantity=parse_decimal(cells[qty_i], "quantidade"),
                    unit_price=parse_decimal(cells[unit_i], "valor unitário"),
                    line_total=parse_decimal(cells[total_i], "total do item"),
                )
            )
        if items:
            return items
    return []


def items_from_text(text: str) -> list[ParsedItem]:
    """Fallback: extrai itens por regex quando não há tabela com grade."""
    return [
        ParsedItem(
            line_number=int(m["line"]),
            description=m["desc"].strip(),
            quantity=parse_decimal(m["qty"], "quantidade"),
            unit_price=parse_decimal(m["unit"], "valor unitário"),
            line_total=parse_decimal(m["total"], "total do item"),
        )
        for m in _ITEM_LINE.finditer(text)
    ]


def extract_pdf(content: bytes) -> tuple[str, list]:
    """Retorna (texto completo, tabelas) de todas as páginas."""
    try:
        pdf = pdfplumber.open(io.BytesIO(content))
    except Exception as exc:  # pdfminer lança vários tipos para PDFs corrompidos
        raise ParserError(f"PDF inválido ou corrompido: {exc}") from exc

    texts: list[str] = []
    tables: list = []
    with pdf:
        for page in pdf.pages:
            texts.append(page.extract_text() or "")
            tables.extend(page.extract_tables() or [])
    return "\n".join(texts), tables


def parse_pdf(content: bytes) -> list[ParsedInvoice]:
    text, tables = extract_pdf(content)
    if not text.strip():
        raise ParserError("PDF sem texto extraível (OCR não suportado na v1)")

    header = _parse_header(text)
    items = items_from_tables(tables) or items_from_text(text)
    if not items:
        raise ParserError("PDF: nenhum item de fatura encontrado")

    invoice = ParsedInvoice(
        invoice_number=header["invoice_number"],
        supplier_name=header["supplier_name"],
        supplier_tax_id=header["supplier_tax_id"],
        issue_date=parse_date(header["issue_date"], "data de emissão"),
        total_amount=parse_decimal(header["total_amount"], "valor total"),
        category=header.get("category"),
        currency=header.get("currency", "BRL"),
        items=items,
    )
    return [invoice]
