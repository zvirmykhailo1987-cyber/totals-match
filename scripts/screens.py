# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Screenshot every screen at 1280 and 375 px, light and dark, and measure what a person would notice: page
overflow, clipped text, low contrast, an empty-looking main. Needs Playwright (not a dependency of the product).

    python scripts/screens.py --url http://127.0.0.1:8164 --out out/shots
"""

import argparse
import json
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

MEASURE = r"""
() => {
  const out = {overflow: document.documentElement.scrollWidth - innerWidth, clipped: [], contrast: [], collisions: 0, bodyText: 0};
  const cv = document.createElement('canvas'); cv.width = cv.height = 1; const cx = cv.getContext('2d', {willReadFrequently: true});
  const parse = c => { cx.clearRect(0,0,1,1); cx.fillStyle = c; cx.fillRect(0,0,1,1); const d = cx.getImageData(0,0,1,1).data; return [d[0], d[1], d[2], d[3] / 255]; };
  const lum = c => { const f = c.slice(0,3).map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; }); return .2126*f[0] + .7152*f[1] + .0722*f[2]; };
  const over = (a, b) => [0,1,2].map(i => a[i]*a[3] + b[i]*(1-a[3])).concat(1);
  const bgOf = el => { const st = []; for (let e = el; e; e = e.parentElement) { const s = getComputedStyle(e); const c = parse(s.backgroundColor); if (s.backgroundImage.includes('gradient')) { const m = s.backgroundImage.match(/(oklch|rgb|color)\([^)]*\)/); if (m) st.push(parse(m[0])); } if (c[3] > 0) st.push(c); if (c[3] >= 1) break; } let base = parse(getComputedStyle(document.documentElement).colorScheme.includes('dark') ? '#000' : '#fff'); for (const c of st.reverse()) base = over(c, base); return base; };
  for (const el of document.querySelectorAll('main *, aside *, footer *, .topbar *')) {
    const own = [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
    if (!own) continue;
    const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    if (!r.width || !r.height || s.visibility === 'hidden' || el.closest('.sr') || el.closest('details:not([open])') || s.clipPath !== 'none') continue;
    out.bodyText += el.textContent.trim().length;
    if (el.namespaceURI.includes('svg')) continue;
    const scroller = el.closest('.table-wrap, .chart-scroll, .side');
    if (!scroller && (r.right > innerWidth + 1 || r.left < -1)) out.clipped.push(el.className + ':' + el.textContent.trim().slice(0, 40));
    if (el.scrollWidth > el.clientWidth + 2 && s.overflowX === 'hidden') out.clipped.push('hidden ' + el.textContent.trim().slice(0, 40));
    const fg = over(parse(s.color), bgOf(el)), bg = bgOf(el); const a = lum(fg), b = lum(bg); const k = (Math.max(a,b)+.05)/(Math.min(a,b)+.05);
    const big = parseFloat(s.fontSize) >= 24 || (parseFloat(s.fontSize) >= 18.6 && parseInt(s.fontWeight) >= 600);
    if (k < (big ? 3 : 4.5)) out.contrast.push(k.toFixed(2) + ' ' + el.textContent.trim().slice(0, 40));
  }
  const cells = [...document.querySelectorAll('.card, .note, .t-account, .q-line, .table-wrap, .answer')].map(e => e.getBoundingClientRect()).filter(r => r.width);
  for (let i = 0; i < cells.length; i++) for (let j = i+1; j < cells.length; j++) { const a = cells[i], b = cells[j]; const inside = (p,q) => p.left >= q.left-1 && p.right <= q.right+1 && p.top >= q.top-1 && p.bottom <= q.bottom+1; const w = Math.min(a.right,b.right)-Math.max(a.left,b.left), h = Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top); if (w > 2 && h > 2 && !inside(a,b) && !inside(b,a)) out.collisions++; }
  return out;
}
"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8164")
    ap.add_argument("--out", type=Path, default=Path("out/shots"))
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    bad, n = [], 0
    with sync_playwright() as p:
        br = p.chromium.launch()
        ctx = br.new_context()
        pg = ctx.new_page()
        pg.goto(a.url + "/questions")
        hrefs = pg.eval_on_selector_all("a[href^='/questions/']", "es => es.map(e => e.getAttribute('href'))")
        pages = {
            "home": "/",
            "questions": "/questions",
            "matches": "/matches",
            "open": "/open",
            "alerts": "/alerts",
            "proof": "/proof",
        }
        pages |= {
            "sales": "/sales",
            "loads": "/loads",
            "upload": "/upload",
            "audit-empty": "/audit",
            "quality": "/quality",
            "about": "/about",
        }
        pages |= {
            "question": hrefs[0],
            "questions-empty": "/questions?q=zzzz",
            "matches-empty": "/matches?q=zzzz",
            "error-404": "/nothing-here",
        }
        for reason in ("short_payment", "wrong_number", "ad_bill_differs", "several_orders", "equal_payouts"):
            pg.goto(a.url + f"/questions?reason={reason}")
            hs = pg.eval_on_selector_all("a[href^='/questions/']", "es => es.map(e => e.getAttribute('href'))")
            if hs:
                pages[f"question-{reason}"] = hs[0]
        for kind in ("payout", "grouped", "currency", "duplicate", "fee", "split"):
            pg.goto(a.url + f"/matches?kind={kind}")
            hs = pg.eval_on_selector_all("a[href^='/matches/']", "es => es.map(e => e.getAttribute('href'))")
            if hs:
                pages[f"match-{kind}"] = hs[0]
        pg.goto(a.url + "/alerts")
        pages["alert"] = pg.eval_on_selector_all("a[href^='/alerts/']", "es => es.map(e => e.getAttribute('href'))")[0]
        pg.goto(a.url + "/open")
        pages["line"] = pg.eval_on_selector_all("a[href^='/lines/']", "es => es.map(e => e.getAttribute('href'))")[0]
        # a visitor who did something: an answer, an upload, a filled log
        pg.goto(a.url + "/questions?reason=late_discount")
        pg.goto(a.url + pg.eval_on_selector_all("a[href^='/questions/']", "es => es.map(e => e.getAttribute('href'))")[-1])
        pg.fill("input[name=who]", "Reviewer")
        pg.fill("input[name=reason]", "asked the customer")
        pg.click("button[name=choice] >> nth=0")  # the first offered answer: one press records it
        pages["after-answer"] = re.sub(r"^https?://[^/]+", "", pg.url)
        pages["audit"] = "/audit"
        for width in (1280, 375):
            for scheme in ("light", "dark"):
                cx = br.new_context(
                    viewport={"width": width, "height": 860}, color_scheme=scheme, storage_state=ctx.storage_state()
                )
                pg = cx.new_page()
                for name, path in pages.items():
                    if a.only and not re.search(a.only, name):
                        continue
                    if name == "audit-empty":
                        fresh = br.new_context(viewport={"width": width, "height": 860}, color_scheme=scheme)
                        page = fresh.new_page()
                    else:
                        page = pg
                    page.goto(a.url + path, wait_until="networkidle")
                    page.evaluate("document.fonts.ready")
                    m = page.evaluate(MEASURE)
                    n += 1
                    issues = []
                    if m["overflow"] > 0:
                        issues.append(f"page is {m['overflow']} px too wide")
                    issues += [f"clipped: {x}" for x in m["clipped"][:4]] + [
                        f"contrast {x}" for x in dict.fromkeys(m["contrast"][:6])
                    ]
                    if m["collisions"]:
                        issues.append(f"{m['collisions']} overlapping blocks")
                    if m["bodyText"] < 150:
                        issues.append("looks empty")
                    if issues:
                        bad.append({"page": name, "width": width, "scheme": scheme, "issues": issues})
                    page.screenshot(path=str(a.out / f"{name}-{width}-{scheme}.png"), full_page=True)
        # the upload result page
        pg = ctx.new_page()
        pg.goto(a.url + "/upload")
        sample = Path(__file__).resolve().parents[1] / "data" / "late" / "bank_lines-late.csv"
        pg.set_input_files("input[type=file]", str(sample))
        pg.select_option("select[name=source]", "bank_lines")
        pg.click("text=Show what it would add")  # nothing is written yet: the page shows what the file would add
        pg.screenshot(path=str(a.out / "upload-look-1280-light.png"), full_page=True)
        m = pg.evaluate(MEASURE)
        if m["overflow"] > 0 or m["clipped"] or m["contrast"]:
            bad.append({"page": "upload-look", "issues": [str(m)]})
        pg.click("button:has-text('Write')")
        pg.screenshot(path=str(a.out / "upload-result-1280-light.png"), full_page=True)
        m = pg.evaluate(MEASURE)
        if m["overflow"] > 0 or m["clipped"] or m["contrast"]:
            bad.append({"page": "upload-result", "issues": [str(m)]})
        br.close()
    result = {"screens": n + 2, "pages": sorted(pages), "widths": [1280, 375], "schemes": ["light", "dark"], "problems": bad}
    text = json.dumps(result, indent=1, ensure_ascii=False)
    print(text)
    if not a.only:
        path = Path(__file__).resolve().parents[1] / "evals" / "results" / "screens.json"
        path.write_text(text + chr(10), encoding="utf-8", newline=chr(10))
    raise SystemExit(1 if bad else 0)


if __name__ == "__main__":
    main()
