# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
from __future__ import annotations

import asyncio
import functools
import re
import threading
import time
from decimal import Decimal

import pytest
from conftest import make_rows, settings
from fastapi import HTTPException
from fastapi.testclient import TestClient

from totalsmatch import snapshot, synth, web
from totalsmatch.evals import _latest

SNAP = None


def snap():
    global SNAP
    if SNAP is None:
        loads = {
            "runs": [],
            "batches": [],
            "rejects": [{"batch_id": "b", "source": "orders", "row": 1, "reason": "<b>bad</b>", "raw": "x"}],
            "events": [{"source": "orders", "event": "e"}],
            "last_good_run": "",
            "audit_head": "",
        }
        SNAP = snapshot.Snapshot(_latest(synth.make(5, days=31).rows), settings(), loads, "a test")
    return SNAP


@pytest.fixture
def make(monkeypatch):
    def go(s=None, **env):
        for k, v in {"TM_DEMO": "1", "TM_COOKIE_SECURE": "0", **env}.items():
            monkeypatch.setenv(k, v)
        app = web.create_app(s or snap())
        return lambda: TestClient(app, base_url="http://testserver", follow_redirects=False)

    return go


@pytest.fixture
def c(make):
    return make()()


def csrf(c, path="/upload"):
    m = re.search(r'name="csrf" value="([0-9a-f]{64})"', c.get(path).text)
    assert m
    return m[1]


def first(c, path, pattern):
    m = re.search(pattern, c.get(path).text)
    assert m, path
    return m[1]


def question(c, reason="", nth=0):
    return re.findall(r'href="/questions/([0-9a-f]{12})["?]', c.get(f"/questions?reason={reason}").text)[nth]


def answer(c, key, choice, who="Ada", reason="asked"):
    return c.post(
        f"/questions/{key}", data={"csrf": csrf(c, f"/questions/{key}"), "choice": choice, "who": who, "reason": reason}
    )


PAGES = [
    "/",
    "/questions",
    "/matches",
    "/open",
    "/alerts",
    "/proof",
    "/sales",
    "/loads",
    "/upload",
    "/audit",
    "/quality",
    "/about",
    "/report",
]


@pytest.mark.parametrize("path", PAGES)
def test_every_page_answers_and_runs_no_script(c, path):
    r = c.get(path)
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "script-src 'none'" in csp and "frame-ancestors 'none'" in csp and "form-action 'self'" in csp
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["cache-control"] == "no-store"
    body = r.text.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "<script" not in body and not re.search(r'\son\w+="', body) and not re.search(r"https?://", body)
    if path != "/report":
        assert " style=" not in body


def test_details_open(c):
    for path, pattern in (
        ("/matches", r'href="(/matches/[0-9a-f]{12})"'),
        ("/questions", r'href="(/questions/[0-9a-f]{12})"'),
        ("/alerts", r'href="(/alerts/[0-9a-f]{10})"'),
        ("/open", r'href="(/lines/[^"]+)"'),
    ):
        assert c.get(first(c, path, pattern)).status_code == 200
    for path in (
        "/lines/cash/nothing",
        "/lines/moon/x",
        "/matches/000000000000",
        "/questions/000000000000",
        "/alerts/x",
        "/nope",
    ):
        assert c.get(path).status_code == 404


def test_every_amount_on_every_page_has_two_decimals(c):
    paths = list(PAGES)
    for kind in ("duplicate", "bank_fee", "cancelled", "payout", "currency", "grouped", "chargeback"):
        paths += re.findall(r'href="(/matches/[0-9a-f]{12})"', c.get(f"/matches?kind={kind}").text)[:1]
    paths += re.findall(r'href="(/questions/[0-9a-f]{12})"', c.get("/questions").text)[:8]
    paths += re.findall(r'href="(/alerts/[0-9a-f]{10})"', c.get("/alerts").text)
    for path in paths:
        for text in re.findall(r'<span class="amt">([^<]*)<', c.get(path).text):
            assert re.fullmatch(r"[+−]?[\d\u00a0]+(\.\d{2})?(\u00a0[A-Z]{3})?|[\d.]+( EUR| USD| GBP)?", text), (path, text)


def test_the_number_in_the_menu_is_the_number_of_rows_behind_it(c):
    """One function counts the questions: the menu, the overview, the list and the rows of the list agree."""
    home, api = c.get("/").text, c.get("/api/summary").json()
    badge = [int(n) for n in re.findall(r'Questions for you<span class="n ask">(\d+)</span>', home)]
    assert badge and set(badge) == {api["questions"]}
    rows, page_n = set(), 1
    while True:
        found = re.findall(r'<td class="main"><a href="/questions/([0-9a-f]{12})"', c.get(f"/questions?page_n={page_n}").text)
        if not found or set(found) <= rows:
            break
        rows |= set(found)
        page_n += 1
    assert len(rows) == badge[0], "a click on the number shows that many rows"
    assert f"<strong>{badge[0]}</strong> questions" in c.get("/questions").text
    # the row of the bank on the overview leads to a list of as many rows as it says
    said = re.search(
        r"Waiting for your answer</a><span class=\"more\">(\d+) of the (\d+) questions?: the bank lines?"
        r"(?: \((\d+) questions touch the bank\))?",
        home,
    )
    assert said and int(said[2]) == badge[0], "the link names the same whole as the count beside it"
    said = (said[0], said[1], said[3])
    bank = c.get("/questions?leg=cash").text
    assert f"Showing {said[2] or said[1]} of {badge[0]} questions, filter:" in bank


def test_the_overview_shows_the_proof(c):
    html, api = c.get("/").text, c.get("/api/summary").json()
    assert api["ties"] and api["bridge_ties"] and api["difference"] == "0.00"
    # the first screen says what is not finished, and never that everything agrees while questions wait
    assert "Not everything is explained yet" in html and "ties to the cent" not in html and api["questions"] > 0
    assert "waits for your answer" in html and "has no document yet" in html and "largest" in html
    assert "Stop any time: every answer can be taken back." in html
    total = Decimal(api["bank_total"])

    def shown(v):
        return f"{Decimal(v):,.2f}".replace(",", "\u00a0")

    for k in ("bank_explained", "bank_asked", "bank_open"):
        assert shown(api[k]) in html, k
    # the sum of all questions is another thing than the bank's sum in question: the page says so in words
    assert f"<strong>{api['questions']}</strong> questions wait for you" in html and " about bank lines + " in html
    n = api["questions"]
    # one unit, the question, on the count, the button and the link to the list; a question nobody can answer here is not asked
    assert "Is that what happened?" not in html and f" of the {n} questions: the bank line" in html and ", as a list" in html
    assert ("Start with the 10 largest questions" if n > 10 else "largest first") in html
    # what the program has done already is said beside what waits, and what is not explained comes before what agrees
    done = re.search(r"the program explained ([\d\u00a0 ]+) of the ([\d\u00a0 ]+) bank lines by itself", html)
    alone, lines = (int(re.sub(r"\D", "", x)) for x in done.groups())
    assert lines == api["bank_lines"] and 0 < alone < lines, "from the data, and less than all while questions wait"
    assert html.index("Not explained yet") < html.index("documents and bank agree to the cent")
    assert '<details class="fold" open' not in html, "what only some people need is folded, under a name"
    assert f"{total:,.2f}".replace(",", " ") in html
    assert Decimal(api["bank_explained"]) + Decimal(api["bank_asked"]) + Decimal(api["bank_open"]) == total
    assert c.get("/health").json()["ok"] is True
    assert len(c.get("/api/questions").json()) == api["questions"] and c.get("/api/alerts").json()


def test_an_answer_is_recorded_and_can_be_taken_back(c):
    n = c.get("/api/summary").json()["questions"]
    key = question(c, "short_payment")
    choice = first(c, f"/questions/{key}", r'name="choice" value="([0-9a-f]{12})"')
    r = answer(c, key, choice)
    assert r.status_code == 303
    s = c.get("/api/summary").json()
    assert s["questions"] == n - 1 and s["confirmed"] == 1 and s["difference"] == "0.00" and s["ties"]
    assert "Recorded as" in c.get(r.headers["location"]).text
    log = c.get("/audit").text
    assert "Ada" in log and "nothing was altered" in log
    r = c.post("/audit/1/revoke", data={"csrf": csrf(c), "who": "Ada", "reason": "wrong"})
    assert r.status_code == 303 and c.get("/api/summary").json()["questions"] == n
    assert c.post("/audit/1/revoke", data={"csrf": csrf(c), "who": "Ada", "reason": "again"}).status_code == 409


def test_leaving_open_needs_a_reason_and_an_answer_needs_a_name(c):
    key = question(c)
    assert answer(c, key, "leave", reason="").status_code == 409
    assert answer(c, key, "leave", who=" ").status_code == 409
    assert answer(c, key, "").status_code == 409
    assert answer(c, key, "ffffffffffff").status_code == 409
    n = c.get("/api/summary").json()["questions"]
    assert answer(c, key, "leave", reason="waiting").status_code == 303
    assert c.get("/api/summary").json()["questions"] == n - 1
    assert answer(c, question(c), "leave").status_code == 303


def test_undo_makes_a_question(c):
    key = first(c, "/matches?leg=cash&kind=exact", r'href="/matches/([0-9a-f]{12})"')
    tok = csrf(c, f"/matches/{key}")
    assert c.post(f"/matches/{key}/undo", data={"csrf": tok, "who": "Ada", "reason": ""}).status_code == 409
    assert c.post(f"/matches/{key}/undo", data={"csrf": tok, "who": "Ada", "reason": "no"}).status_code == 303
    assert c.get(f"/matches/{key}").status_code == 404
    assert "A person undid a match of this line (no)" in c.get("/questions?reason=undone").text
    q = question(c, "undone")
    choice = first(c, f"/questions/{q}", r'name="choice" value="([0-9a-f]{12})"')
    answer(c, q, choice)
    assert "by Ada" in c.get(f"/matches/{key}").text  # confirmed by a person now
    c.post(f"/matches/{key}/undo", data={"csrf": tok, "who": "Ada", "reason": "back"})
    assert question(c, "undone")


def test_visitors_do_not_see_each_other(make):
    new = make()
    a, b = new(), new()
    key = question(a)
    answer(a, key, "leave", reason="mine")
    assert a.get("/api/summary").json()["questions"] + 1 == b.get("/api/summary").json()["questions"]
    assert "mine" in a.get("/audit").text and "mine" not in b.get("/audit").text
    a.post("/reset", data={"csrf": csrf(a)})
    assert a.get("/api/summary").json() == b.get("/api/summary").json()
    other = csrf(b)
    assert a.post("/reset", data={"csrf": other}).status_code == 403  # another visitor's token


def test_forms_without_the_token_are_refused(c):
    key = question(c)
    for data in ({}, {"csrf": "x"}, {"csrf": "é"}):
        assert c.post(f"/questions/{key}", data=data | {"choice": "leave", "who": "a", "reason": "b"}).status_code == 403
    for path in ("/reset", "/matches/x/undo", "/audit/1/revoke", "/logout"):
        assert c.post(path, data={}).status_code == 403
    assert c.post("/upload", files={"file": ("a.csv", b"x")}).status_code == 403
    assert c.get("/reset").status_code == 405


def upload(c, data, source="bank_lines", name="f.csv"):
    """The first step: the file is read and shown. Nothing is written."""
    return c.post("/upload", data={"csrf": csrf(c, "/upload"), "source": source}, files={"file": (name, data, "text/csv")})


def write(c, shown):
    """The second step: the person says yes to what was shown."""
    ticket = re.search(r'name="ticket" value="([0-9a-f]{24})"', shown.text)
    assert ticket, "nothing to write is offered"
    return c.post("/upload/write", data={"csrf": csrf(c, "/upload"), "ticket": ticket[1]})


LATE = b"line_id;Account;Booking date;currency;amount;Name;Remittance\nX1;MAIN-EUR;31.05.2026;EUR;1.234,56;NEW PAYER;late\nX2;MAIN-EUR;32.05.2026;EUR;1,00;a;b\n"


def test_an_upload_is_shown_before_it_is_written(c):
    n = c.get("/api/summary").json()
    r = upload(c, LATE)
    assert r.status_code == 200 and "Nothing is written yet" in r.text
    assert (
        "NEW PAYER" in r.text and "Left out, and why" in r.text and "32.05.2026" in r.text
    )  # what is added, what is not, and why
    assert c.get("/api/summary").json() == n and "f.csv" not in c.get("/loads").text, "looking changes nothing"
    assert "Added a file" not in c.get("/audit").text


def test_an_upload_is_idempotent_and_keeps_the_totals(c):
    n = c.get("/api/summary").json()
    r = write(c, upload(c, LATE))
    assert r.status_code == 200 and "1 new, 0 changed, 0 already there, 1 left out" in r.text
    s = c.get("/api/summary").json()
    assert s["bank_lines"] == n["bank_lines"] + 1 and s["difference"] == "0.00"
    assert Decimal(s["bank_total"]) == Decimal(n["bank_total"]) + Decimal("1234.56")
    again = upload(c, LATE)
    assert "Nothing in this file is new" in again.text and 'name="ticket"' not in again.text
    assert c.get("/api/summary").json()["bank_total"] == s["bank_total"]
    assert "f.csv" in c.get("/loads").text and "Added a file" in c.get("/audit").text


def test_an_uploaded_file_can_be_taken_back(c):
    n = c.get("/api/summary").json()
    done = write(c, upload(c, LATE))
    back = re.search(r'action="(/upload/\d+/back)"', done.text)
    assert back and "Take this file back" in done.text
    assert (
        "32.05.2026" not in c.get("/loads").text and "A date that does not exist" in c.get("/loads").text
    )  # its lost row is listed
    assert c.post(back[1], data={"csrf": "x"}).status_code == 403
    r = c.post(back[1], data={"csrf": csrf(c), "who": "Ada", "reason": "wrong month"})
    assert r.status_code == 303 and r.headers["location"] == "/loads"
    after = c.get("/api/summary").json()
    assert after == n, "the books are what they were before the file"
    page_ = c.get("/loads").text
    assert "is taken back: 1 row left the books" in page_ and "Taken back" in page_
    assert c.post(back[1], data={"csrf": csrf(c), "who": "Ada"}).status_code == 409, "once is enough"
    log = c.get("/audit").text
    assert "Took back the file of entry 1" in log and "wrong month" in log
    # the same file can come again afterwards
    assert "1 new, 0 changed" in write(c, upload(c, LATE)).text


def test_a_file_that_is_not_held_any_more_says_so(c):
    r = c.post("/upload/write", data={"csrf": csrf(c), "ticket": "0" * 24})
    assert r.status_code == 409 and "Choose it again" in r.text and 'type="file"' in r.text


def test_bad_uploads(c, make):
    assert upload(c, b"a,b\n1,2\n").status_code == 422
    assert upload(c, b"  ").status_code == 400
    assert upload(c, b"x", source="passwords").status_code == 400
    assert upload(c, b"\x00\x01\x02").status_code == 422
    big = upload(c, b"a" * (web.MAX_BODY + 1000))
    assert big.status_code == 413
    few = make(TM_WRITES_PER_IP="2")()
    assert [upload(few, b"x").status_code for _ in range(3)] == [422, 422, 429]


def test_a_body_that_lies_about_its_length(c):
    def chunks():
        for _ in range(40):
            yield b"a" * 100_000

    r = c.post("/upload", content=chunks(), headers={"content-type": "multipart/form-data; boundary=x"})
    assert r.status_code in (400, 413)


def drive(headers, chunks):
    """The body limit alone, against a body that must not be read further than needed."""
    read, sent = [], []
    queue = list(chunks)

    async def receive():
        read.append(1)
        return {"type": "http.request", "body": queue.pop(0), "more_body": bool(queue)}

    async def send(m):
        sent.append(m)

    async def app(scope, receive, send):
        while (await receive())["more_body"]:
            pass

    asyncio.run(web.BodyLimit(app, limit=10)({"type": "http", "headers": headers}, receive, send))
    return len(read), sent


def test_the_body_limit_reads_no_more_than_it_has_to():
    n, sent = drive([(b"content-length", b"11")], [b"x"])
    assert n == 0 and sent[0]["status"] == 413
    assert drive([(b"content-length", b"lots")], [b"x"])[1][0]["status"] == 413
    assert drive([(b"content-length", b"10")], [b"12345", b"67890"])[0] == 2
    with pytest.raises(HTTPException) as e:  # no length, or a lie: stopped while it arrives
        drive([], [b"123456", b"789012", b"never read"])
    assert e.value.status_code == 413


EVIL = '"><script>alert(1)</script><img src=x onerror=alert(1)>{{7*7}}'


def test_hostile_text_is_only_ever_text(make):
    rows = make_rows(
        invoices=[{"invoice_id": "INV-2026-0001", "amount": "500.00", "customer_name": EVIL}],
        bank_lines=[
            {"line_id": "b1", "amount": "495.00", "text": "INV-2026-0001 " + EVIL, "counterparty": EVIL},
            {"line_id": "b2", "amount": "500.00", "counterparty": EVIL},
        ],
        orders=[{"order_id": "R<i>1", "total": "5.00", "channel": EVIL}],
    )
    c = make(snapshot.Snapshot(rows, settings(name=EVIL), snap().loads, EVIL))()
    key, other = question(c), question(c, nth=1)
    answer(c, key, "leave", who=EVIL, reason=EVIL)
    upload(c, b"line_id,account,booked_on,currency,amount\n1,A,2026-06-01,EUR,ten\n", name=EVIL + ".csv")
    for path in [
        *PAGES,
        f"/questions/{other}",
        "/lines/cash/bank:b1",
        "/matches?q=" + "%22%3E%3Cscript%3E",
        f"/nothing/{EVIL}",
    ]:
        t = c.get(path).text
        assert "<script" not in t and "<img src=x" not in t and "<i>1" not in t
        assert "{{7*7}}" in t or EVIL[:4] not in t


def test_odd_parameters(c):
    for path in (
        "/matches?page_n=-5",
        "/matches?page_n=99999",
        "/matches?leg=x&kind=y&status=z",
        "/open?kind=zzz&leg=q",
        "/questions?reason=%00&q=" + "a" * 500,
    ):
        assert c.get(path).status_code == 200
    assert c.get("/matches?page_n=abc").status_code == 400
    assert c.get("/audit/x/revoke").status_code in (404, 405)
    assert c.get("/api/nothing").json() == {"error": "There is no page at this address."}


def test_filters_narrow(c):
    assert "No match fits" in c.get("/matches?q=zzzzz").text and "No open question fits" in c.get("/questions?q=zzzzz").text
    key = first(c, "/matches?kind=payout", r'href="/matches/([0-9a-f]{12})"')
    assert key in c.get(f"/matches?q={key}").text
    assert "No match fits" in c.get("/matches?status=confirmed").text
    assert "Nothing is open here" in c.get("/open?leg=payouts&kind=order").text or c.get("/open?leg=payouts").status_code == 200


def test_the_workbook_and_the_report(c, make):
    r = c.get("/export.xlsx")
    assert r.status_code == 200 and r.content[:2] == b"PK" and "reconciliation-" in r.headers["content-disposition"]
    assert c.get("/export.xlsx").content == r.content
    assert "Ties to the cent" in c.get("/report").text
    answer(c, question(c), "leave")
    assert c.get("/export.xlsx").content[:2] == b"PK"
    few = make(TM_EXPORTS_PER_IP="1")()
    few.get("/export.xlsx")
    assert few.get("/export.xlsx").status_code == 429


def test_the_sample_file_of_the_demo(c, tmp_path, monkeypatch):
    r = c.get("/sample/late-bank-lines.csv")
    assert r.status_code == 200 and r.text.startswith("line_id;")
    monkeypatch.setattr(web, "HOME", tmp_path)
    assert c.get("/sample/late-bank-lines.csv").status_code == 404


# ── real books ───────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def real(make, tmp_path):
    return make(TM_DEMO="0", TM_ACCESS_CODE="correct horse", TM_AUDIT=str(tmp_path / "audit.db"))


def log_in(c, access="correct horse", who="Ada"):
    tok = csrf(c, "/login")
    return c.post("/login", data={"csrf": tok, "who": who, "access": access})


def test_real_books_need_the_code(real, monkeypatch):
    c = real()
    assert c.get("/").headers["location"] == "/login" and c.get("/api/summary").status_code == 401
    assert c.get("/health").status_code == 200 and c.get("/static/app.css").status_code == 200
    assert log_in(c, "wrong").status_code == 403 and log_in(c, who=" ").status_code == 403
    before = c.cookies.get("tm_session")
    assert log_in(c).status_code == 303
    assert c.cookies.get("tm_session") != before and c.get("/").status_code == 200  # a new session after login
    assert c.post("/reset", data={"csrf": csrf(c)}).status_code == 403
    c.post("/logout", data={"csrf": csrf(c)})
    assert c.get("/").status_code == 303


def test_wrong_codes_run_out(real):
    c = real()
    for _ in range(10):
        log_in(c, "wrong")
    assert "Too many attempts" in log_in(c).text


def test_real_books_are_shared_and_survive_a_restart(real, make, tmp_path):
    a, b = real(), real()
    log_in(a)
    log_in(b, who="Bob")
    key = question(a)
    answer(a, key, "leave", who="Mallory")  # the name in the form does not count
    log = b.get("/audit").text
    assert ">Ada<" in log and "Mallory" not in log
    n = b.get("/api/summary").json()["questions"]
    again = make(TM_DEMO="0", TM_ACCESS_CODE="correct horse", TM_AUDIT=str(tmp_path / "audit.db"))()
    log_in(again)
    assert again.get("/api/summary").json()["questions"] == n


def test_it_does_not_start_open(monkeypatch):
    for code in ("", "short"):
        monkeypatch.setenv("TM_DEMO", "0")
        monkeypatch.setenv("TM_ACCESS_CODE", code)
        with pytest.raises(RuntimeError):
            web.create_app(snap())


def test_the_demo_has_no_login(c):
    assert c.get("/login").headers["location"] == "/"
    assert c.post("/login", data={"csrf": csrf(c)}).status_code == 404


# ── limits ───────────────────────────────────────────────────────────────────────────────────────


def test_rate_limiter():
    r = web.RateLimiter(2, 10, max_ips=2)
    assert [r.allow("a", t) for t in (0, 1, 2, 10.5)] == [True, True, False, True]
    r.allow("b", 11)
    r.allow("c", 11)
    assert len(r.hits) == 2


def test_sessions_end_and_busy_demos_drop_the_oldest_changes():
    s = web.Sessions(ttl_s=10, max_all=3, max_changed=2)
    made = [s.new() for _ in range(5)]
    for n, x in enumerate(made):
        x.who = f"person {n}"
        s.keep(x)
    assert s.get(made[0].id) is None and s.get(made[4].id) is not None
    assert s.get(made[4].id, time.time() + 11) is None and s.get("nobody") is None
    reader = s.new()
    s.keep(reader)
    assert s.get(reader.id) is None and s.known(reader.id) is not None, "a reader is known by his cookie and not kept"
    assert s.known("made.up") is None and s.known("") is None and s.known(reader.id + "0") is None
    s = web.Sessions(max_changed=2)
    made = [s.new() for _ in range(3)]
    books = [s.own_books(x, object) for x in made]
    assert made[0].books is None and made[0].flash and made[2].books is books[2]
    assert s.own_books(made[2], object) is books[2]


def test_many_at_once(make):
    """Sixteen visitors answer at the same time; every one sees only his own answer, and everything ties."""
    new = make()
    out = []

    def visit():
        c = new()
        answer(c, question(c), "leave", reason="x")
        s = c.get("/api/summary").json()
        out.append((s["questions"], s["difference"], s["ties"]))

    n = new().get("/api/summary").json()["questions"]
    ts = [threading.Thread(target=visit) for _ in range(16)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert out == [(n - 1, "0.00", True)] * 16


def test_a_model_opinion_is_shown_but_cannot_answer(make, monkeypatch):
    from totalsmatch.suggest import Suggestion

    c = make()()
    key = question(c, "short_payment")
    choice = first(c, f"/questions/{key}", r'name="choice" value="([0-9a-f]{12})"')
    fresh = make()
    monkeypatch.setattr(web, "suggest", lambda *a: Suggestion(choice, "It <b>fits</b>.", "line", "answer", "m", "0"))
    html = fresh().get(f"/questions/{key}").text
    assert "a model would choose this" in html and "&lt;b&gt;fits" in html and "checked" not in html


# ── the first audit ──────────────────────────────────────────────────────────────────────────────


def test_visitors_without_a_session_push_nobody_out(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "Sessions", functools.partial(web.Sessions, max_all=20))
    for k, v in {"TM_DEMO": "0", "TM_ACCESS_CODE": "long enough code", "TM_COOKIE_SECURE": "0"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("TM_AUDIT", str(tmp_path / "audit.db"))
    app = web.create_app(snap())
    ada = TestClient(app, base_url="http://testserver", follow_redirects=False)
    ada.post("/login", data={"csrf": csrf(ada, "/login"), "who": "Ada", "access": "long enough code"})
    assert ada.get("/api/summary").status_code == 200
    bare = TestClient(app, base_url="http://testserver", follow_redirects=False)
    for path in ("/login", "/health", "/", "/nothing"):
        for _ in range(60):
            bare.cookies.clear()
            bare.get(path)
    assert ada.get("/api/summary").status_code == 200
    first_cookie = ada.cookies.get(web.SESSION)
    ada.post("/login", data={"csrf": csrf(ada, "/login"), "who": "Bob", "access": "long enough code"})
    assert ada.cookies.get(web.SESSION) != first_cookie and ada.get("/api/summary").status_code == 200
    old = TestClient(app, base_url="http://testserver", follow_redirects=False, cookies={web.SESSION: first_cookie})
    assert old.get("/api/summary").status_code == 401, "the session from before the login is gone"
    ada.post("/logout", data={"csrf": csrf(ada)})
    assert ada.get("/api/summary").status_code == 401


def test_nothing_about_the_books_is_shown_before_the_login(real):
    c = real()
    shop = settings().name.split()[0]
    for path in ("/login", "/login/x", "/static/x", "/health", "/nothing", "/questions", "/health/x", "/api/nothing"):
        r = c.get(path)
        assert shop not in r.text and "Questions" not in r.text and "items" not in r.text, path
    assert set(c.get("/health").json()) == {"ok", "version"} and c.get("/static/x").status_code == 404


def test_behind_a_proxy_the_limits_count_per_visitor(make, monkeypatch):
    monkeypatch.setenv("TM_EXPORTS_PER_IP", "1")

    def export(c, ip):
        return c.get("/export.xlsx", headers={"x-forwarded-for": ip}).status_code

    c = make(TM_PROXY_HOPS="1")()
    assert [export(c, ip) for ip in ("10.0.0.1", "10.0.0.2", "6.6.6.6, 10.0.0.1")] == [200, 200, 429]
    c = make(TM_PROXY_HOPS="0")()
    assert [export(c, ip) for ip in ("10.0.0.1", "10.0.0.2")] == [200, 429], "without a trusted proxy the header is not believed"


def test_a_charge_that_names_two_amounts_does_not_take_the_console_down(make):
    rows = make_rows(
        orders=[{"order_id": "R1", "total": "100.00"}],
        processor_txns=[
            {"txn_id": "t1", "amount": "100.00", "currency": "EUR", "gross": "90.00", "fee": "1.00", "order_ref": "R1"}
        ],
    )
    loads = {"runs": [], "batches": [], "rejects": [], "events": [], "last_good_run": "", "audit_head": ""}
    c = make(snapshot.Snapshot(rows, settings(), loads, "a test"))()
    for path in ("/", "/audit", "/upload", "/questions", "/proof", "/matches", "/report", "/health"):
        assert c.get(path).status_code == 200, path
    head = "txn_id,processor,type,created_at,currency,amount,settle_currency,gross,fee,net,order_ref\n"
    bad = head + "t2,cardway,charge,2026-06-01 10:01:00,EUR,100.00,EUR,90.00,1.00,89.00,R1\n"
    r = c.post("/upload", data={"csrf": csrf(c), "source": "processor_txns"}, files={"file": ("t.csv", bad.encode(), "text/csv")})
    assert r.status_code == 200 and "differ, both in EUR" in r.text
    assert c.post("/reset", data={"csrf": csrf(c)}).status_code == 303 and c.get("/").status_code == 200


def test_uploads_into_one_copy_of_the_books_have_an_end(make, monkeypatch):
    c = make()()
    head = "line_id,account,booked_on,currency,amount,counterparty,text\n"

    def show(n):
        return upload(c, (head + f"Z{n},A,2026-05-05,EUR,1.00,x,y\n").encode(), name="b.csv")

    assert write(c, show(1)).status_code == 200
    held = show(2)  # looked at while there was room
    assert held.status_code == 200
    monkeypatch.setattr(web, "MAX_UPLOADED", 0)
    assert show(3).status_code == 409 and "Take a file back" in show(3).text
    assert write(c, held).status_code == 409, "what was looked at before does not get past the end either"


def test_a_busy_demo_drops_the_oldest_copy_and_says_so():
    s = web.Sessions(max_changed=1)
    a, b = s.new(), s.new()
    first = s.own_books(a, object)
    assert s.own_books(a, object) is first, "one's own changes are never what is dropped"
    s.own_books(b, object)
    assert a.books is None and a.flash[0][0] == "warn" and b.flash == []
    s.keep(a)
    early = web.Sessions(max_changed=1)
    first_seen, later = early.new(), early.new()
    first_seen.who = "Ada"
    early.keep(first_seen)  # kept long before it changed anything
    early.own_books(later, object)
    assert early.own_books(first_seen, object) is first_seen.books is not None and later.books is None
    assert s.own_books(b, object) is b.books and b.flash == []


def test_what_is_missing_from_the_numbers_is_on_every_page(make):
    rows = make_rows(orders=[{"order_id": "R1", "total": "100", "currency": "JPY"}])
    outside = {
        "refused": [{"source": "orders", "origin": "orders-9.csv", "reason": "required column missing: total"}],
        "rejected": [],
    }
    loads = {"runs": [], "batches": [], "rejects": [], "events": [], "last_good_run": "", "audit_head": "", "outside": outside}
    c = make(snapshot.Snapshot(rows, settings(), loads, "a test"))()
    for path in ("/", "/proof", "/loads", "/questions", "/matches", "/open", "/audit"):
        assert "1 file refused whole, 1 amount in a currency without a rate" in c.get(path).text, path
    assert "orders-9.csv" in c.get("/loads").text and "orders-9.csv" in c.get("/").text


def test_a_broken_log_is_on_every_page_and_takes_no_answer(monkeypatch, tmp_path):
    from totalsmatch.audit import AuditLog

    log = AuditLog(tmp_path / "audit.db")
    log.append("Ada", "note", {})
    log.db.execute("DROP TRIGGER log_no_update")
    log.db.execute("UPDATE log SET who = 'Eve'")
    for k, v in {"TM_DEMO": "0", "TM_ACCESS_CODE": "long enough code", "TM_COOKIE_SECURE": "0"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("TM_AUDIT", str(tmp_path / "audit.db"))
    c = TestClient(web.create_app(snap()), base_url="http://testserver", follow_redirects=False)
    c.post("/login", data={"csrf": csrf(c, "/login"), "who": "Ada", "access": "long enough code"})
    assert "No answer of a person is applied" in c.get("/").text and c.get("/audit").status_code == 200
    assert answer(c, question(c), "leave", reason="x").status_code == 409
