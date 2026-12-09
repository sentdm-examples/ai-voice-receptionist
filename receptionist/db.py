from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, create_engine, event, inspect, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from .models import Base

BUSY_TIMEOUT_MS = 5000
SCHEMA_LOCK_KEY = 7_340_112_021
SERVERLESS_POOL_SIZE = 2
SERVERLESS_OVERFLOW = 3
SERVERLESS_RECYCLE_SECONDS = 240
CONNECT_TIMEOUT_SECONDS = 10


def _is_memory(database: str | None) -> bool:
    return database in (None, "", ":memory:")


def _configure_sqlite(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def on_connect(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA synchronous = NORMAL")
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.close()

    @event.listens_for(engine, "begin")
    def on_begin(connection: Any) -> None:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def make_engine(url: str, *, serverless: bool = False) -> Engine:
    """Every engine hides the bound parameters, so a logged database error names the statement and never the phone
    numbers, names and descriptions in it."""
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        if not serverless:
            return create_engine(url, pool_pre_ping=True, hide_parameters=True)
        # A function instance may be frozen for minutes and thawed with dead sockets, so connections are few, tested
        # before use and recycled. Prepared statements are off because a transaction pooler such as the one in
        # front of Neon can hand the next statement to another backend.
        return create_engine(
            url,
            pool_pre_ping=True,
            hide_parameters=True,
            pool_size=SERVERLESS_POOL_SIZE,
            max_overflow=SERVERLESS_OVERFLOW,
            pool_recycle=SERVERLESS_RECYCLE_SECONDS,
            connect_args={"prepare_threshold": None, "connect_timeout": CONNECT_TIMEOUT_SECONDS},
        )

    if _is_memory(parsed.database):
        engine = create_engine(
            url, connect_args={"check_same_thread": False}, poolclass=StaticPool, hide_parameters=True
        )
    else:
        assert parsed.database is not None
        Path(parsed.database).expanduser().parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"check_same_thread": False}, hide_parameters=True)
    _configure_sqlite(engine)
    return engine


# Columns that a later version added to a table that an earlier version already made. `create_all` never alters a
# table, so each one is added here to a database that lacks it. Every definition is valid on SQLite and on Postgres.
ADDED_COLUMNS = (("work_orders", "text_phone", "VARCHAR(20) NOT NULL DEFAULT ''"),)


def _missing_columns(connection: Connection) -> list[tuple[str, str, str]]:
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    return [
        (table, column, definition)
        for table, column, definition in ADDED_COLUMNS
        if table in tables and column not in {found["name"] for found in inspector.get_columns(table)}
    ]


def _add_missing_columns(connection: Connection) -> None:
    for table, column, definition in _missing_columns(connection):
        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {definition}"))


def create_schema(connection: Connection) -> None:
    """Creates the missing tables and adds the missing columns. On Postgres, instances that start together take
    turns instead of racing.

    The lock is a transaction lock, so it works through a transaction pooler. A complete schema costs two catalog
    queries and no lock.
    """
    if connection.dialect.name != "postgresql":
        Base.metadata.create_all(connection)
        _add_missing_columns(connection)
        return
    if set(Base.metadata.tables) <= set(inspect(connection).get_table_names()) and not _missing_columns(connection):
        return
    connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK_KEY})
    Base.metadata.create_all(connection)
    _add_missing_columns(connection)


class Database:
    """The engine and the sessions. With `serverless`, the tables are made on first use and the pool stays small."""

    def __init__(self, url: str, *, serverless: bool = False) -> None:
        self.engine = make_engine(url, serverless=serverless)
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        self._ready = False
        self._lock = threading.Lock()
        if not serverless:
            self.ensure_schema()

    def ensure_schema(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            with self.engine.begin() as connection:
                create_schema(connection)
            self._ready = True

    @contextmanager
    def session(self) -> Iterator[Session]:
        self.ensure_schema()
        with self.factory() as session:
            yield session

    def dispose(self) -> None:
        self.engine.dispose()
