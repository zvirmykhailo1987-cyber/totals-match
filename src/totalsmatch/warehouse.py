# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""One small interface over DuckDB (a file) and PostgreSQL. Money columns are DECIMAL(18,2) and come back
as ``Decimal``; raw columns are the canonical text exactly as loaded.

    duckdb:///path/to/file.duckdb      postgresql://user:password@host:port/db
"""

from __future__ import annotations

import csv
import io
import os
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from totalsmatch.sources import SOURCES


def _raw_ddl(source: str) -> str:
    cols = ", ".join(f"{c.name} TEXT" for c in SOURCES[source].cols)
    return (
        f"CREATE TABLE IF NOT EXISTS raw.{source} (natural_key TEXT NOT NULL, version BIGINT NOT NULL, row_hash TEXT NOT NULL, "
        f"batch_id TEXT NOT NULL, loaded_at TIMESTAMP NOT NULL, is_late BOOLEAN NOT NULL, {cols}, "
        "PRIMARY KEY (natural_key, version))"
    )


DDL = [
    "CREATE SCHEMA IF NOT EXISTS raw",
    "CREATE SCHEMA IF NOT EXISTS ctl",
    "CREATE SCHEMA IF NOT EXISTS rec",
    *[_raw_ddl(s) for s in SOURCES],
    """CREATE TABLE IF NOT EXISTS ctl.batches (batch_id TEXT PRIMARY KEY, run_id TEXT, source TEXT NOT NULL,
       origin TEXT NOT NULL, file_hash TEXT, loaded_at TIMESTAMP NOT NULL, rows_read BIGINT, rows_new BIGINT,
       rows_changed BIGINT, rows_unchanged BIGINT, rows_rejected BIGINT, rows_late BIGINT, control_total TEXT,
       status TEXT NOT NULL, seq BIGINT)""",
    """CREATE TABLE IF NOT EXISTS ctl.rejects (batch_id TEXT NOT NULL, source TEXT NOT NULL, row_number BIGINT NOT NULL,
       reason TEXT NOT NULL, raw TEXT, natural_key TEXT, resolved TEXT)""",
    """CREATE TABLE IF NOT EXISTS ctl.schema_events (batch_id TEXT NOT NULL, source TEXT NOT NULL, event TEXT NOT NULL,
       seen_at TIMESTAMP NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS ctl.state (name TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TIMESTAMP NOT NULL)",
    """CREATE TABLE IF NOT EXISTS ctl.runs (run_id TEXT PRIMARY KEY, started_at TIMESTAMP NOT NULL, finished_at TIMESTAMP,
       stage TEXT NOT NULL, status TEXT NOT NULL, note TEXT, seconds DECIMAL(12,2))""",
    """CREATE TABLE IF NOT EXISTS rec.items (leg TEXT NOT NULL, side TEXT NOT NULL, item_id TEXT NOT NULL,
       kind TEXT NOT NULL, day DATE NOT NULL, currency TEXT NOT NULL, amount DECIMAL(18,2) NOT NULL,
       base DECIMAL(18,2) NOT NULL, open_amount DECIMAL(18,2) NOT NULL, open_base DECIMAL(18,2) NOT NULL,
       status TEXT NOT NULL, ref TEXT, party TEXT, sender TEXT, description TEXT, PRIMARY KEY (leg, item_id))""",
    """CREATE TABLE IF NOT EXISTS rec.matches (match_key TEXT PRIMARY KEY, leg TEXT NOT NULL, kind TEXT NOT NULL,
       status TEXT NOT NULL, base DECIMAL(18,2) NOT NULL, why TEXT NOT NULL, about TEXT, confirmed_by TEXT)""",
    """CREATE TABLE IF NOT EXISTS rec.allocations (match_key TEXT NOT NULL, leg TEXT NOT NULL, side TEXT NOT NULL,
       item_id TEXT NOT NULL, currency TEXT NOT NULL, amount DECIMAL(18,2) NOT NULL, base DECIMAL(18,2) NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS rec.components (match_key TEXT NOT NULL, leg TEXT NOT NULL, kind TEXT NOT NULL,
       currency TEXT NOT NULL, amount DECIMAL(18,2) NOT NULL, base DECIMAL(18,2) NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS rec.excluded (source TEXT NOT NULL, item_key TEXT NOT NULL, currency TEXT NOT NULL,
       amount DECIMAL(18,2) NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS rec.questions (ask_key TEXT PRIMARY KEY, leg TEXT NOT NULL, item_id TEXT NOT NULL,
       reason TEXT NOT NULL, question TEXT NOT NULL, answers BIGINT NOT NULL, base DECIMAL(18,2) NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS rec.alerts (alert_id TEXT PRIMARY KEY, kind TEXT NOT NULL, severity TEXT NOT NULL,
       title TEXT NOT NULL, cost DECIMAL(18,2) NOT NULL, cost_means TEXT NOT NULL, day DATE, items TEXT)""",
]

#: columns that warehouses from before them lack
UPGRADES = [
    "ALTER TABLE ctl.batches ADD COLUMN IF NOT EXISTS seq BIGINT",  # the order of the batches; clocks have seconds
    "ALTER TABLE ctl.rejects ADD COLUMN IF NOT EXISTS natural_key TEXT",
    "ALTER TABLE ctl.rejects ADD COLUMN IF NOT EXISTS resolved TEXT",
]


class Warehouse(Protocol):
    url: str
    dialect: str

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]: ...
    def execute(self, sql: str, params: Sequence[Any] = ()) -> None: ...
    def bulk(self, table: str, columns: Sequence[str], rows: Iterable[Sequence[Any]]) -> int: ...
    @contextmanager
    def transaction(self) -> Iterator[None]: ...
    def close(self) -> None: ...


def _csv(rows: Iterable[Sequence[Any]], out: Any) -> int:
    """Every value in quotes, NULL as nothing at all: no text a file can hold means NULL."""
    w = csv.writer(out, lineterminator="\n", quoting=csv.QUOTE_NOTNULL)
    n = 0
    for r in rows:
        w.writerow([None if v is None else ("true" if v is True else "false" if v is False else str(v)) for v in r])
        n += 1
    return n


class DuckWarehouse:
    dialect = "duckdb"

    def __init__(self, path: Path, read_only: bool = False) -> None:
        import duckdb

        self.url = f"duckdb:///{path.as_posix()}"
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.con = duckdb.connect(str(path), read_only=read_only)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        return list(self.con.execute(sql, list(params)).fetchall())

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self.con.execute(sql, list(params))

    def bulk(self, table: str, columns: Sequence[str], rows: Iterable[Sequence[Any]]) -> int:
        fd, name = tempfile.mkstemp(suffix=".csv", prefix="tm-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                n = _csv(rows, f)
            if n:
                self.con.execute(
                    f"COPY {table} ({', '.join(columns)}) FROM '{Path(name).as_posix()}' "
                    "(FORMAT csv, HEADER false, NULLSTR '', ALLOW_QUOTED_NULLS false, QUOTE '\"', ESCAPE '\"', "
                    "DELIMITER ',', AUTO_DETECT false, NEW_LINE '\\n')"
                )
        finally:
            os.unlink(name)
        return n

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.con.execute("BEGIN")
        try:
            yield
        except BaseException:
            self.con.execute("ROLLBACK")
            raise
        self.con.execute("COMMIT")

    def close(self) -> None:
        self.con.close()


class PgWarehouse:
    dialect = "postgres"

    def __init__(self, url: str) -> None:
        import psycopg

        self.url = url
        self.con = psycopg.connect(url, autocommit=True)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        return list(self.con.execute(sql.replace("?", "%s").encode(), list(params)).fetchall())

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self.con.execute(sql.replace("?", "%s").encode(), list(params))

    def bulk(self, table: str, columns: Sequence[str], rows: Iterable[Sequence[Any]]) -> int:
        buf = io.StringIO()
        n = _csv(rows, buf)
        stmt = f"COPY {table} ({', '.join(columns)}) FROM STDIN (FORMAT csv, NULL '')"
        with self.con.cursor() as cur, cur.copy(stmt.encode()) as copy:
            copy.write(buf.getvalue())
        return n

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self.con.transaction():
            yield

    def close(self) -> None:
        self.con.close()


def connect(url: str, read_only: bool = False) -> DuckWarehouse | PgWarehouse:
    if url.startswith("duckdb:///"):
        return DuckWarehouse(Path(url.removeprefix("duckdb:///")), read_only)
    if url.startswith(("postgresql://", "postgres://")):
        return PgWarehouse(url)
    raise ValueError("the warehouse URL must start with duckdb:/// or postgresql://")


def prepare(wh: DuckWarehouse | PgWarehouse) -> None:
    for stmt in (*DDL, *UPGRADES):
        wh.execute(stmt)
