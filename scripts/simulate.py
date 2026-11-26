# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""A month of use, day by day: every evening what had been exported by then is loaded (shop and processor through
the mock API with its bad manners, files for the rest), matched, and a simulated accountant answers the questions
that the known truth can answer. Counted: rows, late rows, questions, answers, and above all how often a match
made earlier was taken back when later data arrived.

The accountant is a script that knows the truth of the synthetic world, so it shows the workload, not a person's
speed; no minutes are claimed. Same author for world and engine: see "Limits" in the README.

    python scripts/simulate.py           # writes evals/results/simulation.json
    python scripts/simulate.py --check   # recomputes and compares
"""

import argparse
import json
import sys
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from totalsmatch import evals, load, mockapi, synth
from totalsmatch.apiclient import ApiClient
from totalsmatch.audit import AuditLog
from totalsmatch.service import Books
from totalsmatch.sources import SOURCES, parse_csv
from totalsmatch.warehouse import connect, prepare
from totalsmatch.world import Settings

SEED, WARM, DAYS = 61, 30, 31


def stage(wh):
    """The staging models as views, so that thirty-one evenings do not need thirty-one dbt builds."""
    wh.execute("CREATE SCHEMA IF NOT EXISTS stg")
    for s, src in SOURCES.items():
        cols = ", ".join(c.name for c in src.cols)
        wh.execute(
            f"CREATE OR REPLACE VIEW stg.stg_{s} AS SELECT {cols} FROM raw.{s} QUALIFY row_number() OVER (PARTITION BY natural_key ORDER BY version DESC) = 1"
        )


def simulate() -> dict:
    world = synth.make(SEED, days=WARM + DAYS)
    truth = {}
    for t in evals.truth_of(world.cases):
        for p in t.pivot:
            truth.setdefault((t.leg, p), []).append(t)
    today = [world.start + timedelta(days=WARM)]
    api = ApiClient(
        TestClient(
            mockapi.create_api(world, lambda: today[0], mockapi.Manners(20, 17, 29), world.start + timedelta(days=WARM + 12))
        ),
        mockapi.KEY,
        sleep=lambda s: None,
    )
    log = AuditLog()
    known: dict[str, str] = {}
    rows_out, totals = (
        [],
        {"loaded": 0, "late": 0, "changed": 0, "answers": 0, "left_open": 0, "taken_back": 0, "taken_back_that_were_right": 0},
    )
    asked_ever: set[str] = set()
    with tempfile.TemporaryDirectory() as tmp:
        wh = connect(f"duckdb:///{(Path(tmp) / 'w.duckdb').as_posix()}")
        prepare(wh)
        stage(wh)
        for n in range(DAYS + 12):  # the twelve days after the month bring what was late
            today[0] = world.start + timedelta(days=WARM + n)
            batches = load.load_api(wh, api, today[0], f"d{n}")
            seen = world.until(today[0])
            for s in ("invoices", "bank_lines", "ad_spend", "fx_rates"):
                batches.append(
                    load.load_parsed(
                        wh,
                        parse_csv(s, synth.to_csv(s, seen.get(s, []), "bank" if s == "bank_lines" else "plain")),
                        s,
                        f"{s}-{n}",
                        f"d{n}",
                    )
                )
            books = Books(load.latest_rows(wh), Settings.parse(world.settings), log)
            auto = {m.key: m for m in books.result.matches if m.status != "confirmed"}
            gone = [k for k in known if k not in auto]
            right = {(t.leg, t.items) for ts in truth.values() for t in ts if t.expect == "auto"}
            taken_back = len(gone)
            taken_back_that_were_right = sum(1 for k in gone if known[k] == "right")
            new_asks = {a.key for a in books.result.asks} - asked_ever
            asked_ever |= new_asks
            answers = left = 0
            for a in list(books.result.asks):
                if n < 3 or a.key not in {x.key for x in books.result.asks}:
                    continue
                for t in truth.get((a.leg, a.pivot), []):
                    cand = next((c for c in a.candidates if frozenset(i for i, _ in (*c.left, *c.right)) == t.items), None)
                    if cand is not None:
                        books.answer(a.key, cand.key, "accountant", "knows")
                        answers += 1
                        break
                    if t.expect == "open" and t.type != "document_missing":
                        books.answer(a.key, "leave", "accountant", "nothing to find")
                        left += 1
                        break
            known = {
                m.key: ("right" if (m.leg, frozenset(m.items)) in right else "wrong")
                for m in books.result.matches
                if m.status != "confirmed"
            }
            s = books.summary()
            assert s["ties"] and s["difference"] == 0 and books.bridge().ties
            day = {
                "day": today[0].isoformat(),
                "new": sum(b.new for b in batches),
                "late": sum(b.late for b in batches) if n else 0,
                "changed": sum(b.changed for b in batches),
                "matches": s["matches"],
                "questions_new": len(new_asks),
                "answers": answers,
                "left_open": left,
                "questions_open": s["questions"],
                "taken_back": taken_back,
                "bank_explained_share": f"{(s['bank_explained'] / s['bank_total']):.4f}" if s["bank_total"] else "0",
                "difference": f"{s['difference']:f}",
            }
            rows_out.append(day)
            totals["loaded"] += day["new"]
            for k in ("late", "changed", "answers", "left_open", "taken_back"):
                totals[k] += day[k]
            totals["taken_back_that_were_right"] += taken_back_that_were_right
        w = books.world
        made = [f for f, m in zip(evals.engine_found(books.result), books.result.matches, strict=True) if m.status != "confirmed"]
        sc = evals.score(evals.truth_of(world.cases), made, evals.engine_asked(books.result), w)
        wh.close()
    month = rows_out[1:DAYS]
    return {
        "what": "synthetic; a scripted accountant that knows the truth; rules only; the same author made world and engine",
        "seed": SEED,
        "evenings": len(rows_out),
        "month": {
            "evenings": len(month),
            "rows_new": sum(d["new"] for d in month),
            "rows_late": sum(d["late"] for d in month),
            "questions_new": sum(d["questions_new"] for d in month),
            "questions_per_evening": round(sum(d["questions_new"] for d in month) / len(month), 2),
            "answers": sum(d["answers"] for d in month),
            "matches_taken_back": sum(d["taken_back"] for d in month),
        },
        "totals": totals,
        "api": {k: v for k, v in api.stats.items() if k != "waited_s"},
        "end": {
            "matches": books.summary()["matches"],
            "questions_open": books.summary()["questions"],
            "wrong_auto_matches": sc.auto_wrong,
            "confirmed": books.summary()["confirmed"],
            "audit_entries": len(log.entries()),
            "audit_intact": log.verify()[0],
        },
        "every_evening_tied": all(Decimal(d["difference"]) == 0 for d in rows_out),
        "days": rows_out,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    path = ROOT / "evals" / "results" / "simulation.json"
    got = json.loads(json.dumps(simulate()))
    if a.check:
        want = json.loads(path.read_text(encoding="utf-8"))
        print("OK: the simulation equals the file" if got == want else "MISMATCH")
        return 0 if got == want else 1
    path.write_text(json.dumps(got, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: v for k, v in got.items() if k != "days"}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
