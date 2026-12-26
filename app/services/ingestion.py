"""Caso de uso de ingestão idempotente de documentos.

Idempotência: o SHA-256 do conteúdo bruto é único por organization_id
(constraint uq_documents_org_hash). Reenviar o mesmo arquivo para a mesma
organização devolve o documento já existente sem reprocessar nada.
Faturas já existentes (mesmo fornecedor + número) vindas de outro arquivo
também são ignoradas, evitando duplicidade de ingestão.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Document, Invoice, InvoiceItem
from app.parsers.csv_parser import parse_csv
from app.parsers.pdf_parser import parse_pdf
from app.parsers.types import ParsedInvoice, ParserError


@dataclass
class IngestionResult:
    document: Document
    duplicate: bool
    invoices_created: int = 0
    invoices_skipped: int = 0
    items_created: int = 0


def compute_sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def detect_source_type(filename: str, content: bytes) -> str:
    name = (filename or "").lower()
    if content.startswith(b"%PDF") or name.endswith(".pdf"):
        return "pdf"
    if name.endswith((".csv", ".txt")):
        return "csv"
    raise ParserError("Tipo de arquivo não suportado (use .csv ou .pdf)")


def _parse(source_type: str, content: bytes) -> list[ParsedInvoice]:
    return parse_pdf(content) if source_type == "pdf" else parse_csv(content)


def _find_document(db: Session, organization_id: str, content_hash: str) -> Document | None:
    return db.scalar(
        select(Document).where(
            Document.organization_id == organization_id, Document.content_hash == content_hash
        )
    )


def ingest_document(
    db: Session,
    organization_id: str,
    filename: str,
    content: bytes,
    content_type: str | None = None,
) -> IngestionResult:
    content_hash = compute_sha256(content)

    existing = _find_document(db, organization_id, content_hash)
    if existing is not None:
        return IngestionResult(document=existing, duplicate=True)

    source_type = detect_source_type(filename, content)
    parsed_invoices = _parse(source_type, content)  # valida antes de persistir

    document = Document(
        organization_id=organization_id,
        filename=filename,
        content_type=content_type,
        source_type=source_type,
        content_hash=content_hash,
        size_bytes=len(content),
        status="processed",
    )
    db.add(document)

    result = IngestionResult(document=document, duplicate=False)
    try:
        db.flush()
        existing_keys = set(
            db.execute(
                select(Invoice.supplier_tax_id, Invoice.invoice_number).where(
                    Invoice.organization_id == organization_id
                )
            ).all()
        )
        for parsed in parsed_invoices:
            key = (parsed.supplier_tax_id, parsed.invoice_number)
            if key in existing_keys:
                result.invoices_skipped += 1
                continue
            existing_keys.add(key)
            db.add(_to_invoice(parsed, organization_id, document.id))
            result.invoices_created += 1
            result.items_created += len(parsed.items)

        document.invoices_count = result.invoices_created
        db.commit()
    except IntegrityError:
        # Corrida entre dois uploads do mesmo arquivo: o outro venceu.
        db.rollback()
        winner = _find_document(db, organization_id, content_hash)
        if winner is None:
            raise
        return IngestionResult(document=winner, duplicate=True)

    return result


def _to_invoice(parsed: ParsedInvoice, organization_id: str, document_id: int) -> Invoice:
    invoice = Invoice(
        organization_id=organization_id,
        document_id=document_id,
        invoice_number=parsed.invoice_number,
        supplier_name=parsed.supplier_name,
        supplier_tax_id=parsed.supplier_tax_id,
        category=parsed.category,
        issue_date=parsed.issue_date,
        total_amount=parsed.total_amount,
        currency=parsed.currency,
    )
    invoice.items = [
        InvoiceItem(
            organization_id=organization_id,
            line_number=item.line_number,
            description=item.description,
            quantity=item.quantity,
            unit_price=item.unit_price,
            line_total=item.line_total,
        )
        for item in parsed.items
    ]
    return invoice
