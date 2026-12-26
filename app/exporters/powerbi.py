"""Aplica as views de sql/views_powerbi.sql e exporta cada uma para CSV (Power BI Desktop)."""

from __future__ import annotations

import csv
from decimal import Decimal
from pathlib import Path

from sqlalchemy import Engine, text

ROOT = Path(__file__).resolve().parents[2]
VIEWS_SQL_PATH = ROOT / "sql" / "views_powerbi.sql"
POWERBI_VIEWS = ("vw_gasto_por_fornecedor", "vw_alertas_economia", "vw_eficiencia_ia")

# pt-BR: ";" como separador e "," como decimal (padrão do Power BI/Excel em Windows pt-BR).
# us:    "," como separador e "." como decimal.
CSV_FORMATS = {"br": (";", ","), "us": (",", ".")}


def split_sql_statements(sql: str) -> list[str]:
    """Remove comentários de linha (--) e separa por ';'. O arquivo não tem ';' dentro de strings."""
    lines = [line.split("--", 1)[0] if "--" in line else line for line in sql.splitlines()]
    return [stmt.strip() for stmt in "\n".join(lines).split(";") if stmt.strip()]


def apply_views(engine: Engine, sql_path: Path = VIEWS_SQL_PATH) -> list[str]:
    statements = split_sql_statements(sql_path.read_text(encoding="utf-8"))
    with engine.begin() as conn:
        for stmt in statements:
            conn.execute(text(stmt))
    return list(POWERBI_VIEWS)


def _fmt(value, decimal_sep: str):
    if value is None:
        return ""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (float, Decimal)):  # as views já arredondam (ROUND ... 2)
        return str(value).replace(".", decimal_sep)
    return value


def export_views_to_csv(
    engine: Engine,
    output_dir: Path,
    organization_id: str | None = None,
    csv_format: str = "br",
) -> dict[str, Path]:
    """Exporta as 3 views para output_dir/<view>.csv (UTF-8 com BOM). Retorna {view: caminho}."""
    delimiter, decimal_sep = CSV_FORMATS[csv_format]
    output_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    with engine.connect() as conn:
        for view in POWERBI_VIEWS:
            query = f"SELECT * FROM {view}"  # nomes fixos (whitelist), sem input do usuário
            params = {}
            if organization_id:
                query += " WHERE organization_id = :org"
                params["org"] = organization_id
            query += " ORDER BY 1, 2"
            result = conn.execute(text(query), params)
            path = output_dir / f"{view}.csv"
            with path.open("w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.writer(fh, delimiter=delimiter)
                writer.writerow(result.keys())
                for row in result:
                    writer.writerow([_fmt(v, decimal_sep) for v in row])
            written[view] = path
    return written
