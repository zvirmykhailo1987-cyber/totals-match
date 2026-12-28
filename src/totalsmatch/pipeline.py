# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""One run: load, build the staging models, match, build the marts, write the report. Scheduled or by hand.

Every stage can be repeated, so a run that died is finished by the next one: loads are idempotent, dbt
rebuilds its tables, the match result is replaced in one transaction, files are written beside and
renamed. Only one run at a time holds the lock.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess  # nosec B404 - runs dbt of this interpreter with fixed arguments
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from totalsmatch import alerts as alerts_
from totalsmatch.apiclient import ApiClient
from totalsmatch.audit import AuditLog, LogBroken
from totalsmatch.engine import Result
from totalsmatch.ledger import LEGS
from totalsmatch.load import (
    BatchResult,
    Wh,
    fault,
    get_state,
    latest_rows,
    load_api,
    load_inbox,
    now,
    outstanding,
    reject_id,
    set_state,
)
from totalsmatch.paths import HOME
from totalsmatch.service import Books
from totalsmatch.sources import Parsed
from totalsmatch.warehouse import connect, prepare
from totalsmatch.world import Settings, settings_json


class Busy(RuntimeError):
    """Another run holds the lock."""


class DbtFailed(RuntimeError):
    pass


@dataclass
class Run:
    run_id: str
    status: str = "ok"
    stage: str = ""
    note: str = ""
    seconds: float = 0.0
    stages: dict[str, float] = field(default_factory=dict)
    loads: list[BatchResult] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)
    outside: dict[str, Any] = field(default_factory=lambda: {"refused": [], "rejected": []})

    @property
    def needs_a_look(self) -> bool:
        """Money the numbers do not hold: a file or a row that could not be read, or amounts without a rate."""
        return bool(self.outside["refused"] or self.outside["rejected"] or self.summary.get("excluded"))


@contextmanager
def lock(path: Path, until: float = 0.0) -> Iterator[None]:
    """A lock the operating system holds on an open file. It is gone when its owner is, however he went; while he
    lives nobody takes it over. The file stays, and what is in it does not matter."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as f:
        while not _grab(f.fileno()):
            if time.monotonic() >= until:
                raise Busy(f"another run holds {path.name}")
            time.sleep(0.1)
        yield


def _grab(fd: int) -> bool:
    try:
        if sys.platform == "win32":  # mypy follows sys.platform, not os.name
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined,unused-ignore]
    except OSError:
        return False
    return True


def lock_wait() -> float:
    """How long a run, or a command that reads, waits for a warehouse in use. The console holds it for a moment."""
    return float(os.environ.get("TM_LOCK_WAIT_S", "30"))


@contextmanager
def warehouse_lock(url: str, wait_s: float | None = None) -> Iterator[None]:
    """One run per warehouse, wherever it was started from: a lock beside the DuckDB file, an advisory lock in PostgreSQL."""
    until = time.monotonic() + (lock_wait() if wait_s is None else wait_s)
    if url.startswith("duckdb:///"):
        path = Path(url.removeprefix("duckdb:///")).resolve()
        with lock(path.with_name(path.name + ".lock"), until):
            yield
        return
    wh = connect(url)
    try:
        while not wh.query("SELECT pg_try_advisory_lock(8164, 1)")[0][0]:
            if time.monotonic() >= until:
                raise Busy("another run holds this warehouse")
            time.sleep(0.2)
        yield
    finally:
        wh.close()  # ends the session, and with it the lock


@contextmanager
def reading(url: str, wait_s: float | None = None) -> Iterator[Wh]:
    """The warehouse, to read. A DuckDB file is open in one process or written by one: a reader takes the lock of the
    runs, so it neither breaks a run nor reads half of one. PostgreSQL needs none of that."""
    if not url.startswith("duckdb:///"):
        wh = connect(url, read_only=True)
        try:
            yield wh
        finally:
            wh.close()
        return
    path = Path(url.removeprefix("duckdb:///")).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"there is no warehouse at {url}: run the pipeline first")
    held = path.with_name(path.name + ".lock")
    with lock(held, time.monotonic() + (lock_wait() if wait_s is None else wait_s)) if _writable(held) else nullcontext():
        wh = connect(url, read_only=True)
        try:
            yield wh
        finally:
            wh.close()


def _writable(path: Path) -> bool:
    """Where nothing can be written (a warehouse baked into an image), no run writes either."""
    try:
        with open(path, "a+b"):
            return True
    except OSError:
        return False


def dbt_env(url: str) -> dict[str, str]:
    env = {**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false", "DO_NOT_TRACK": "1", "PYTHONUTF8": "1"}
    if url.startswith("duckdb:///"):
        return {**env, "TM_DBT_TARGET": "duckdb", "TM_DUCKDB": str(Path(url.removeprefix("duckdb:///")).resolve())}
    u = urlsplit(url)
    return {
        **env,
        "TM_DBT_TARGET": "postgres",
        "TM_PG_HOST": u.hostname or "127.0.0.1",
        "TM_PG_PORT": str(u.port or 5432),
        "TM_PG_USER": unquote(u.username or ""),
        "TM_PG_PASSWORD": unquote(u.password or ""),
        "TM_PG_DB": u.path.lstrip("/"),
    }


def dbt(url: str, select: str, work: Path) -> None:
    """``dbt build``: models and their tests. A failing test stops the run. ``TM_DBT_WORK`` shares dbt's parse cache."""
    work = Path(os.environ.get("TM_DBT_WORK", work)).resolve()  # dbt reads a relative path from its project folder
    work.mkdir(parents=True, exist_ok=True)
    project = HOME / "dbt"
    cmd = [
        sys.executable,
        "-c",
        "from dbt.cli.main import cli; cli()",
        "--no-use-colors",
        "--log-path",
        str(work / "logs"),
        "build",
    ]
    cmd += [
        "--project-dir",
        str(project),
        "--profiles-dir",
        str(project),
        "--target-path",
        str(work / "target"),
        "--select",
        select,
        *(["--exclude", "tag:marts" if select == "tag:staging" else "tag:staging"] if select.startswith("tag:") else []),
        "--indirect-selection",
        "cautious",
    ]
    limit = float(os.environ.get("TM_DBT_TIMEOUT_S", "1800"))  # a dbt that hangs must not hold the lock for ever
    try:
        done = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
            cmd, env=dbt_env(url), capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=limit
        )
    except subprocess.TimeoutExpired as exc:
        raise DbtFailed(f"dbt build --select {select}: no end after {limit:.0f} seconds") from exc
    if done.returncode:
        told = done.stdout.partition("Completed with")[2] or done.stdout[-1500:]
        raise DbtFailed(f"dbt build --select {select}: {told.strip()[:1200]}{done.stderr[-500:]}")


def grants(wh: Wh) -> list[tuple[str, str, str, str]]:
    """Who else may do what on the tables dbt is about to replace: (schema, table, grantee, privilege). PostgreSQL only."""
    if wh.dialect != "postgres":
        return []
    rows = wh.query(
        "SELECT table_schema, table_name, grantee, privilege_type FROM information_schema.role_table_grants "
        "WHERE table_schema IN ('stg', 'mart', 'bi') AND grantee <> grantor"
    )
    return [(str(a), str(b), str(c), str(d)) for a, b, c, d in rows]


def grant(wh: Wh, given: list[tuple[str, str, str, str]]) -> None:
    """The same rights on the new tables: a reader's access must survive the next run."""
    if not given:
        return
    there = {(str(a), str(b)) for a, b in wh.query("SELECT table_schema, table_name FROM information_schema.tables")}

    def name(x: str) -> str:
        return '"' + x.replace('"', '""') + '"'

    for schema, table, who, right in given:
        if (schema, table) in there and right.replace(" ", "").isalpha():
            to = "PUBLIC" if who == "PUBLIC" else name(who)
            wh.execute(f"GRANT {right} ON {name(schema)}.{name(table)} TO {to}")


def dbt_keeping_rights(wh: Wh, url: str, select: str, work: Path) -> Wh:
    """Build the models; who could read the tables can read the new ones. What is to be granted is written down first,
    so a build that fails, or a run that dies in it, loses nobody's rights: they are given back here or by the next run."""
    known = json.loads(get_state(wh, "grants") or "[]")
    given = list(dict.fromkeys([*grants(wh), *(tuple(g) for g in known)]))
    with wh.transaction():
        set_state(wh, "grants", json.dumps(given))
    wh.close()  # DuckDB lets one process write at a time
    built = False
    try:
        dbt(url, select, work)
        built = True
    finally:
        wh = connect(url)
        try:
            grant(wh, given)
            if built and set(given) <= set(grants(wh)):
                set_state(wh, "grants", "[]")
        finally:
            if not built:
                wh.close()
    return wh


def save_result(wh: Wh, res: Result, found: list[alerts_.Alert]) -> None:
    """Replace the match result in one transaction: readers see the old one or the new one, never half."""
    items: list[list[Any]] = []
    for name in LEGS:
        leg = res.legs[name]
        for side, pool in (("left", leg.left), ("right", leg.right)):
            for i in pool.values():
                rem, remb = leg.rem[i.id], leg.remb[i.id]
                state = (
                    "question"
                    if i.id in leg.asks
                    else "matched"
                    if not leg.open(i.id)
                    else "open"
                    if rem == i.amount
                    else "partly"
                )
                row = [name, side, i.id, i.kind, i.day, i.currency, i.amount, i.base, rem, remb, state]
                items.append([*row, i.ref, i.party, i.sender, i.text])
    matches, allocs, comps = [], [], []
    for m in res.matches:
        matches.append([m.key, m.leg, m.kind, m.status, m.base, " | ".join(m.why), " ".join(m.about), m.by])
        for side, parts in (("left", m.left), ("right", m.right)):
            for a in parts:
                allocs.append([m.key, m.leg, side, a.item, res.legs[m.leg].items[a.item].currency, a.amount, a.base])
        comps += [[m.key, m.leg, c.kind, c.currency, c.amount, c.base] for c in m.components]
    asks = [[a.key, a.leg, a.pivot, a.reason, a.question, len(a.candidates), res.legs[a.leg].remb[a.pivot]] for a in res.asks]
    alerts = [
        [a.id, a.kind, a.severity, a.title, a.cost, a.cost_means, a.day, " ".join(r.item.replace(" ", "_") for r in a.rows)]
        for a in found
    ]
    excluded = [[source, key, cur, amount] for source, key, amount, cur in res.world.excluded]
    tables: list[tuple[str, str, list[list[Any]]]] = [
        ("excluded", "source item_key currency amount", excluded),
        (
            "items",
            "leg side item_id kind day currency amount base open_amount open_base status ref party sender description",
            items,
        ),
        ("matches", "match_key leg kind status base why about confirmed_by", matches),
        ("allocations", "match_key leg side item_id currency amount base", allocs),
        ("components", "match_key leg kind currency amount base", comps),
        ("questions", "ask_key leg item_id reason question answers base", asks),
        ("alerts", "alert_id kind severity title cost cost_means day items", alerts),
    ]
    with wh.transaction():
        for name, _, _ in tables:
            wh.execute(f"DELETE FROM rec.{name}")  # noqa: S608  # nosec B608 - fixed names
        fault("mid:match")
        for name, cols, rows in tables:
            wh.bulk(f"rec.{name}", cols.split(), rows)


def digest(wh: Wh) -> str:
    """One hash over the result and the marts, without clocks: equal on DuckDB and PostgreSQL, before and after a crash."""
    h = hashlib.sha256()
    for table, order in (
        ("rec.items", "leg, item_id"),
        ("rec.matches", "match_key"),
        ("rec.allocations", "match_key, side, item_id"),
        ("rec.components", "match_key, kind, base"),
        ("rec.questions", "ask_key"),
        ("rec.alerts", "alert_id"),
        ("rec.excluded", "source, item_key"),
        ("mart.fct_matches", "match_key"),
        ("mart.rpt_tie_out", "leg"),
        ("mart.rpt_sales_by_channel", "month, channel"),
        ("mart.rpt_processor_fees", "month, processor, card_region, settle_currency"),
        ("mart.rpt_open_items", "leg, item_id"),
        ("bi.bi_fees", "month, processor, card_region, settle_currency"),
    ):
        rows = wh.query(f"SELECT * FROM {table}")  # noqa: S608  # nosec B608 - fixed names
        h.update(f"{table} {order}\n".encode())
        for line in sorted("\x1f".join("" if v is None else str(v) for v in r) for r in rows):
            h.update(line.encode() + b"\n")
    return h.hexdigest()


def run(
    url: str,
    inbox: Path,
    out: Path,
    settings: Settings,
    api: ApiClient | None = None,
    today: date | None = None,
    log: AuditLog | None = None,
    with_dbt: bool = True,
    report: Callable[[Books, Run, Path], list[str]] | None = None,
    uploads: Path | None = None,
) -> Run:
    """A whole run. ``uploads``: what people uploaded in the console, loaded like a second inbox. Raises Busy when
    another one is under way; any other failure is recorded and raised."""
    started, t0 = now(), time.perf_counter()
    r = Run(hashlib.sha256(f"{started}{os.getpid()}{t0}".encode()).hexdigest()[:12])
    with lock(out / "run.lock"), warehouse_lock(url):
        wh = connect(url)
        prepare(wh)
        dead = wh.query("SELECT count(*) FROM ctl.runs WHERE status = 'running'")[0][0]
        wh.execute("UPDATE ctl.runs SET status = 'died', finished_at = ? WHERE status = 'running'", [started])
        if dead:
            r.note = f"finishes what {dead} earlier run(s) left unfinished"
        wh.execute(
            "INSERT INTO ctl.runs (run_id, started_at, stage, status, note) VALUES (?, ?, 'load', 'running', ?)",
            [r.run_id, started, r.note],
        )
        try:
            _stages(r, wh, url, inbox, out, settings, api, today, log, with_dbt, report, uploads)
        except Exception as exc:
            r.status, r.note = "failed", f"{type(exc).__name__}: {str(exc)[:600]}"
            _finish(r, url, t0)
            raise
        _finish(r, url, t0)
    return r


def _stages(
    r: Run,
    wh: Wh,
    url: str,
    inbox: Path,
    out: Path,
    settings: Settings,
    api: ApiClient | None,
    today: date | None,
    log: AuditLog | None,
    with_dbt: bool,
    report: Callable[[Books, Run, Path], list[str]] | None,
    uploads: Path | None,
) -> None:
    def stage(name: str) -> None:
        r.stage = name
        r.stages[name] = time.perf_counter()
        wh.execute("UPDATE ctl.runs SET stage = ? WHERE run_id = ?", [name, r.run_id])
        fault(f"stage:{name}")

    try:
        kept = get_state(wh, "audit_head")
        if log is not None and (told := log.problem(kept)):
            raise LogBroken(f"the audit log is broken: {told}")
        stage("load")
        r.loads = load_inbox(wh, inbox, r.run_id)
        if uploads is not None and uploads.is_dir():
            r.loads += load_inbox(wh, uploads, r.run_id)
        if api is not None:
            r.loads += load_api(wh, api, today or date.today(), r.run_id)
        stage("staging")
        if with_dbt:
            wh = dbt_keeping_rights(wh, url, "tag:staging", out / "dbt")
        stage("match")
        r.outside = outstanding(wh)
        books = Books(latest_rows(wh), settings, log or AuditLog(), kept=kept, outside=r.outside)
        save_result(wh, books.result, books.alerts)
        r.summary = books.summary()
        stage("marts")
        if with_dbt:
            wh = dbt_keeping_rights(wh, url, "tag:marts", out / "dbt")
        stage("report")
        if report is not None:
            r.files = report(books, r, out)
        with wh.transaction():
            set_state(wh, "last_good_run", r.run_id)
            set_state(wh, "settings", settings_json(settings))
            if log is not None:
                set_state(wh, "audit_head", log.head()[1])
        stage("done")
    finally:
        wh.close()


def _finish(r: Run, url: str, t0: float) -> None:
    r.seconds = time.perf_counter() - t0
    names = list(r.stages)
    if not names:  # it stopped before the first stage
        r.stages["start"] = time.perf_counter()
        names = ["start"]
    ends = [r.stages[n] for n in names[1:]] + [time.perf_counter()]
    r.stages = {n: round(e - r.stages[n], 2) for n, e in zip(names, ends, strict=True) if n != "done"}
    wh = connect(url)
    try:
        wh.execute(
            "UPDATE ctl.runs SET finished_at = ?, status = ?, stage = ?, note = ?, seconds = ? WHERE run_id = ?",
            [now(), r.status, r.stage, r.note, f"{r.seconds:.2f}", r.run_id],
        )
    finally:
        wh.close()


def schedule(
    once: Callable[[], Run],
    every: timedelta,
    max_runs: int = 0,
    sleep: Callable[[float], None] = time.sleep,
    say: Callable[[str], None] = print,
) -> list[str]:
    """Run, wait, run again. A failed run is tried again sooner, and later each time it fails; a busy lock is skipped."""
    out: list[str] = []
    failures = 0
    while True:
        try:
            r = once()
            failures = 0
            wait = every.total_seconds()
            out.append("needs a look" if r.needs_a_look else r.status)
            say(f"run {r.run_id}: {r.status} in {r.seconds:.1f} s")
            for line in outside_lines(r.summary, r.outside):
                say(line)
        except Busy as exc:
            wait = every.total_seconds()
            out.append("busy")
            say(f"skipped: {exc}")
        except Exception as exc:
            failures += 1
            wait = min(every.total_seconds(), 60.0 * 2 ** min(failures - 1, 6))
            out.append("failed")
            say(f"failed ({type(exc).__name__}), next try in {wait:.0f} s: {str(exc)[:300]}")
        if max_runs and len(out) >= max_runs:
            return out
        sleep(wait)


def outside_lines(summary: dict[str, Any], outside: dict[str, Any]) -> list[str]:
    """What the numbers do not hold, in words: the same on the command line, in the schedule's log and in the report."""
    out = [f"NOT LOADED: {x['origin']} ({x['source']}): {x['reason']} [{x['id']}]" for x in outside["refused"]]
    for x in outside["rejected"]:
        out.append(f"REJECTED: {x['rows']} rows of {x['origin']} ({x['source']})")
        out += [f"    row {w['row']}: {w['reason']} [{w['id']}]" for w in x["what"][:20]]
    for source, per in summary.get("excluded_totals", {}).items():
        out += [f"NOT CONVERTED: {source} {amount} {cur}, no reference rate: in no total" for cur, amount in per.items()]
    return out


def outside_of(reports: dict[str, list[Parsed]]) -> dict[str, Any]:
    """The same for a folder of files that is read without a warehouse."""
    refused, rejected = [], []
    for s, ps in reports.items():
        for p in ps:
            o = p.origin or s
            what = [{"id": reject_id(o, r.row, r.raw), "row": r.row, "reason": r.reason, "key": r.key} for r in p.rejects]
            if not p.ok:
                first = next(x for x in what if not x["row"])
                refused.append({"id": first["id"], "source": s, "origin": o, "reason": first["reason"]})
            elif what:
                rejected.append({"source": s, "origin": o, "rows": len(what), "what": what})
    return {"refused": refused, "rejected": rejected}


def _id_of(r: tuple[Any, ...]) -> tuple[str, int, str]:
    return str(r[0]), int(r[2]), str(r[4] or "")


def status(wh: Wh) -> dict[str, Any]:
    """What the loads page and ``totals-match status`` show."""
    runs = wh.query(
        "SELECT run_id, started_at, finished_at, stage, status, note, seconds FROM ctl.runs "
        "ORDER BY started_at DESC, run_id LIMIT 30"
    )
    batches = wh.query(
        "SELECT source, origin, loaded_at, rows_read, rows_new, rows_changed, rows_unchanged, rows_rejected, rows_late, "
        "control_total, status, batch_id FROM ctl.batches ORDER BY loaded_at DESC, source, batch_id LIMIT 400"
    )
    rejects = wh.query(
        "SELECT r.batch_id, r.source, r.row_number, r.reason, r.raw, coalesce(r.resolved, '') FROM ctl.rejects AS r "
        "JOIN ctl.batches AS b ON b.batch_id = r.batch_id "
        "ORDER BY CASE WHEN r.resolved IS NULL THEN 0 ELSE 1 END, b.seq DESC, r.row_number LIMIT 400"
    )
    events = wh.query("SELECT DISTINCT source, event FROM ctl.schema_events ORDER BY source, event LIMIT 200")
    rnames = ["run_id", "started_at", "finished_at", "stage", "status", "note", "seconds"]
    bnames = [
        "source",
        "origin",
        "loaded_at",
        "read",
        "new",
        "changed",
        "unchanged",
        "rejected",
        "late",
        "control_total",
        "status",
        "batch_id",
    ]
    out_b = []
    for b in batches:
        row = dict(zip(bnames, b, strict=True))
        row["control_total"] = json.loads(row["control_total"] or "{}")
        out_b.append(row)
    return {
        "runs": [dict(zip(rnames, r, strict=True)) for r in runs],
        "batches": out_b,
        "rejects": [
            {**dict(zip(["batch_id", "source", "row", "reason", "raw", "resolved"], x, strict=True)), "id": reject_id(*_id_of(x))}
            for x in rejects
        ],
        "events": [{"source": s, "event": e} for s, e in events],
        "last_good_run": get_state(wh, "last_good_run"),
        "audit_head": get_state(wh, "audit_head"),
        "outside": outstanding(wh),
    }
