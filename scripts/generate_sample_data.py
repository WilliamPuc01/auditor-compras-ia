"""Gera dataset sintético e determinístico de faturas de TI/Operações.

Saída (padrão: data/sample/):
    invoices.csv              50 faturas (1 linha por item) de 7 fornecedores, jan-jul/2026
    pdfs/fatura_*.pdf         3 faturas em PDF (ago/2026), sem anomalias
    invoices_ambiguas.csv     6 faturas sem categoria/ambíguas (set/2026) para a camada de IA
    anomalies_manifest.json   documentação das anomalias plantadas (gabarito dos testes)

Anomalias plantadas (disjuntas entre si):
    - 4 cobranças duplicadas: cópia de uma fatura existente (mesmo fornecedor, mesmos
      itens e valor) com outro número, emitida 1 a 6 dias depois.
    - 5 aumentos de preço: o item principal do fornecedor cobrado 30% a 75% acima do
      preço de tabela, com pelo menos 3 compras anteriores como histórico.
    - 3 divergências de total: invoice_total diferente da soma dos itens.

Preços normais variam no máximo ±3% sobre o preço de tabela, portanto nunca
disparam a regra de +20%.

Uso:
    python scripts/generate_sample_data.py [--output data/sample] [--seed 42]
"""

from __future__ import annotations

import argparse
import csv
import json
import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "data" / "sample"

CENTS = Decimal("0.01")
UNIT = Decimal("0.0001")
YEAR = 2026

CSV_COLUMNS = [
    "invoice_number",
    "supplier_name",
    "supplier_tax_id",
    "category",
    "issue_date",
    "currency",
    "invoice_total",
    "line_number",
    "item_description",
    "quantity",
    "unit_price",
    "line_total",
]


@dataclass(frozen=True)
class CatalogItem:
    description: str
    base_price: Decimal
    qty_range: tuple[int, int]


@dataclass(frozen=True)
class Supplier:
    code: str
    name: str
    tax_id: str
    category: str
    invoices: int  # quantidade de faturas mensais (jan..)
    catalog: tuple[CatalogItem, ...]  # o primeiro item é o "principal", sempre faturado


def _ci(desc: str, price: str, lo: int, hi: int) -> CatalogItem:
    return CatalogItem(desc, Decimal(price), (lo, hi))


SUPPLIERS: tuple[Supplier, ...] = (
    Supplier("TNV", "TechNova Hardware Ltda", "11.222.333/0001-81", "hardware", 7, (
        _ci("Notebook corporativo 14 pol. i7 16GB", "6890.00", 2, 6),
        _ci("Monitor 27 pol. QHD", "1890.00", 2, 8),
        _ci("Dock station USB-C", "1290.00", 2, 6),
        _ci("Kit teclado e mouse sem fio", "289.90", 5, 15),
    )),
    Supplier("NSC", "NuvemSul Cloud Services S.A.", "22.333.444/0001-92", "nuvem", 7, (
        _ci("Instâncias de computação (vCPU-hora)", "0.4200", 18000, 26000),
        _ci("Armazenamento em bloco (GB-mês)", "0.6500", 8000, 12000),
        _ci("Transferência de dados de saída (GB)", "0.3800", 3000, 7000),
        _ci("Suporte Enterprise mensal", "4500.00", 1, 1),
    )),
    Supplier("REX", "RotaExpress Logística Ltda", "33.444.555/0001-03", "logistica", 7, (
        _ci("Frete rodoviário FTL SP-RJ", "3850.00", 2, 6),
        _ci("Armazenagem pallet/mês", "42.00", 80, 160),
        _ci("Seguro de carga ad valorem", "610.00", 1, 3),
        _ci("Coleta urgente", "480.00", 1, 4),
    )),
    Supplier("PFX", "PredialFix Manutenção e Serviços Ltda", "44.555.666/0001-14", "manutencao", 7, (
        _ci("Contrato de manutenção preventiva HVAC", "7200.00", 1, 1),
        _ci("Troca de filtros HVAC", "185.00", 6, 20),
        _ci("Atendimento corretivo (hora técnica)", "165.00", 4, 16),
        _ci("Manutenção de nobreak 20kVA", "1350.00", 1, 2),
    )),
    Supplier("CTL", "ConectaTel Telecomunicações S.A.", "55.666.777/0001-25", "telecom", 6, (
        _ci("Link dedicado 1 Gbps", "5400.00", 1, 1),
        _ci("Linhas móveis corporativas", "59.90", 80, 120),
        _ci("Pacote de dados adicional 50GB", "149.00", 2, 10),
    )),
    Supplier("SFL", "SoftLic Licenciamento de Software Ltda", "66.777.888/0001-36", "software", 6, (
        _ci("Licença suíte de produtividade (usuário/mês)", "54.00", 180, 240),
        _ci("Licença antivírus endpoint (usuário/mês)", "18.50", 180, 240),
        _ci("Licença CAD profissional (usuário/mês)", "820.00", 3, 6),
    )),
    Supplier("DGB", "DataGuard Backup e Segurança Ltda", "77.888.999/0001-47", "seguranca", 6, (
        _ci("Backup gerenciado (TB-mês)", "380.00", 18, 30),
        _ci("Monitoramento SOC 24x7", "9800.00", 1, 1),
        _ci("Teste de restauração", "1200.00", 1, 1),
    )),
)

# (código do fornecedor, índice da fatura no ano [0 = janeiro])
PRICE_SPIKES = [  # fator sobre o preço de tabela do item principal
    ("TNV", 4, Decimal("1.30")),
    ("NSC", 5, Decimal("1.35")),
    ("REX", 3, Decimal("1.42")),
    ("CTL", 4, Decimal("1.55")),
    ("DGB", 5, Decimal("1.75")),
]
DUPLICATES = [  # (fornecedor, índice da original, dias depois)
    ("TNV", 2, 1),
    ("PFX", 3, 4),
    ("SFL", 1, 2),
    ("NSC", 1, 6),
]
TOTAL_MISMATCHES = [  # (fornecedor, índice, delta aplicado ao total)
    ("REX", 5, Decimal("1250.00")),
    ("PFX", 5, Decimal("480.00")),
    ("SFL", 4, Decimal("-95.50")),
]
PDF_INVOICES = [  # (fornecedor, mês) - faturas limpas de agosto
    ("TNV", 8),
    ("REX", 8),
    ("PFX", 8),
]


# Faturas com categoria ausente/ambígua (setembro/2026), sem anomalias de SQL.
# Exercitam a camada de IA: (número, fornecedor, CNPJ, categoria declarada, data, itens,
# resolução esperada sem API key, categoria esperada, revisão humana esperada).
AMBIGUOUS_INVOICES = [
    ("TNV-2026-0100", "TechNova Hardware Ltda", "11.222.333/0001-81", "", "2026-09-02",
     [("Monitor 27 pol. QHD", "2", "1890.00")],
     "sql_supplier_history", "hardware", False),
    ("ALF-2026-0001", "Alfa Soluções Corporativas ME", "88.111.222/0001-58", "diversos", "2026-09-04",
     [("Licença anual software de gestão ERP (usuário)", "10", "1200.00")],
     "fallback_rules", "software", False),
    ("MLT-2026-0001", "Multi Distribuidora Ltda", "88.222.333/0001-69", "", "2026-09-08",
     [("Switch 24 portas gerenciável", "3", "2450.00"), ("Cabo de rede Cat6 caixa 305m", "4", "690.00")],
     "fallback_rules", "hardware", False),
    ("EXV-2026-0001", "Expresso Veloz Transportes ME", "88.333.444/0001-70", "outros", "2026-09-10",
     [("Frete expresso de documentos", "12", "85.00"), ("Coleta urgente de malotes", "6", "120.00")],
     "fallback_rules", "logistica", False),
    ("ELR-2026-0001", "Eletro Reparos Industriais Ltda", "88.444.555/0001-81", "", "2026-09-15",
     [("Manutenção elétrica corretiva do quadro geral", "1", "3980.00")],
     "fallback_rules", "manutencao", False),
    ("GHZ-2026-0001", "Grupo Horizonte Serviços Ltda", "88.555.666/0001-92", "", "2026-09-18",
     [("Serviços diversos conforme contrato", "1", "7400.00"), ("Taxa administrativa", "1", "350.00")],
     "fallback_rules", "outros", True),
]


def write_ambiguous_csv(path: Path) -> list[dict]:
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = []
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for number, name, tax_id, category, issued, items, resolution, expected, review in AMBIGUOUS_INVOICES:
            lines = [(d, Decimal(q), Decimal(p)) for d, q, p in items]
            totals = [(q * p).quantize(CENTS, rounding=ROUND_HALF_UP) for _, q, p in lines]
            invoice_total = sum(totals, Decimal("0.00"))
            for line_no, ((desc, qty, price), line_total) in enumerate(zip(lines, totals), start=1):
                writer.writerow({
                    "invoice_number": number,
                    "supplier_name": name,
                    "supplier_tax_id": tax_id,
                    "category": category,
                    "issue_date": issued,
                    "currency": "BRL",
                    "invoice_total": f"{invoice_total:.2f}",
                    "line_number": line_no,
                    "item_description": desc,
                    "quantity": f"{qty:.0f}",
                    "unit_price": f"{price:.4f}",
                    "line_total": f"{line_total:.2f}",
                })
            entries.append({
                "invoice_number": number,
                "supplier_name": name,
                "declared_category": category,
                "total_amount": f"{invoice_total:.2f}",
                "expected_resolution_without_api_key": resolution,
                "expected_category": expected,
                "expected_needs_human_review": review,
            })
    return entries


@dataclass
class Item:
    description: str
    quantity: Decimal
    unit_price: Decimal

    @property
    def line_total(self) -> Decimal:
        return (self.quantity * self.unit_price).quantize(CENTS, rounding=ROUND_HALF_UP)


@dataclass
class Invoice:
    number: str
    supplier: Supplier
    issue_date: date
    items: list[Item]
    total_override: Decimal | None = None
    tags: list[str] = field(default_factory=list)

    @property
    def items_total(self) -> Decimal:
        return sum((i.line_total for i in self.items), Decimal("0.00"))

    @property
    def total(self) -> Decimal:
        return self.total_override if self.total_override is not None else self.items_total


def _price(value: Decimal) -> Decimal:
    """Preços unitários: 4 casas para tarifas fracionárias (nuvem), 2 casas para o resto."""
    return value.quantize(UNIT if value < 1 else CENTS, rounding=ROUND_HALF_UP)


def _jitter(rng: random.Random, price: Decimal) -> Decimal:
    factor = Decimal(str(round(rng.uniform(0.97, 1.03), 4)))
    return _price(price * factor)


def _make_items(rng: random.Random, supplier: Supplier) -> list[Item]:
    core, *others = supplier.catalog
    extras = rng.sample(others, k=rng.randint(1, len(others)))
    chosen = [core] + [c for c in others if c in extras]  # ordem estável do catálogo
    return [
        Item(c.description, Decimal(rng.randint(*c.qty_range)), _jitter(rng, c.base_price))
        for c in chosen
    ]


def _number(supplier: Supplier, seq: int) -> str:
    return f"{supplier.code}-{YEAR}-{seq:04d}"


def build_dataset(seed: int = 42) -> tuple[list[Invoice], list[Invoice], list[dict]]:
    rng = random.Random(seed)
    by_code = {s.code: s for s in SUPPLIERS}
    per_supplier: dict[str, list[Invoice]] = {}

    for s in SUPPLIERS:
        per_supplier[s.code] = [
            Invoice(
                number=_number(s, k + 1),
                supplier=s,
                issue_date=date(YEAR, k + 1, rng.randint(3, 22)),
                items=_make_items(rng, s),
            )
            for k in range(s.invoices)
        ]

    anomalies: list[dict] = []

    for code, idx, factor in PRICE_SPIKES:
        inv = per_supplier[code][idx]
        core = by_code[code].catalog[0]
        inv.items[0].unit_price = _price(core.base_price * factor)
        inv.tags.append("price_increase")
        anomalies.append({
            "type": "price_increase",
            "invoice_number": inv.number,
            "supplier": inv.supplier.name,
            "item_description": core.description,
            "list_price": str(core.base_price),
            "charged_unit_price": str(inv.items[0].unit_price),
            "increase_vs_list_price": f"{(factor - 1):.0%}",
        })

    for code, idx, delta in TOTAL_MISMATCHES:
        inv = per_supplier[code][idx]
        inv.total_override = inv.items_total + delta
        inv.tags.append("total_mismatch")
        anomalies.append({
            "type": "total_mismatch",
            "invoice_number": inv.number,
            "supplier": inv.supplier.name,
            "invoice_total": str(inv.total),
            "items_total": str(inv.items_total),
            "difference": str(delta),
        })

    base_invoices = [inv for invs in per_supplier.values() for inv in invs]
    duplicates: list[Invoice] = []
    for n, (code, idx, days) in enumerate(DUPLICATES, start=1):
        original = per_supplier[code][idx]
        assert not original.tags, f"anomalias devem ser disjuntas ({original.number})"
        copy = Invoice(
            number=_number(original.supplier, 900 + n),
            supplier=original.supplier,
            issue_date=original.issue_date + timedelta(days=days),
            items=[Item(i.description, i.quantity, i.unit_price) for i in original.items],
            tags=["duplicate_charge"],
        )
        original.tags.append("duplicate_original")
        duplicates.append(copy)
        anomalies.append({
            "type": "duplicate_charge",
            "invoice_number": copy.number,
            "duplicate_of": original.number,
            "supplier": original.supplier.name,
            "amount": str(copy.total),
            "days_apart": days,
        })

    csv_invoices = sorted(base_invoices + duplicates, key=lambda i: (i.issue_date, i.number))

    pdf_invoices = []
    for code, month in PDF_INVOICES:
        s = by_code[code]
        pdf_invoices.append(
            Invoice(
                number=_number(s, month),
                supplier=s,
                issue_date=date(YEAR, month, rng.randint(3, 22)),
                items=_make_items(rng, s),
            )
        )
    return csv_invoices, pdf_invoices, anomalies


def write_csv(invoices: list[Invoice], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for inv in invoices:
            for line_no, item in enumerate(inv.items, start=1):
                writer.writerow({
                    "invoice_number": inv.number,
                    "supplier_name": inv.supplier.name,
                    "supplier_tax_id": inv.supplier.tax_id,
                    "category": inv.supplier.category,
                    "issue_date": inv.issue_date.isoformat(),
                    "currency": "BRL",
                    "invoice_total": f"{inv.total:.2f}",
                    "line_number": line_no,
                    "item_description": item.description,
                    "quantity": f"{item.quantity:.0f}",
                    "unit_price": f"{item.unit_price:.4f}",
                    "line_total": f"{item.line_total:.2f}",
                })


def fmt_brl(value: Decimal, decimals: int = 2) -> str:
    s = f"{value:,.{decimals}f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def write_pdf(inv: Invoice, path: Path) -> None:
    from reportlab import rl_config
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    rl_config.invariant = 1  # PDF byte-a-byte determinístico (hash estável)
    path.parent.mkdir(parents=True, exist_ok=True)
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(
        str(path), pagesize=A4, title=f"Fatura {inv.number}", author=inv.supplier.name,
        leftMargin=2 * cm, rightMargin=2 * cm, topMargin=2 * cm, bottomMargin=2 * cm,
    )

    def line(label: str, value: str) -> Paragraph:
        return Paragraph(f"{label}: {value}", styles["Normal"])

    story = [
        Paragraph("FATURA DE SERVIÇOS / PRODUTOS", styles["Title"]),
        line("Número da Fatura", inv.number),
        line("Fornecedor", inv.supplier.name),
        line("CNPJ", inv.supplier.tax_id),
        line("Data de Emissão", inv.issue_date.strftime("%d/%m/%Y")),
        line("Categoria", inv.supplier.category),
        line("Moeda", "BRL"),
        Spacer(1, 0.6 * cm),
    ]

    rows = [["#", "Descrição", "Qtd", "Valor Unitário", "Total"]]
    for n, item in enumerate(inv.items, start=1):
        decimals = 4 if item.unit_price < 1 else 2
        rows.append([
            str(n), item.description, f"{item.quantity:.0f}",
            fmt_brl(item.unit_price, decimals), fmt_brl(item.line_total),
        ])
    table = Table(rows, colWidths=[0.8 * cm, 8.2 * cm, 1.8 * cm, 3.0 * cm, 3.2 * cm])
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f3b5c")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
    ]))
    story += [
        table,
        Spacer(1, 0.6 * cm),
        line("Subtotal dos itens", fmt_brl(inv.items_total)),
        Paragraph(f"<b>VALOR TOTAL: {fmt_brl(inv.total)}</b>", styles["Heading3"]),
        Paragraph("Documento sintético gerado para testes do Auditor de Compras IA.", styles["Italic"]),
    ]
    doc.build(story)


def generate(output_dir: Path = DEFAULT_OUTPUT, seed: int = 42) -> dict:
    output_dir = Path(output_dir)
    csv_invoices, pdf_invoices, anomalies = build_dataset(seed)

    csv_path = output_dir / "invoices.csv"
    write_csv(csv_invoices, csv_path)

    pdf_entries = []
    for inv in pdf_invoices:
        pdf_path = output_dir / "pdfs" / f"fatura_{inv.number}.pdf"
        write_pdf(inv, pdf_path)
        pdf_entries.append({
            "file": f"pdfs/{pdf_path.name}",
            "invoice_number": inv.number,
            "supplier_name": inv.supplier.name,
            "supplier_tax_id": inv.supplier.tax_id,
            "issue_date": inv.issue_date.isoformat(),
            "total_amount": str(inv.total),
            "items_count": len(inv.items),
        })

    ambiguous_entries = write_ambiguous_csv(output_dir / "invoices_ambiguas.csv")

    counts = {t: sum(1 for a in anomalies if a["type"] == t)
              for t in ("duplicate_charge", "price_increase", "total_mismatch")}
    manifest = {
        "seed": seed,
        "csv_file": "invoices.csv",
        "csv_invoices": len(csv_invoices),
        "csv_items": sum(len(i.items) for i in csv_invoices),
        "suppliers": [{"name": s.name, "tax_id": s.tax_id, "category": s.category} for s in SUPPLIERS],
        "rules": {
            "duplicate_charge": "mesmo fornecedor + mesmo valor total em janela de até 7 dias",
            "price_increase": "preço unitário > 20% acima da média histórica do item no fornecedor",
            "total_mismatch": "soma dos itens diferente do total da fatura (tolerância R$ 0,01)",
        },
        "expected_alert_counts": counts,
        "anomalies": anomalies,
        "pdf_invoices": pdf_entries,
        "ambiguous_csv_file": "invoices_ambiguas.csv",
        "ambiguous_invoices": ambiguous_entries,
        "notes": (
            "As faturas em PDF e as de invoices_ambiguas.csv não contêm anomalias; ingeri-las não "
            "altera a contagem de alertas. invoices_ambiguas.csv chega sem categoria (ou com "
            "'diversos'/'outros') e exercita a camada de IA/fallback."
        ),
    }
    (output_dir / "anomalies_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    manifest = generate(args.output, args.seed)
    print(f"Dataset gerado em {args.output}")
    print(f"  CSV: {manifest['csv_invoices']} faturas / {manifest['csv_items']} itens")
    print(f"  PDFs: {len(manifest['pdf_invoices'])}")
    print(f"  Faturas ambíguas (camada de IA): {len(manifest['ambiguous_invoices'])}")
    print(f"  Anomalias plantadas: {manifest['expected_alert_counts']}")


if __name__ == "__main__":
    main()
