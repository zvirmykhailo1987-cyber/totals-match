# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Through every layer: a month is served by the badly behaved API over real HTTP and dropped as files, loaded by
the pipeline, matched, answered in the console over HTTP, undone, exported; the CLI, the MCP tools, the report
and the workbook must all say the same numbers, and they must be the engine's."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import threading
import time
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
import uvicorn
from conftest import settings
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from totalsmatch import load, mcp_server, mockapi, pipeline, snapshot, synth, web
from totalsmatch.apiclient import ApiClient
from totalsmatch.audit import AuditLog
from totalsmatch.service import Books
from totalsmatch.sources import SOURCES
from totalsmatch.warehouse import connect, prepare


@pytest.fixture(scope="module")
def served(month):
    today = [month.end + timedelta(days=12)]
    app = mockapi.create_api(month, lambda: today[0], mockapi.Manners(12, 9, 13), month.start + timedelta(days=10))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}", today
    server.should_exit = True
    t.join(timeout=10)


def stage_without_dbt(wh):
    """What the staging models do, for runs of this test that skip dbt."""
    wh.execute("CREATE SCHEMA IF NOT EXISTS stg")
    for s, src in SOURCES.items():
        cols = ", ".join(c.name for c in src.cols)
        wh.execute(
            f"CREATE OR REPLACE VIEW stg.stg_{s} AS SELECT {cols} FROM raw.{s} QUALIFY row_number() OVER (PARTITION BY natural_key ORDER BY version DESC) = 1"
        )


def test_full_cycle(served, month, tmp_path, monkeypatch):
    base, today = served
    inbox, out = tmp_path / "inbox", tmp_path / "out"
    inbox.mkdir()
    for s in ("invoices", "bank_lines", "ad_spend", "fx_rates"):
        (inbox / f"{s}.csv").write_text(
            synth.to_csv(s, month.rows[s], "bank" if s == "bank_lines" else "plain"), encoding="utf-8", newline="\n"
        )
    url = f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}"
    use_dbt = os.environ.get("TM_SKIP_DBT") != "1"
    if not use_dbt:
        wh = connect(url)
        prepare(wh)
        stage_without_dbt(wh)
        wh.close()
    log = AuditLog(out / "audit.db")
    client = ApiClient(httpx.Client(base_url=base, timeout=20), key=mockapi.KEY, page_size=60)
    r = pipeline.run(url, inbox, out, settings(), client, today[0], log, with_dbt=use_dbt)
    assert r.status == "ok" and r.summary["ties"] and client.stats["retries"] > 0

    # the pipeline through HTTP and files says what the engine says of the rows in memory
    from totalsmatch.evals import _latest

    direct = Books(_latest(month.rows), settings(), AuditLog())
    want = direct.summary()
    assert r.summary == want
    assert direct.bridge().ties

    # the console starts from that warehouse and shows the same
    wh = connect(url)
    if not use_dbt:
        assert load.latest_rows(wh)["orders"]
    snap = snapshot.Snapshot(load.latest_rows(wh), settings(), pipeline.status(wh), "the warehouse")
    wh.close()
    monkeypatch.setenv("TM_DEMO", "0")
    monkeypatch.setenv("TM_ACCESS_CODE", "full cycle code")
    monkeypatch.setenv("TM_AUDIT", str(out / "audit.db"))
    monkeypatch.setenv("TM_COOKIE_SECURE", "0")
    c = TestClient(web.create_app(snap), base_url="http://testserver", follow_redirects=False)

    def token(path):
        return re.search(r'name="csrf" value="([0-9a-f]{64})"', c.get(path).text)[1]

    c.post("/login", data={"csrf": token("/login"), "who": "Ada", "access": "full cycle code"})
    api = c.get("/api/summary").json()
    assert (api["matches"], api["questions"], api["bank_total"]) == (
        want["matches"],
        want["questions"],
        f"{want['bank_total']:f}",
    )

    # every question is answered: the first offered answer, or left open
    answered = 0
    while keys := re.findall(r'href="/questions/([0-9a-f]{12})"', c.get("/questions").text):
        html = c.get(f"/questions/{keys[0]}").text
        choice = re.findall(r'name="choice" value="([0-9a-f]{12}|leave)"', html)[0]
        done = c.post(
            f"/questions/{keys[0]}", data={"csrf": token("/upload"), "choice": choice, "who": "x", "reason": "full cycle"}
        )
        assert done.status_code == 303, done.text[:300]
        answered += 1
        assert answered < 200
    assert answered > want["questions"] / 2  # an answer may settle its neighbour
    final = c.get("/api/summary").json()
    assert final["questions"] == 0 and final["difference"] == "0.00" and final["bridge_ties"] and final["confirmed"] > 0
    assert Decimal(final["bank_explained"]) + Decimal(final["bank_open"]) == Decimal(final["bank_total"])

    # one answer is taken back: its question returns; undo of an automatic match: a question too
    key = re.search(r'href="/matches/([0-9a-f]{12})"', c.get("/matches?status=confirmed").text)[1]
    c.post(f"/matches/{key}/undo", data={"csrf": token("/upload"), "reason": "second thoughts"})
    back = c.get("/api/summary").json()["questions"]
    assert back >= 1

    # the next pipeline run reads the same log and gives the marts the same answers
    r2 = pipeline.run(url, inbox, out, settings(), None, today[0], log, with_dbt=use_dbt)
    now = c.get("/api/summary").json()
    assert (
        r2.loads == []
        and f"{r2.summary['bank_explained']:f}" == now["bank_explained"]
        and r2.summary["confirmed"] == now["confirmed"]
    )
    wh = connect(url)
    assert wh.query("SELECT count(*) FROM rec.matches WHERE status = 'confirmed'")[0][0] == now["confirmed"]
    wh.close()
    assert log.verify()[0] and "nothing was altered" in c.get("/audit").text

    # the workbook, the report and the MCP tools say the same
    wb = load_workbook(io.BytesIO(c.get("/export.xlsx").content))
    explained = sum(
        Decimal(str(row[10].value)) if row[4].value == "right" and row[1].value == "cash" else 0
        for row in wb["Matches"].iter_rows(min_row=2)
    )
    r_books = Books(snap.rows, settings(), log)
    assert explained == r_books.result.proofs["cash"].right_matched
    assert f"{now['matches']} matches" in c.get("/report").text.replace("\u00a0", " ")
    monkeypatch.setenv("TM_WAREHOUSE", url)  # as a process of its own: the warehouse, its settings, the log
    monkeypatch.delenv("TM_FOLDER", raising=False)
    mcp_server._live = None
    try:
        tools = {t.name for t in asyncio.run(mcp_server.server.list_tools())}
        assert tools == {"summary", "tie_out", "questions", "explain", "alerts", "match"}
        s = mcp_server.summary()
        assert s["bank_explained"] == now["bank_explained"] and s["difference"] == "0.00"
        assert all(x["ties"] and x["difference"] == "0.00" for x in mcp_server.tie_out())
        assert len(mcp_server.questions()) == back and mcp_server.questions(leg="nowhere") == []
        bank_line = next(i for i in r_books.result.legs["cash"].right)
        assert mcp_server.explain(bank_line)["found"][0]["leg"] == "cash" and "error" in mcp_server.explain("nothing")
        m = r_books.result.matches[0]
        assert mcp_server.match(m.key)["kind"] == m.kind and "error" in mcp_server.match("nothing")
        a = mcp_server.alerts()
        assert sum(Decimal(v) for v in a["cost_by_meaning"].values()) == sum(Decimal(x["cost_eur"]) for x in a["alerts"])
        json.dumps([s, a, mcp_server.questions()])
    finally:
        mcp_server._live = None


def test_the_mcp_server_starts_from_a_folder(tmp_path, monkeypatch, month):
    synth.write(month, tmp_path / "w")
    monkeypatch.setenv("TM_FOLDER", str(tmp_path / "w"))
    monkeypatch.setenv("TM_AUDIT", str(tmp_path / "audit.db"))
    mcp_server._live = None
    try:
        assert mcp_server.summary()["ties"] is True
    finally:
        mcp_server._live = None
