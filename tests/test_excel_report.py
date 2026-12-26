"""Relatório Excel: 3 abas, KPIs corretos, cabeçalho em negrito, largura automática e formato BRL."""

from __future__ import annotations

import io
from decimal import Decimal

import pytest
from openpyxl import load_workbook
from sqlalchemy import func, select

from app.ai.classifier import classify_pending
from app.exporters.excel_report import BRL_FORMAT, build_excel_report
from app.models import AuditAlert, Invoice
from tests.fakes import FakeLLM


def _kpis(ws) -> dict[str, object]:
    out = {}
    for row in ws.iter_rows(min_row=5, max_col=2, values_only=True):
        if row[0] is None:
            break
        out[row[0]] = row[1]
    return out


def _headers(ws) -> list[str]:
    return [c.value for c in ws[1]]


@pytest.fixture
def workbook(loaded_db):
    classify_pending(loaded_db, "org_a", llm=None)
    return load_workbook(io.BytesIO(build_excel_report(loaded_db, "org_a")))


def test_workbook_has_three_sheets_with_expected_columns(workbook):
    assert workbook.sheetnames == ["Resumo", "Faturas", "Alertas"]
    assert _headers(workbook["Faturas"])[:7] == [
        "Fatura", "Fornecedor", "CNPJ", "Data", "Categoria", "Origem da categoria", "Valor"
    ]
    assert "Status" in _headers(workbook["Faturas"])
    assert _headers(workbook["Alertas"]) == [
        "Tipo", "Severidade", "Fornecedor", "Fatura", "Data", "Economia potencial", "Explicação"
    ]


def test_summary_kpis_match_database(workbook, loaded_db):
    kpis = _kpis(workbook["Resumo"])
    total_spend = loaded_db.scalar(select(func.sum(Invoice.total_amount)))
    savings = loaded_db.scalar(select(func.sum(AuditAlert.potential_savings)))

    assert Decimal(str(kpis["Total faturado"])).quantize(Decimal("0.01")) == Decimal(str(total_spend))
    assert kpis["Total de alertas"] == 12
    assert Decimal(str(kpis["Economia potencial estimada"])).quantize(Decimal("0.01")) == Decimal(str(savings))
    assert kpis["% resolvido sem custo de IA"] == 1.0  # sem API key: zero tokens
    assert kpis["Faturas"] == 59
    assert kpis["Classificadas por fallback de regras"] == 5
    assert kpis["Requerem revisão humana"] == 1


def test_sheets_list_all_invoices_and_alerts(workbook):
    faturas = workbook["Faturas"]
    alertas = workbook["Alertas"]
    assert faturas.max_row - 1 == 59
    assert alertas.max_row - 1 == 12

    rows = {r[0]: r for r in faturas.iter_rows(min_row=2, values_only=True)}
    headers = _headers(faturas)
    status = headers.index("Status")
    origem = headers.index("Origem da categoria")
    assert rows["GHZ-2026-0001"][status] == "Revisão humana"
    assert rows["TNV-2026-0100"][origem] == "Histórico do fornecedor (SQL)"
    assert rows["TNV-2026-0100"][headers.index("Categoria")] == "hardware"
    assert sum(1 for r in rows.values() if str(r[status]).startswith("Com alerta")) == 12

    severities = [r[1] for r in alertas.iter_rows(min_row=2, values_only=True)]
    order = {"Alta": 0, "Média": 1, "Baixa": 2}
    assert severities == sorted(severities, key=order.__getitem__)
    assert all(r[6] for r in alertas.iter_rows(min_row=2, values_only=True))  # explicação preenchida


def test_formatting_bold_header_autowidth_and_brl(workbook):
    for name in ("Faturas", "Alertas"):
        ws = workbook[name]
        assert all(cell.font.bold for cell in ws[1])
        assert ws.freeze_panes == "A2"
        for letter in ("A", "B"):
            assert ws.column_dimensions[letter].width and ws.column_dimensions[letter].width > 8

    faturas = workbook["Faturas"]
    valor_col = _headers(faturas).index("Valor") + 1
    assert all(faturas.cell(row=r, column=valor_col).number_format == BRL_FORMAT for r in range(2, faturas.max_row + 1))
    assert faturas.cell(row=2, column=4).number_format == "DD/MM/YYYY"
    assert workbook["Alertas"].cell(row=2, column=6).number_format == BRL_FORMAT

    resumo = workbook["Resumo"]
    assert resumo["A4"].font.bold and resumo["B4"].font.bold
    assert resumo["B5"].number_format == BRL_FORMAT  # Total faturado


def test_llm_tokens_reduce_no_cost_kpi(loaded_db):
    classify_pending(loaded_db, "org_a", FakeLLM())
    wb = load_workbook(io.BytesIO(build_excel_report(loaded_db, "org_a")))
    kpis = _kpis(wb["Resumo"])
    assert kpis["% resolvido sem custo de IA"] == pytest.approx(54 / 59)
    assert kpis["Classificadas por IA (LLM)"] == 5
    assert kpis["Tokens consumidos (prompt + completion)"] == 5 * (120 + 45)


def test_export_excel_endpoint(client, sample_dir):
    with (sample_dir / "invoices.csv").open("rb") as fh:
        client.post("/upload", files={"file": ("invoices.csv", fh)}, data={"organization_id": "org_a"})
    client.post("/audit", json={"organization_id": "org_a"})

    resp = client.get("/export/excel", params={"organization_id": "org_a"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "auditoria_compras_org_a.xlsx" in resp.headers["content-disposition"]
    wb = load_workbook(io.BytesIO(resp.content))
    assert wb["Faturas"].max_row - 1 == 50
    assert wb["Alertas"].max_row - 1 == 12

    empty = load_workbook(io.BytesIO(client.get("/export/excel", params={"organization_id": "org_b"}).content))
    assert empty["Faturas"].max_row == 1 and _kpis(empty["Resumo"])["Total de alertas"] == 0

    assert client.get("/export/excel", params={"organization_id": "org b!"}).status_code == 422
