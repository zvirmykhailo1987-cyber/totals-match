# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""End to end against the real processes:

1. the console over HTTP: every page and header, an answer, an upload twice, an undo, isolation, a load burst;
2. the MCP server over its stdio protocol, as another agent would start it;
3. the command line on the demo folder;
4. the pipeline against the mock API as a separate process (skipped with --web-only).

    python scripts/e2e_check.py --url http://127.0.0.1:8164 [--web-only] [--out evals/results/e2e.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
ENV = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1", "TM_FOLDER": str(ROOT / "data" / "demo")}
results: list[dict[str, Any]] = []


def check(name: str, ok: bool, info: str = "", skipped: bool = False) -> bool:
    results.append({"check": name, "ok": bool(ok), "skipped": skipped, "info": info})
    print(f"{'SKIP' if skipped else 'PASS' if ok else 'FAIL'}  {name}" + (f"  ({info})" if info else ""))
    return ok


def web(base: str) -> dict[str, Any]:
    c = httpx.Client(base_url=base, timeout=30)
    s = c.get("/api/summary").json()
    check(
        "books tie over HTTP",
        s["ties"] and s["bridge_ties"] and s["difference"] == "0.00",
        f"{s['matches']} matches, {s['questions']} questions",
    )
    parts = Decimal(s["bank_explained"]) + Decimal(s["bank_asked"]) + Decimal(s["bank_open"])
    check("bank explained + asked + open = moved", parts == Decimal(s["bank_total"]), s["bank_total"])
    # the button above the list opens the first question too: the same address twice
    q = list(dict.fromkeys(re.findall(r'href="(/questions/[0-9a-f]{12})"', c.get("/questions").text)))
    m = re.findall(r'href="(/matches/[0-9a-f]{12})"', c.get("/matches").text)
    a = re.findall(r'href="(/alerts/[0-9a-f]{10})"', c.get("/alerts").text)
    ln = re.findall(r'href="(/lines/[^"]+)"', c.get("/open").text)
    pages = [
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
        "/health",
        q[0],
        m[0],
        a[0],
        ln[0],
    ]
    bad = []
    for p in pages:
        r = c.get(p)
        if r.status_code != 200 or "script-src 'none'" not in r.headers.get("content-security-policy", ""):
            bad.append(f"{p}:{r.status_code}")
        if re.search(r"<script|https?://", r.text.replace('xmlns="http://www.w3.org/2000/svg"', "")):
            bad.append(f"{p}:script-or-foreign-url")
    check(f"{len(pages)} pages answer, CSP without scripts, no foreign URL", not bad, ", ".join(bad))
    check("unknown page is 404", c.get("/no/such").status_code == 404)
    runs = "Files and pages" in c.get("/loads").text

    def token(x: httpx.Client) -> str:
        return re.search(r'name="csrf" value="([0-9a-f]{64})"', x.get("/upload").text)[1]

    choice = re.search(r'name="choice" value="([0-9a-f]{12}|leave)"', c.get(q[0]).text)[1]
    r = c.post(q[0], data={"csrf": token(c), "choice": choice, "who": "e2e", "reason": "check"})
    after = c.get("/api/summary").json()
    check(
        "an answer is recorded and everything still ties",
        r.status_code == 303 and after["questions"] < s["questions"] and after["difference"] == "0.00" and after["ties"],
    )
    other = httpx.Client(base_url=base, timeout=30)
    check("another visitor does not see it", other.get("/api/summary").json()["questions"] == s["questions"])
    sample = c.get("/sample/late-bank-lines.csv").content

    def look() -> str:
        form = {"csrf": token(c), "source": "bank_lines"}
        return c.post("/upload", data=form, files={"file": ("late.csv", sample, "text/csv")}).text

    shown = look()
    ticket = re.search(r'name="ticket" value="([0-9a-f]{24})"', shown)
    untouched = c.get("/api/summary").json()["bank_lines"] == after["bank_lines"]
    done = c.post("/upload/write", data={"csrf": token(c), "ticket": ticket[1]}).text if ticket else ""
    n = re.search(r"(\d+) new, (\d+) changed, (\d+) already there, (\d+) left out", done)
    again = look()
    check(
        "a late file is shown first, written on a yes, and the second time nothing is new",
        bool(n) and untouched and int(n[1]) > 0 and "Nothing in this file is new" in again and 'name="ticket"' not in again,
        f"{n.groups() if n else 'not written'}",
    )
    with_file = c.get("/api/summary").json()
    check("it ties after the upload", with_file["difference"] == "0.00" and with_file["bank_lines"] > after["bank_lines"])
    back = re.search(r'action="(/upload/\d+/back)"', done)
    r = c.post(back[1], data={"csrf": token(c), "who": "e2e", "reason": "check"}) if back else None
    without = c.get("/api/summary").json()
    check(
        "the file is taken back whole and the books are as before it",
        r is not None and r.status_code == 303 and without["bank_lines"] == after["bank_lines"] and without["ties"],
    )
    key = m[0]
    r = c.post(key + "/undo", data={"csrf": token(c), "who": "e2e", "reason": "check"})
    check(
        "an undo is recorded",
        r.status_code == 303 and "Took a match apart" in c.get("/audit").text and "nothing was altered" in c.get("/audit").text,
    )
    r = c.post(q[1], data={"csrf": token(c), "choice": "leave", "who": "Somebody", "reason": ""})
    check(
        "a wrong form stays on its page with what was typed",
        r.status_code == 409 and "Say why it stays open." in r.text and 'value="Somebody"' in r.text,
    )
    check(
        "a form without its token is refused",
        c.post(q[1], data={"choice": "leave", "who": "x", "reason": "y"}).status_code == 403,
    )
    check(
        "a huge upload is refused",
        c.post("/upload", data={"csrf": token(c), "source": "bank_lines"}, files={"file": ("a", b"a" * 3_000_000)}).status_code
        == 413,
    )
    x = c.get("/export.xlsx")
    check("the workbook downloads", x.content[:2] == b"PK", f"{len(x.content) // 1024} kB")

    pool = httpx.Client(base_url=base, timeout=60, limits=httpx.Limits(max_connections=16))
    pool.get("/")

    def hit(i: int) -> float:
        t0 = time.perf_counter()
        assert pool.get(pages[i % len(pages)]).status_code == 200
        return (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    with ThreadPoolExecutor(16) as ex:
        ms = sorted(ex.map(hit, range(400)))
    wall = time.perf_counter() - t0
    check(
        "load: 400 requests, 16 at a time, all 200",
        len(ms) == 400,
        f"p50 {statistics.median(ms):.0f} ms, p95 {ms[int(len(ms) * 0.95)]:.0f} ms, {400 / wall:.0f} req/s",
    )
    return {"summary": s, "from_pipeline": runs}


async def mcp(summary: dict[str, Any]) -> None:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "totalsmatch.mcp_server"], env=ENV, cwd=str(ROOT))
    async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
        await s.initialize()
        tools = sorted(t.name for t in (await s.list_tools()).tools)
        check(
            "MCP lists its six read-only tools",
            tools == ["alerts", "explain", "match", "questions", "summary", "tie_out"],
            ", ".join(tools),
        )
        out = json.loads((await s.call_tool("summary", {})).content[0].text)
        check(
            "MCP summary = the console's",
            (out["matches"], out["bank_explained"], out["difference"]) == (summary["matches"], summary["bank_explained"], "0.00"),
        )
        one = json.loads((await s.call_tool("explain", {"item": "R20001"})).content[0].text)
        check("MCP explains a line", "found" in one)
        check(
            "MCP says when a line is unknown",
            "error" in json.loads((await s.call_tool("explain", {"item": "nope"})).content[0].text),
        )


def cli() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "totalsmatch.cli", "match", str(ROOT / "data" / "demo"), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=ENV,
        cwd=ROOT,
    )
    out = json.loads(done.stdout)
    check(
        "CLI matches the demo folder and it ties",
        done.returncode == 2 and out["ties"] and out["difference"] == "0.00",
        f"{out['matches']} matches",
    )


def pipeline() -> None:
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    api = subprocess.Popen(
        [sys.executable, "-m", "totalsmatch.mockapi", "--port", str(port), "--seed", "1", "--today", "2026-11-20"],
        env=ENV,
        cwd=ROOT,
    )
    try:
        for _ in range(100):
            try:
                httpx.get(f"http://127.0.0.1:{port}/")
                break
            except httpx.TransportError:
                time.sleep(0.2)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            inbox = Path(tmp) / "inbox"
            inbox.mkdir()
            for p in (ROOT / "data" / "demo").iterdir():
                if p.name.split("-")[0].split(".")[0] in ("invoices", "bank_lines", "ad_spend", "fx_rates", "settings"):
                    (inbox / p.name).write_bytes(p.read_bytes())
            url = f"duckdb:///{(Path(tmp) / 'w.duckdb').as_posix()}"
            cmd = [
                sys.executable,
                "-m",
                "totalsmatch.cli",
                "--warehouse",
                url,
                "--out",
                tmp,
                "run",
                "--inbox",
                str(inbox),
                "--api",
                f"http://127.0.0.1:{port}",
                "--today",
                "2026-11-20",
            ]
            t0 = time.perf_counter()
            first = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV, cwd=ROOT)
            secs = time.perf_counter() - t0
            second = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV, cwd=ROOT)
            line = re.search(r"\d+ matches.*", first.stdout)
            check(
                "pipeline: API and files, dbt, match, report",
                first.returncode == 2 and "difference 0.00" in first.stdout and "REJECTED: 3 rows" in first.stdout,
                f"{line[0] if line else first.stderr[-300:]}, {secs:.0f} s",
            )
            new = sum(int(x) for x in re.findall(r": (\d+) new", second.stdout))
            still = second.returncode == 2 and "REJECTED: 3 rows" in second.stdout
            check(
                "pipeline: a second run loads nothing new and still says what was rejected", still and new == 0, f"{new} new rows"
            )
            head = cmd[: cmd.index("run")]
            for ident in re.findall(r"\[([0-9a-f]{8})\]", second.stdout):
                subprocess.run(
                    [*head, "resolve", ident, "--who", "e2e", "--why", "rows of the demo"], env=ENV, cwd=ROOT, check=True
                )
            third = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV, cwd=ROOT)
            told = subprocess.run([*head, "audit"], capture_output=True, text=True, encoding="utf-8", env=ENV, cwd=ROOT)
            fine = third.returncode == 0 and "REJECTED" not in third.stdout and told.returncode == 0
            check("pipeline: resolved by a person, the run ends with 0 and the log holds it", fine, told.stdout.strip()[-60:])
    finally:
        api.terminate()
        api.wait(timeout=10)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://127.0.0.1:8164")
    ap.add_argument("--web-only", action="store_true")
    ap.add_argument("--out", type=Path, default=ROOT / "evals/results/e2e.json")
    a = ap.parse_args()
    got = web(a.url)
    if not a.web_only:
        asyncio.run(mcp(got["summary"]))
        cli()
        pipeline()
    ok = all(r["ok"] for r in results)
    body = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "all_ok": ok,
        "books_from_pipeline_run": got["from_pipeline"],
        "checks": results,
    }
    a.out.write_text(json.dumps(body, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print("ALL PASS" if ok else "SOME FAILED")
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
