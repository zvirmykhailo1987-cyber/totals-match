# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The workbook for the accountant: the detail as values, every total as a live formula over the detail.

Excel stores numbers as binary floats, so the cells are a copy for reading; the check cells round to the
cent. Text that a spreadsheet would run as a formula is written as text. ``scripts/xlsx_check.py``
recalculates the workbook with LibreOffice and compares every formula with the engine's Decimal totals.
"""

from __future__ import annotations

import io
from decimal import Decimal
from typing import Any

from openpyxl import Workbook
from openpyxl.cell import Cell
from openpyxl.formatting.rule import CellIsRule, FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.worksheet import Worksheet

from totalsmatch.ledger import COMPONENTS, LEGS
from totalsmatch.money import show
from totalsmatch.service import Books, describe
from totalsmatch.sources import SOURCES, tidy

INK, ACCENT, SOFT, LINE = "1D2433", "0F6E6A", "E6F2F1", "C9CFD8"
MONEY = "#,##0.00;[Red]-#,##0.00;0.00"
LEG_TITLE = {"sales": "Sales to processor", "payouts": "Processor to payouts", "cash": "Documents to bank"}


def put(ws: Worksheet, row: int, col: int, value: Any, fmt: str = "", bold: bool = False) -> Cell:
    """A cell; text is always text, even when it starts like a formula."""
    cell: Cell = ws.cell(row=row, column=col)
    if isinstance(value, str):
        cell.value = tidy(value.replace("\r", " "))[:32_000]
        cell.data_type = "s"
        if value[:1] in "=+-@\t\r":
            cell.quotePrefix = True
    else:
        cell.value = value
    if fmt:
        cell.number_format = fmt
    if bold:
        cell.font = Font(name="Calibri", bold=True, color=INK)
    return cell


def formula(ws: Worksheet, row: int, col: int, text: str, fmt: str = MONEY, bold: bool = False) -> Cell:
    cell: Cell = ws.cell(row=row, column=col)
    cell.value = text
    cell.number_format = fmt
    if bold:
        cell.font = Font(name="Calibri", bold=True, color=INK)
    return cell


def header(ws: Worksheet, row: int, names: list[str]) -> None:
    for n, name in enumerate(names, 1):
        c = put(ws, row, n, name)
        c.font = Font(name="Calibri", bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=ACCENT)
        c.alignment = Alignment(
            vertical="center", wrap_text=True, horizontal="right" if n > 1 and ws.title == "Summary" else None
        )
    ws.row_dimensions[row].height = 30


def table(ws: Worksheet, name: str, columns: list[tuple[str, int, str]], rows: list[list[Any]]) -> None:
    """A detail sheet: header, rows, an Excel table, frozen header, set widths, print setup."""
    header(ws, 1, [c[0] for c in columns])
    for r, row in enumerate(rows, 2):
        for n, v in enumerate(row, 1):
            put(ws, r, n, v, columns[n - 1][2])
    if not rows:
        put(ws, 2, 1, "Nothing here")
    last = max(2, len(rows) + 1)
    t = Table(displayName=name, ref=f"A1:{get_column_letter(len(columns))}{last}")
    t.tableStyleInfo = TableStyleInfo(name="TableStyleLight1", showRowStripes=True)
    ws.add_table(t)
    ws.freeze_panes = "A2"
    for n, (_, width, _) in enumerate(columns, 1):
        ws.column_dimensions[get_column_letter(n)].width = width
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "1:1"


def _items(books: Books) -> list[list[Any]]:
    out = []
    for leg in LEGS:
        lg = books.result.legs[leg]
        for side, pool in (("left", lg.left), ("right", lg.right)):
            for i in pool.values():
                state = "in question" if i.id in lg.asks else "matched" if not lg.open(i.id) else "open"
                out.append(
                    [
                        leg,
                        side,
                        i.kind,
                        i.key,
                        i.day,
                        i.party or i.sender,
                        i.currency,
                        i.amount,
                        i.base,
                        lg.remb[i.id],
                        state,
                        i.text,
                    ]
                )
    return out


def _allocations(books: Books) -> list[list[Any]]:
    out = []
    for m in books.result.matches:
        lg = books.result.legs[m.leg]
        for side, parts in (("left", m.left), ("right", m.right)):
            for a in parts:
                i = lg.items[a.item]
                out.append(
                    [m.key, m.leg, m.kind, m.status, side, i.kind, i.key, i.day, i.currency, a.amount, a.base, "; ".join(m.why)]
                )
        for c in m.components:
            out.append(
                [m.key, m.leg, m.kind, m.status, "component", c.kind, "", None, c.currency, c.amount, c.base, COMPONENTS[c.kind]]
            )
    return out


def workbook(books: Books) -> bytes:
    wb = Workbook()
    ws = wb.active
    if ws is None:  # pragma: no cover - a new workbook always has a sheet
        raise RuntimeError("no sheet")
    ws.title = "Summary"
    wb.properties.creator = "totals-match"
    wb.properties.title = "Reconciliation"
    wb.calculation.fullCalcOnLoad = True
    items, allocs = _items(books), _allocations(books)
    money: list[tuple[str, int, str]]
    money = [
        ("Leg", 10, ""),
        ("Side", 8, ""),
        ("Kind", 18, ""),
        ("Number", 26, ""),
        ("Day", 12, "yyyy-mm-dd"),
        ("Party or sender", 30, ""),
        ("Currency", 10, ""),
        ("Amount", 14, MONEY),
        ("EUR", 14, MONEY),
        ("Open EUR", 14, MONEY),
        ("Status", 13, ""),
        ("Text", 48, ""),
    ]
    table(wb.create_sheet("Items"), "Items", money, items)
    cols = [("Match", 16, ""), ("Leg", 10, ""), ("Match kind", 20, ""), ("Status", 12, ""), ("Side", 12, ""), ("Kind", 20, "")]
    cols += [
        ("Number", 26, ""),
        ("Day", 12, "yyyy-mm-dd"),
        ("Currency", 10, ""),
        ("Amount", 14, MONEY),
        ("EUR", 14, MONEY),
        ("Why", 80, ""),
    ]
    table(wb.create_sheet("Matches"), "Matches", cols, allocs)
    _questions(wb.create_sheet("Questions"), books)
    _alerts(wb.create_sheet("Alerts"), books)
    _summary(ws, wb, books, len(items), len(allocs))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _questions(ws: Worksheet, books: Books) -> None:
    rows = []
    for a in books.result.asks:
        lg = books.result.legs[a.leg]
        i = lg.items[a.pivot]
        answers = " | ".join(f"{n}) {c.kind}: {'; '.join(c.why)}" for n, c in enumerate(a.candidates, 1))
        rows.append(
            [
                a.key,
                a.leg,
                describe(i),
                i.day,
                i.currency,
                i.amount,
                lg.remb[a.pivot],
                a.question,
                answers or "none that ties",
                "",
            ]
        )
    cols = [
        ("Question", 16, ""),
        ("Leg", 10, ""),
        ("About", 34, ""),
        ("Day", 12, "yyyy-mm-dd"),
        ("Currency", 10, ""),
        ("Amount", 14, MONEY),
    ]
    cols += [("EUR", 14, MONEY), ("What is asked", 70, ""), ("Answers that tie", 90, ""), ("Your answer", 24, "")]
    table(ws, "Questions", cols, rows)
    for row in ws.iter_rows(min_row=2, min_col=8, max_col=9):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")


def _alerts(ws: Worksheet, books: Books) -> None:
    rows: list[list[Any]] = [[a.title, a.severity, a.cost_means, r.label, r.day, r.cost] for a in books.alerts for r in a.rows]
    cols = [
        ("Alert", 40, ""),
        ("Severity", 10, ""),
        ("The number means", 16, ""),
        ("Detail", 70, ""),
        ("Day", 12, "yyyy-mm-dd"),
        ("EUR", 14, MONEY),
    ]
    table(ws, "Alerts", cols, rows)


def _summary(ws: Worksheet, wb: Workbook, books: Books, n_items: int, n_allocs: int) -> None:
    """Only formulas over the detail sheets; the last block compares them with the engine's own totals."""
    last_i, last_a = max(2, n_items + 1), max(2, n_allocs + 1)

    def rng(sheet: str, col: str, last: int) -> str:
        return f"{sheet}!${col}$2:${col}${last}"

    i_leg, i_side, i_eur, i_open, i_state = (rng("Items", c, last_i) for c in "ABIJK")
    m_leg, m_side, m_kind, m_eur = (rng("Matches", c, last_a) for c in "BEFK")
    for n, w in enumerate([42, 22, 22, 22], 1):
        ws.column_dimensions[get_column_letter(n)].width = w
    put(ws, 1, 1, f"Reconciliation: {books.settings.name}").font = Font(name="Calibri", bold=True, size=16, color=INK)
    s = books.summary()
    put(ws, 2, 1, f"Data up to {s['as_of']}. All amounts in EUR. Every number on this sheet is a formula over the other sheets.")
    ws.sheet_view.showGridLines = False
    row = 4
    header(ws, row, ["Totals", *[LEG_TITLE[x] for x in LEGS]])
    lines = [
        ("Left side, total", "left", "total"),
        ("  matched", "left", "matched"),
        ("  in question", "left", "in question"),
        ("  open", "left", "open"),
    ]
    lines += [
        ("Right side, total", "right", "total"),
        ("  matched", "right", "matched"),
        ("  in question", "right", "in question"),
        ("  open", "right", "open"),
    ]
    where: dict[tuple[str, str], int] = {}
    for label, side, what in lines:
        row += 1
        where[(side, what)] = row
        put(ws, row, 1, label, bold=what == "total")
        for n, leg in enumerate(LEGS, 2):
            total_f = f'SUMIFS({i_eur},{i_leg},"{leg}",{i_side},"{side}")'
            if what == "total":
                f = f"=ROUND({total_f},2)"
            elif what == "matched":
                f = f'=ROUND(SUMIFS({m_eur},{m_leg},"{leg}",{m_side},"{side}"),2)'
            elif what == "in question":
                f = f'=ROUND(SUMIFS({i_open},{i_leg},"{leg}",{i_side},"{side}",{i_state},"in question"),2)'
            else:
                f = f'=ROUND(SUMIFS({i_open},{i_leg},"{leg}",{i_side},"{side}",{i_state},"open"),2)'
            formula(ws, row, n, f, bold=what == "total")
    row += 2
    header(ws, row, ["Differences explained, by kind", *[LEG_TITLE[x] for x in LEGS]])
    first = row + 1
    kinds = sorted({c.kind for m in books.result.matches for c in m.components})
    for k in kinds:
        row += 1
        put(ws, row, 1, COMPONENTS[k])
        for n, leg in enumerate(LEGS, 2):
            formula(ws, row, n, f'=ROUND(SUMIFS({m_eur},{m_leg},"{leg}",{m_side},"component",{m_kind},"{k}"),2)')
    row += 1
    put(ws, row, 1, "All differences explained", bold=True)
    for n in range(2, 5):
        col = get_column_letter(n)
        formula(ws, row, n, f"=ROUND(SUM({col}{first}:{col}{row - 1}),2)" if kinds else "=0", bold=True)
    all_row = row
    row += 2
    header(ws, row, ["Checks: every one must be 0.00", *[LEG_TITLE[x] for x in LEGS]])
    parts = ("matched", "in question", "open")
    checks: list[tuple[str, int, list[int]]] = [
        ("Left matched - right matched - differences", where[("left", "matched")], [where[("right", "matched")], all_row]),
        ("Left total - matched - in question - open", where[("left", "total")], [where[("left", x)] for x in parts]),
        ("Right total - matched - in question - open", where[("right", "total")], [where[("right", x)] for x in parts]),
    ]
    check_first = row + 1
    for label, plus, minus in checks:
        row += 1
        put(ws, row, 1, label)
        for n in range(2, 5):
            col = get_column_letter(n)
            formula(ws, row, n, f"=ROUND({col}{plus}{''.join(f'-{col}{m}' for m in minus)},2)", "0.00")
    area = f"B{check_first}:D{row}"
    ws.conditional_formatting.add(
        area,
        CellIsRule(
            operator="notEqual",
            formula=["0"],
            fill=PatternFill("solid", bgColor="F8D7DA"),
            font=Font(name="Calibri", bold=True, color="9C1C28"),
        ),
    )
    row += 1
    put(ws, row, 1, "Verdict", bold=True)
    formula(ws, row, 2, f'=IF(SUMPRODUCT(ABS({area}))=0,"Ties to the cent","DOES NOT TIE")', "General", bold=True)
    ws.conditional_formatting.add(
        f"B{row}",
        FormulaRule(
            formula=[f'$B${row}="Ties to the cent"'],
            fill=PatternFill("solid", bgColor=SOFT),
            font=Font(name="Calibri", bold=True, color=ACCENT),
        ),
    )
    wb.defined_names["verdict"] = DefinedName("verdict", attr_text=f"Summary!$B${row}")
    row += 2
    header(ws, row, ["Questions and alerts", "Count", "EUR"])
    row += 1
    put(ws, row, 1, "Questions for the accountant")
    q_last = max(2, len(books.result.asks) + 1)
    formula(ws, row, 2, f'=COUNTIFS(Questions!$B$2:$B${q_last},"?*")', "0")
    formula(ws, row, 3, f"=ROUND(SUMPRODUCT(ABS(Questions!$G$2:$G${q_last})),2)" if books.result.asks else "=0")
    a_last = max(2, sum(len(a.rows) for a in books.alerts) + 1)
    for means in ("lost", "owed to us", "we owe", "to check"):
        row += 1
        put(ws, row, 1, f"Alerts: {means}")
        formula(ws, row, 2, f'=COUNTIFS(Alerts!$C$2:$C${a_last},"{means}")', "0")
        formula(ws, row, 3, f'=ROUND(SUMIFS(Alerts!$F$2:$F${a_last},Alerts!$C$2:$C${a_last},"{means}"),2)')
    missing = [f"File {x['origin']} refused whole: {x['reason']}" for x in books.outside["refused"]]
    missing += [f"{x['rows']} rows of {x['origin']} could not be read" for x in books.outside["rejected"]]
    for source, per in s["excluded_totals"].items():
        missing += [f"{SOURCES[source].title}: {show(v, cur)} without a reference rate" for cur, v in per.items()]
    if missing:
        row += 2
        header(ws, row, ["Not in these numbers"])
        for text in missing:
            row += 1
            put(ws, row, 1, text).font = Font(name="Calibri", bold=True, color="9C1C28")
    thin = Side(style="thin", color=LINE)
    for r in ws.iter_rows(min_row=4, max_row=row, max_col=4):
        for c in r:
            c.border = Border(bottom=thin)
    ws.freeze_panes = "B5"
    ws.page_setup.orientation = "portrait"
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True


def expected(books: Books) -> dict[str, dict[str, Decimal]]:
    """What the summary must show after recalculation, straight from the proof."""
    out: dict[str, dict[str, Decimal]] = {}
    for leg in LEGS:
        p = books.result.proofs[leg]
        out[leg] = {
            "left total": p.left_total,
            "left matched": p.left_matched,
            "left in question": p.left_asked,
            "left open": p.left_open,
            "right total": p.right_total,
            "right matched": p.right_matched,
            "right in question": p.right_asked,
            "right open": p.right_open,
            "components": sum(p.components.values(), Decimal("0.00")),
        }
    return out
