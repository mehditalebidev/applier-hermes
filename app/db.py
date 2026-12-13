"""Database engine and session helpers."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, Optional

from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select

from app import config
from app.models import KV

_engine = None


def engine():
    global _engine
    if _engine is None:
        config.ensure_dirs()
        _engine = create_engine(
            f"sqlite:///{config.DB_PATH}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(_engine, "connect")
        def _pragmas(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        SQLModel.metadata.create_all(_engine)
    return _engine


def reset_engine(url: Optional[str] = None) -> None:
    """For tests: use another database."""
    global _engine
    from sqlalchemy.pool import StaticPool

    url = url or "sqlite://"
    extra = {"poolclass": StaticPool} if url in ("sqlite://", "sqlite:///:memory:") else {}
    _engine = create_engine(url, connect_args={"check_same_thread": False}, **extra)  # one shared in-memory DB
    SQLModel.metadata.create_all(_engine)


@contextmanager
def session() -> Iterator[Session]:
    with Session(engine(), expire_on_commit=False) as s:
        yield s


def kv_get(key: str, default: Optional[str] = None) -> Optional[str]:
    with session() as s:
        row = s.get(KV, key)
        return row.value if row else default


def kv_set(key: str, value: str) -> None:
    with session() as s:
        row = s.get(KV, key) or KV(key=key, value=value)
        row.value = value
        s.add(row)
        s.commit()


__all__ = ["engine", "session", "kv_get", "kv_set", "select", "reset_engine"]
