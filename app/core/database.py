from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import Session, sessionmaker

from .settings import Settings, get_settings

_pool_lock = threading.Lock()
_firebird_engine: Engine | None = None


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


@lru_cache
def get_metastore_engine() -> Engine:
    settings = get_settings()
    settings.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        _sqlite_url(settings.sqlite_path),
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute(f"PRAGMA busy_timeout={settings.sqlite_busy_timeout_ms}")
        cursor.close()

    return engine


def get_session() -> Session:
    factory = sessionmaker(bind=get_metastore_engine(), expire_on_commit=False)
    return factory()


@contextmanager
def get_db_connection() -> Iterator[sqlite3.Connection]:
    settings = get_settings()
    settings.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        settings.sqlite_path,
        timeout=settings.sqlite_busy_timeout_ms / 1000,
        check_same_thread=False,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={settings.sqlite_busy_timeout_ms}")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        yield conn
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_firebird_engine() -> Engine:
    global _firebird_engine
    # Concurrent cache misses must not construct independent connection pools.
    with _pool_lock:
        if _firebird_engine is None:
            _firebird_engine = create_firebird_engine(get_settings())
        return _firebird_engine


def create_firebird_engine(settings: Settings) -> Engine:
    if not settings.firebird_configured:
        raise RuntimeError("Conexao Firebird nao configurada")
    url = URL.create(
        drivername="firebird+firebird",
        username=settings.firebird_user,
        password=settings.firebird_password,
        host=settings.firebird_host,
        port=settings.firebird_port,
        database=settings.firebird_db_path,
        query={"charset": settings.firebird_charset},
    )
    engine = create_engine(
        url,
        pool_size=settings.firebird_pool_size,
        max_overflow=settings.firebird_max_overflow,
        pool_timeout=2,
        pool_pre_ping=True,
        echo=False,
        hide_parameters=True,
    )

    def safe_terminate(dbapi_connection) -> None:
        terminate = getattr(dbapi_connection, "terminate", None)
        if callable(terminate):
            terminate()
        else:
            dbapi_connection.close()

    def ping(dbapi_connection) -> bool:
        # The default SELECT-based ping opens an implicit SNAPSHOT transaction.
        dbapi_connection.ping()
        return True

    engine.dialect.do_ping = ping  # type: ignore[method-assign]
    engine.dialect.do_terminate = safe_terminate  # type: ignore[method-assign]
    return engine


def dispose_engines() -> None:
    global _firebird_engine
    if get_metastore_engine.cache_info().currsize:
        get_metastore_engine().dispose()
    with _pool_lock:
        engine, _firebird_engine = _firebird_engine, None
    if engine is not None:
        engine.dispose()
