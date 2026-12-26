"""Views do Power BI: criação idempotente, números consistentes com as tabelas e exportação CSV."""

from __future__ import annotations

import csv
from decimal import Decimal

import pytest
from sqlalchemy import func, inspect, select, text

from app.ai.classifier import classify_pending
from app.exporters.powerbi import (
    POWERBI_VIEWS,
    VIEWS_SQL_PATH,
    apply_views,
    export_views_to_csv,
    split_sql_statements,
)
from app.models import AuditAlert, Invoice
from tests.conftest import load_full_dataset
from tests.fakes import FakeLLM


def _rows(engine, view, org="org_a"):
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(text(f"SELECT * FROM {view} WHERE organization_id = :o"), {"o": org}).mappings()]


def _read_csv(path, delimiter, as_dict=False):
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    reader = csv.DictReader(lines, delimiter=delimiter) if as_dict else csv.reader(lines, delimiter=delimiter)
    return list(reader)


@pytest.fixture
def pipeline(engine, loaded_db):
    classify_pending(loaded_db, "org_a", llm=None)
    apply_views(engine)
    return engine


def test_views_sql_has_three_create_view_statements():
    statements = split_sql_statements(VIEWS_SQL_PATH.read_text(encoding="utf-8"))
    created = [s.split()[2] for s in statements if s.upper().startswith("CREATE VIEW")]
    assert created == list(POWERBI_VIEWS)


def test_apply_views_is_idempotent(engine):
    apply_views(engine)
    apply_views(engine)
    assert set(POWERBI_VIEWS) <= set(inspect(engine).get_view_names())


def test_vw_gasto_por_fornecedor(pipeline, loaded_db):
    rows = _rows(pipeline, "vw_gasto_por_fornecedor")
    assert len(rows) == 12
    total = loaded_db.scalar(select(func.sum(Invoice.total_amount)).where(Invoice.organization_id == "org_a"))
    assert Decimal(str(sum(r["total_faturado"] for r in rows))).quantize(Decimal("0.01")) == Decimal(str(total))
    assert sum(r["qtd_faturas"] for r in rows) == 59
    assert sum(r["qtd_alertas"] for r in rows) == 12
    technova = next(r for r in rows if r["fornecedor"] == "TechNova Hardware Ltda")
    assert technova["categoria"] == "hardware" and technova["qtd_faturas"] == 10
    horizonte = next(r for r in rows if r["fornecedor"].startswith("Grupo Horizonte"))
    assert horizonte["categoria"] == "outros" and horizonte["qtd_alertas"] == 0


def test_vw_alertas_economia(pipeline, loaded_db):
    rows = _rows(pipeline, "vw_alertas_economia")
    assert len(rows) == 12
    savings = loaded_db.scalar(select(func.sum(AuditAlert.potential_savings)))
    assert round(sum(r["economia_potencial"] for r in rows), 2) == pytest.approx(float(savings))
    assert {r["tipo_alerta"] for r in rows} == {"duplicate_charge", "price_increase", "total_mismatch"}
    assert all(r["explicacao"] and r["fornecedor"] for r in rows)
    assert {r["severidade_ordem"] for r in rows} <= {1, 2, 3}


def test_vw_eficiencia_ia_without_llm(pipeline):
    (row,) = _rows(pipeline, "vw_eficiencia_ia")
    assert row["total_faturas"] == 59
    assert (row["resolvidas_sql"], row["resolvidas_ia_llm"], row["resolvidas_fallback"], row["pendentes"]) == (54, 0, 5, 0)
    assert row["pct_resolvido_sql"] == pytest.approx(91.53)
    assert row["pct_resolvido_sql"] + row["pct_resolvido_ia_llm"] + row["pct_resolvido_fallback"] + row["pct_pendente"] \
        == pytest.approx(100, abs=0.05)
    assert row["execucoes_ia"] == 5 and row["chamadas_llm"] == 0 and row["pct_fallback"] == 100
    assert row["revisao_humana"] == 1
    assert row["latencia_media_ms"] >= 0


def test_vw_eficiencia_ia_with_llm_and_pending(engine, db, sample_dir, manifest):
    load_full_dataset(db, sample_dir, manifest, "org_b")
    apply_views(engine)
    (pending,) = _rows(engine, "vw_eficiencia_ia", "org_b")
    assert pending["pendentes"] == 6 and pending["execucoes_ia"] == 0  # antes do /classify
    assert pending["resolvidas_sql"] == 53

    classify_pending(db, "org_b", FakeLLM(prompt_tokens=200, completion_tokens=50))
    (row,) = _rows(engine, "vw_eficiencia_ia", "org_b")
    # TechNova sai pelo histórico SQL do fornecedor; as outras 5 pelo LLM.
    assert (row["resolvidas_sql"], row["resolvidas_ia_llm"], row["pendentes"]) == (54, 5, 0)
    assert row["chamadas_llm"] == 5 and row["pct_fallback"] == 0
    assert (row["prompt_tokens"], row["completion_tokens"]) == (1000, 250)
    assert row["pct_resolvido_ia_llm"] == pytest.approx(8.47)


def test_export_csvs_for_powerbi(pipeline, tmp_path):
    files = export_views_to_csv(pipeline, tmp_path, organization_id="org_a")
    assert set(files) == set(POWERBI_VIEWS)
    for view, path in files.items():
        raw = path.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf")  # BOM: acentos corretos no Power BI/Excel
        rows = _read_csv(path, ";")
        assert rows[0][0] == "organization_id"
        assert len(rows) > 1 and all(r[0] == "org_a" for r in rows[1:])

    eff = _read_csv(files["vw_eficiencia_ia"], ";", as_dict=True)
    assert eff[0]["pct_resolvido_sql"] == "91,53"  # decimal pt-BR

    us = export_views_to_csv(pipeline, tmp_path / "us", organization_id="org_a", csv_format="us")
    eff_us = _read_csv(us["vw_eficiencia_ia"], ",", as_dict=True)
    assert eff_us[0]["pct_resolvido_sql"] == "91.53"
