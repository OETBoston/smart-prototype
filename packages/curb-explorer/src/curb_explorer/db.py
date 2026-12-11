"""Read-only database access."""

from __future__ import annotations

from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL

from .settings import Settings


@lru_cache(maxsize=8)
def get_engine(settings: Settings, dbname: str) -> Engine:
    if not settings.db_user or not settings.db_password:
        raise RuntimeError("DB_USER and DB_PASSWORD must be set (see env_template).")
    query = {"sslmode": settings.db_sslmode} if settings.db_sslmode else {}
    url = URL.create(
        "postgresql+psycopg2",
        username=settings.db_user,
        password=settings.db_password,
        host=settings.db_host,
        port=settings.db_port,
        database=dbname,
        query=query,
    )
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=4,
        # The explorer never writes; make the server enforce that.
        connect_args={"options": "-c default_transaction_read_only=on"},
    )
