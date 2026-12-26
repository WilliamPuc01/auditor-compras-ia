"""Aplica as views de sql/views_powerbi.sql e exporta os 3 CSVs para o Power BI Desktop.

Uso:
    python scripts/export_powerbi_csvs.py                       # usa DATABASE_URL (.env)
    python scripts/export_powerbi_csvs.py --organization-id demo
    python scripts/export_powerbi_csvs.py --database-url sqlite:///./outro.db --formato us

Saída (padrão data/powerbi/):
    vw_gasto_por_fornecedor.csv, vw_alertas_economia.csv, vw_eficiencia_ia.csv
    (UTF-8 com BOM; formato "br" = separador ";" e decimal ",")

Para popular um banco de demonstração do zero, rode antes: python scripts/run_demo.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.database import DATABASE_URL, init_db, make_engine  # noqa: E402
from app.exporters.powerbi import CSV_FORMATS, apply_views, export_views_to_csv  # noqa: E402

DEFAULT_OUTPUT = ROOT / "data" / "powerbi"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=DATABASE_URL)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--organization-id", default=None, help="filtra um tenant (padrão: todos)")
    parser.add_argument("--formato", choices=sorted(CSV_FORMATS), default="br")
    args = parser.parse_args()

    engine = make_engine(args.database_url)
    init_db(engine)  # garante as tabelas base antes de criar as views
    apply_views(engine)
    files = export_views_to_csv(engine, args.output, args.organization_id, args.formato)
    engine.dispose()

    print(f"Views aplicadas e CSVs exportados em {args.output}:")
    for view, path in files.items():
        rows = max(0, len(path.read_text(encoding="utf-8-sig").splitlines()) - 1)
        print(f"  {view:<26} {rows:>4} linha(s)  -> {path.name}")


if __name__ == "__main__":
    main()
