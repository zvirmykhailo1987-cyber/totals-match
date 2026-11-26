# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The scheduled report: one self-contained HTML page, the same as Markdown, and the workbook. Written to a
folder; sending it is up to a person."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from totalsmatch.alerts import cost_by_meaning
from totalsmatch.ledger import COMPONENTS, LEGS
from totalsmatch.money import show
from totalsmatch.pipeline import Run
from totalsmatch.service import Books, describe
from totalsmatch.sources import SOURCES
from totalsmatch.xlsx import LEG_TITLE, workbook

HERE = Path(__file__).resolve().parent
env = Environment(loader=FileSystemLoader(str(HERE / "templates")), autoescape=select_autoescape(["html"]))
env.filters["money"] = show


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def context(books: Books) -> dict[str, Any]:
    s = books.summary()
    asks = sorted(books.result.asks, key=lambda a: -abs(books.result.legs[a.leg].remb[a.pivot]))
    return {
        "name": books.settings.name,
        "s": s,
        "legs": LEGS,
        "leg_title": LEG_TITLE,
        "proofs": books.result.proofs,
        "components": COMPONENTS,
        "alerts": books.alerts,
        "costs": cost_by_meaning(books.alerts),
        "asks": [(a, books.result.legs[a.leg].items[a.pivot], books.result.legs[a.leg].remb[a.pivot]) for a in asks[:12]],
        "describe": describe,
        "audit": (not books.log_problem, books.log_problem or books.log.head()[1]),
        "outside": books.outside,
        "excluded": [(s_, cur, v) for s_, per in s["excluded_totals"].items() for cur, v in per.items()],
        "sources": SOURCES,
    }


def html(books: Books, run: Run | None = None) -> str:
    return env.get_template("report.html").render(**context(books), run=run)


def markdown(books: Books) -> str:
    c = context(books)
    s = c["s"]
    out = [
        f"# {_md(c['name'])}: reconciliation up to {s['as_of']}",
        "",
        f"**{'Ties to the cent.' if s['ties'] else 'DOES NOT TIE.'}** {s['matches']} matches "
        f"({s['auto']} automatic, {s['confirmed']} confirmed by a person), {s['questions']} questions.",
        "",
        "| Leg | Left matched | Right matched | Differences | In question, left / right | Open, left / right | Off by |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for leg in LEGS:
        p = c["proofs"][leg]
        comps = sum(p.components.values(), p.difference * 0)
        asked = f"{show(p.left_asked)} / {show(p.right_asked)}"
        open_ = f"{show(p.left_open)} / {show(p.right_open)}"
        row = [LEG_TITLE[leg], show(p.left_matched), show(p.right_matched), show(comps), asked, open_, show(p.difference)]
        out.append("| " + " | ".join(row) + " |")
    if c["outside"]["refused"] or c["outside"]["rejected"] or c["excluded"]:
        out += ["", "## Not in these numbers", ""]
        for x in c["outside"]["refused"]:
            out.append(f"- File {_md(x['origin'])} was refused whole: {_md(x['reason'])}")
        for x in c["outside"]["rejected"]:
            out.append(f"- {x['rows']} rows of {_md(x['origin'])} could not be read")
            out += [f"  - row {w['row']}: {_md(w['reason'])}" for w in x["what"][:20]]
        for source, cur, amount in c["excluded"]:
            out.append(f"- {SOURCES[source].title}: {show(amount, cur)} without a reference rate")
    out += ["", "## Alerts", "", "| Alert | EUR | The number means |", "|---|---:|---|"]
    out += [f"| {_md(a.title)} ({len(a.rows)}) | {show(a.cost)} | {_md(a.cost_means)} |" for a in c["alerts"]]
    out += ["", "## Largest questions", ""]
    out += [f"- {_md(describe(i))}, {show(b, 'EUR')}: {_md(a.question)}" for a, i, b in c["asks"]]
    ok, head = c["audit"]
    out += ["", f"Audit log: {'intact, last entry ' + head[:16] if ok else 'BROKEN, ' + _md(head)}.", ""]
    return "\n".join(out)


def _md(text: str) -> str:
    """Free text into Markdown: no markup of its own."""
    return "".join("\\" + ch if ch in "\\`*_{}[]<>()#|!~&:@" else ch for ch in text.replace("\n", " "))


def write(books: Books, run: Run, out: Path) -> list[str]:
    day = books.summary()["as_of"]
    folder = out / "reports"
    files = {
        folder / f"reconciliation-{day}.html": html(books, run).encode(),
        folder / f"reconciliation-{day}.md": markdown(books).encode(),
        folder / f"reconciliation-{day}.xlsx": workbook(books),
    }
    for path, data in files.items():
        write_atomic(path, data)
    return [p.name for p in files]
