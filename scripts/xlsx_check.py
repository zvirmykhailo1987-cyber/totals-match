# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Recalculate the workbook with LibreOffice and compare every formula cell of the summary with the engine.

The workbook openpyxl writes has no cached values, so what is compared was computed by LibreOffice.
Writes evals/results/xlsx.json. Without LibreOffice it says so and fails.

    python scripts/xlsx_check.py [--keep out/check.xlsx]
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from openpyxl import load_workbook

from totalsmatch.audit import AuditLog
from totalsmatch.ledger import COMPONENTS, LEGS
from totalsmatch.service import Books
from totalsmatch.world import Settings, read_folder
from totalsmatch.xlsx import expected, workbook

CANDIDATES = [shutil.which("soffice"), r"C:\Program Files\LibreOffice\program\soffice.exe", "/usr/bin/soffice"]


def cents(v: object) -> Decimal:
    return Decimal(repr(round(float(v), 2))).quantize(
        Decimal("0.01")
    )  # the cell is a double; two decimals are exact enough to compare


def recalc(data: bytes, office: str, work: Path) -> Path:
    src = work / "in" / "book.xlsx"
    src.parent.mkdir(parents=True)
    src.write_bytes(data)
    subprocess.run(
        [
            office,
            "--headless",
            "--norestore",
            f"-env:UserInstallation={(work / 'profile').as_uri()}",
            "--convert-to",
            "xlsx:Calc MS Excel 2007 XML",
            "--outdir",
            str(work / "out"),
            str(src),
        ],
        check=True,
        capture_output=True,
        timeout=240,
    )
    return work / "out" / "book.xlsx"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--folder", type=Path, default=ROOT / "data" / "demo")
    ap.add_argument("--keep", type=Path)
    a = ap.parse_args()
    office = next((c for c in CANDIDATES if c and Path(c).exists()), None)
    if office is None:
        print("LibreOffice not found: the formulas were NOT recalculated")
        return 1
    rows, _ = read_folder(a.folder)
    books = Books(rows, Settings.load(a.folder / "settings.json"), AuditLog())
    data = workbook(books)
    with tempfile.TemporaryDirectory() as tmp:
        out = recalc(data, office, Path(tmp))
        values = load_workbook(out, data_only=True)
        formulas = load_workbook(out)
        if a.keep:
            a.keep.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(out, a.keep)
        ws, fs = values["Summary"], formulas["Summary"]
        errors, n_formulas = [], 0
        for sheet in formulas.worksheets:
            for row in sheet.iter_rows():
                for c in row:
                    v = values[sheet.title][c.coordinate].value
                    if c.data_type == "f":
                        n_formulas += 1
                        if v is None:
                            errors.append(f"{sheet.title}!{c.coordinate}: not calculated")
                    if isinstance(v, str) and v.startswith("#"):
                        errors.append(f"{sheet.title}!{c.coordinate}: {v}")
        if n_formulas < 40:
            errors.append(f"only {n_formulas} formulas")
        want = expected(books)
        compared = 0
        side, seen = "", {}
        for r in range(1, ws.max_row + 1):
            label = ws.cell(r, 1).value or ""
            if label in ("Left side, total", "Right side, total"):
                side = label.split()[0].lower()
            seen[label.strip() if not label.startswith("  ") else f"{side} {label.strip()}"] = r
        names = {"Left side, total": "left total", "Right side, total": "right total", "All differences explained": "components"}
        for label, r in seen.items():
            key = names.get(label, label)
            for n, leg in enumerate(LEGS, 2):
                if key in want[leg]:
                    compared += 1
                    if cents(ws.cell(r, n).value) != want[leg][key]:
                        errors.append(f"{label} {leg}: {ws.cell(r, n).value} is not {want[leg][key]}")
                for k, title in COMPONENTS.items():
                    if title == label:
                        compared += 1
                        w = books.result.proofs[leg].components.get(k, Decimal("0.00"))
                        if cents(ws.cell(r, n).value) != w:
                            errors.append(f"{label} {leg}: {ws.cell(r, n).value} is not {w}")
                if label.startswith(("Left matched - ", "Left total - ", "Right total - ")):
                    compared += 1
                    if cents(ws.cell(r, n).value) != 0:
                        errors.append(f"check '{label}' {leg}: {ws.cell(r, n).value}")
        verdict = ws.cell(seen["Verdict"], 2).value
        if verdict != "Ties to the cent":
            errors.append(f"verdict: {verdict}")
        if ws.cell(seen["Questions for the accountant"], 2).value != len(books.result.asks):
            errors.append("question count differs")
        if not fs.cell(seen["Verdict"], 2).value.startswith("="):
            errors.append("the verdict is not a formula")
        # the check is alive: spoil one amount and the verdict must turn
        spoiled = load_workbook(out)
        cell = next(c for c in spoiled["Matches"]["K"][1:] if isinstance(c.value, (int, float)))
        cell.value += 0.01
        bad = Path(tmp) / "spoiled.xlsx"
        spoiled.save(bad)
        out2 = recalc(bad.read_bytes(), office, Path(tmp) / "second")
        turned = load_workbook(out2, data_only=True)["Summary"].cell(seen["Verdict"], 2).value
        if turned != "DOES NOT TIE":
            errors.append(f"one cent was added to a match and the verdict still says {turned!r}")
    version = (
        subprocess.run([office, "--version"], capture_output=True, text=True).stdout.strip()
        if sys.platform != "win32"
        else "LibreOffice (Windows, headless)"
    )
    report = {
        "recalculated_by": version,
        "formulas": n_formulas,
        "compared_with_engine": compared,
        "one_cent_turns_the_verdict": turned == "DOES NOT TIE",
        "errors": errors[:20],
        "ok": not errors,
    }
    (ROOT / "evals" / "results" / "xlsx.json").write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(report, indent=1))
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
