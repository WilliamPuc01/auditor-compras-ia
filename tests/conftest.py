from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.database import get_db, init_db, make_engine
from app.main import app
from scripts.generate_sample_data import generate


@pytest.fixture(scope="session")
def sample_dir(tmp_path_factory) -> Path:
    """Dataset sintético gerado do zero (determinístico, seed 42) para os testes."""
    out = tmp_path_factory.mktemp("sample")
    generate(out, seed=42)
    return out


@pytest.fixture(scope="session")
def manifest(sample_dir) -> dict:
    return json.loads((sample_dir / "anomalies_manifest.json").read_text(encoding="utf-8"))


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture
def db(session_factory):
    session = session_factory()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch):
    """Nenhum teste chama a API real, mesmo que a máquina tenha ANTHROPIC_API_KEY."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def load_full_dataset(db, sample_dir: Path, manifest: dict, org: str = "org_a") -> None:
    """Ingere CSV + PDFs + faturas ambíguas e roda a auditoria SQL para o tenant."""
    from app.rules.sql_auditor import run_audit
    from app.services.ingestion import ingest_document

    paths = [sample_dir / "invoices.csv"]
    paths += [sample_dir / pdf["file"] for pdf in manifest["pdf_invoices"]]
    paths.append(sample_dir / manifest["ambiguous_csv_file"])
    for path in paths:
        ingest_document(db, org, path.name, path.read_bytes())
    run_audit(db, org)


@pytest.fixture
def loaded_db(db, sample_dir, manifest):
    load_full_dataset(db, sample_dir, manifest, "org_a")
    return db


@pytest.fixture
def client(session_factory):
    def _override():
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override
    yield TestClient(app)  # sem "with": não dispara o lifespan (não cria o banco padrão)
    app.dependency_overrides.clear()
