# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Loading: incremental, idempotent, nothing thrown away silently.

* A row is identified by its natural key and its content hash. The same content again is a no-op; a
  changed row becomes a new version; the models read the latest version.
* A file is loaded when its bytes are not the ones last loaded under its name: once, however often it lies in the
  inbox, and again when somebody puts an earlier version back. Under another name it is another file, and of two
  files the later one counts; what it repeats adds nothing.
* Each batch (a file, or a page of the API) is one transaction together with its cursor, so a crash
  leaves either all of it or none of it.
* Rows that arrive after the day they belong to was already loaded are marked late.
* What cannot be read goes to ``ctl.rejects`` with the reason and the row as it came, and stays outstanding until
  that row is read in a later batch, or a person says in the log what became of it.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from totalsmatch.apiclient import ApiClient
from totalsmatch.sources import SOURCES, Parsed, file_hash, natural_keys, parse_csv, parse_records, row_hash, tidy
from totalsmatch.warehouse import DuckWarehouse, PgWarehouse
from totalsmatch.world import file_order

Wh = DuckWarehouse | PgWarehouse
API_SOURCES = ("orders", "order_refunds", "processor_txns", "payouts")
LOOKBACK_DAYS = 2


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def fault(point: str) -> None:
    """For the crash tests: die hard, as a power cut would, when TM_FAULT names this point."""
    if os.environ.get("TM_FAULT") == point:
        os._exit(86)


class LoadError(RuntimeError):
    """The warehouse does not hold what the batch sums to."""


@dataclass
class BatchResult:
    batch_id: str
    source: str
    origin: str
    read: int = 0
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    rejected: int = 0
    late: int = 0
    status: str = "loaded"

    def add(self, o: BatchResult) -> None:
        for f in ("read", "new", "changed", "unchanged", "rejected", "late"):
            setattr(self, f, getattr(self, f) + getattr(o, f))


def get_state(wh: Wh, name: str) -> str:
    rows = wh.query("SELECT value FROM ctl.state WHERE name = ?", [name])
    return str(rows[0][0]) if rows else ""


def set_state(wh: Wh, name: str, value: str) -> None:
    wh.execute("DELETE FROM ctl.state WHERE name = ?", [name])
    wh.execute("INSERT INTO ctl.state (name, value, updated_at) VALUES (?, ?, ?)", [name, value, now()])


def control_total(source: str, rows: list[dict[str, str]]) -> dict[str, str]:
    """What the batch sums to, per currency: the number to compare with the sender's own total."""
    src = SOURCES[source]
    if source == "fx_rates":
        return {}
    cur = src.col(src.amount).currency
    out: dict[str, Decimal] = {}
    for r in rows:
        out[r[cur]] = out.get(r[cur], Decimal(0)) + Decimal(r[src.amount])
    return {k: f"{v:f}" for k, v in sorted(out.items())}


def load_parsed(
    wh: Wh,
    p: Parsed,
    origin: str,
    batch_id: str,
    run_id: str = "",
    file_hash: str = "",
    after: Callable[[], None] | None = None,
) -> BatchResult:
    """One batch, one transaction. ``after`` runs inside it (the API cursor)."""
    src = SOURCES[p.source]
    res = BatchResult(batch_id, p.source, origin, read=p.read, rejected=len(p.rejects))
    res.status = "loaded" if p.ok else "refused"
    keys = natural_keys(p.source, p.rows)
    batch = {k: {**r, "line_id": r["line_id"] or k} if p.source == "bank_lines" else r for k, r in zip(keys, p.rows, strict=True)}
    wanted = control_total(p.source, p.rows)
    at = now()
    with wh.transaction():
        known = {
            str(k): (str(h), int(v))
            for k, h, v in wh.query(
                f"SELECT natural_key, row_hash, version FROM raw.{p.source} AS t WHERE natural_key = ANY(?) "  # noqa: S608  # nosec B608
                f"AND version = (SELECT max(version) FROM raw.{p.source} AS u WHERE u.natural_key = t.natural_key)",
                [list(batch)],
            )
        }
        marks = _watermarks(wh, p.source)
        out = []
        for k, r in batch.items():
            h = row_hash(r)
            old = known.get(k)
            if old and old[0] == h:
                res.unchanged += 1
                continue
            part = r[src.partition] if src.partition else ""
            late = old is None and r[src.event][:10] < marks.get(part, "")
            res.new += old is None
            res.changed += old is not None
            res.late += late
            out.append([k, old[1] + 1 if old else 1, h, batch_id, at, late, *(r[c.name] for c in src.cols)])
        meta = ["natural_key", "version", "row_hash", "batch_id", "loaded_at", "is_late"]
        wh.bulk(f"raw.{p.source}", [*meta, *(c.name for c in src.cols)], out)
        stored = control_total(p.source, _stored(wh, p.source, list(batch)))
        if stored != wanted:  # unreachable unless the code is wrong: then nothing of the batch is kept
            raise LoadError(f"{p.source} {origin}: the batch sums to {wanted}, the warehouse holds {stored}")
        fault(f"mid:{p.source}")
        wh.execute(
            "UPDATE ctl.rejects SET resolved = ? WHERE source = ? AND resolved IS NULL AND natural_key = ANY(?)",
            [f"read in {origin}", p.source, list(batch)],
        )
        wh.bulk(
            "ctl.rejects",
            ["batch_id", "source", "row_number", "reason", "raw", "natural_key"],
            [[batch_id, p.source, r.row, r.reason, r.raw, r.key or None] for r in p.rejects],
        )
        wh.bulk(
            "ctl.schema_events",
            ["batch_id", "source", "event", "seen_at"],
            [[batch_id, p.source, e, at] for e in dict.fromkeys(p.events)],
        )
        wh.execute(
            "INSERT INTO ctl.batches (batch_id, run_id, source, origin, file_hash, loaded_at, rows_read, rows_new, rows_changed, "
            "rows_unchanged, rows_rejected, rows_late, control_total, status, seq) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "(SELECT coalesce(max(seq), 0) + 1 FROM ctl.batches))",
            [
                *(batch_id, run_id, p.source, origin, file_hash, at, res.read, res.new, res.changed, res.unchanged),
                *(res.rejected, res.late, json.dumps(wanted), res.status),
            ],
        )
        if after:
            after()
    fault(f"after:{p.source}")
    return res


def _stored(wh: Wh, source: str, keys: list[str]) -> list[dict[str, str]]:
    """The latest version of these keys, as the warehouse has it."""
    src = SOURCES[source]
    cols = [src.amount] if source == "fx_rates" else [src.amount, src.col(src.amount).currency]
    rows = wh.query(
        f"SELECT {', '.join(cols)} FROM raw.{source} AS t WHERE natural_key = ANY(?) "  # noqa: S608  # nosec B608 - fixed names
        f"AND version = (SELECT max(version) FROM raw.{source} AS u WHERE u.natural_key = t.natural_key)",
        [keys],
    )
    return [dict(zip(cols, map(str, r), strict=True)) for r in rows]


def outstanding(wh: Wh) -> dict[str, Any]:
    """What was sent and is in no number: every refused file, page and row nobody has resolved yet. The same one sent
    again counts once."""
    rows = wh.query(
        "SELECT r.source, b.origin, r.batch_id, r.row_number, r.reason, coalesce(r.natural_key, ''), coalesce(r.raw, ''), "
        "coalesce(b.file_hash, '') FROM ctl.rejects AS r JOIN ctl.batches AS b ON b.batch_id = r.batch_id "
        "WHERE r.resolved IS NULL ORDER BY b.seq, r.row_number"
    )
    refused: dict[tuple[str, str, str], dict[str, Any]] = {}
    once: dict[tuple[str, ...], dict[str, Any]] = {}
    for source, origin, batch, row, reason, key, raw, digest in rows:
        s, o = str(source), str(origin)
        one = {"id": reject_id(str(batch), int(row), str(raw)), "source": s, "origin": o, "reason": str(reason)}
        if not row:
            refused.setdefault((s, o, str(digest)), one)
        else:
            same = (s, "key", str(key)) if key else (s, o, str(raw))
            once.setdefault(same, {**one, "row": int(row)})
    files: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for x in once.values():
        files.setdefault((x["source"], x["origin"]), []).append({k: x[k] for k in ("id", "row", "reason")})
    return {
        "refused": sorted(refused.values(), key=lambda x: (x["source"], x["origin"], x["id"])),
        "rejected": [{"source": s, "origin": o, "rows": len(xs), "what": xs} for (s, o), xs in sorted(files.items())],
    }


def reject_id(batch: str, row: int, raw: str) -> str:
    return hashlib.sha256(f"{batch}|{row}|{raw}".encode()).hexdigest()[:8]


def resolve(wh: Wh, ident: str, note: str) -> int:
    """Mark a refused file, page or row as dealt with, and every copy of it that was sent again. Returns how many."""
    rows = wh.query(
        "SELECT r.source, b.origin, r.batch_id, r.row_number, coalesce(r.natural_key, ''), coalesce(r.raw, ''), "
        "coalesce(b.file_hash, '') FROM ctl.rejects AS r JOIN ctl.batches AS b ON b.batch_id = r.batch_id "
        "WHERE r.resolved IS NULL ORDER BY b.seq, r.row_number"
    )

    def same(r: tuple[Any, ...]) -> tuple[str, ...]:
        source, origin, _, row, key, raw, digest = map(str, r)
        return (source, origin, digest, "0") if row == "0" else (source, "key", key) if key else (source, origin, raw)

    hit = next((r for r in rows if reject_id(str(r[2]), int(r[3]), str(r[5])) == ident), None)
    if hit is None:
        return 0
    copies = [r for r in rows if same(r) == same(hit)]
    with wh.transaction():
        for r in copies:
            wh.execute(
                "UPDATE ctl.rejects SET resolved = ? WHERE batch_id = ? AND row_number = ? AND coalesce(raw, '') = ? "
                "AND resolved IS NULL",
                [note, r[2], r[3], r[5]],
            )
    return len(copies)


def _watermarks(wh: Wh, source: str) -> dict[str, str]:
    """The latest event day loaded so far, per sender inside the source."""
    src = SOURCES[source]
    part = src.partition or "''"
    rows = wh.query(f"SELECT {part}, max(substr({src.event}, 1, 10)) FROM raw.{source} GROUP BY 1")  # noqa: S608  # nosec B608
    return {str(p): str(d) for p, d in rows}


def _new_id(run_id: str, *parts: str) -> str:
    return hashlib.sha256("|".join([run_id, *parts]).encode()).hexdigest()[:16]


def load_inbox(wh: Wh, inbox: Path, run_id: str) -> list[BatchResult]:
    """Every ``<source>*.csv`` whose bytes are not the last ones seen under its name. A refused file is tried again only
    when its bytes change."""
    last = {
        (str(s), str(o)): str(h)
        for s, o, h in wh.query("SELECT source, origin, file_hash FROM ctl.batches WHERE file_hash <> '' ORDER BY seq")
    }
    out = []
    for source in SOURCES:
        for path in sorted(inbox.glob(f"{source}*.csv"), key=file_order):
            data = path.read_bytes()
            digest = file_hash(source, data)
            name = tidy(path.name)
            if last.get((source, name)) == digest:
                continue
            last[source, name] = digest
            out.append(load_parsed(wh, parse_csv(source, data), name, _new_id(run_id, path.name, digest), run_id, digest))
    return out


def load_api(wh: Wh, client: ApiClient, today: date, run_id: str, sources: tuple[str, ...] = API_SOURCES) -> list[BatchResult]:
    """Pages changed since the last finished load, minus a lookback. The page cursor is saved with each page, so
    an interrupted load continues where it stopped."""
    out = []
    for source in sources:
        mark = get_state(wh, f"api:{source}:done")
        since = (date.fromisoformat(mark) - timedelta(days=LOOKBACK_DAYS)).isoformat() if mark else "1970-01-01"
        resume = json.loads(get_state(wh, f"api:{source}:page") or "{}")
        cursor = resume["cursor"] if resume.get("since") == since and resume.get("today") == today.isoformat() else ""
        total = BatchResult("", source, "api")
        for n, (records, nxt) in enumerate(client.pages(source, since, cursor)):

            def save(to: str = nxt, name: str = source, since_: str = since) -> None:
                set_state(wh, f"api:{name}:page", json.dumps({"since": since_, "today": today.isoformat(), "cursor": to}))

            p = parse_records(source, records)
            total.add(load_parsed(wh, p, f"api {source}", _new_id(run_id, source, str(n), cursor), run_id, after=save))
            if not p.ok:
                total.status = "refused"
            fault(f"page:{source}:{n}")
        if total.status == "loaded":  # a refused page: the next run asks for the same days again
            with wh.transaction():
                set_state(wh, f"api:{source}:done", today.isoformat())
                set_state(wh, f"api:{source}:page", "{}")
                wh.execute(  # the days of a refused page were asked for again, and this time all of them were read
                    "UPDATE ctl.rejects SET resolved = ? WHERE source = ? AND row_number = 0 AND resolved IS NULL "
                    "AND batch_id IN (SELECT batch_id FROM ctl.batches WHERE origin = ?)",
                    ["read when asked again", source, f"api {source}"],
                )
        out.append(total)
    return out


def latest_rows(wh: Wh, schema: str = "stg") -> dict[str, list[dict[str, str]]]:
    """Canonical rows from the staging models (typed there) back as text for the engine."""
    out: dict[str, list[dict[str, str]]] = {}
    for source, src in SOURCES.items():
        cols = [c.name for c in src.cols]
        order = ", ".join(src.key)
        sql = f"SELECT {', '.join(cols)} FROM {schema}.stg_{source} ORDER BY {order}"  # noqa: S608  # nosec B608 - fixed names
        out[source] = [dict(zip(cols, map(_text, row), strict=True)) for row in wh.query(sql)]
    return out


def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.isoformat(sep=" ", timespec="seconds")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return f"{v:f}"
    return str(v)


def as_dict(r: BatchResult) -> dict[str, Any]:
    return asdict(r)
