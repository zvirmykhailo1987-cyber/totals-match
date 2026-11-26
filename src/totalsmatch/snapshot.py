# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""What the console and the MCP server start from: the warehouse of the last run, or a folder of CSV files.

The warehouse is read and closed, under the lock of the runs (DuckDB lets one process write), and read
again when a later run finished. ``TM_FOLDER`` wins over ``TM_WAREHOUSE``; the
settings are those of the run that filled the warehouse, unless ``TM_SETTINGS`` names others.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from totalsmatch.audit import AuditLog
from totalsmatch.load import get_state, latest_rows, reject_id
from totalsmatch.paths import HOME, audit_path, uploads_path
from totalsmatch.pipeline import outside_of, reading, status
from totalsmatch.service import Books
from totalsmatch.world import Rows, Settings, read_folder


@dataclass
class Snapshot:
    rows: Rows
    settings: Settings
    loads: dict[str, Any]
    origin: str
    loaded: frozenset[tuple[str, str]] = frozenset()  # (name, hash) of the files the warehouse has

    @property
    def books(self) -> Books:
        """Fresh books over the same rows, with their own empty log: a visitor's copy."""
        return Books(self.rows, self.settings, AuditLog(), outside=self.loads.get("outside"))

    def shared(self, log: AuditLog, store: Path) -> Books:
        """The real books: the decisions of the one log, the uploads kept beside it."""
        kept = str(self.loads.get("audit_head", ""))
        return Books(self.rows, self.settings, log, store, self.loaded, kept, self.loads.get("outside"))


def load() -> Snapshot:
    folder = os.environ.get("TM_FOLDER", "")
    url = os.environ.get("TM_WAREHOUSE", "")
    if not folder and url:
        return _from_warehouse(url)
    path = Path(folder) if folder else HOME / "data" / "demo"
    rows, reports = read_folder(path)
    rejects = [
        {
            "batch_id": path.name,
            "source": s,
            "row": r.row,
            "reason": r.reason,
            "raw": r.raw,
            "resolved": "",
            "id": reject_id(p.origin, r.row, r.raw),
        }
        for s, ps in reports.items()
        for p in ps
        for r in p.rejects
    ]
    events = [{"source": s, "event": e} for s, e in sorted({(s, e) for s, ps in reports.items() for p in ps for e in p.events})]
    outside = outside_of(reports)
    loads = {"runs": [], "batches": [], "rejects": rejects, "events": events, "last_good_run": "", "audit_head": ""}
    return Snapshot(rows, _settings(path / "settings.json"), {**loads, "outside": outside}, "a folder of CSV files")


def _settings(path: Path) -> Settings:
    given = os.environ.get("TM_SETTINGS", "")
    return Settings.load(Path(given) if given else path)


def _from_warehouse(url: str, wait_s: float | None = None) -> Snapshot:
    with reading(url, wait_s) as wh:
        raw = get_state(wh, "settings")
        if os.environ.get("TM_SETTINGS"):
            settings = _settings(HOME / "settings.json")
        elif raw:
            settings = Settings.parse(json.loads(raw))
        else:
            raise RuntimeError("the warehouse has no settings of a finished run: run the pipeline, or set TM_SETTINGS")
        files = frozenset(
            (str(o), str(h)) for o, h in wh.query("SELECT origin, file_hash FROM ctl.batches WHERE file_hash <> ''")
        )
        return Snapshot(latest_rows(wh), settings, status(wh), "the warehouse of the last pipeline run", files)


class Live:
    """The real books for a process that stays up: read again when a later pipeline run finished, recomputed when
    somebody else wrote to the log. What cannot be read just now (a run holds the file) is tried again later."""

    def __init__(self, snap: Snapshot | None = None, every_s: float | None = None) -> None:
        self.log = AuditLog(audit_path())
        self.store = uploads_path(audit_path())
        self.every_s = float(os.environ.get("TM_REFRESH_S", "20")) if every_s is None else every_s
        self.snap = snap or load()
        self.url = "" if snap is not None or os.environ.get("TM_FOLDER") else os.environ.get("TM_WAREHOUSE", "")
        self._books = self.snap.shared(self.log, self.store)
        self._stamp: tuple[int, int] = (0, 0)
        self._next = time.monotonic() + self.every_s
        self._lock = threading.Lock()

    def books(self) -> Books:
        with self._lock:
            if self.url and time.monotonic() >= self._next:
                self._next = time.monotonic() + self.every_s
                self._reload()
            self._books.refresh()
            return self._books

    def _reload(self) -> None:
        """A DuckDB file is looked at from outside (its size and time) and opened only under the runs' lock, and only
        when it changed: polling must never be in a run's way."""
        try:
            if self.url.startswith("duckdb:///"):
                at = _stamp(self.url)
                if at == self._stamp:
                    return
                snap = _from_warehouse(self.url, wait_s=0)
                self._stamp = at
            elif _last_run(self.url) == self.snap.loads.get("last_good_run"):
                return
            else:
                snap = _from_warehouse(self.url)
            if snap.loads.get("last_good_run") == self.snap.loads.get("last_good_run") and snap.loads.get(
                "outside"
            ) == self.snap.loads.get("outside"):
                return
            self._books = snap.shared(self.log, self.store)
            self.snap = snap
        except Exception:  # a run is writing it, or it is away: the books of before stay
            return


def _stamp(url: str) -> tuple[int, int]:
    st = Path(url.removeprefix("duckdb:///")).stat()
    return st.st_mtime_ns, st.st_size


def _last_run(url: str) -> str:
    with reading(url) as wh:
        return get_state(wh, "last_good_run")


def evals_file(name: str) -> dict[str, Any]:
    path = HOME / "evals" / "results" / name
    try:
        out: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return out
