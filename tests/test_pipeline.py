# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The whole pipeline with real dbt: the result in the warehouse is the engine's, a crash anywhere is finished by
the next run, and PostgreSQL gives the same cents as DuckDB. dbt takes seconds per run: TM_SKIP_DBT=1 skips these
(the mutation check does), everything else here runs always."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import settings

from totalsmatch import cli, evals, pipeline, report, snapshot, synth
from totalsmatch.audit import AuditLog
from totalsmatch.cash import reconcile
from totalsmatch.ledger import LEGS
from totalsmatch.load import get_state
from totalsmatch.service import Books
from totalsmatch.warehouse import connect, prepare
from totalsmatch.world import Settings, build, read_folder

ROOT = Path(__file__).resolve().parents[1]
needs_dbt = pytest.mark.skipif(os.environ.get("TM_SKIP_DBT") == "1", reason="TM_SKIP_DBT=1")
PG = os.environ.get("TM_PG_DSN", "")


@pytest.fixture(scope="module")
def inbox(tmp_path_factory):
    folder = tmp_path_factory.mktemp("data") / "demo"
    cli.write_demo(folder, seed=5)
    return folder


@pytest.fixture(scope="module")
def done(tmp_path_factory, inbox):
    """One good run, with dbt."""
    if os.environ.get("TM_SKIP_DBT") == "1":
        pytest.skip("TM_SKIP_DBT=1")
    out = tmp_path_factory.mktemp("run")
    url = f"duckdb:///{(out / 'w.duckdb').as_posix()}"
    log = AuditLog(out / "audit.db")
    r = pipeline.run(url, inbox, out, Settings.load(inbox / "settings.json"), log=log, report=report.write)
    return url, out, r


def test_the_run_holds_the_engines_numbers(done, inbox):
    url, _out, r = done
    rows, _ = read_folder(inbox)
    res = reconcile(build(rows, Settings.load(inbox / "settings.json")))
    assert r.status == "ok" and r.stage == "done" and r.summary["matches"] == len(res.matches) and r.summary["ties"]
    wh = connect(url)
    assert wh.query("SELECT count(*) FROM rec.matches")[0][0] == len(res.matches)
    tie = {
        leg: (lm, rm, c, diff)
        for leg, lm, rm, c, diff in wh.query(
            "SELECT leg, left_matched, right_matched, components, difference FROM mart.rpt_tie_out"
        )
    }
    for leg in LEGS:
        p = res.proofs[leg]
        assert tie[leg] == (p.left_matched, p.right_matched, sum(p.components.values(), Decimal("0.00")), Decimal("0.00"))
    sales = wh.query("SELECT sum(sales) FROM bi.bi_sales")[0][0]
    assert sales == sum(i.base for i in res.world.sales_left if i.kind == "order" and i.extra["status"] != "cancelled")
    fees = wh.query("SELECT sum(fee) FROM bi.bi_fees WHERE settle_currency = 'EUR'")[0][0]
    assert fees == sum(i.extra["fee"] for i in res.world.payouts_left if i.kind == "charge" and i.currency == "EUR")
    assert wh.query("SELECT count(*) FROM bi.bi_open_items")[0][0] == sum(
        res.legs[x].open(i) for x in LEGS for i in res.legs[x].items
    )
    assert {
        c
        for (c,) in wh.query(
            "SELECT data_type FROM information_schema.columns WHERE table_schema IN ('mart','stg','rec') AND data_type IN ('DOUBLE','FLOAT','REAL')"
        )
    } == set()
    wh.close()


def test_the_run_writes_its_files_and_its_state(done):
    url, out, r = done
    assert {Path(f).suffix for f in r.files} == {".html", ".md", ".xlsx"} and all(
        (out / "reports" / f).stat().st_size for f in r.files
    )
    assert "Ties to the cent" in (out / "reports" / r.files[1]).read_text(encoding="utf-8")
    assert not list((out / "reports").glob("*.tmp"))
    wh = connect(url)
    st = pipeline.status(wh)
    assert st["runs"][0]["status"] == "ok" and st["last_good_run"] == r.run_id and len(st["rejects"]) == 3
    assert {"source": "bank_lines", "event": "column 'Booking date' read as 'booked_on'"} in st["events"]
    wh.close()


def test_the_console_can_start_from_the_warehouse(done, monkeypatch, inbox):
    url, _, r = done
    monkeypatch.setenv("TM_WAREHOUSE", url)
    monkeypatch.setenv("TM_SETTINGS", str(inbox / "settings.json"))
    snap = snapshot.load()
    assert len(snap.books.result.matches) == r.summary["matches"] and snap.loads["runs"]


@needs_dbt
def test_again_changes_nothing_and_an_answer_changes_the_marts(done, inbox):
    url, out, _r = done
    wh = connect(url)
    before = pipeline.digest(wh)
    wh.close()
    log = AuditLog(out / "audit.db")
    again = pipeline.run(url, inbox, out, Settings.load(inbox / "settings.json"), log=log)
    wh = connect(url)
    assert again.loads == [] and pipeline.digest(wh) == before
    rows, _ = read_folder(inbox)
    wh.close()
    books = Books(rows, Settings.load(inbox / "settings.json"), log)
    a = next(a for a in books.result.asks if a.candidates)
    books.answer(a.key, a.candidates[0].key, "Ada", "checked")
    pipeline.run(url, inbox, out, Settings.load(inbox / "settings.json"), log=log)
    wh = connect(url)
    assert wh.query("SELECT confirmed_by FROM mart.fct_matches WHERE status = 'confirmed'") == [("Ada",)]
    assert pipeline.digest(wh) != before and get_state(wh, "audit_head") == log.verify()[1]
    wh.close()


CRASHES = ["mid:orders", "stage:staging", "mid:match", "stage:marts", "stage:report"]


@needs_dbt
@pytest.mark.parametrize("point", CRASHES)
def test_a_crash_is_finished_by_the_next_run(point, tmp_path, inbox):
    """The process dies as in a power cut (os._exit), at five points; the next run must give the same bytes."""
    url = f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}"
    cmd = [sys.executable, "-m", "totalsmatch.cli", "--warehouse", url, "--out", str(tmp_path), "run", "--inbox", str(inbox)]
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1", "TM_FAULT": point}
    died = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", cwd=ROOT)
    assert died.returncode == 86, died.stderr[-500:]
    env.pop("TM_FAULT")
    ok = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", cwd=ROOT)
    assert ok.returncode == 2 and "REJECTED: 3 rows" in ok.stdout, ok.stderr[-800:]  # it ties; three rows are unreadable
    a, b = connect(url), connect(_clean(tmp_path, inbox))
    assert pipeline.digest(a) == pipeline.digest(b)
    notes = a.query("SELECT status, note FROM ctl.runs ORDER BY started_at, run_id")
    assert ("died" in {s for s, _ in notes}) and any("unfinished" in (n or "") for _, n in notes)
    a.close()
    b.close()


_CLEAN: dict[str, str] = {}


def _clean(tmp_path: Path, inbox: Path) -> str:
    """The same inbox, never interrupted (built once)."""
    if "url" not in _CLEAN:
        keep = tmp_path.parent / "clean"
        url = f"duckdb:///{(keep / 'w.duckdb').as_posix()}"
        pipeline.run(url, inbox, keep, Settings.load(inbox / "settings.json"))
        _CLEAN["url"] = url
    return _CLEAN["url"]


@needs_dbt
def test_a_failing_data_test_stops_the_run_and_the_next_one_recovers(tmp_path, inbox):
    url = f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}"
    wh = connect(url)
    prepare(wh)
    cols = "natural_key, version, row_hash, batch_id, loaded_at, is_late, txn_id, processor, type, created_at, settle_currency, gross, fee, net"
    wh.execute(
        f"INSERT INTO raw.processor_txns ({cols}) VALUES ('x',1,'h','b',TIMESTAMP '2026-01-01','f','x','p','charge','2026-06-01 10:00:00','EUR','10.00','1.00','9.50')"
    )
    wh.close()
    with pytest.raises(pipeline.DbtFailed, match="assert_processor_lines_add_up"):
        pipeline.run(url, inbox, tmp_path, Settings.load(inbox / "settings.json"))
    wh = connect(url)
    assert wh.query("SELECT status, stage FROM ctl.runs") == [("failed", "staging")] and wh.query(
        "SELECT count(*) FROM rec.matches"
    ) == [(0,)]
    wh.execute("DELETE FROM raw.processor_txns WHERE natural_key = 'x'")
    wh.close()
    assert pipeline.run(url, inbox, tmp_path, Settings.load(inbox / "settings.json")).status == "ok"


ORDERS = "order_id,created_at,currency,total,payment_method,status,channel\n"
TXNS = "txn_id,processor,type,created_at,settle_currency,gross,fee,net,order_ref,card_region\n"
REFUNDS = "refund_id,order_id,created_at,currency,amount\n"
ADS = "platform,day,campaign,currency,spend\n"


def odd_inbox(folder: Path) -> Path:
    """Money without a rate, a refund of an order nobody knows, fees that round either way."""
    folder.mkdir()
    files = {
        "orders": ORDERS + "R1,2026-06-01 10:00:00,EUR,100.00,card,paid,adnet\nR2,2026-06-01 10:00:00,JPY,5000,card,paid,\n",
        "processor_txns": TXNS
        + "t1,cardway,charge,2026-06-01 10:01:00,EUR,100.00,1.45,98.55,R1,eu\n"
        + "t2,cardway,charge,2026-06-01 10:01:00,JPY,5000,100,4900,R2,eu\n"
        + "t3,cardway,charge,2026-06-02 10:01:00,EUR,33.35,1.01,32.34,,us\n"
        + "t4,cardway,refund,2026-06-03 10:01:00,EUR,-40.00,0.25,-40.25,R9,eu\n"
        + "t5,cardway,fee_adjustment,2026-06-03 10:01:00,JPY,0,30,-30,,\n",
        "order_refunds": REFUNDS + "f1,R9,2026-06-03 10:00:00,EUR,40.00\n",
        "ad_spend": ADS + "adnet,2026-06-01,a,EUR,5.00\nadnet,2026-06-01,b,EUR,2.00\nadnet,2026-06-01,c,SEK,9.00\n",
        "bank_lines": "line_id,account,booked_on,currency,amount,counterparty,text\n1,A,2026-06-04,SEK,77.00,x,\\N\n",
    }
    for name, text in files.items():
        (folder / f"{name}.csv").write_text(text, encoding="utf-8", newline="\n")
    return folder


def odd_run(url: str, tmp_path: Path) -> None:
    r = pipeline.run(url, odd_inbox(tmp_path / "in"), tmp_path / "out", settings(), report=report.write)
    again = pipeline.run(url, tmp_path / "in", tmp_path / "out", settings(), report=report.write)
    assert r.status == again.status == "ok" and r.needs_a_look and again.needs_a_look and r.summary["ties"]
    wh = connect(url)
    left_out = wh.query("SELECT source, item_key, currency, amount FROM rec.excluded ORDER BY source, item_key")
    assert left_out == [
        ("ad_spend", "adnet|2026-06-01", "SEK", Decimal("-9.00")),
        ("bank_lines", "1", "SEK", Decimal("77.00")),
        ("orders", "R2", "JPY", Decimal("5000.00")),
        ("processor_txns", "t2", "JPY", Decimal("5000.00")),
        ("processor_txns", "t5", "JPY", Decimal("-30.00")),
    ]
    assert wh.query("SELECT channel, refunds FROM bi.bi_sales WHERE refunds <> 0") == [("unknown", Decimal("40.00"))]
    fees = wh.query(
        "SELECT card_region, settle_currency, charges, fee, other_fee, fee_percent FROM bi.bi_fees "
        "ORDER BY settle_currency, card_region"
    )
    assert fees == [
        ("eu", "EUR", 1, Decimal("1.45"), Decimal("0.25"), Decimal("1.450")),
        ("us", "EUR", 1, Decimal("1.01"), Decimal("0.00"), Decimal("3.028")),  # 1.01 of 33.35 is 3.02848
        ("eu", "JPY", 1, Decimal("100.00"), Decimal("0.00"), Decimal("2.000")),
        ("unknown", "JPY", 0, Decimal("0.00"), Decimal("30.00"), None),
    ]
    wh.close()


@needs_dbt
def test_money_without_a_rate_and_orphans_do_not_stop_a_run_and_do_not_vanish(tmp_path):
    odd_run(f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}", tmp_path)


@needs_dbt
def test_staging_that_is_not_the_latest_version_fails_its_test(tmp_path):
    """The data test of the staging tables, against tables that are wrong on purpose."""
    url = f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}"
    pipeline.run(url, odd_inbox(tmp_path / "in"), tmp_path / "out", settings())
    for spoil in (
        "UPDATE stg.stg_orders SET total = total + 0.01 WHERE order_id = 'R1'",
        "DELETE FROM stg.stg_ad_spend WHERE campaign = 'b'",
    ):
        wh = connect(url)
        wh.execute(spoil)
        wh.close()
        with pytest.raises(pipeline.DbtFailed, match="assert_staging_is_latest"):
            pipeline.dbt(url, "assert_staging_is_latest", tmp_path / "dbt")
        pipeline.dbt(url, "tag:staging", tmp_path / "dbt")


@pytest.mark.pg
@needs_dbt
@pytest.mark.skipif(not PG, reason="TM_PG_DSN is not set")
def test_postgres_odd_money_the_readers_rights_and_one_run_at_a_time(tmp_path):
    wh = connect(PG)
    for s in ("raw", "ctl", "rec", "stg", "mart", "bi"):
        wh.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")
    wh.close()
    odd_run(PG, tmp_path)
    wh = connect(PG)
    wh.execute("DROP ROLE IF EXISTS bi_reader")
    wh.execute("CREATE ROLE bi_reader")
    wh.execute("GRANT USAGE ON SCHEMA bi TO bi_reader")
    wh.execute("GRANT SELECT ON bi.bi_sales TO bi_reader")
    wh.execute("GRANT SELECT ON stg.stg_orders TO PUBLIC")
    wh.close()
    with pipeline.warehouse_lock(PG), pytest.raises(pipeline.Busy):
        pipeline.run(PG, tmp_path / "in", tmp_path / "another", settings())
    pipeline.run(PG, tmp_path / "in", tmp_path / "another", settings())
    wh = connect(PG)
    asked = "SELECT has_table_privilege('bi_reader', '{}', 'SELECT')"
    assert [wh.query(asked.format(t))[0][0] for t in ("bi.bi_sales", "stg.stg_orders", "bi.bi_fees")] == [True, True, False]
    wh.execute("DROP OWNED BY bi_reader")
    wh.execute("DROP ROLE bi_reader")
    wh.close()


@pytest.mark.pg
@needs_dbt
@pytest.mark.skipif(not PG, reason="TM_PG_DSN is not set")
def test_postgres_gives_the_same_cents(tmp_path, inbox):
    wh = connect(PG)
    for s in ("raw", "ctl", "rec", "stg", "mart", "bi"):
        wh.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")
    wh.close()
    r = pipeline.run(PG, inbox, tmp_path, Settings.load(inbox / "settings.json"))
    assert r.status == "ok"
    a, b = connect(PG), connect(_clean(tmp_path, inbox))
    assert pipeline.digest(a) == pipeline.digest(b)
    a.close()
    b.close()
    again = pipeline.run(PG, inbox, tmp_path, Settings.load(inbox / "settings.json"))
    assert again.loads == []


# ── without dbt ──────────────────────────────────────────────────────────────────────────────────


def test_one_run_at_a_time(tmp_path):
    with pipeline.lock(tmp_path / "l"), pytest.raises(pipeline.Busy), pipeline.lock(tmp_path / "l"):
        pass
    for left_behind in ("999999 1", "", "garbage"):  # what is in the file does not matter: nobody holds it
        (tmp_path / "l").write_text(left_behind, encoding="utf-8")
        with pipeline.lock(tmp_path / "l"), pytest.raises(pipeline.Busy), pipeline.lock(tmp_path / "l"):
            pass


def test_the_schedule_waits_skips_and_backs_off():
    ok = pipeline.Run("x")
    results = iter([ok, pipeline.Busy("busy"), RuntimeError("a"), RuntimeError("b"), ok, ok])
    waits: list[float] = []

    def once():
        r = next(results)
        if isinstance(r, Exception):
            raise r
        return r

    said = pipeline.schedule(once, timedelta(minutes=60), 6, waits.append, lambda s: None)
    assert said == ["ok", "busy", "failed", "failed", "ok", "ok"] and waits == [3600, 3600, 60, 120, 3600]


def test_saving_a_result_replaces_it_whole(tmp_path, month_rows):
    wh = connect(f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}")
    prepare(wh)
    res = Books(month_rows, settings(), AuditLog())
    pipeline.save_result(wh, res.result, res.alerts)
    pipeline.save_result(wh, res.result, res.alerts)
    assert wh.query("SELECT count(*) FROM rec.matches")[0][0] == len(res.result.matches)
    got = wh.query("SELECT sum(base) FROM rec.allocations WHERE side = 'left'")[0][0]
    assert got == sum(a.base for m in res.result.matches for a in m.left)
    states = {s for (s,) in wh.query("SELECT DISTINCT status FROM rec.items")}
    assert states >= {"matched", "question", "open"}
    wh.close()


def test_a_failed_run_is_recorded(tmp_path):
    url = f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}"
    with pytest.raises(RuntimeError, match="no report"):

        def broken(*a):
            raise RuntimeError("no report")

        wh = connect(url)
        prepare(wh)
        wh.execute("CREATE SCHEMA stg")
        from totalsmatch.sources import SOURCES

        for s, src in SOURCES.items():
            wh.execute(f"CREATE TABLE stg.stg_{s} AS SELECT {', '.join(c.name for c in src.cols)} FROM raw.{s}")
        wh.close()
        pipeline.run(url, tmp_path, tmp_path, settings(), with_dbt=False, report=broken)
    wh = connect(url)
    assert wh.query("SELECT status, stage FROM ctl.runs") == [("failed", "report")]
    wh.close()


def test_dbt_environment():
    env = pipeline.dbt_env("postgresql://u%40x:p%2F1@db.example:6000/books")
    assert (env["TM_PG_USER"], env["TM_PG_PASSWORD"], env["TM_PG_HOST"], env["TM_PG_PORT"], env["TM_PG_DB"]) == (
        "u@x",
        "p/1",
        "db.example",
        "6000",
        "books",
    )
    got = Path(pipeline.dbt_env("duckdb:///a/b.duckdb")["TM_DUCKDB"])
    assert got.is_absolute() and got.parts[-2:] == ("a", "b.duckdb")


def test_the_models_never_use_floats():
    for path in (ROOT / "dbt").rglob("*.sql"):
        if "target" not in path.parts:
            text = path.read_text(encoding="utf-8").lower()
            assert "float" not in text and "double" not in text and " real" not in text, path


@needs_dbt
def test_bigquery_files_are_up_to_date():
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "build_bigquery.py"), "--check"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_synthetic_worlds_repeat(month):
    assert synth.make(5, days=31).rows == month.rows
    assert evals._latest(month.rows)["ad_spend"]
