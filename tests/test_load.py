# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from totalsmatch import load, mockapi, synth
from totalsmatch.apiclient import ApiClient, ApiError
from totalsmatch.sources import natural_keys, parse_csv
from totalsmatch.warehouse import DuckWarehouse, connect, prepare


@pytest.fixture
def wh(tmp_path):
    w = connect(f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}")
    assert isinstance(w, DuckWarehouse)
    prepare(w)
    prepare(w)  # twice is fine
    yield w
    w.close()


HEAD = "line_id,account,booked_on,currency,amount,counterparty,text\n"


def put(wh, text, name="f", source="bank_lines"):
    return load.load_parsed(wh, parse_csv(source, HEAD + text if source == "bank_lines" else text), name, name)


def test_the_same_again_is_a_no_op_and_a_change_is_a_version(wh):
    a = put(wh, "1,A,2026-06-01,EUR,1.00,x,y\n", "a")
    assert (a.new, a.changed, a.unchanged) == (1, 0, 0)
    b = put(wh, "1,A,2026-06-01,EUR,1.00,x,y\n", "b")
    assert (b.new, b.changed, b.unchanged) == (0, 0, 1)
    c = put(wh, "1,A,2026-06-01,EUR,2.00,x,y\n", "c")
    assert (c.new, c.changed) == (0, 1)
    back = put(wh, "1,A,2026-06-01,EUR,1.00,x,y\n", "d")  # back to the first content is a change too
    assert back.changed == 1
    assert wh.query("SELECT version, amount FROM raw.bank_lines ORDER BY version") == [(1, "1.00"), (2, "2.00"), (3, "1.00")]


def test_rejects_events_and_control_totals_are_kept(wh):
    r = load.load_parsed(
        wh, parse_csv("bank_lines", "line_id,IBAN,date,cur,Betrag\n1,A,2026-06-01,EUR,ten\n2,A,2026-06-01,EUR,2.50\n"), "f", "f"
    )
    assert r.rejected == 1 and r.new == 1
    assert wh.query("SELECT row_number, reason FROM ctl.rejects") == [(1, "not an amount: 'ten'")]
    assert ("column 'Betrag' read as 'amount'",) in wh.query("SELECT event FROM ctl.schema_events")
    assert wh.query("SELECT control_total, status FROM ctl.batches") == [('{"EUR": "2.50"}', "loaded")]


def test_a_refused_file_loads_nothing(wh):
    r = put(wh, "1,A,03/04/2026,EUR,1.00,x,y\n")
    assert r.status == "refused" and r.new == 0 and wh.query("SELECT count(*) FROM raw.bank_lines") == [(0,)]


def test_late_rows_are_marked_per_sender(wh):
    put(wh, "1,A,2026-06-10,EUR,1.00,x,y\n", "a")
    r = put(wh, "2,A,2026-06-09,EUR,1.00,x,y\n3,A,2026-06-10,EUR,1.00,x,y\n4,B,2026-06-01,EUR,1.00,x,y\n", "b")
    assert r.late == 1
    assert wh.query("SELECT natural_key FROM raw.bank_lines WHERE is_late") == [("A|2",)]


def test_text_survives_the_bulk_load(wh):
    nasty = "a \"quoted\", b\\N c\\n; 'x' 日本 =1+1 \\N"
    rows = [
        {
            "line_id": "1",
            "account": "A",
            "booked_on": "2026-06-01",
            "currency": "EUR",
            "amount": "1.00",
            "counterparty": "\\N",
            "text": nasty,
        }
    ]
    put(wh, synth.to_csv("bank_lines", rows).split("\n", 1)[1])
    got = wh.query("SELECT text, counterparty FROM raw.bank_lines")[0]
    assert got[0] == nasty


def test_a_batch_is_all_or_nothing(wh):
    def boom():
        raise RuntimeError("the cursor could not be saved")

    with pytest.raises(RuntimeError):
        load.load_parsed(wh, parse_csv("bank_lines", HEAD + "1,A,2026-06-01,EUR,1.00,x,y\n"), "f", "f", after=boom)
    for t in ("raw.bank_lines", "ctl.batches", "ctl.rejects"):
        assert wh.query(f"SELECT count(*) FROM {t}") == [(0,)]


def test_an_inbox_is_read_once(wh, tmp_path):
    inbox = tmp_path / "in"
    inbox.mkdir()
    (inbox / "bank_lines-a.csv").write_text(HEAD + "1,A,2026-06-01,EUR,1.00,x,y\n", encoding="utf-8")
    (inbox / "bank_lines-b.csv").write_text(HEAD + "1,A,2026-06-01,EUR,1.00,x,y\n2,A,2026-06-02,EUR,1.00,x,y\n", encoding="utf-8")
    (inbox / "orders.csv").write_text("not,a,known,header\n", encoding="utf-8")
    first = load.load_inbox(wh, inbox, "r1")
    assert [(b.new, b.unchanged, b.status) for b in first] == [(0, 0, "refused"), (1, 0, "loaded"), (1, 1, "loaded")]
    assert load.load_inbox(wh, inbox, "r2") == []
    assert load.as_dict(first[1])["origin"] == "bank_lines-a.csv"


# ── the API ──────────────────────────────────────────────────────────────────────────────────────


def client(world, today, manners=None, change=None, **kw):
    app = mockapi.create_api(world, lambda: today[0], manners, change, retry_after="3")
    waits: list[float] = []
    c = ApiClient(TestClient(app), mockapi.KEY, sleep=waits.append, **kw)
    return c, waits


def test_everything_arrives_through_bad_manners(wh, month):
    today = [month.end + timedelta(days=20)]
    manners = mockapi.Manners(burst=5, error_every=7, cut_every=11)
    c, waits = client(month, today, manners, page_size=40, change=month.start + timedelta(days=12))
    res = {r.source: r for r in load.load_api(wh, c, today[0], "run1")}
    for s in load.API_SOURCES:
        want = set(natural_keys(s, month.rows[s]))
        got = {k for (k,) in wh.query(f"SELECT DISTINCT natural_key FROM raw.{s}")}
        assert got == want and res[s].status == "loaded"
    assert c.stats["rate_limited"] > 0 and c.stats["retries"] > c.stats["rate_limited"] and 3.0 in waits
    events = {e for (e,) in wh.query("SELECT event FROM ctl.schema_events WHERE source = 'orders'")}
    assert events == {"column 'total_amount' read as 'total'", "unknown column 'tax_included' ignored"}
    want_total = sum(Decimal(r["total"]) for r in month.rows["orders"])
    got_total = sum(Decimal(v) for (v,) in wh.query("SELECT total FROM raw.orders"))
    assert got_total == want_total


def test_only_what_is_new_is_asked_for(wh, month):
    today = [month.start + timedelta(days=15)]
    c, _ = client(month, today)
    load.load_api(wh, c, today[0], "run1")
    before = c.stats["requests"]
    n1 = wh.query("SELECT count(*) FROM raw.orders")[0][0]
    today[0] += timedelta(days=1)
    r = {x.source: x for x in load.load_api(wh, c, today[0], "run2")}
    assert r["orders"].read < n1 / 2 and r["orders"].new > 0 and c.stats["requests"] - before < 12
    assert load.get_state(wh, "api:orders:done") == today[0].isoformat()


def test_days_one_by_one_equal_one_big_load(tmp_path, month):
    stores = []
    for name, days in (("slow", range(0, 45, 3)), ("fast", [42])):
        w = connect(f"duckdb:///{(tmp_path / name).as_posix()}.duckdb")
        prepare(w)
        today = [month.start]
        c, _ = client(month, today, manners=mockapi.Manners(0, 0, 0))
        for n in days:
            today[0] = month.start + timedelta(days=n)
            load.load_api(w, c, today[0], f"r{n}")
        stores.append({s: sorted(w.query(f"SELECT natural_key, row_hash FROM raw.{s}")) for s in load.API_SOURCES})
        if name == "slow":
            assert w.query("SELECT count(*) FROM raw.orders WHERE is_late")[0][0] > 0
        w.close()
    assert stores[0] == stores[1]


def test_an_interrupted_load_goes_on_from_its_page(wh, month):
    today = [month.end]
    c, _ = client(month, today, manners=mockapi.Manners(0, 0, 0), page_size=30)
    real, calls = c.pages, []

    def breaking(resource, since, cursor=""):
        calls.append(cursor)
        for n, page in enumerate(real(resource, since, cursor)):
            if n == 3 and len(calls) == 1:
                raise ApiError("the line went dead")
            yield page

    c.pages = breaking
    with pytest.raises(ApiError):
        load.load_api(wh, c, today[0], "r1", ("orders",))
    assert load.get_state(wh, "api:orders:done") == ""
    load.load_api(wh, c, today[0], "r2", ("orders",))
    assert calls[1] != "" and load.get_state(wh, "api:orders:page") == "{}"
    n_seen = sum(1 for v in month.visible["orders"] if v <= today[0])
    assert wh.query("SELECT count(DISTINCT natural_key) FROM raw.orders") == [(n_seen,)]


def test_a_refused_page_is_asked_for_again(wh, month):
    today = [month.end]
    c, _ = client(month, today, manners=mockapi.Manners(0, 0, 0))
    c.pages = lambda *a: iter([([{"nothing": "known"}], "")])
    assert load.load_api(wh, c, today[0], "r1", ("orders",))[0].status == "refused"
    assert load.get_state(wh, "api:orders:done") == ""


def replying(*answers):
    queue = list(answers)

    def handle(request):
        a = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(a, Exception):
            raise a
        return a

    waits: list[float] = []
    return ApiClient(
        httpx.Client(transport=httpx.MockTransport(handle), base_url="http://x"), sleep=waits.append, attempts=3
    ), waits


def test_the_client_gives_up_and_says_why():
    with pytest.raises(ApiError, match="HTTP 503"):
        replying(httpx.Response(503))[0].get("/v1/orders", {})
    with pytest.raises(ApiError, match="HTTP 401"):
        replying(httpx.Response(401))[0].get("/v1/orders", {})
    with pytest.raises(ApiError, match="not JSON"):
        replying(httpx.Response(200, text="{"))[0].get("/v1/orders", {})
    with pytest.raises(ApiError, match="ConnectError"):
        replying(httpx.ConnectError("no"))[0].get("/v1/orders", {})
    c, waits = replying(httpx.Response(429, headers={"retry-after": "7"}), httpx.Response(200, json={"data": []}))
    assert c.get("/v1/orders", {}) == {"data": []} and waits == [7.0]
    c, waits = replying(httpx.Response(429, headers={"retry-after": "soon"}), httpx.Response(200, json={}))
    assert c.get("/v1/orders", {}) == {} and waits == [0.5]
    c, waits = replying(httpx.Response(429, headers={"retry-after": "99999"}), httpx.Response(200, json={}))
    assert c.get("/v1/orders", {}) == {} and waits == [30.0]


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ({"rows": []}, "not a page"),
        ([], "not a page"),
        ({"data": [1]}, "not an object"),
        ({"data": [], "next_cursor": "a"}, "repeats"),
    ],
)
def test_pages_that_are_not_pages(body, why):
    with pytest.raises(ApiError, match=why):
        list(replying(httpx.Response(200, json=body))[0].pages("orders", "2026-01-01"))


def test_limits_of_the_client(monkeypatch):
    from totalsmatch import apiclient

    monkeypatch.setattr(apiclient, "MAX_BODY", 5)
    with pytest.raises(ApiError, match="too large"):
        replying(httpx.Response(200, json={"data": []}))[0].get("/v1/orders", {})
    monkeypatch.undo()
    monkeypatch.setattr(apiclient, "MAX_PAGES", 2)
    n = iter(range(100))
    c = ApiClient(
        httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [], "next_cursor": str(next(n))})),
            base_url="http://x",
        )
    )
    with pytest.raises(ApiError, match="more than 2 pages"):
        list(c.pages("orders", "2026-01-01"))


def test_the_mock_refuses_strangers(month):
    t = TestClient(mockapi.create_api(month, lambda: date(2026, 6, 1), mockapi.Manners(0, 0, 0)))
    ok = {"Authorization": f"Bearer {mockapi.KEY}"}
    assert t.get("/v1/orders").status_code == 401 and t.get("/v1/nothing", headers=ok).status_code == 404
    assert t.get("/v1/orders?cursor=%%%", headers=ok).status_code == 400
    assert len(t.get("/v1/orders?limit=100000", headers=ok).json()["data"]) <= 500


def test_warehouse_urls():
    with pytest.raises(ValueError):
        connect("mysql://x")


def test_money_comes_back_as_decimal(wh):
    v = wh.query("SELECT CAST('1234.50' AS DECIMAL(18,2))")[0][0]
    assert v == Decimal("1234.50") and isinstance(v, Decimal)
