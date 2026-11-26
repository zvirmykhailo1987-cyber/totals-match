# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Score the engine, and two baselines, against known truth.

    python -m totalsmatch.evals                      # the dev seeds, writes evals/results/latest.json
    python -m totalsmatch.evals --verify             # recompute and compare with the committed file
    python -m totalsmatch.evals --folder PATH        # score an outside folder (see evals/HOLDOUT_FORMAT.md)
    python -m totalsmatch.evals --blind PATH         # score every world of a blind set and add them up

The baselines: ``lookup`` is what a careful spreadsheet user does and never matches when two documents
fit; ``naive`` is amount and date, first one wins. Neither asks anything.

The unit is a case: the lines that belong together, or a line a person must be asked about. An
automatic match counts as right only when it holds exactly the case's lines. Matching a line that
should have been asked about counts as wrong even when the guess happens to be lucky.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from totalsmatch import synth
from totalsmatch.cash import reconcile
from totalsmatch.engine import Result
from totalsmatch.ledger import LEGS
from totalsmatch.lookup import lookup_matches
from totalsmatch.money import ZERO, D
from totalsmatch.naive import naive_matches
from totalsmatch.paths import HOME
from totalsmatch.sources import SOURCES
from totalsmatch.world import Rows, Settings, World, build, read_folder

DEV_SEEDS = (1, 2, 3, 4, 5)
FRESH_SEEDS = (901, 902, 903, 904, 905)  # same generator, scored once after the rules were final
RESULTS = HOME / "evals" / "results"


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, mid - half), min(1.0, mid + half))


@dataclass(frozen=True)
class Truth:
    id: str
    leg: str
    type: str
    expect: str
    items: frozenset[str]
    pivot: tuple[str, ...]
    amount: Decimal


@dataclass(frozen=True)
class Found:
    """One automatic match, from the engine or from the naive join."""

    leg: str
    kind: str
    items: frozenset[str]
    base: Decimal


@dataclass
class Tally:
    cases: int = 0
    right: int = 0
    asked: int = 0
    wrong: int = 0
    missed: int = 0
    predicted: int = 0
    predicted_right: int = 0

    def row(self) -> dict[str, Any]:
        return {
            "cases": self.cases,
            "right": self.right,
            "asked": self.asked,
            "wrong": self.wrong,
            "missed": self.missed,
            "recall": _rate(self.right, self.cases),
            "auto_matches": self.predicted,
            "precision": _rate(self.predicted_right, self.predicted),
        }


def _rate(k: int, n: int) -> dict[str, Any]:
    low, high = wilson(k, n)
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None, "ci": [round(low, 4), round(high, 4)] if n else None}


@dataclass
class Score:
    by_type: dict[str, Tally] = field(default_factory=lambda: defaultdict(Tally))
    expect: dict[str, str] = field(default_factory=dict)
    auto: int = 0
    auto_wrong: int = 0
    auto_wrong_ambiguous: int = 0  # of those: lines a person had to be asked about
    by_leg: dict[str, list[int]] = field(default_factory=lambda: defaultdict(lambda: [0, 0]))  # leg -> auto, wrong
    by_kind: dict[str, list[int]] = field(default_factory=lambda: defaultdict(lambda: [0, 0]))  # leg/kind -> auto, wrong
    wrong_money: Decimal = ZERO
    asks: int = 0
    asks_needed: int = 0
    ambiguous: int = 0
    ambiguous_asked: int = 0
    bank_total: Decimal = ZERO  # every bank line, absolute, in euro
    bank_matched: Decimal = ZERO
    bank_asked: Decimal = ZERO
    bank_asked_decidable: Decimal = ZERO  # of those: lines the truth says a careful accountant books without asking
    bank_open: Decimal = ZERO
    bank_open_decidable: Decimal = ZERO
    worst: list[str] = field(default_factory=list)

    def merge(self, o: Score) -> None:
        for t, x in o.by_type.items():
            mine = self.by_type[t]
            for f in Tally.__dataclass_fields__:
                setattr(mine, f, getattr(mine, f) + getattr(x, f))
        self.expect.update(o.expect)
        self.auto += o.auto
        self.auto_wrong += o.auto_wrong
        self.auto_wrong_ambiguous += o.auto_wrong_ambiguous
        for mine_, theirs in ((self.by_leg, o.by_leg), (self.by_kind, o.by_kind)):
            for k, (n, bad) in theirs.items():
                mine_[k][0] += n
                mine_[k][1] += bad
        self.wrong_money += o.wrong_money
        self.asks += o.asks
        self.asks_needed += o.asks_needed
        self.ambiguous += o.ambiguous
        self.ambiguous_asked += o.ambiguous_asked
        for f in ("bank_total", "bank_matched", "bank_asked", "bank_asked_decidable", "bank_open", "bank_open_decidable"):
            setattr(self, f, getattr(self, f) + getattr(o, f))
        self.worst += o.worst


def score(truth: list[Truth], found: list[Found], asked: set[tuple[str, str]], world: World) -> Score:
    s = Score()
    in_match: dict[tuple[str, str], list[Found]] = defaultdict(list)
    for f in found:
        for i in f.items:
            in_match[(f.leg, i)].append(f)
    exact = {(t.leg, t.items): t for t in truth if t.expect == "auto"}
    must_ask = {(t.leg, p) for t in truth if t.expect == "ask" for p in t.pivot}
    type_of: dict[tuple[str, str], str] = {}
    for t in truth:
        for i in (*t.items, *t.pivot):
            type_of.setdefault((t.leg, i), t.type)
    for f in found:
        s.auto += 1
        hit = exact.get((f.leg, f.items))
        ambiguous = any((f.leg, i) in must_ask for i in f.items)
        kind = hit.type if hit else next((type_of[(f.leg, i)] for i in sorted(f.items) if (f.leg, i) in type_of), "not_in_truth")
        s.by_type[kind].predicted += 1
        wrong = not hit or ambiguous
        for table, key in ((s.by_leg, f.leg), (s.by_kind, f"{f.leg}/{f.kind}")):
            table[key][0] += 1
            table[key][1] += wrong
        if hit and not ambiguous:
            s.by_type[kind].predicted_right += 1
        else:
            s.auto_wrong += 1
            s.auto_wrong_ambiguous += ambiguous
            s.wrong_money += abs(f.base)
            s.worst.append(f"{f.leg}/{f.kind}: {', '.join(sorted(f.items)[:5])} (truth: {kind})")
    pivots_needed: set[tuple[str, str]] = set()
    for t in truth:
        tally = s.by_type[t.type]
        tally.cases += 1
        s.expect[t.type] = t.expect
        touched = [f for i in t.items for f in in_match.get((t.leg, i), [])]
        if t.expect == "auto":
            if any(f.items == t.items for f in touched):
                tally.right += 1
            elif any((t.leg, i) in asked for i in t.items):
                tally.asked += 1
            elif any(f.items != t.items for f in touched):
                tally.wrong += 1
            else:
                tally.missed += 1
        else:
            hit_pivot = [f for p in t.pivot for f in in_match.get((t.leg, p), [])]
            was_asked = any((t.leg, p) in asked for p in t.pivot)
            if t.expect == "ask":
                s.ambiguous += 1
                s.ambiguous_asked += was_asked and not hit_pivot
                pivots_needed.update((t.leg, p) for p in t.pivot)
            if hit_pivot:
                tally.wrong += 1
            elif was_asked:
                tally.asked += 1
                tally.right += t.expect == "ask"
            elif t.expect == "open":
                tally.right += 1
            else:
                tally.missed += 1
    s.asks = len(asked)
    s.asks_needed = len(asked & pivots_needed)
    decidable = {i for t in truth if t.leg == "cash" and t.expect == "auto" for i in t.items if i.startswith("bank:")}
    for b in world.cash_right:
        money = abs(b.base)
        s.bank_total += money
        if ("cash", b.id) in asked:
            s.bank_asked += money
            s.bank_asked_decidable += money if b.id in decidable else ZERO
        elif in_match.get(("cash", b.id)):
            s.bank_matched += money
        else:
            s.bank_open += money
            s.bank_open_decidable += money if b.id in decidable else ZERO
    return s


def truth_of(cases: list[dict[str, Any]] | list[synth.Case]) -> list[Truth]:
    out = []
    for c in cases:
        raw = c if isinstance(c, dict) else c.__dict__
        pivot = raw.get("pivot") or raw["right"] or raw["left"]
        items = frozenset((*raw["left"], *raw["right"]))
        out.append(Truth(raw["id"], raw["leg"], raw["type"], raw["expect"], items, tuple(pivot), D(str(raw.get("amount", "0")))))
    return out


def engine_found(res: Result) -> list[Found]:
    return [Found(m.leg, m.kind, frozenset(m.items), m.base) for m in res.matches]


def joined(found: list[Found]) -> list[Found]:
    """Matches of one leg that share a line, as one: an invoice paid in parts, booked part by part."""
    group: dict[tuple[str, str], int] = {}
    parts: dict[int, list[Found]] = {}
    for n, f in enumerate(found):
        near = {group[f.leg, i] for i in f.items if (f.leg, i) in group}
        parts[n] = [f, *(x for g in sorted(near) for x in parts.pop(g))]
        for x in parts[n]:
            group.update(((x.leg, i), n) for i in x.items)
    return [
        fs[0]
        if len(fs) == 1
        else Found(fs[0].leg, fs[0].kind, frozenset().union(*(f.items for f in fs)), sum((f.base for f in fs), ZERO))
        for fs in parts.values()
    ]


def engine_asked(res: Result) -> set[tuple[str, str]]:
    return {(a.leg, a.pivot) for a in res.asks}


@dataclass
class Scores:
    """The engine, the two baselines, and the engine with the parts of one invoice counted as one match."""

    engine: Score = field(default_factory=Score)
    lookup: Score = field(default_factory=Score)
    naive: Score = field(default_factory=Score)
    parts_joined: Score = field(default_factory=Score)

    def merge(self, o: Scores) -> None:
        for f in Scores.__dataclass_fields__:
            getattr(self, f).merge(getattr(o, f))

    def report(self) -> dict[str, Any]:
        short = ("by_type", "by_kind", "wrong_examples", "questions_needed", "ambiguous_asked")
        joined_ = report(self.parts_joined)
        return {
            "engine": report(self.engine),
            "engine_parts_joined": {
                k: joined_[k] for k in ("auto_matches", "wrong_auto_matches", "wrong_auto_money_eur", "recall")
            },
            **{n: {k: v for k, v in report(getattr(self, n)).items() if k not in short} for n in ("lookup", "naive")},
        }


def evaluate(world: World, truth: list[Truth]) -> tuple[Scores, Result, dict[str, float]]:
    t0 = time.perf_counter()
    res = reconcile(world)
    t1 = time.perf_counter()
    lookup = lookup_matches(world)
    t2 = time.perf_counter()
    found, asked = engine_found(res), engine_asked(res)
    scores = Scores(
        score(truth, found, asked, world),
        score(truth, lookup, set(), world),
        score(truth, naive_matches(world), set(), world),
        score(truth, joined(found), asked, world),
    )
    return scores, res, {"engine_s": t1 - t0, "lookup_s": t2 - t1}


def report(s: Score) -> dict[str, Any]:
    right = sum(x.right for t, x in s.by_type.items() if s.expect.get(t) == "auto")
    cases = sum(x.cases for t, x in s.by_type.items() if s.expect.get(t) == "auto")
    return {
        "auto_matches": s.auto,
        "wrong_auto_matches": _rate(s.auto_wrong, s.auto),
        "wrong_per_leg": {k: _rate(bad, n) for k, (n, bad) in sorted(s.by_leg.items())},
        "wrong_auto_money_eur": f"{s.wrong_money:f}",
        "wrong_auto_on_ambiguous": s.auto_wrong_ambiguous,
        "precision": _rate(s.auto - s.auto_wrong, s.auto),
        "recall": _rate(right, cases),
        "ambiguous_cases": s.ambiguous,
        "ambiguous_asked": _rate(s.ambiguous_asked, s.ambiguous),
        "questions": s.asks,
        "questions_needed": _rate(s.asks_needed, s.asks),
        "bank_eur": {
            "moved": f"{s.bank_total:f}",
            "matched": f"{s.bank_matched:f}",
            "in_question": f"{s.bank_asked:f}",
            "in_question_but_decidable": f"{s.bank_asked_decidable:f}",
            "open": f"{s.bank_open:f}",
            "open_but_decidable": f"{s.bank_open_decidable:f}",
        },
        "by_kind": {k: {"auto": n, "wrong": bad} for k, (n, bad) in sorted(s.by_kind.items())},
        "by_type": {t: {"expect": s.expect.get(t, "-"), **x.row()} for t, x in sorted(s.by_type.items())},
        "wrong_examples": s.worst[:12],
    }


def run_seeds(seeds: tuple[int, ...], book_listed_charges: bool = False, **kw: Any) -> dict[str, Any]:
    sums = Scores()
    rows = 0
    per_seed = []
    leaks: list[str] = []
    for seed in seeds:
        s = synth.make(seed, **kw)
        st = Settings.parse({**s.settings, "book_listed_charges": book_listed_charges})
        world = build(_latest(s.rows), st)
        got, res, _ = evaluate(world, truth_of(s.cases))
        a = got.engine
        rows += sum(len(v) for v in s.rows.values())
        leaks += [f"{seed}/{n}: {p.difference} {p.leak}" for n, p in res.proofs.items() if not p.ties]
        per_seed.append({"seed": seed, "auto": a.auto, "wrong": a.auto_wrong, "questions": a.asks, "ambiguous": a.ambiguous})
        sums.merge(got)
    return {"seeds": list(seeds), "rows": rows, "does_not_tie": leaks, **sums.report(), "per_seed": per_seed}


def _latest(rows: dict[str, list[dict[str, str]]]) -> dict[str, list[dict[str, str]]]:
    """What the warehouse keeps: the last version of each key."""
    from totalsmatch.sources import natural_keys
    from totalsmatch.world import with_keys

    return {s: with_keys(s, dict(zip(natural_keys(s, rs), rs, strict=True))) for s, rs in rows.items()}


def speed(target_rows: int = 100_000) -> dict[str, Any]:
    """Seconds for a world of about that many rows, engine only, on this machine."""
    per_day = target_rows / 184 / 2.25
    s = synth.make(7, per_day=per_day, invoices_per_month=90)
    rows = sum(len(v) for v in s.rows.values())
    t0 = time.perf_counter()
    world = build(_latest(s.rows), Settings.parse(s.settings))
    t1 = time.perf_counter()
    res = reconcile(world)
    t2 = time.perf_counter()
    lookup_matches(world)
    t3 = time.perf_counter()
    return {
        "rows": rows,
        "build_s": round(t1 - t0, 2),
        "match_s": round(t2 - t1, 2),
        "lookup_s": round(t3 - t2, 2),
        "per_100k_rows_s": round((t2 - t0) * 100_000 / rows, 2),
        "matches": len(res.matches),
        "ties": res.ties,
    }


def corrupt(rows: Rows, cases: list[synth.Case], level: float, seed: int) -> tuple[Rows, list[Truth]]:
    """Damage the data blindly, without knowing the engine's rules: characters of bank texts change, order
    numbers and customer tokens vanish or lose a digit, dates slip, and documents go missing. A case whose
    document went missing must not be matched at all."""
    r = random.Random(seed)  # noqa: S311  # nosec B311 - synthetic damage
    gone: set[str] = set()

    def noise(text: str) -> str:
        out = []
        for ch in text:
            x = r.random()
            if x < level * 0.04:
                continue
            out.append(r.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ") if x < level * 0.1 else ch)
        return "".join(out)

    def slip(ref: str) -> str:
        if not ref or r.random() >= level:
            return ref
        if r.random() < 0.5:
            return ""
        i = r.randrange(len(ref))
        return ref[:i] + str(r.randrange(10)) + ref[i + 1 :]

    out: dict[str, list[dict[str, str]]] = {}
    for source, rs in rows.items():
        kept = []
        for row in rs:
            new = dict(row)
            if source in ("orders", "invoices", "order_refunds") and r.random() < level / 5:
                prefix = {"orders": "order", "invoices": "invoice", "order_refunds": "shop_refund"}[source]
                gone.add(f"{prefix}:{row[SOURCES[source].key[0]]}")
                continue
            if source == "bank_lines" and row["line_id"]:
                new["text"], new["counterparty"] = noise(row["text"]), noise(row["counterparty"])
                if r.random() < level:
                    new["booked_on"] = (date.fromisoformat(row["booked_on"]) + timedelta(days=r.randint(-1, 4))).isoformat()
            if source == "processor_txns":
                new["order_ref"] = slip(row["order_ref"])
                new["customer_ref"] = "" if r.random() < level else row["customer_ref"]
            kept.append(new)
        out[source] = kept
    truth = []
    for t in truth_of(cases):
        if t.items & gone:
            rest = t.items - gone
            right = tuple(i for i in rest if i.startswith(("bank:", "txn:", "payout:")))
            if right:
                truth.append(Truth(t.id, t.leg, "document_missing", "open", rest, right, t.amount))
        else:
            truth.append(t)
    return out, truth


def run_noise(level: float, seeds: tuple[int, ...]) -> dict[str, Any]:
    sums = Scores()
    ties = True
    for seed in seeds:
        s = synth.make(seed)
        rows, truth = corrupt(_latest(s.rows), s.cases, level, seed * 1000 + int(level * 100))
        got, res, _ = evaluate(build(rows, Settings.parse(s.settings)), truth)
        ties = ties and res.ties
        sums.merge(got)
    out = sums.report()
    out["engine"].pop("by_type")
    return {"level": level, "seeds": list(seeds), "ties": ties, **out}


def score_folder(folder: Path, book_listed_charges: bool | None = None) -> dict[str, Any]:
    return _folder(folder, book_listed_charges)[0]


def score_blind(folder: Path, book_listed_charges: bool | None = None) -> dict[str, Any]:
    """Every world of a blind set, and all of them together. The label says whether the set was still blind."""
    sums = Scores()
    worlds = []
    for path in sorted(p for p in folder.iterdir() if (p / "truth.json").exists()):
        one, got = _folder(path, book_listed_charges)
        sums.merge(got)
        e, look = one["engine"], one["lookup"]
        worlds.append(
            {
                "world": path.name,
                "ties": one["ties"],
                "auto_matches": e["auto_matches"],
                "wrong": e["wrong_auto_matches"]["k"],
                "wrong_lookup": look["wrong_auto_matches"]["k"],
                "wrong_naive": one["naive"]["wrong_auto_matches"]["k"],
                "recall": e["recall"],
                "recall_lookup": look["recall"],
                "questions": e["questions"],
                "questions_needed": e["questions_needed"]["k"],
                "ambiguous_asked": e["ambiguous_asked"],
            }
        )
    return {"worlds": worlds, "all": sums.report()}


def _folder(folder: Path, book_listed_charges: bool | None = None) -> tuple[dict[str, Any], Scores]:
    rows, reports = read_folder(folder)
    rejects = {s: sum(len(p.rejects) for p in ps) for s, ps in reports.items() if any(p.rejects for p in ps)}
    st = Settings.load(folder / "settings.json")
    if book_listed_charges is not None:
        st = replace(st, book_listed_charges=book_listed_charges)
    world = build(rows, st)
    truth = truth_of(json.loads((folder / "truth.json").read_text(encoding="utf-8"))["cases"])
    got, res, times = evaluate(world, truth)
    out = {
        "folder": folder.name,
        "rows": sum(len(v) for v in rows.values()),
        "rejected_rows": rejects,
        "ties": res.ties,
        "proof": {n: {"difference": str(res.proofs[n].difference), "leak": str(res.proofs[n].leak)} for n in LEGS},
        "components_eur": {k: str(v) for n in LEGS for k, v in res.proofs[n].components.items()},
        **got.report(),
        "seconds": {k: round(v, 3) for k, v in times.items()},
    }
    return out, got


def full(fresh: bool) -> dict[str, Any]:
    out: dict[str, Any] = {
        "what": "synthetic data by the author of the engine; rules only, no model was called",
        "period": "184 days from 2026-05-01, about 12 orders a day",
        "dev": run_seeds(DEV_SEEDS),
        "dev_messy": run_seeds((11, 12), mess=2.5),
        "dev_clean": run_seeds((21, 22), mess=0.3),
        "short_month": run_seeds((31, 32, 33), days=31, start=date(2026, 9, 1)),
    }
    booked = run_seeds(DEV_SEEDS, book_listed_charges=True)["engine"]
    keep = ("auto_matches", "wrong_auto_matches", "wrong_auto_money_eur", "recall", "questions", "questions_needed")
    out["dev_listed_charges_booked"] = {k: booked[k] for k in keep}
    out["noise"] = [run_noise(level, (41, 42)) for level in (0.05, 0.15, 0.3)]
    if fresh:
        out["fresh_seeds"] = run_seeds(FRESH_SEEDS)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Score the matching engine against known truth.")
    ap.add_argument("--folder", type=Path, help="score an outside folder (evals/HOLDOUT_FORMAT.md)")
    ap.add_argument("--blind", type=Path, help="score every world below this folder")
    ap.add_argument(
        "--listed-charges", choices=("booked", "asked"), help="override book_listed_charges of the scored worlds' settings"
    )
    ap.add_argument("--label", default="", help="a sentence kept in the result: what this run is, and what it is not")
    ap.add_argument("--out", type=Path, help="where to write the JSON")
    ap.add_argument("--verify", action="store_true", help="recompute and compare with the committed results")
    ap.add_argument("--fresh", action="store_true", help="also the fresh seeds")
    ap.add_argument("--speed", action="store_true", help="time 100k rows, writes evals/results/speed.json")
    a = ap.parse_args(argv)
    if a.folder or a.blind:
        flag = None if a.listed_charges is None else a.listed_charges == "booked"
        out = score_folder(a.folder, flag) if a.folder else score_blind(a.blind, flag)
        out = {"label": a.label, **out} if a.label else out
        text = json.dumps(out, indent=1, ensure_ascii=False)
        if a.out:
            a.out.write_text(text + "\n", encoding="utf-8", newline="\n")
        print(text)
        return 0
    if a.speed:
        path = a.out or RESULTS / "speed.json"
        path.write_text(json.dumps(speed(), indent=1) + "\n", encoding="utf-8", newline="\n")
        print(path.read_text(encoding="utf-8"))
        return 0
    path = a.out or RESULTS / "latest.json"
    if a.verify:
        want = json.loads(path.read_text(encoding="utf-8"))
        got = json.loads(json.dumps(full("fresh_seeds" in want)))
        if got != want:
            print("MISMATCH: recomputed results differ from", path)
            return 1
        print("OK: recomputed results equal", path)
        return 0
    out = full(a.fresh)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    for name in ("engine", "lookup", "naive"):
        e = out["dev"][name]
        print(f"{name}: wrong {e['wrong_auto_matches']}, {e['wrong_auto_money_eur']} EUR, recall {e['recall']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
