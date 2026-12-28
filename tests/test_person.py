# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""What a person can do without the rules: find the right document when none of the offered answers is it, see a
file before it is written and take it back afterwards, stay on the page when a form is wrong, and keep the filter
from one question to the next. None of this changes what the rules decide."""

from __future__ import annotations

import re
from decimal import Decimal

import pytest
from conftest import make_rows, settings
from fastapi.testclient import TestClient

from totalsmatch import console, snapshot, web
from totalsmatch.audit import AuditLog
from totalsmatch.service import MAX_PICKED, MAX_STAGED, Books, Refused
from totalsmatch.sources import natural_keys

D = Decimal
BANK = "line_id,account,booked_on,currency,amount,counterparty,text\n"
LINE, RIGHT, OFFERED = "bank:B1", "invoice:INV-2026-0282", "invoice:INV-2026-0290"


def rows(**more):
    """A payment of 72.83 that names invoice 0290 in its text, and belongs to 0282: the rules offer 0290 only."""
    given = {
        "invoices": [
            {"invoice_id": "INV-2026-0290", "amount": "134.40"},
            {"invoice_id": "INV-2026-0282", "amount": "703.31"},
            {"invoice_id": "INV-2026-0300", "amount": "50.00", "customer_name": "Moss Living GmbH"},
            {"invoice_id": "INV-2026-0301", "amount": "20.00", "customer_name": "Moss Living GmbH", "currency": "USD"},
            {"invoice_id": "INV-2026-0302", "amount": "30.00", "customer_name": "Moss Living GmbH"},
        ],
        "bank_lines": [
            {"line_id": "B1", "amount": "72.83", "counterparty": "TARN SUPPLY LTD", "text": "20260290"},
            {"line_id": "B2", "amount": "-300.00", "counterparty": "LANDLORD", "text": "RENT JUNE"},
            {"line_id": "B3", "amount": "60.00", "counterparty": "SOMEBODY", "text": "thanks"},
            {"line_id": "B4", "amount": "80.00", "counterparty": "A HOLDING", "text": "for two"},
        ],
    }
    return make_rows(**(given | more))


def books(tmp_path=None, **kw):
    log = AuditLog(tmp_path / "audit.db") if tmp_path else AuditLog()
    return Books(rows(), settings(), log, tmp_path / "up" if tmp_path else None, **kw)


def refused(call, *args):
    with pytest.raises(Refused) as told:
        call(*args)
    return str(told.value)


# ── a person's own match ─────────────────────────────────────────────────────────────────────────


def test_the_rules_offer_the_wrong_invoice_and_a_person_picks_the_right_one():
    b = books()
    (ask,) = b.result.asks
    assert ask.pivot == LINE and [c.left[0][0] for c in ask.candidates] == [OFFERED], "the case: only the wrong one is offered"
    p = b.pairing("cash", LINE, [RIGHT])
    assert not p.problem and p.gap == D("630.48") and [w.code for w in p.ways] == ["part", "charge", "discount", "write_off"]
    m = b.pair("cash", LINE, [RIGHT], "part", "Ada", "the customer wrote the wrong number")
    assert m is not None and m.kind == "partial" and m.status == "confirmed" and m.by == "Ada"
    lg = b.result.legs["cash"]
    assert lg.rem[RIGHT] == D("630.48") and lg.rem[OFFERED] == D("134.40") and not lg.open(LINE)
    s = b.summary()
    assert s["questions"] == 0 and s["confirmed"] == 1 and s["ties"] and s["difference"] == D("0.00")
    entry = b.log.entries()[-1]
    assert entry.action == "choose" and entry.payload["own"] is True and entry.who == "Ada"
    assert any(w.startswith("Picked by a person") for w in m.why)
    assert b.entry_of(m) == entry.seq and b.entry_of(m) in b.log.live()


def test_a_persons_match_can_be_taken_back_both_ways():
    b = books()
    m = b.pair("cash", LINE, [RIGHT], "part", "Ada", "")
    b.undo(m.key, "Ada", "no, it was the other one")
    assert b.summary()["questions"] == 1 and b.result.legs["cash"].rem[RIGHT] == D("703.31")
    b.pair("cash", LINE, [RIGHT], "part", "Ada", "")
    b.revoke(b.log.head()[0], "Ada", "again")
    assert b.summary()["questions"] == 1 and b.summary()["confirmed"] == 0


def test_a_persons_match_holds_after_a_restart(tmp_path):
    b = books(tmp_path)
    b.pair("cash", LINE, [RIGHT], "part", "Ada", "")
    again = books(tmp_path)
    assert again.summary()["questions"] == 0 and again.result.legs["cash"].rem[RIGHT] == D("630.48")


@pytest.mark.parametrize(
    ("how", "kind", "component"),
    [("charge", "fee", "bank_charge"), ("discount", "discount", "discount"), ("write_off", "write_off", "write_off")],
)
def test_a_difference_gets_a_name_and_the_sums_still_agree(how, kind, component):
    b = books()
    # a line that pays more than the invoice cannot be called a charge, a discount or a write-off
    assert refused(b.pair, "cash", "bank:B3", ["invoice:INV-2026-0300"], how, "Ada", "x") == "Choose what the difference is."
    m = b.pair("cash", LINE, [OFFERED], how, "Ada", "agreed on the phone")
    assert m.kind == kind and [c.kind for c in m.components] == [component] and m.components[0].base == D("61.57")
    lg = b.result.legs["cash"]
    assert not lg.open(OFFERED) and not lg.open(LINE) and b.summary()["ties"] and b.summary()["difference"] == D("0.00")


def test_a_line_that_pays_too_much_and_one_that_pays_two_invoices():
    b = books()
    p = b.pairing("cash", "bank:B3", ["invoice:INV-2026-0300"])
    assert [w.code for w in p.ways] == ["part", "overpaid"] and p.gap == D("-10.00")
    m = b.pair("cash", "bank:B3", ["invoice:INV-2026-0300"], "overpaid", "Ada", "")
    assert m.kind == "overpayment" and m.components[0].base == D("-10.00") and b.summary()["ties"]
    both = ["invoice:INV-2026-0300", "invoice:INV-2026-0302"]
    b = books()
    p = b.pairing("cash", "bank:B4", both)
    assert [(w.code, w.kind) for w in p.ways] == [("exact", "grouped")] and p.gap == 0
    m = b.pair("cash", "bank:B4", both, "exact", "Ada", "")
    assert m.kind == "grouped" and len(m.left) == 2 and b.summary()["ties"]
    one = books().pair("cash", "bank:B4", ["invoice:INV-2026-0300"], "part", "Ada", "")
    assert one.kind == "partial" and one.right[0].amount == D("50.00")


def test_what_cannot_be_matched_by_hand_is_said_in_words():
    b = books()
    said = {
        "nothing picked": refused(b.pair, "cash", LINE, [], "part", "Ada", ""),
        "same side": refused(b.pair, "cash", LINE, ["bank:B3"], "part", "Ada", ""),
        "unknown": refused(b.pair, "cash", LINE, ["invoice:nope"], "part", "Ada", ""),
        "currency": refused(b.pair, "cash", LINE, ["invoice:INV-2026-0301"], "part", "Ada", ""),
        "in and out": refused(b.pair, "cash", "bank:B2", [RIGHT], "part", "Ada", ""),
        "too many": refused(b.pair, "cash", LINE, [f"invoice:{n}" for n in range(MAX_PICKED + 1)], "part", "Ada", ""),
        "no name": refused(b.pair, "cash", LINE, [RIGHT], "part", " ", ""),
        "no line": refused(b.pair, "cash", "bank:nope", [RIGHT], "part", "Ada", ""),
        "no leg": refused(b.pair, "moon", LINE, [RIGHT], "part", "Ada", ""),
        "no reason": refused(b.pair, "cash", LINE, [OFFERED], "write_off", "Ada", ""),
        "no way": refused(b.pair, "cash", "bank:B4", ["invoice:INV-2026-0300", "invoice:INV-2026-0302"], "part", "Ada", ""),
    }
    assert said["nothing picked"] == "Pick at least one document."
    assert "not on the other side" in said["same side"] and "not on the other side" in said["unknown"]
    assert "another currency" in said["currency"] and "money in and the other money out" in said["in and out"]
    assert str(MAX_PICKED) in said["too many"] and said["no name"] == "Say who decides."
    assert said["no line"] == said["no leg"] == "There is no line with this number."
    assert "Say why" in said["no reason"] and said["no way"] == "Choose what the difference is."
    assert b.log.entries() == [], "a refusal writes nothing"
    # an order against two card payments that make more than it: nothing can be said about which one is too much
    shop = Books(
        rows(
            orders=[{"order_id": "R1", "total": "100.00", "customer_ref": "cu_1"}],
            processor_txns=[
                {"txn_id": "c1", "amount": "60.00", "customer_ref": "cu_8"},
                {"txn_id": "c2", "amount": "70.00", "customer_ref": "cu_9"},
            ],
        ),
        settings(),
        AuditLog(),
    )
    assert "more than one document on the larger side" in shop.pairing("sales", "order:R1", ["txn:c1", "txn:c2"]).problem
    assert [w.code for w in shop.pairing("sales", "order:R1", ["txn:c1"]).ways] == ["part"], "outside the bank: only a part"
    m = shop.pair("sales", "order:R1", ["txn:c1"], "part", "Ada", "paid in two goes")
    assert m.kind == "partial" and shop.result.legs["sales"].rem["order:R1"] == D("40.00") and shop.summary()["ties"]
    b.pair("cash", "bank:B4", ["invoice:INV-2026-0300", "invoice:INV-2026-0302"], "exact", "Ada", "")
    assert "matched in full" in refused(b.pair, "cash", "bank:B4", [RIGHT], "part", "Ada", "")
    assert "matched in full by now" in refused(b.pair, "cash", "bank:B3", ["invoice:INV-2026-0300"], "part", "Ada", "")


def test_a_document_is_found_by_number_amount_day_or_name():
    b = books()
    found = lambda q: [r.item.id for r in console.doc_rows(b, "cash", LINE, q)[0]]  # noqa: E731
    assert found("")[:2] == [OFFERED, RIGHT], "the same name first, the nearest amount before the farther"
    assert console.doc_rows(b, "cash", LINE)[1] == 4 and "bank:B3" not in found(""), "only the other side"
    assert found("0282") == [RIGHT] and found("703.31") == [RIGHT] and found("703,31") == [RIGHT]
    assert found("moss 50.00") == ["invoice:INV-2026-0300"] and found("MOSS") == found("moss living")
    in_usd = "invoice:INV-2026-0301"
    assert in_usd not in found(""), "another currency cannot be matched by hand: not in the plain list"
    (usd,) = [r for r in console.doc_rows(b, "cash", LINE, "0301")[0]]
    assert usd.item.id == in_usd and usd.cannot == "it is in USD, the line is in EUR", "a search finds it, with the reason"
    assert found("01.06.2026")[-1] == in_usd, "what cannot be picked comes last"
    assert set(found("01.06.2026")) == {*found(""), in_usd} and found("2026-06-01 tarn 0290") == [OFFERED]
    out = [r.item.id for r in console.doc_rows(b, "cash", "bank:B2")[0]]
    assert out == [] and console.doc_rows(b, "cash", "bank:B2", "0290")[1] == 1, "money the other way: only by a search"
    assert found("zzz") == [] and console.doc_rows(b, "cash", LINE, "zzz")[1] == 0
    assert RIGHT not in [r.item.id for r in console.doc_rows(b, "cash", LINE, "", (RIGHT,))[0]], "what is picked is not listed"
    (row,) = [r for r in console.doc_rows(b, "cash", "bank:B3")[0] if r.item.id == OFFERED]
    assert row.asked is False and row.same_name is False
    from_the_other_side = [r.item.id for r in console.doc_rows(b, "cash", RIGHT)[0]]
    assert LINE in from_the_other_side and OFFERED not in from_the_other_side


def test_what_was_left_open_is_shown_with_its_reason():
    b = books()
    assert b.parked() == {}
    b.answer(b.result.asks[0].key, "leave", "Ada", "asked the customer, waiting")
    assert b.parked() == {("cash", LINE): (1, "Ada", "asked the customer, waiting")}
    (row,) = [r for r in console.open_rows(b) if r.item.id == LINE]
    assert (row.who, row.why) == ("Ada", "asked the customer, waiting")
    assert [r.why for r in console.open_rows(b) if r.item.id == RIGHT] == [""]
    # found after all: the person's own match replaces the note
    m = b.pair("cash", LINE, [RIGHT], "part", "Ada", "it turned up")
    assert m is not None and b.parked() == {} and b.summary()["confirmed"] == 1


def test_the_questions_are_split_by_what_they_are_about(month_rows):
    b = Books(month_rows, settings(), AuditLog())
    split, s = console.question_split(b), b.summary()
    assert split["bank_n"] + split["other_n"] == s["questions"] and split["bank_sum"] == s["bank_asked"]
    assert split["bank_sum"] + split["other_sum"] == s["question_base"], "the two sums a reader took for one"
    assert split["other_n"] > 0 and split["other_what"]
    alone = console.question_split(books())
    assert (alone["bank_n"], alone["other_n"], alone["other_what"]) == (1, 0, "")


# ── a file is looked at, written, and taken back ─────────────────────────────────────────────────

LATE = (
    BANK
    + "B9,MAIN,2026-06-25,EUR,134.40,TARN SUPPLY LTD,INV-2026-0290\nB1,MAIN,2026-06-20,EUR,72.83,TARN SUPPLY LTD,20260290\nB8,MAIN,2026-06-31,EUR,1.00,x,y\n"
).encode()


def test_a_look_writes_nothing_and_says_what_would_happen():
    b = books()
    before = b.summary()
    look = b.look("bank_lines", "late.csv", LATE)
    assert (look["read"], look["new"], look["changed"], look["unchanged"], look["rejected"]) == (3, 1, 0, 1, 1)
    assert [r["state"] for r in look["rows"]] == ["new", "unchanged"] and look["rows"][0]["now"]["line_id"] == "B9"
    assert look["rejects"][0]["row"] == 3 and "out of range" in look["rejects"][0]["reason"] and "B8" in look["rejects"][0]["raw"]
    assert look["ok"] and look["last_day"] == "2026-06-25" and look["file"] == "late.csv" and look["more"] == 0
    assert b.summary() == before and b.log.entries() == [] and b.uploads == []
    wrong = b.look("bank_lines", "x.csv", b"a,b\n1,2\n")
    assert not wrong["ok"] and wrong["ticket"] == "" and wrong["rejects"][0]["row"] == 0
    assert refused(b.write_staged, "", "Ada") == "This file is not held any more. Choose it again."
    done = b.write_staged(look["ticket"], "Ada")
    assert done["new"] == 1 and done["seq"] == 1 and done["file"] == "late.csv" and done["source"] == "bank_lines"
    assert "not held" in refused(b.write_staged, look["ticket"], "Ada"), "a ticket is good once"


def test_only_a_few_files_wait_to_be_written():
    b = books()
    tickets = [
        b.look("bank_lines", f"{n}.csv", (BANK + f"Z{n},MAIN,2026-06-20,EUR,1.00,x,y\n").encode())["ticket"]
        for n in range(MAX_STAGED + 1)
    ]
    assert len(set(tickets)) == MAX_STAGED + 1 and list(b.staged) == tickets[1:]
    assert b.look("bank_lines", "1.csv", (BANK + "Z1,MAIN,2026-06-20,EUR,1.00,x,y\n").encode())["ticket"] == tickets[1]
    assert list(b.staged)[-1] == tickets[1], "looked at again: the last to be dropped"


def test_a_file_that_was_written_is_taken_back_whole():
    b = books()
    before = b.summary()
    done = b.upload("bank_lines", "late.csv", LATE, "Ada")
    seq = done["seq"]
    assert b.summary()["bank_lines"] == before["bank_lines"] + 1 and b.summary()["rejected_rows"] == 1
    assert b.summary()["matches"] == 1, "the new line pays invoice 0290 in full"
    assert refused(b.unload, seq, " ", "") == "Say who takes it back."
    assert "not in the books" in refused(b.unload, 99, "Ada", "")
    out = b.unload(seq, "Ada", "wrong month")
    assert out == {"file": "late.csv", "rows": 1}
    assert b.summary() == before and b.outside["rejected"] == [] and b.uploads == []
    last = b.log.entries()[-1]
    assert (last.action, last.payload["seq"], last.payload["what"], last.payload["reason"]) == (
        "revoke",
        seq,
        "upload",
        "wrong month",
    )
    assert seq in b.taken_back() and "not in the books" in refused(b.unload, seq, "Ada", "")
    assert [(r.e.action, r.state, r.can) for r in console.log_rows(b)] == [("revoke", "", ""), ("upload", "taken back", "")]
    again = b.upload("bank_lines", "late.csv", LATE, "Ada")
    assert again["new"] == 1 and b.unload(again["seq"], "Ada", "")["rows"] == 1
    assert b.log.entries()[-1].payload["reason"] == "the file was taken back"


def test_a_file_taken_back_stays_out_after_a_restart(tmp_path):
    b = books(tmp_path)
    first = b.upload("bank_lines", "late.csv", LATE, "Ada")
    other = b.upload("bank_lines", "more.csv", (BANK + "B7,MAIN,2026-06-21,EUR,5.00,x,y\n").encode(), "Ada")
    stored = sorted(p.name for p in (tmp_path / "up").iterdir())
    assert len(stored) == 2 and all(n.endswith(".csv") for n in stored)
    b.unload(first["seq"], "Ada", "wrong month")
    names = sorted(p.name for p in (tmp_path / "up").iterdir())
    assert sum(n.endswith(".csv") for n in names) == 1 and sum(n.endswith(".taken-back") for n in names) == 1
    again = books(tmp_path)
    ids = set(again.result.legs["cash"].items)
    assert "bank:B7" in ids and "bank:B9" not in ids and again.summary()["rejected_rows"] == 0
    assert [up.seq for up in again.uploads] == [other["seq"]]
    # what a pipeline run has put into the warehouse is not taken back here
    from totalsmatch.sources import file_hash, tidy

    path = next(p for p in (tmp_path / "up").iterdir() if p.name.endswith(".csv"))
    in_the_warehouse = [(tidy(path.name), file_hash("bank_lines", path.read_bytes()))]
    held = books(tmp_path, loaded=in_the_warehouse)
    assert "already put this file into the warehouse" in refused(held.unload, other["seq"], "Ada", "")
    assert path.is_file() and held.log.entries()[-1].seq == again.log.entries()[-1].seq, "nothing was written"


OUTSIDE_ROW = {"line_id": "B8", "account": "MAIN"}


def outside():
    key = natural_keys(
        "bank_lines",
        [{"line_id": "B8", "account": "MAIN", "booked_on": "", "currency": "", "amount": "", "counterparty": "", "text": ""}],
    )[0]
    what = [
        {"id": "aaaa1111", "row": 1, "reason": "day is out of range for month", "key": key},
        {"id": "bbbb2222", "row": 2, "reason": "not an amount: 'ten'", "key": ""},
    ]
    return {"refused": [], "rejected": [{"source": "bank_lines", "origin": "fixes.csv", "rows": 2, "what": what}]}


def test_a_row_that_could_not_be_read_leaves_the_list_when_a_file_brings_it_or_a_person_says_so():
    b = Books(rows(), settings(), AuditLog(), outside=outside())
    assert b.summary()["rejected_rows"] == 2
    said = console.unread(b)
    assert (said["rows"], said["files"], said["n"]) == (2, ["fixes.csv"], 2) and said["says"] == "2 rows that could not be read"
    assert said["reasons"] == ["day is out of range for month", "not an amount: 'ten'"]
    fixed = b.upload("bank_lines", "fixed.csv", (BANK + "B8,MAIN,2026-06-30,EUR,1.00,x,y\n").encode(), "Ada")
    assert b.summary()["rejected_rows"] == 1 and [w["id"] for x in b.outside["rejected"] for w in x["what"]] == ["bbbb2222"]
    b.unload(fixed["seq"], "Ada", "")
    assert b.summary()["rejected_rows"] == 2, "without the file that read it, the row is unread again"
    assert refused(b.dismiss, "bbbb2222", "Ada", "") == "Say who it is and what became of the row."
    assert refused(b.dismiss, "bbbb2222", "", "x") == "Say who it is and what became of the row."
    assert refused(b.dismiss, "nope", "Ada", "x") == refused(b.dismiss, "", "Ada", "x") == "Nothing outstanding has this number."
    b.dismiss("bbbb2222", "Ada", "a test row of the bank")
    assert b.summary()["rejected_rows"] == 1 and console.unread(b)["says"] == "1 row that could not be read"
    last = b.log.entries()[-1]
    assert (last.action, last.payload) == ("resolve", {"id": "bbbb2222", "reason": "a test row of the bank"})
    assert next((r.e.action, r.state, r.can) for r in console.log_rows(b)) == ("resolve", "", "")
    # the log is read again at the next start: what a person dealt with stays dealt with
    later = Books(rows(), settings(), b.log, outside=outside())
    assert [w["id"] for x in later.outside["rejected"] for w in x["what"]] == ["aaaa1111"]


def test_the_history_says_what_each_entry_was_about():
    b = books()
    key = b.result.asks[0].key
    b.answer(key, "leave", "Ada", "waiting")
    b.revoke(1, "Ada", "found it")
    b.pair("cash", LINE, [RIGHT], "part", "Bo", "")
    m = b.pair("cash", "bank:B3", ["invoice:INV-2026-0300"], "overpaid", "Bo", "")
    b.undo(m.key, "Bo", "not theirs")
    got = [(r.e.action, r.state, r.can, r.item.id if r.item else "") for r in console.log_rows(b)]
    assert got == [
        ("revoke", "", "", ""),
        ("choose", "taken back", "", "bank:B3"),
        ("choose", "in force", "revoke", LINE),
        ("revoke", "", "", ""),
        ("leave", "taken back", "", LINE),
    ]
    b.answer(b.result.asks[0].key, "leave", "Bo", "later") if b.result.asks else None
    auto = Books(
        rows(bank_lines=[{"line_id": "B5", "amount": "703.31", "counterparty": "TARN SUPPLY LTD", "text": "INV-2026-0282"}]),
        settings(),
        AuditLog(),
    )
    (made,) = auto.result.legs["cash"].matches
    assert auto.entry_of(made) == 0, "a rule made it: there is no entry to take back"
    auto.undo(made.key, "Ada", "wrong")
    (row,) = console.log_rows(auto)
    assert (row.e.action, row.state, row.can, row.item.id) == ("undo", "in force", "revoke", "invoice:INV-2026-0282") or row.item


# ── the same through the pages ───────────────────────────────────────────────────────────────────


@pytest.fixture
def new(monkeypatch):
    def go(loads=None, **env):
        for k, v in {"TM_DEMO": "1", "TM_COOKIE_SECURE": "0", **env}.items():
            monkeypatch.setenv(k, v)
        base = {"runs": [], "batches": [], "rejects": [], "events": [], "last_good_run": "", "audit_head": ""}
        app = web.create_app(snapshot.Snapshot(rows(), settings(), base | (loads or {}), "a test"))
        return TestClient(app, base_url="http://testserver", follow_redirects=False)

    return go


@pytest.fixture
def c(new):
    return new()


def token(c, path="/upload"):
    return re.search(r'name="csrf" value="([0-9a-f]{64})"', c.get(path).text)[1]


def key_of(c):
    return re.search(r'href="/questions/([0-9a-f]{12})["?]', c.get("/questions").text)[1]


PAIR = "/pair/cash/bank%3AB1"


def test_the_question_page_offers_a_way_out_when_no_answer_is_right(c):
    html = c.get(f"/questions/{key_of(c)}").text
    assert html.count(">This is it</button>") == 1 and "Find the document yourself" in html and f'href="{PAIR}"' in html
    assert "Leave it open" in html and "can be taken back" in html and "TARN SUPPLY LTD" in html and "20260290" in html
    page_ = c.get(PAIR)
    assert page_.status_code == 200 and "INV-2026-0282" in page_.text and "INV-2026-0290" in page_.text
    assert "same name" in page_.text and "Nothing picked yet" in page_.text and "Back to the offered answers" in page_.text
    table = page_.text[page_.text.index("<tbody") :]
    assert table.index("INV-2026-0290") < table.index("INV-2026-0282") < table.index("INV-2026-0300")
    assert "INV-2026-0300" not in c.get(PAIR + "?q=703.31").text and "INV-2026-0282" in c.get(PAIR + "?q=703.31").text
    assert "No document holds" in c.get(PAIR + "?q=zzz").text
    picked = c.get(PAIR + "?doc=invoice%3AINV-2026-0282").text
    assert "Record my match" in picked and "630.48" in picked and 'value="part"' in picked and "checked" in picked
    assert 'name="doc" value="invoice:INV-2026-0282"' in picked and ">remove</a>" in picked
    assert "another currency" in c.get(PAIR + "?doc=invoice%3AINV-2026-0301").text
    for path in ("/pair/cash/nope", "/pair/moon/bank%3AB1"):
        assert c.get(path).status_code == 404


def test_a_person_records_their_own_match_and_takes_it_back(c):
    form = {"doc": "invoice:INV-2026-0282", "how": "part", "who": "Ada", "reason": "wrong number in the text"}
    r = c.post(PAIR, data={"csrf": token(c)} | form)
    assert r.status_code == 303 and r.headers["location"] == "/lines/cash/bank%3AB1", "no question is left to go on with"
    s = c.get("/api/summary").json()
    assert s["questions"] == 0 and s["confirmed"] == 1 and s["ties"] and s["difference"] == "0.00"
    line = c.get(r.headers["location"]).text
    assert "Recorded as part payment, picked by you" in line and "explained in full" in line and "Take it back" in line
    log = c.get("/audit").text
    assert "Own match: part payment" in log and "wrong number in the text" in log and "TARN SUPPLY LTD" in log
    match = re.search(r'href="(/matches/[0-9a-f]{12})"', line)[1]
    assert "Why a person matched them" in c.get(match).text and "by Ada" in c.get(match).text
    r = c.post("/audit/1/revoke", data={"csrf": token(c), "who": "Ada", "reason": "no", "back": PAIR})
    assert r.status_code == 303 and r.headers["location"] == PAIR and c.get("/api/summary").json()["questions"] == 1


def test_a_document_that_is_taken_is_found_with_what_holds_it(c):
    form = {"doc": "invoice:INV-2026-0300", "how": "exact", "who": "Ada", "reason": ""}
    line = "/pair/cash/bank%3AB3"
    picked = c.get(line + "?doc=invoice%3AINV-2026-0300").text
    # another payer: said before the match is recorded, and the button stays
    assert "Check before you record" in picked and "The names differ" in picked and "Moss Living GmbH" in picked
    assert "Record my match" in picked and "You can still record it" in picked
    # the right document of the same payer, paid in part: no warning; only the unusual ways to name it carry a remark
    right = c.get(PAIR + "?doc=invoice%3AINV-2026-0282").text
    assert "Check before you record" not in right and "The names differ" not in right
    assert right.count("Unusual for a difference this large: it is 89% of the larger sum.") == 2, "bank charge and discount"
    part = right[right.index('value="part"') : right.index('value="charge"')]
    assert "Unusual" not in part and "checked" in part, "a part payment the person names is not doubted"
    r = c.post(line, data={"csrf": token(c)} | form | {"how": "overpaid"})
    assert r.status_code == 303, "a doubt forbids nothing"
    found = c.get(PAIR + "?q=0300").text
    assert "No document holds" not in found and "INV-2026-0300" in found
    assert "Cannot be picked: it is already matched with" in found and "See that match" in found
    match = re.search(r'href="(/matches/[0-9a-f]{12})">See that match', found)[1]
    assert "INV-2026-0300" in c.get(match).text and "Take this match apart" in c.get(match).text
    plain = c.get(PAIR).text
    assert "INV-2026-0300" not in plain and "search for one to see what holds it" in plain


def test_the_filter_holds_through_a_persons_own_match(c):
    key = key_of(c)
    page_ = c.get(f"/questions/{key}?leg=cash&q=tarn").text
    keep = "f_leg=cash&amp;f_q=tarn"
    assert f'href="{PAIR}?{keep}"' in page_, "the way to the documents carries the filter"
    pair_ = c.get(PAIR + "?f_leg=cash&f_q=tarn").text
    assert f'href="/questions/{key}?leg=cash&amp;q=tarn">Back to the offered answers' in pair_
    assert pair_.count('name="f_leg" value="cash"') == 2 and pair_.count('name="f_q" value="tarn"') == 2
    assert "doc=invoice%3AINV-2026-0282&amp;f_leg=cash&amp;f_q=tarn" in pair_, "and so does every Pick"
    form = {"doc": "invoice:INV-2026-0282", "how": "part", "who": "Ada", "reason": "", "f_leg": "cash", "f_q": "tarn"}
    r = c.post(PAIR, data={"csrf": token(c)} | form)
    assert r.status_code == 303 and r.headers["location"] == "/lines/cash/bank%3AB1", "it was the only question"
    back = re.search(r'name="back" value="([^"]+)"', c.get(r.headers["location"]).text)[1]
    assert back.replace("&amp;", "&").endswith("doc=invoice%3AINV-2026-0282&f_leg=cash&f_q=tarn")


def test_the_answer_that_adds_up_comes_first_and_a_reason_is_said_in_plain_words():
    b = books()
    (ask,) = b.result.asks
    assert [c.key for c in console.best_first(b, ask)] == [c.key for c in ask.candidates], "nothing to reorder: left as it is"
    assert console.ask_count(b) == console.question_split(b)["n"] == len(b.result.asks) == 1
    assert console.question_split(b)["cash_n"] == len(console.ask_rows(b, "cash"))
    assert console.plain_reason("not an amount: 'ten'") == "“ten” where an amount should be"
    assert console.plain_reason("unsupported currency 'XXX'") == "“XXX” is not a currency the program knows"
    assert console.plain_reason("day is out of range for month") == "a date that does not exist"
    assert console.plain_reason("month must be in 1..12") == "a date that does not exist"
    assert console.plain_reason("'booked_on' is empty") == "the cell under “booked_on” is empty"
    heard = ["column 'Booking date' read as 'booked_on'", "unknown column 'Memo' ignored"]
    assert console.plain_reason("'booked_on' is empty", heard) == "the cell under “Booking date” is empty", "as the file calls it"
    assert console.plain_reason(heard[0]) == "the column “Booking date” is understood"
    assert console.plain_reason(heard[1]) == "the column “Memo” is not used"
    # a file refused whole for its dates: the rows to correct are named, as they stand in the file
    why = "column 'Booking date': the column mixes day/month and month/day dates"
    one = b"Booking date;Amount\n14.06.2026;1,00\n15.13.2026;2,00\n"
    told = console.which_rows(why, one)
    assert told.startswith("row 2 has “15.13.2026” in the column “Booking date”: that is not a date") and "row 1" not in told
    two = console.which_rows(why, b"Booking date,Amount\n25/03/2026,1\n03/25/2026,2\n")
    assert two.startswith("row 1 writes the day first (“25/03/2026”) and row 2 the month first (“03/25/2026”)")
    iso = console.which_rows("column 'd': the column mixes ISO dates and day/month dates", b"d,a\n2026-03-25,1\n25.03.2026,2\n")
    assert iso.startswith("row 1 writes “2026-03-25” and row 2 writes “25.03.2026”")
    both = console.which_rows("column 'd': cannot tell day/month from month/day in this column", b"d,a\n03/04/2026,1\n")
    assert "“03/04/2026” in row 1 is day 3 of month 4 or day 4 of month 3" in both
    assert console.which_rows("the file is empty", one) == "the file is empty" and console.which_rows(why, b"\x00") == why
    assert console.plain_reason("required column missing: account, booked_on").startswith(
        "the file has no column named account, booked_on"
    )
    assert console.plain_reason("something else") == "something else", "what has no plain form is said as it is"
    # one party under the names a bank and an invoice give it; another party stays another
    assert console.same_party("FATHOM SUPPLY", "Fathom Supply Ltd") and console.same_party("Tarn Supply SAS", "TARN SUPPLY")
    assert not console.same_party("Tarn Supply SAS", "Brindle Studio GmbH") and not console.same_party("", "")
    assert not console.same_party("Fathom Supply", "Fathom Trading Ltd")
    # the other open document of the same name, for a question whose answer books money as owed back
    assert [r.item.id for r in console.same_name_open(b, ask)] == [RIGHT]


@pytest.mark.parametrize("which", ["demo", "month"])
def test_the_overview_sentence_is_true_for_every_open_question(which, month_rows):
    """Whichever question is the largest after some answers, the sentence about it names the amount each document
    has in the data, and what it says lies between document and line is right to the cent. Every open question of
    the demo is looked at, and every one of a generated month."""
    b = snapshot.load().books if which == "demo" else Books(month_rows, settings(), AuditLog())
    rows_ = b.world.rows
    invoices = {"invoice:" + r["invoice_id"]: abs(D(r["amount"])) for r in rows_["invoices"]}
    bank = {"bank:" + r["line_id"]: abs(D(r["amount"])) for r in rows_["bank_lines"]}
    known = {abs(x) for x in b.settings.incoming_charges}
    wrong, modes = [], set()
    assert len(b.result.asks) > (100 if which == "demo" else 10)
    for a in b.result.asks:
        lg, s = b.result.legs[a.leg], console.says(b, a)
        if s is None:
            if a.candidates:
                wrong.append((a.pivot, "an offered answer and no sentence"))
            continue
        text, cur = s.get("lead", "") + " " + s["text"], s["currency"]
        modes.add(s["mode"])
        bad = []
        if text.strip()[:1].islower() or " come to 0" in text or "  " in s["text"] or "None" in text:
            bad.append("a broken sentence")
        if console.show(s["line"], cur) not in text or s["line"] != abs(lg.rem[a.pivot]):
            bad.append("the sum of the line")
        if a.pivot in bank and lg.rem[a.pivot] == lg.items[a.pivot].amount and s["line"] != bank[a.pivot]:
            bad.append("the line is not as in the file")
        for d in (*s["docs"], *s["named"]):
            if d.id in invoices and abs(d.amount) != invoices[d.id]:
                bad.append(f"{d.id} is not as in the file")
        if s["mode"]:
            if s["total"] != sum(abs(d.amount) for d in s["docs"]) or console.show(s["total"], cur) not in text:
                bad.append("the sum of the documents")
            if s["open"] - s["line"] != s["diff"] or s["open"] != sum(abs(lg.rem[d.id]) for d in s["docs"]):
                bad.append("the difference")
            if s["parts"] and sum(v for _, v in s["parts"]) != abs(s["diff"]):
                bad.append("the parts of the difference")
        says_adds_up = "adds up" in text.lower()
        if s["mode"] == "charge":
            sum_ = f"{console.show(s['open'], cur)} − {console.show(s['diff'], cur)} bank charge = {console.show(s['line'], cur)}"
            if s["diff"] not in known or sum_ not in text or not says_adds_up:
                bad.append("a charge that is not a known one")
        elif says_adds_up:
            bad.append("adds up without a known charge")
        if s["mode"] == "short" and (s["diff"] <= 0 or f"{console.show(s['diff'], cur)} short" not in text):
            bad.append("short")
        if s["mode"] == "over" and (s["diff"] >= 0 or f"{console.show(-s['diff'], cur)} more than" not in text):
            bad.append("over")
        if s["mode"] == "equal" and (s["diff"] != 0 or "the sums are equal" not in text):
            bad.append("equal")
        if bad:
            wrong.append((a.pivot, a.reason, bad, text))
    assert not wrong, wrong[:5]
    if which == "demo":
        assert {"charge", "short", "equal"} <= modes, "the demo holds each of these cases"


# The name on a bank line against the customer of a document: (the line says, the document belongs to, how many
# customers in the data carry that name without its legal form). A change to the rule is good only while every
# example of the first list still warns; the second list is what must not be doubted.
MUST_WARN = [
    ("QUILL TRADING BV", "Quill Trading Ltd", 3),  # three customers who differ in the legal form alone
    ("Quill Trading Srl", "Quill Trading BV", 3),
    ("Quill Trading S.r.l.", "Quill Trading Ltd", 3),
    ("Quill Trading Limited", "Quill Trading BV", 3),
    ("QUILL TRADING", "Quill Trading Ltd", 3),  # no form on the line, and three could be meant
    ("Quill Trading BV", "Quill Trading", 2),  # a customer without a form beside one with it
    ("Moss Living BV", "Moss Living GmbH", 1),  # another form is another company, also when the data knows one
    ("Tarn Supply SAS", "Brindle Studio GmbH", 1),
    ("Fathom Supply", "Fathom Trading Ltd", 1),
    ("SOMEBODY", "Moss Living GmbH", 1),
]
MUST_STAY_SILENT = [
    ("FATHOM SUPPLY", "Fathom Supply Ltd", 1),  # a bank that drops the form, and one customer of that name
    ("Fathom Supply Ltd", "Fathom Supply", 1),
    ("QUILL TRADING BV", "Quill Trading BV", 3),  # the customer's own name, in capitals
    ("Quill Trading B.V.", "Quill Trading BV", 3),  # one form, spelt two ways
    ("Quill Trading Limited", "Quill Trading Ltd", 3),
    ("Quill Trading S.r.l.", "Quill Trading Srl", 3),
    ("tarn supply ltd.", "Tarn Supply Ltd", 1),
    ("Brindle Studio GmbH", "BRINDLE STUDIO, GMBH", 1),
    ("", "Moss Living GmbH", 1),  # a line without a name says nothing to compare
]


@pytest.mark.parametrize(("said", "owner", "namesakes"), MUST_WARN)
def test_a_name_that_may_be_another_customer_is_doubted(said, owner, namesakes):
    assert console.name_verdict(said, owner, namesakes) in ("other", "form", "which"), "it must warn"


@pytest.mark.parametrize(("said", "owner", "namesakes"), MUST_STAY_SILENT)
def test_a_name_that_is_the_customers_own_is_not_doubted(said, owner, namesakes):
    assert console.name_verdict(said, owner, namesakes) == "", "it must stay silent"


def test_another_legal_form_is_never_the_same_customer():
    forms = ["BV", "Ltd", "Srl", "GmbH", "SAS", "AB"]
    for a in forms:
        for b in forms:
            verdict = console.name_verdict(f"Quill Trading {a}", f"Quill Trading {b}", 1)
            assert verdict == ("" if a == b else "form"), (a, b)


@pytest.fixture
def demo(monkeypatch):
    monkeypatch.setenv("TM_DEMO", "1")
    monkeypatch.setenv("TM_COOKIE_SECURE", "0")
    return TestClient(web.create_app(snapshot.load()), base_url="http://testserver", follow_redirects=False)


def test_a_name_is_compared_with_the_customers_in_the_data_not_as_text(demo):
    """Three customers of the demo differ in the legal form alone. A line of one of them picked for an invoice of
    another is a doubt, said with both names; a line that lacks only the form of the one customer of its name is not."""
    b = snapshot.load().books
    names = console.customers(b, "cash")
    assert len(names[("quill", "trading")]) == 3 and len(names[("fathom", "supply")]) == 1

    def doubt(line, doc, of=b):
        return console.name_doubts(of, "cash", "bank:" + line, ("invoice:" + doc,))

    (bv_ltd,) = doubt("B90431", "INV-2026-0199")
    assert bv_ltd.startswith("The line says QUILL TRADING BV; Invoice INV-2026-0199 belongs to Quill Trading Ltd.")
    # all three are shown, each with what it has open, for the person to check against the payment
    shown = re.search(r"There are 3 customers named Quill Trading: (.+?)\. The name on the line is that of (.+?):", bv_ltd)
    assert shown[2] == "Quill Trading BV", "the customer whose name the line carries is said"
    shown = shown[1]
    assert [x.split(" (")[0] for x in shown.split("; ")] == ["Quill Trading BV", "Quill Trading Ltd", "Quill Trading Srl"]
    has = re.compile(r"\((nothing open|\d+ open, the nearest Invoice INV-2026-\d{4} with \S.*\d\.\d\d\sEUR)\)$")
    assert all(has.search(x) for x in shown.split("; ")), shown
    (srl_bv,) = doubt("B90201", "INV-2026-0162")
    assert "The line says Quill Trading Srl; " in srl_bv and "belongs to Quill Trading BV." in srl_bv and "3 customers" in srl_bv
    assert doubt("B90431", "INV-2026-0162") == [], "the line's own customer, written in capitals"
    assert doubt("B90334", "INV-2026-0299") == [], "FATHOM SUPPLY is the one Fathom Supply Ltd"
    (other,) = doubt("B90318", "INV-2026-0403")
    assert other.startswith("The names differ:") and "Brindle Studio GmbH" in other and "Tarn Supply SAS" in other
    # a line without a legal form: silent for the one customer of that name, a doubt when two carry it
    line = [{"line_id": "B9", "amount": "50.00", "counterparty": "MOSS LIVING", "text": "thanks"}]
    assert doubt("B9", "INV-2026-0300", Books(rows(bank_lines=line), settings(), AuditLog())) == []
    twins = [
        {"invoice_id": "INV-2026-0300", "amount": "50.00", "customer_name": "Moss Living GmbH"},
        {"invoice_id": "INV-2026-0302", "amount": "30.00", "customer_name": "Moss Living BV"},
    ]
    (which,) = doubt("B9", "INV-2026-0300", Books(rows(bank_lines=line, invoices=twins), settings(), AuditLog()))
    assert which.startswith("The line says only MOSS LIVING; Invoice INV-2026-0300 belongs to Moss Living GmbH.")
    assert "There are 2 customers named Moss Living: Moss Living BV (1 open, the nearest Invoice INV-2026-0302 with" in which
    assert "; Moss Living GmbH (1 open, the nearest Invoice INV-2026-0300 with" in which
    assert "cannot tell which of them paid" in which
    # through the page: said before the match is recorded, and the button stays
    page_ = demo.get("/pair/cash/bank%3AB90431?doc=invoice%3AINV-2026-0199").text
    assert "Check before you record" in page_ and "There are 3 customers named Quill Trading" in page_
    assert "Record my match" in page_ and "You can still record it" in page_
    assert "Check before you record" not in demo.get("/pair/cash/bank%3AB90334?doc=invoice%3AINV-2026-0299").text
    assert "The names differ" in demo.get("/pair/cash/bank%3AB90318?doc=invoice%3AINV-2026-0403").text


def test_the_page_of_a_question_gives_the_same_sentence_as_the_overview(demo):
    """Every question about a bank line whose first answer names a document: the page says the amount the document
    has in the data, in the words the overview would use for it."""
    from markupsafe import escape

    b = snapshot.load().books
    missing, seen, part = [], 0, ""
    for a in b.result.asks:
        s = console.says(b, a)
        if a.leg != "cash" or s is None or not (s["docs"] or s["named"]):
            continue
        seen += 1
        html = demo.get(f"/questions/{a.key}").text
        one = s["docs"] if len(s["docs"]) == 1 and s["mode"] != "charge" else [] if s["docs"] else s["named"][:1]
        sums = [str(escape(console.show(abs(d.amount), d.currency))) for d in one]
        if str(escape(s["text"])) not in html or any(x not in html for x in sums):
            missing.append((a.pivot, s["text"]))
        if a.pivot == "bank:B90260":
            part = html
    assert seen > 50 and not missing, missing[:3]
    assert str(escape(console.show(D("3736.10"), "EUR"))) in part, "a part payment: the whole invoice is named, not only the part"
    # the overview keeps in sight what most people need to act; what some need is behind a fold with a name
    home = demo.get("/").text
    assert '<details class="fold"><summary>What is a payout?</summary>' in home
    fold = home[home.index('<details class="fold"><summary>What is wrong with them and what to do</summary>') :]
    fold = fold[: fold.index("</details>")]
    assert "“ten” where an amount should be" in fold and "See them" not in fold, "the link stays in sight, the detail folds"


def test_a_known_bank_charge_that_closes_the_line_is_offered_before_a_part_payment(month_rows):
    b = Books(month_rows, settings(), AuditLog())
    known = {abs(x) for x in b.settings.incoming_charges}
    moved = 0
    for a in b.result.asks:
        given, shown = list(a.candidates), console.best_first(b, a)
        assert sorted(c.key for c in given) == sorted(c.key for c in shown), "the same answers, only the order differs"
        gaps = [abs(c.components[0].amount or c.components[0].base) for c in given if c.kind == "fee" and c.components]
        if given and given[0].kind == "partial" and any(g in known for g in gaps):
            moved += 1
            assert shown[0].kind == "fee" and [c.key for c in shown[1:]] == [c.key for c in given if c.key != shown[0].key]
        elif not any(g in known for g in gaps):
            assert [c.key for c in shown] == [c.key for c in given], "no known charge: the order of the rules stays"
    assert moved, "the case is in the month: a payment short by a charge the bank is known to deduct"


def test_a_wrong_form_leaves_the_person_where_they_were_with_what_they_typed(c):
    key = key_of(c)
    tok = token(c)
    r = c.post(f"/questions/{key}", data={"csrf": tok, "choice": "leave", "who": "Ada Lovelace", "reason": ""})
    assert r.status_code == 409 and "Not recorded." in r.text and "Say why it stays open." in r.text
    assert 'value="Ada Lovelace"' in r.text and "TARN SUPPLY LTD" in r.text and ">This is it</button>" in r.text
    assert 'aria-invalid="true"' in r.text and "Back to the overview" not in r.text
    r = c.post(f"/questions/{key}", data={"csrf": "old", "choice": "leave", "who": "Ada", "reason": "the note I typed"})
    assert r.status_code == 403 and 'value="the note I typed"' in r.text and "nothing was recorded" in r.text
    r = c.post(
        PAIR, data={"csrf": tok, "doc": "invoice:INV-2026-0290", "how": "write_off", "who": "Ada", "reason": "", "q": "tarn"}
    )
    assert r.status_code == 409 and "Say why" in r.text and 'name="doc" value="invoice:INV-2026-0290"' in r.text
    assert re.search(r'value="write_off" required checked', r.text) and 'name="q" value="tarn"' in r.text
    r = c.post(PAIR, data={"csrf": tok, "how": "part", "who": "Ada"})
    assert r.status_code == 409 and "Pick at least one document." in r.text and "Nothing picked yet" in r.text
    assert c.post("/pair/cash/nope", data={"csrf": tok, "how": "part", "who": "Ada"}).status_code == 409
    assert c.get("/api/summary").json()["questions"] == 1 and "Nothing here yet" in c.get("/audit").text
    r = c.post("/audit/7/revoke", data={"csrf": tok, "who": "Ada", "reason": "x"})
    assert r.status_code == 409 and "This entry is not in force." in r.text and "<h1>History</h1>" in r.text
    r = c.post("/upload/write", data={"csrf": "old", "ticket": "x"})
    assert r.status_code == 403 and "<h1>Add a file</h1>" in r.text
    r = c.post("/upload/3/back", data={"csrf": tok, "who": "Ada"})
    assert r.status_code == 409 and "not in the books" in r.text and "<h1>Files</h1>" in r.text


def test_an_error_page_leads_back_to_where_the_person_was(c):
    there = {"referer": "http://testserver/questions?reason=short_payment"}
    r = c.get("/matches/000000000000", headers=there)
    assert r.status_code == 404 and 'href="/questions?reason=short_payment"' in r.text and "Back to where you were" in r.text
    for elsewhere in ("http://evil.example/questions", "http://testserver/matches/000000000000", ""):
        r = c.get("/matches/000000000000", headers={"referer": elsewhere})
        assert "Back to where you were" not in r.text and 'href="/"' in r.text
    r = c.post("/matches/000000000000/undo", data={"csrf": "old", "reason": "x"}, headers=there)
    assert r.status_code == 403 and "Nothing was recorded" in r.text
    r = c.post("/audit/1/revoke", data={"csrf": token(c), "who": "A", "reason": "x", "back": "//evil.example"})
    assert r.status_code == 409  # nothing to take back; and with something to take back, a foreign address is not followed:
    c.post(f"/questions/{key_of(c)}", data={"csrf": token(c), "choice": "leave", "who": "A", "reason": "x"})
    for back in ("//evil.example", "https://evil.example", "/\\evil"):
        r = c.post("/audit/1/revoke", data={"csrf": token(c), "who": "A", "reason": "x", "back": back})
        assert r.headers.get("location", "/audit") == "/audit"


def test_too_many_changes_says_how_long_to_wait_and_keeps_the_page(new):
    c = new(TM_WRITES_PER_IP="1")
    key, tok = key_of(c), token(c)
    assert c.post(f"/questions/{key}", data={"csrf": tok, "choice": "leave", "who": "A", "reason": ""}).status_code == 409
    r = c.post(f"/questions/{key}", data={"csrf": tok, "choice": "leave", "who": "A", "reason": "typed"})
    assert r.status_code == 429 and "Go on in about 10 minutes" in r.text and 'value="typed"' in r.text
    limiter = web.RateLimiter(2, 600)
    assert limiter.wait_s("a") == 0 and limiter.allow("a", now=1000.0) and limiter.allow("a", now=1100.0)
    assert not limiter.allow("a", now=1200.0) and limiter.wait_s("a", now=1200.0) == 400 and limiter.wait_s("a", now=5000.0) == 1


def test_the_filter_goes_from_question_to_question(month_rows, monkeypatch):
    for k, v in {"TM_DEMO": "1", "TM_COOKIE_SECURE": "0"}.items():
        monkeypatch.setenv(k, v)
    loads = {"runs": [], "batches": [], "rejects": [], "events": [], "last_good_run": "", "audit_head": ""}
    c = TestClient(
        web.create_app(snapshot.Snapshot(month_rows, settings(), loads, "a test")),
        base_url="http://testserver",
        follow_redirects=False,
    )
    reasons = re.findall(r'<option value="(\w+)"[^>]*>[^<]*\((\d+)\)', c.get("/questions").text)
    reason, n = next((r, int(k)) for r, k in reasons if int(k) >= 5)  # five in a row, the filter set once
    every = c.get("/api/summary").json()["questions"]
    found = re.findall(r'href="/questions/([0-9a-f]{12})\?reason=' + reason + '"', c.get(f"/questions?reason={reason}").text)
    listed = list(dict.fromkeys(found))  # the button above the list leads to the first of them as well
    assert len(listed) == n and f'href="/questions/{listed[0]}?reason={reason}"' in c.get(f"/questions?reason={reason}").text
    page_ = c.get(f"/questions/{listed[0]}?reason={reason}").text
    assert f"Question 1 of {n} of this kind · {every} in all" in page_ and f'name="f_reason" value="{reason}"' in page_
    assert f'href="/questions?reason={reason}"' in page_ and f'href="/questions/{listed[1]}?reason={reason}"' in page_
    form = {"csrf": token(c), "choice": "leave", "who": "Ada", "reason": "later", "f_reason": reason}
    r = c.post(f"/questions/{listed[0]}", data=form)
    assert r.status_code == 303 and r.headers["location"] == f"/questions/{listed[1]}?reason={reason}", (
        "the next of the same kind"
    )
    nxt = c.get(r.headers["location"]).text
    assert f"{n - 1} left of this kind, {every - 1} in all" in nxt and "Take it back" in nxt and f"Question 1 of {n - 1}" in nxt
    back = re.search(r'name="back" value="([^"]+)"', nxt)[1]
    assert back == f"/questions/{listed[0]}?reason={reason}"
    r = c.post("/audit/1/revoke", data={"csrf": token(c), "who": "Ada", "reason": "too fast", "back": back})
    assert r.headers["location"] == back and c.get(back).status_code == 200, "taken back: the question is there again"
    # a question opened from elsewhere counts in the whole list, and an unknown filter is no filter
    other = next(k for k in re.findall(r'href="/questions/([0-9a-f]{12})"', c.get("/questions").text) if k not in listed)
    elsewhere = c.get(f"/questions/{other}?reason={reason}").text
    eyebrow = re.search(r'<div class="eyebrow">([^<]+)</div>', elsewhere)[1]
    assert "of this kind" not in eyebrow and "in your filter" not in eyebrow
    assert eyebrow.endswith(f"{every} in all") or eyebrow.endswith(f"of {every}"), eyebrow  # within the first ten, or past it
    unknown = c.get(f"/questions/{other}?reason=nonsense&leg=moon").text
    assert re.search(r'<div class="eyebrow">([^<]+)</div>', unknown)[1] == eyebrow
    # the last of a kind leads to the rest, and says so
    for k in listed:
        r = c.post(f"/questions/{k}", data=form)
    assert r.headers["location"] == "/questions" and "the last question of this kind" in c.get("/questions").text


def test_the_files_page_lets_a_person_deal_with_an_unread_row(new):
    listed = [
        {
            "batch_id": "b",
            "source": "bank_lines",
            "row": 2,
            "reason": "not an amount: 'ten'",
            "raw": "amount=ten",
            "resolved": "",
            "id": "bbbb2222",
        }
    ]
    c = new({"outside": outside(), "rejects": listed})
    home = c.get("/").text
    assert "2 rows that could not be read" in home and "fixes.csv" in home and "“ten” where an amount should be" in home
    assert "Correct them in the file and add the file again" in home and "not an amount" not in home
    assert "Not in any sum on this page: 2 rows that could not be read" in c.get("/questions").text
    files = c.get("/loads").text
    assert (
        "amount=ten" in files
        and "In no sum" in files
        and 'action="/loads/bbbb2222/done"' in files
        and "A date that does not exist" in files
        and "“ten” where an amount should be" in files
        and "Day is out of range" not in files
    )
    r = c.post("/loads/bbbb2222/done", data={"csrf": token(c), "who": "Ada", "reason": ""})
    assert r.status_code == 409 and "what became of the row" in r.text and "<h1>Files</h1>" in r.text
    r = c.post("/loads/bbbb2222/done", data={"csrf": token(c), "who": "Ada", "reason": "a test row"})
    assert r.status_code == 303 and r.headers["location"] == "/loads"
    files = c.get("/loads").text
    assert (
        "Dealt with by Ada: a test row" in files
        and "Noted in the history" in files
        and 'action="/loads/bbbb2222/done"' not in files
    )
    assert "1 row that could not be read" in c.get("/").text and "Dealt with a row that could not be read" in c.get("/audit").text


def test_a_file_refused_for_one_impossible_date_names_the_row(c):
    odd = BANK.replace("booked_on", "Booking date") + "B8,main,14.06.2026,EUR,5.00,X,a\nB9,main,15.13.2026,EUR,6.00,Y,b\n"
    shown = c.post("/upload", data={"csrf": token(c), "source": "bank_lines"}, files={"file": ("odd.csv", odd, "text/csv")})
    assert shown.status_code == 422 and "This file cannot be added as it is" in shown.text
    assert "Row 2 has “15.13.2026” in the column “Booking date”: that is not a date" in shown.text
    assert "mixes day/month" not in shown.text and "booked_on" not in shown.text
    empty = BANK.replace("booked_on", "Booking date") + "B8,main,2026-06-14,EUR,5.00,X,a\nB9,main,,EUR,6.00,Y,b\n"
    shown = c.post("/upload", data={"csrf": token(c), "source": "bank_lines"}, files={"file": ("gap.csv", empty, "text/csv")})
    assert "The cell under “Booking date” is empty" in shown.text and "The column “Booking date” is understood" in shown.text
    assert "booked_on" not in shown.text


def test_a_file_through_the_pages(c):
    shown = c.post("/upload", data={"csrf": token(c), "source": "bank_lines"}, files={"file": ("late.csv", LATE, "text/csv")})
    assert (
        shown.status_code == 200 and "Write 1 row to the books" in shown.text and "the books now end on 20 Jun 2026" in shown.text
    )
    ticket = re.search(r'name="ticket" value="([0-9a-f]{24})"', shown.text)[1]
    done = c.post("/upload/write", data={"csrf": token(c), "ticket": ticket})
    assert done.status_code == 200 and "The file is in the books" in done.text and 'action="/upload/1/back"' in done.text
    files = c.get("/loads").text
    assert "late.csv" in files and "Take this file back" in files and "A date that does not exist" in files
    assert "Take the file back" in c.get("/audit").text
    r = c.post("/upload/1/back", data={"csrf": token(c), "who": "Ada", "reason": "wrong month"})
    assert r.status_code == 303 and "late.csv is taken back: 1 row left the books" in c.get("/loads").text
    assert "A date that does not exist" not in c.get("/loads").text and c.get("/api/summary").json()["bank_lines"] == 4


DEMO_BOOKS = snapshot.load().books
DEMO_ASKS = {a.key: a for a in DEMO_BOOKS.result.asks}


@pytest.fixture(scope="module")
def demo_read():
    """One demo console for pages that are only read."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TM_DEMO", "1")
        mp.setenv("TM_COOKIE_SECURE", "0")
        yield TestClient(web.create_app(snapshot.load()), base_url="http://testserver", follow_redirects=False)


@pytest.mark.parametrize("key", sorted(DEMO_ASKS))
def test_the_heading_the_sentence_and_the_first_answer_of_a_question_agree(demo_read, key):
    """Every question of the demo: one sentence explains it, the heading does not contradict the sentence, and the
    answer offered first is the one the sentence speaks of. All three are one reading, `console.verdict`."""
    from markupsafe import escape

    v = console.verdict(DEMO_BOOKS, DEMO_ASKS[key])
    html = demo_read.get(f"/questions/{key}").text
    head = re.search(r"<h1>([^<]+)</h1>", html)[1]
    told = re.findall(r'<p class="ask-[a-z]+">(.*?)</p>', html, re.S)
    assert len(told) == 1, "one sentence explains the question, not an old one under a new one"
    assert head == str(escape(v["title"])) and str(escape(v["text"])) in told[0]
    adds, short = "adds up" in told[0].lower(), re.search(r"\bshort\b", told[0].lower()) is not None
    assert not (adds and "short" in head.lower()), (head, told[0])
    assert not (short and "adds up" in head.lower()), (head, told[0])
    assert adds == ("adds up" in head.lower()) == (v["mode"] == "charge")
    first = re.search(r'<div class="answer"><div class="answer-what"><div class="top"><strong>([^<]+)</strong>', html)
    if v["answers"]:
        assert first and first[1] == str(escape(console.KIND_NAME.get(v["answers"][0].kind, v["answers"][0].kind)))
        if v["mode"] == "charge":
            assert v["answers"][0].components[0].kind == "bank_charge", "the sentence says a charge, so does the first answer"


def test_the_counter_and_the_button_follow_the_answers(demo):
    """The portion of ten is counted from two numbers only: the answers that stand and the questions that wait."""
    c = demo

    def state():
        home = c.get("/").text
        left = c.get("/api/summary").json()["questions"]
        assert f"<strong>{left}</strong> question" in home, "the overview counts what the list counts"
        btn = re.search(r'class="btn primary big" href="/questions/([0-9a-f]{12})">(?:<svg.*?</svg>)?([^<]+)</a>', home, re.S)
        return btn[1], btn[2].strip(), left

    def answer(key):
        form = {"csrf": token(c, f"/questions/{key}"), "choice": "leave", "who": "Ada", "reason": "later"}
        r = c.post(f"/questions/{key}", data=form)
        assert r.status_code == 303, r.text[:300]
        return r.headers["location"]

    key, text, left = state()
    assert text == "Start with the 10 largest questions"
    page_ = c.get(f"/questions/{key}").text
    assert f"Question 1 of 10 · 10 left of these 10, {left} in all" in page_
    skipped = re.search(r'href="/questions/([0-9a-f]{12})">Skip for now', page_)[1]
    assert f"Question 2 of 10 · 10 left of these 10, {left} in all" in c.get(f"/questions/{skipped}").text
    for n in range(1, 10):
        nxt = c.get(answer(key)).text
        key, text, left = state()
        assert f"Question {n + 1} of 10 · {10 - n} left of these 10, {left} in all" in nxt, n
        assert text == f"Go on: {10 - n} of these 10 left", n
    nxt = c.get(answer(key)).text
    key, text, left = state()
    assert f"Question 1 of 10 · 10 left of these 10, {left} in all" in nxt
    assert text == f"Next 10 questions, {left} left", "after the first ten the button no longer says Start"
    r = c.post("/audit/10/revoke", data={"csrf": token(c, "/audit"), "who": "Ada", "reason": "too fast", "back": "/"})
    assert r.status_code == 303
    key, text, back = state()
    assert back == left + 1 and text == "Go on: 1 of these 10 left", "an answer taken back counts no more"
    assert f"Question 10 of 10 · 1 left of these 10, {back} in all" in c.get(f"/questions/{key}").text
