# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
from __future__ import annotations

import os
import tempfile
from typing import Any

import pytest

from totalsmatch import synth
from totalsmatch.cash import reconcile
from totalsmatch.engine import Decision, Result
from totalsmatch.evals import _latest
from totalsmatch.sources import SOURCES
from totalsmatch.world import Settings, World, build

os.environ.pop("TM_MODEL", None)
os.environ.setdefault("TM_DBT_WORK", os.path.join(tempfile.gettempdir(), f"tm-dbt-{os.getpid()}"))  # one parse cache for all runs
os.environ.setdefault("TM_LOCK_WAIT_S", "0")  # a lock that is held is an answer, not something to wait for
for name in ("TM_WAREHOUSE", "TM_FOLDER", "TM_DEMO", "TM_ACCESS_CODE", "TM_FAULT"):
    os.environ.pop(name, None)

DEFAULTS: dict[str, dict[str, str]] = {
    "orders": {"created_at": "2026-06-01 10:00:00", "currency": "EUR", "payment_method": "card", "status": "paid"},
    "order_refunds": {"created_at": "2026-06-05 10:00:00", "currency": "EUR"},
    "processor_txns": {
        "processor": "cardway",
        "type": "charge",
        "created_at": "2026-06-01 10:01:00",
        "settle_currency": "EUR",
        "card_region": "eu",
    },
    "payouts": {"processor": "cardway", "arrival_date": "2026-06-03", "currency": "EUR", "status": "paid"},
    "invoices": {"issued_on": "2026-06-01", "due_on": "2026-07-01", "customer_name": "Tarn Supply Ltd", "currency": "EUR"},
    "bank_lines": {"account": "MAIN", "booked_on": "2026-06-20", "currency": "EUR"},
    "ad_spend": {"campaign": "c", "currency": "EUR"},
    "fx_rates": {},
}


def settings(**kw: Any) -> Settings:
    return Settings.parse({**synth.SETTINGS, **kw})


def make_rows(**given: list[dict[str, str]]) -> dict[str, list[dict[str, str]]]:
    out: dict[str, list[dict[str, str]]] = {}
    for s, src in SOURCES.items():
        out[s] = []
        for r in given.get(s, []):
            row = {c.name: "" for c in src.cols} | DEFAULTS[s] | r
            if s == "processor_txns":
                row.setdefault("fee", "0.00")
                row["fee"] = row["fee"] or "0.00"
                row["gross"] = row["gross"] or row["amount"]
                row["net"] = f"{float(row['gross']) - float(row['fee']):.2f}"
                if row["amount"]:
                    row["currency"] = row["currency"] or "EUR"
            out[s].append(row)
    if not out["fx_rates"]:
        out["fx_rates"] = [
            {"day": f"2026-{m:02d}-{d:02d}", "currency": c, "rate": r}
            for m in (5, 6, 7)
            for d in (1, 5, 10, 15, 20, 25, 30)
            for c, r in (("USD", "0.900000"), ("GBP", "1.150000"))
        ]
    return out


def world(**given: Any) -> World:
    st = given.pop("settings", None) or settings()
    return build(make_rows(**given), st)


def run(decisions: list[Decision] | None = None, **given: Any) -> Result:
    return reconcile(world(**given), decisions or [])


@pytest.fixture(scope="session")
def month() -> synth.Synth:
    return synth.make(5, days=31)


@pytest.fixture(scope="session")
def month_rows(month: synth.Synth) -> dict[str, list[dict[str, str]]]:
    return _latest(month.rows)


def kinds(res: Result, leg: str) -> list[str]:
    return sorted(m.kind for m in res.legs[leg].matches)


def asked(res: Result, leg: str) -> dict[str, str]:
    return {a.pivot: a.reason for a in res.legs[leg].asks.values()}
