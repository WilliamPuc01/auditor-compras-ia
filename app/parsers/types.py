"""Tipos canônicos produzidos pelos parsers e utilitários de normalização."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation


class ParserError(ValueError):
    """Documento inválido ou fora do layout esperado."""


@dataclass(frozen=True)
class ParsedItem:
    line_number: int
    description: str
    quantity: Decimal
    unit_price: Decimal
    line_total: Decimal


@dataclass
class ParsedInvoice:
    invoice_number: str
    supplier_name: str
    supplier_tax_id: str
    issue_date: date
    total_amount: Decimal
    category: str | None = None
    currency: str = "BRL"
    items: list[ParsedItem] = field(default_factory=list)

    @property
    def items_total(self) -> Decimal:
        return sum((i.line_total for i in self.items), Decimal("0"))


_CURRENCY_PREFIX = re.compile(r"^(R\$|US\$|\$|BRL|USD)\s*", re.IGNORECASE)


def parse_decimal(raw: str | None, field_name: str = "valor") -> Decimal:
    """Converte números em formato BR ("1.234,56", "R$ 9,90") ou internacional ("1234.56")."""
    if raw is None:
        raise ParserError(f"{field_name}: valor ausente")
    value = _CURRENCY_PREFIX.sub("", str(raw).strip()).replace(" ", "").replace(" ", "")
    if not value:
        raise ParserError(f"{field_name}: valor vazio")

    if "," in value and "." in value:
        if value.rfind(",") > value.rfind("."):  # 1.234,56
            value = value.replace(".", "").replace(",", ".")
        else:  # 1,234.56
            value = value.replace(",", "")
    elif "," in value:  # 1234,56
        value = value.replace(",", ".")

    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise ParserError(f"{field_name}: número inválido '{raw}'") from exc


def parse_date(raw: str | None, field_name: str = "data") -> date:
    """Aceita ISO (YYYY-MM-DD) ou formato brasileiro (DD/MM/YYYY)."""
    value = (raw or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ParserError(f"{field_name}: data inválida '{raw}'")
