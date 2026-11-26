# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Command line.

totals-match demo data/demo            write the synthetic demo data
totals-match run --inbox data/demo     load, build, match, report
totals-match schedule --every-minutes 60
totals-match status | questions | alerts | tie-out
totals-match match FOLDER              match a folder of CSV files, no warehouse
totals-match export out.xlsx           the workbook
totals-match audit                     verify the log
totals-match resolve ID --who NAME --why "..."   a refused file or a rejected row has been dealt with
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from totalsmatch import pipeline, report, synth
from totalsmatch.apiclient import ApiClient
from totalsmatch.audit import AuditLog
from totalsmatch.ledger import LEGS
from totalsmatch.load import get_state, latest_rows, outstanding, resolve
from totalsmatch.money import show
from totalsmatch.paths import HOME, audit_path, uploads_path
from totalsmatch.service import Books, clean, describe
from totalsmatch.warehouse import connect, prepare
from totalsmatch.world import Settings, read_folder
from totalsmatch.xlsx import workbook


def default_url() -> str:
    return os.environ.get("TM_WAREHOUSE", f"duckdb:///{(HOME / 'out' / 'warehouse.duckdb').as_posix()}")


def jsonable(x: Any) -> Any:
    if isinstance(x, Decimal):
        return f"{x:f}"
    if isinstance(x, dict):
        return {str(k): jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [jsonable(v) for v in x]
    return x if isinstance(x, (str, int, float, bool)) or x is None else str(x)


def open_books(a: argparse.Namespace) -> Books:
    """From the warehouse's staging tables, with the decisions of the log."""
    with pipeline.reading(a.warehouse) as wh:
        rows = latest_rows(wh)
        raw, kept, outside = get_state(wh, "settings"), get_state(wh, "audit_head"), outstanding(wh)
    settings = Settings.load(a.settings) if a.settings or not raw else Settings.parse(json.loads(raw))
    return Books(rows, settings, AuditLog(audit_path(a.out)), kept=kept, outside=outside)


def cmd_demo(a: argparse.Namespace) -> int:
    write_demo(a.folder, a.seed)
    print(f"wrote {a.folder}")
    return 0


def write_demo(folder: Path, seed: int = 1) -> synth.Synth:
    """What lies in an inbox after half a year: one bank file a month with an overlap, a renamed column in the
    ad files from October, a file with bad rows, and the sources the API would serve, as CSV."""
    world = synth.make(seed)
    synth.write(world, folder)
    for source in ("bank_lines", "ad_spend"):
        (folder / f"{source}.csv").unlink()
        rows, _ = synth.versions(source, world.rows[source])  # what a platform restated lies in a file of its own
        day_col = "booked_on" if source == "bank_lines" else "day"
        for month in sorted({r[day_col][:7] for r in rows}):
            last = date.fromisoformat(month + "-01") - timedelta(days=3)
            part = [
                r
                for r in rows
                if r[day_col][:7] == month or (source == "bank_lines" and last.isoformat() <= r[day_col] < month + "-01")
            ]
            if source == "bank_lines":
                part = [r for r in part if r["line_id"] or r[day_col][:7] == month]
            dialect = "bank" if source == "bank_lines" else "renamed" if month >= "2026-10" else "plain"
            name = f"{source}-{month}.csv"
            (folder / name).write_text(synth.to_csv(source, part, dialect), encoding="utf-8", newline="\n")
    bad = [
        "line_id;Account;Booking date;currency;amount;Name;Remittance",
        "B1;MAIN-EUR;31.06.2026;EUR;10,00;SOMEBODY;no such day",
        "B2;MAIN-EUR;30.06.2026;EUR;ten;SOMEBODY;not a number",
        "B3;MAIN-EUR;30.06.2026;XXX;10,00;SOMEBODY;unknown currency",
    ]
    (folder / "bank_lines-2026-06-fixes.csv").write_text("\n".join(bad) + "\n", encoding="utf-8", newline="\n")
    late = folder.parent / "late"
    late.mkdir(parents=True, exist_ok=True)
    (late / "bank_lines-late.csv").write_text(late_lines(world), encoding="utf-8", newline="\n")
    return world


def late_lines(world: synth.Synth) -> str:
    """A late bank export for the demo: the payouts that had not arrived, a line already loaded, a row nobody can read."""
    payouts = {f"payout:{r['payout_id']}": r for r in world.rows["payouts"]}
    out = ["line_id;Account;Booking date;currency;amount;Name;Remittance"]
    missing = [c for c in world.cases if c.type in ("payout_never_arrived", "payout_in_transit")]
    for n, c in enumerate(missing, 1):
        p = payouts[c.left[0]]
        if p["currency"] == "EUR":
            day = max(date.fromisoformat(p["arrival_date"]) + timedelta(days=1), world.end - timedelta(days=1))
            name = "CARDWAY" if p["processor"] == "cardway" else "PAYLINK"
            amount = p["amount"].replace(".", ",")
            out.append(f"B9900{n};MAIN-EUR;{day:%d.%m.%Y};EUR;{amount};{name} PAYMENTS;{name} {p['payout_id']} LATE")
    old = synth.to_csv("bank_lines", world.rows["bank_lines"][-1:], "bank").splitlines()[1]
    out += [old, "B99999;MAIN-EUR;31.11.2026;EUR;12,00;SOMEBODY;a day that does not exist"]
    return "\n".join(out) + "\n"


def api_client(a: argparse.Namespace) -> ApiClient | None:
    if not a.api:
        return None
    return ApiClient(httpx.Client(base_url=a.api, timeout=20), key=os.environ.get("TM_API_KEY", "demo-key"))


def one_run(a: argparse.Namespace) -> pipeline.Run:
    log = AuditLog(audit_path(a.out))
    try:
        return pipeline.run(
            a.warehouse,
            a.inbox,
            a.out,
            Settings.load(a.settings or a.inbox / "settings.json"),
            api_client(a),
            a.today,
            log,
            report=report.write,
            uploads=uploads_path(audit_path(a.out)),
        )
    finally:
        log.close()


def cmd_run(a: argparse.Namespace) -> int:
    try:
        r = one_run(a)
    except pipeline.Busy as exc:
        print(f"busy: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:
        print(f"failed: {exc}", file=sys.stderr)
        return 1
    loaded = [
        f"{b.source}: {b.new} new, {b.changed} changed, {b.unchanged} unchanged, {b.rejected} rejected, {b.late} late"
        for b in r.loads
    ]
    print("\n".join(loaded) or "nothing new to load")
    s = r.summary
    print(f"{s['matches']} matches ({s['auto']} automatic), {s['questions']} questions, difference {s['difference']} EUR")
    print(f"stages: {r.stages}; files: {', '.join(r.files)}")
    print("\n".join(pipeline.outside_lines(s, r.outside)))
    return 0 if s["ties"] and not r.needs_a_look else 2


def cmd_schedule(a: argparse.Namespace) -> int:
    done = pipeline.schedule(lambda: one_run(a), timedelta(minutes=a.every_minutes), a.max_runs)
    return {"failed": 1, "needs a look": 2}.get(done[-1], 0) if done else 1


def cmd_status(a: argparse.Namespace) -> int:
    with pipeline.reading(a.warehouse) as wh:
        print(json.dumps(jsonable(pipeline.status(wh)), indent=1, ensure_ascii=False))
    return 0


def cmd_resolve(a: argparse.Namespace) -> int:
    """A person says what became of a refused file or a rejected row: first into the log, then off the list."""
    who, why = clean(a.who, 60), clean(a.why, 300)
    if not who or not why:
        print("say who resolves it (--who) and what became of it (--why)", file=sys.stderr)
        return 1
    with pipeline.warehouse_lock(a.warehouse):
        wh = connect(a.warehouse)
        log = AuditLog(audit_path(a.out))
        try:
            prepare(wh)
            known = outstanding(wh)
            ids = {x["id"] for x in known["refused"]} | {w["id"] for x in known["rejected"] for w in x["what"]}
            if a.id not in ids:
                print(f"nothing outstanding has the number {a.id}", file=sys.stderr)
                return 1
            if told := log.problem(get_state(wh, "audit_head")):
                print(f"the audit log is broken: {told}", file=sys.stderr)
                return 1
            e = log.append(who, "resolve", {"id": a.id, "reason": why})
            n = resolve(wh, a.id, f"{who}: {why} (log entry {e.seq})")
        finally:
            log.close()
            wh.close()
    print(f"resolved: {n}")
    return 0


def print_books(books: Books, what: str) -> None:
    if what == "questions":
        for q in books.result.asks:
            i = books.result.legs[q.leg].items[q.pivot]
            print(f"{q.key}  {describe(i)}  {show(i.amount, i.currency)}  {q.question}")
            for c in q.candidates:
                print(f"    {c.key}  {c.kind}: {'; '.join(c.why)}")
    elif what == "alerts":
        for al in books.alerts:
            print(f"{al.severity:7} {show(al.cost, 'EUR'):>16}  {al.cost_means:11} {al.title} ({len(al.rows)})")
    else:
        for leg in LEGS:
            p = books.result.proofs[leg]
            parts = ", ".join(f"{k} {show(v)}" for k, v in p.components.items())
            print(f"{leg:8} left {show(p.left_matched)} = right {show(p.right_matched)} + [{parts}]; difference {p.difference}")


def cmd_show(a: argparse.Namespace) -> int:
    books = open_books(a)
    print_books(books, a.command)
    return 0 if books.result.ties else 2


def cmd_match(a: argparse.Namespace) -> int:
    rows, reports = read_folder(a.folder)
    outside = pipeline.outside_of(reports)
    books = Books(rows, Settings.load(a.folder / "settings.json"), AuditLog(), outside=outside)
    if a.json:
        print(json.dumps(jsonable(books.summary()), indent=1))
    else:
        print_books(books, "tie-out")
        print_books(books, "alerts")
    print("\n".join(pipeline.outside_lines(books.summary(), outside)), file=sys.stderr if a.json else sys.stdout)
    return 0 if books.result.ties and not (outside["refused"] or outside["rejected"] or books.world.excluded) else 2


def cmd_export(a: argparse.Namespace) -> int:
    report.write_atomic(a.file, workbook(open_books(a)))
    print(f"wrote {a.file}")
    return 0


def cmd_audit(a: argparse.Namespace) -> int:
    log = AuditLog(audit_path(a.out))
    kept, compared = "", "not compared with a warehouse"
    try:
        with pipeline.reading(a.warehouse) as wh:
            kept = get_state(wh, "audit_head")
        compared = "holds the last entry the warehouse saw" if kept else "the warehouse has seen no entry yet"
    except FileNotFoundError:
        pass
    told, head = log.problem(kept), log.head()[1]
    log.close()
    print(f"BROKEN: {told}" if told else f"intact: {head} ({compared})")
    return 2 if told else 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="totals-match", description="Reconciliation that ties to the cent and says why.")
    ap.add_argument("--warehouse", default=default_url(), help="duckdb:///file or postgresql://...")
    ap.add_argument("--out", type=Path, default=HOME / "out", help="reports, the audit log, the lock")
    ap.add_argument("--settings", type=Path, default=None, help="settings.json (default: the inbox's)")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("demo", help="write the synthetic demo data")
    p.add_argument("folder", type=Path)
    p.add_argument("--seed", type=int, default=1)
    p.set_defaults(fn=cmd_demo)
    for name, fn in (("run", cmd_run), ("schedule", cmd_schedule)):
        p = sub.add_parser(name)
        p.add_argument("--inbox", type=Path, default=HOME / "data" / "demo")
        p.add_argument("--api", default="", help="base URL of the REST API (key in TM_API_KEY)")
        p.add_argument("--today", type=date.fromisoformat, default=None)
        p.set_defaults(fn=fn)
        if name == "schedule":
            p.add_argument("--every-minutes", type=float, default=60)
            p.add_argument("--max-runs", type=int, default=0)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    for name in ("questions", "alerts", "tie-out"):
        sub.add_parser(name).set_defaults(fn=cmd_show)
    p = sub.add_parser("match", help="match a folder of CSV files without a warehouse")
    p.add_argument("folder", type=Path)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_match)
    p = sub.add_parser("export", help="the workbook with live formulas")
    p.add_argument("file", type=Path)
    p.set_defaults(fn=cmd_export)
    sub.add_parser("audit", help="verify the audit log").set_defaults(fn=cmd_audit)
    p = sub.add_parser("resolve", help="a refused file or a rejected row has been dealt with")
    p.add_argument("id", help="the number in brackets, from run or status")
    p.add_argument("--who", default="")
    p.add_argument("--why", default="")
    p.set_defaults(fn=cmd_resolve)
    return ap


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")  # a Windows console may be cp1251
    a = parser().parse_args(argv)
    if a.settings is None and os.environ.get("TM_SETTINGS"):
        a.settings = Path(os.environ["TM_SETTINGS"])
    try:
        return int(a.fn(a))
    except (FileNotFoundError, pipeline.Busy) as exc:
        print(str(exc), file=sys.stderr)
        return 3 if isinstance(exc, pipeline.Busy) else 1


if __name__ == "__main__":
    sys.exit(main())
