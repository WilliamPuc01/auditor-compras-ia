"""Pipeline completo de demonstração, do zero, num SQLite isolado.

    1. ingere data/sample (CSV + PDFs + faturas ambíguas) para o tenant "demo"
    2. roda as regras SQL determinísticas (/audit)
    3. roda a camada de IA só nas faturas ambíguas (/classify)
       - sem ANTHROPIC_API_KEY (ou com --sem-llm): 100% fallback determinístico, custo zero
    4. gera o Excel (data/exports/auditoria_compras_demo.xlsx)
    5. aplica as views e exporta os CSVs do Power BI (data/powerbi/)

Uso:
    python scripts/run_demo.py [--sem-llm] [--organization-id demo]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.ai.classifier import classify_pending, get_default_llm_client  # noqa: E402
from app.database import init_db, make_engine  # noqa: E402
from app.exporters.excel_report import build_excel_report, compute_kpis  # noqa: E402
from app.exporters.powerbi import apply_views, export_views_to_csv  # noqa: E402
from app.rules.sql_auditor import run_audit  # noqa: E402
from app.services.ingestion import ingest_document  # noqa: E402

SAMPLE_DIR = ROOT / "data" / "sample"
DEMO_DB = ROOT / "data" / "demo" / "auditor_demo.db"
EXPORTS_DIR = ROOT / "data" / "exports"
POWERBI_DIR = ROOT / "data" / "powerbi"


def _brl(value) -> str:
    s = f"{float(value):,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--organization-id", default="demo")
    parser.add_argument("--sem-llm", action="store_true", help="força o fallback determinístico")
    args = parser.parse_args()
    org = args.organization_id

    if not (SAMPLE_DIR / "invoices_ambiguas.csv").exists():
        sys.exit("Dataset ausente: rode antes  python scripts/generate_sample_data.py")

    DEMO_DB.parent.mkdir(parents=True, exist_ok=True)
    if DEMO_DB.exists():
        DEMO_DB.unlink()
    engine = make_engine(f"sqlite:///{DEMO_DB.as_posix()}")
    init_db(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()

    files = [SAMPLE_DIR / "invoices.csv", *sorted((SAMPLE_DIR / "pdfs").glob("*.pdf")),
             SAMPLE_DIR / "invoices_ambiguas.csv"]
    for path in files:
        ingest_document(db, org, path.name, path.read_bytes())

    audit = run_audit(db, org)
    llm = None if args.sem_llm else get_default_llm_client()
    run = classify_pending(db, org, llm)

    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
    xlsx_path = EXPORTS_DIR / f"auditoria_compras_{org}.xlsx"
    xlsx_path.write_bytes(build_excel_report(db, org))

    apply_views(engine)
    csvs = export_views_to_csv(engine, POWERBI_DIR, organization_id=org)
    k = compute_kpis(db, org)
    db.close()
    engine.dispose()

    print(f"Banco de demonstração: {DEMO_DB.relative_to(ROOT)}  (tenant '{org}')")
    print(f"Faturas: {k.invoices} | Fornecedores: {k.suppliers} | Total faturado: {_brl(k.total_spend)}")
    print(f"Alertas SQL: {audit.total_alerts} {audit.alerts_by_type}")
    print(f"Economia potencial: {_brl(k.total_potential_savings)} ({k.savings_pct_of_spend:.2%} do gasto)")
    print(
        f"Camada de IA: {run.candidates} candidatas | histórico SQL {run.resolved_by_sql_history} | "
        f"LLM {run.resolved_by_llm} | fallback {run.resolved_by_fallback} | revisão humana {run.needs_human_review} | "
        f"chamadas LLM {run.llm_calls} | tokens {run.prompt_tokens + run.completion_tokens}"
    )
    print(f"% resolvido sem custo de IA: {k.resolved_without_ai_cost_pct:.2%} | latência média IA: {k.avg_latency_ms} ms")
    print(f"Excel: {xlsx_path.relative_to(ROOT)}")
    for view, path in csvs.items():
        print(f"CSV Power BI: {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
