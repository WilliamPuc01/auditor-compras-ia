"""Engine SQLAlchemy, SessionLocal e utilitários de sessão.

SQLite é o padrão em desenvolvimento; qualquer URL compatível com SQLAlchemy
(ex.: PostgreSQL) pode ser usada via variável de ambiente DATABASE_URL.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./auditor_compras.db")
SQL_ECHO = os.getenv("SQL_ECHO", "false").lower() == "true"


class Base(DeclarativeBase):
    """Base declarativa de todos os modelos ORM."""


def make_engine(url: str, echo: bool = False) -> Engine:
    """Cria um engine; em SQLite habilita FKs e uso multi-thread (FastAPI)."""
    connect_args: dict = {}
    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False

    engine = create_engine(url, echo=echo, connect_args=connect_args, pool_pre_ping=True)

    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def _enable_sqlite_fks(dbapi_connection, _record):  # pragma: no cover - trivial
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


engine = make_engine(DATABASE_URL, echo=SQL_ECHO)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(bind: Engine | None = None) -> None:
    """Cria as tabelas (v1 sem migrations; Alembic entra numa versão futura)."""
    from app import models  # noqa: F401  (registra os modelos no metadata)

    Base.metadata.create_all(bind=bind or engine)


def get_db() -> Iterator[Session]:
    """Dependência FastAPI: abre e fecha uma sessão por request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
