# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Web console for the accountant: the proof, the questions, the open items, the alerts, the workbook.

    uvicorn totalsmatch.web:create_app --factory --port 8164

Demo (``TM_DEMO=1``): synthetic data, every visitor gets an isolated copy of the books in memory, gone
after two idle hours. Otherwise ``TM_ACCESS_CODE`` is required and one shared set of books keeps its
decisions in ``out/audit.db``. No page runs a script, nothing is sent anywhere.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import secrets
import threading
import time
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlencode, urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from totalsmatch import __version__, console, llm, report, snapshot
from totalsmatch.alerts import cost_by_meaning
from totalsmatch.cli import jsonable
from totalsmatch.ledger import COMPONENTS, CONFIRMED, LEGS
from totalsmatch.money import show, total
from totalsmatch.paths import HOME
from totalsmatch.service import MAX_PICKED, Books, Refused, describe
from totalsmatch.sources import SOURCES
from totalsmatch.suggest import suggest
from totalsmatch.xlsx import LEG_TITLE, workbook

HERE = Path(__file__).resolve().parent
PAGE = 40
MAX_BODY = 2_500_000
MAX_UPLOADED = 60_000  # rows added to one copy of the books
SESSION = "tm_session"
templates = Jinja2Templates(directory=str(HERE / "templates"))


def pct(x: float | None, digits: int = 1) -> str:
    return "—" if x is None else f"{x * 100:.{digits}f}%"


def num(x: int | Decimal | None) -> str:
    return "—" if x is None else f"{x:,.0f}".replace(",", "\u00a0")


def day(d: date | None) -> str:
    return "—" if d is None else f"{d.day} {d:%b %Y}"


templates.env.filters.update(
    money=show,
    eur=lambda s: show(Decimal(str(s))),
    pct=pct,
    num=num,
    day=day,
    q=lambda s: quote(str(s), safe=""),
    plain=console.plain_reason,
    cap=lambda s: str(s)[:1].upper() + str(s)[1:],  # a sentence starts with a capital; a currency code inside it stays as it is
)
templates.env.globals.update(
    describe=describe,
    LEG_NAME=console.LEG_NAME,
    LEG_SAYS=console.LEG_SAYS,
    LEG_HEAD=console.LEG_HEAD,
    SIDES=console.SIDES,
    LEG_TITLE=LEG_TITLE,
    KIND_NAME=console.KIND_NAME,
    REASON_NAME=console.REASON_NAME,
    REASON_LACKS=console.REASON_LACKS,
    COMPONENTS=COMPONENTS,
    LEGS=LEGS,
    SOURCES=SOURCES,
)


class RateLimiter:
    """Sliding window per address, bounded memory (an LRU of addresses)."""

    def __init__(self, per_ip: int, window_s: int, max_ips: int = 10_000) -> None:
        self.per_ip, self.window_s, self.max_ips = per_ip, window_s, max_ips
        self.hits: OrderedDict[str, deque[float]] = OrderedDict()
        self.lock = threading.Lock()

    def allow(self, ip: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.lock:
            seen = self.hits.pop(ip, deque())
            while seen and now - seen[0] > self.window_s:
                seen.popleft()
            self.hits[ip] = seen
            while len(self.hits) > self.max_ips:
                self.hits.popitem(last=False)
            if len(seen) >= self.per_ip:
                return False
            seen.append(now)
            return True

    def wait_s(self, ip: str, now: float | None = None) -> int:
        """Seconds until the oldest change of this address leaves the window."""
        now = time.time() if now is None else now
        with self.lock:
            seen = self.hits.get(ip)
            return max(1, math.ceil(self.window_s - (now - seen[0]))) if seen else 0


class BodyLimit:
    """Refuses a request body over the limit while it is still arriving, whatever Content-Length says."""

    def __init__(self, app: Any, limit: int = MAX_BODY) -> None:
        self.app, self.limit = app, limit

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = next((v for k, v in scope["headers"] if k == b"content-length"), b"0")
        seen = 0
        if not declared.isdigit() or int(declared) > self.limit:
            await self._refuse(send)
            return

        async def limited() -> Any:
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > self.limit:
                raise HTTPException(413, "The upload is too large.")
            return message

        await self.app(scope, limited, send)

    @staticmethod
    async def _refuse(send: Any) -> None:
        body = b"The upload is too large."
        headers = [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode())]
        await send({"type": "http.response.start", "status": 413, "headers": headers})
        await send({"type": "http.response.body", "body": body})


@dataclass
class Session:
    id: str  # what the cookie holds: a random part and the server's mark over it
    last: float = 0.0
    who: str = ""
    books: Books | None = None  # only once the visitor changes something; until then the shared books are read
    # (kind, text) or (kind, text, how to take it back): shown once, on the next page
    flash: list[tuple[Any, ...]] = field(default_factory=list)
    suggestions: dict[str, Any] = field(default_factory=dict)


class Sessions:
    """Only sessions that hold something are kept here: a name, changed books, a message. A visitor who only reads
    costs nothing and can push nobody out."""

    def __init__(self, ttl_s: int = 7200, max_all: int = 5000, max_changed: int = 40) -> None:
        self.ttl_s, self.max_all, self.max_changed = ttl_s, max_all, max_changed
        self.secret = secrets.token_bytes(32)
        self.by: OrderedDict[str, Session] = OrderedDict()
        self.lock = threading.Lock()

    def get(self, sid: str, now: float | None = None) -> Session | None:
        now = time.time() if now is None else now
        with self.lock:
            s = self.by.get(sid)
            if s is None or now - s.last > self.ttl_s:
                self.by.pop(sid, None)
                return None
            s.last = now
            self.by.move_to_end(sid)
            return s

    def _mark(self, part: str) -> str:
        return hmac.new(self.secret, b"session:" + part.encode(), hashlib.sha256).hexdigest()[:32]

    def new(self) -> Session:
        part = secrets.token_urlsafe(24)
        return Session(f"{part}.{self._mark(part)}", time.time())

    def known(self, sid: str) -> Session | None:
        """The kept session of this cookie, or an empty one when the cookie is ours."""
        if s := self.get(sid):
            return s
        part, _, mark = sid.partition(".")
        ours = part.isascii() and hmac.compare_digest(self._mark(part).encode(), mark.encode("utf-8", "replace"))
        return Session(sid, time.time()) if part and ours else None

    def keep(self, s: Session) -> None:
        if not (s.who or s.books is not None or s.flash or s.id in self.by):
            return
        with self.lock:
            self.by[s.id] = s
            s.last = time.time()
            self.by.move_to_end(s.id)
            while len(self.by) > self.max_all:
                idle = next((k for k, x in self.by.items() if not x.who and x.books is None), None)
                self.by.pop(idle if idle is not None else next(iter(self.by)))

    def drop(self, s: Session) -> None:
        with self.lock:
            self.by.pop(s.id, None)
        s.who, s.books, s.flash = "", None, []

    def own_books(self, s: Session, make: Any) -> Books:
        with self.lock:
            if s.books is None:
                s.books = make()
                self.by[s.id] = s
            others = [x for x in self.by.values() if x.books is not None and x is not s]
            for old in others[: max(0, len(others) + 1 - self.max_changed)]:
                old.books = None
                old.flash.append(("warn", "Your changes were dropped because the demo is busy. The books are as at the start."))
            return s.books


def create_app(snap: snapshot.Snapshot | None = None) -> FastAPI:
    demo = os.environ.get("TM_DEMO") == "1"
    code = os.environ.get("TM_ACCESS_CODE", "")
    if not demo and len(code) < 8:
        raise RuntimeError("set TM_DEMO=1 for the demo, or TM_ACCESS_CODE (8 characters or more) for real books")
    secure = os.environ.get("TM_COOKIE_SECURE", "1") == "1"
    live = None if demo else snapshot.Live(snap)
    given = live.snap if live else snap or snapshot.load()
    untouched = given.books if live is None else None
    sessions = Sessions()
    hops = int(os.environ.get("TM_PROXY_HOPS", "0"))  # reverse proxies in front that can be trusted with the address

    def shared() -> Books:
        """The books everybody sees: the demo's, as they came; or the real ones, as they are now."""
        return live.books() if live is not None else untouched  # type: ignore[return-value]

    def current() -> snapshot.Snapshot:
        return live.snap if live is not None else given

    _ = (shared().result, shared().alerts)  # compute once, before the first visitor
    # an answer is one click: sixty in ten minutes stopped a person who works through the first backlog
    writes = RateLimiter(int(os.environ.get("TM_WRITES_PER_IP", "120")), 600)
    heavy = RateLimiter(int(os.environ.get("TM_EXPORTS_PER_IP", "20")), 600)
    logins = RateLimiter(10, 600)
    budget = llm.Budget(Decimal(os.environ.get("TM_MODEL_MAX_USD", "0.50")))
    files: dict[str, bytes] = {}  # the workbook of the untouched books, built once
    files_lock = threading.Lock()

    app = FastAPI(title="totals-match", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BodyLimit)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.middleware("http")
    async def around(request: Request, call_next: Any) -> Any:
        path = request.url.path
        s = sessions.known(request.cookies.get(SESSION, ""))
        fresh = False
        if s is None:
            s, fresh = sessions.new(), True
        request.state.session = s
        is_open = path.startswith("/static/") or path in ("/health", "/login")
        if not demo and not s.who and not is_open:
            resp: Any = JSONResponse({"error": "log in"}, 401) if path.startswith("/api/") else RedirectResponse("/login", 303)
        else:
            resp = await call_next(request)
        sessions.keep(s)
        if fresh and not path.startswith(("/static/", "/health", "/api/")):
            resp.set_cookie(SESSION, s.id, httponly=True, samesite="strict", secure=secure, max_age=sessions.ttl_s)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        if not path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-store"
        style = "'unsafe-inline'" if path == "/report" else "'self'"  # the report is one self-contained file
        resp.headers["Content-Security-Policy"] = (
            f"default-src 'none'; img-src 'self' data:; font-src 'self'; style-src {style}; script-src 'none'; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        return resp

    def session(request: Request) -> Session:
        s: Session = request.state.session
        return s

    def books(request: Request) -> Books:
        return session(request).books or shared()

    def mine(request: Request) -> Books:
        """Books this visitor may change."""
        if not demo:
            return shared()
        return sessions.own_books(session(request), lambda: current().books)

    def token(s: Session) -> str:
        return hmac.new(sessions.secret, b"form:" + s.id.encode(), hashlib.sha256).hexdigest()

    def guard(request: Request, csrf: str) -> None:
        if not hmac.compare_digest(token(session(request)).encode(), csrf.encode()):
            raise HTTPException(403, "The form expired, so nothing was recorded. What you entered is still here: send it again.")
        if not writes.allow(ip(request)):
            minutes = max(1, math.ceil(writes.wait_s(ip(request)) / 60))
            wait = f"about {minutes} minute{'s' if minutes > 1 else ''}"
            raise HTTPException(
                429, f"Too many changes in a short time from this address. Go on in {wait}; what you entered stays here."
            )

    def told(exc: Exception) -> tuple[int, str]:
        """Status and words for a form that is shown again where the person was. Anything else is raised on."""
        if isinstance(exc, Refused):
            return 409, str(exc)
        if isinstance(exc, HTTPException) and exc.status_code in (403, 429):
            return exc.status_code, str(exc.detail)
        raise exc

    def came_from(request: Request) -> str:
        """The page of this console the person came from, as a path; empty when it is not one of ours."""
        ref = urlsplit(request.headers.get("referer", ""))
        if ref.netloc != request.url.netloc or request.url.path == ref.path:
            return ""
        return local(ref.path + (f"?{ref.query}" if ref.query else ""))

    def local(path: str) -> str:
        """A path inside this console, or nothing: a form must not send a person elsewhere."""
        ok = path.startswith("/") and not path.startswith("//") and "\\" not in path and len(path) <= 400
        return path if ok and path.isprintable() else ""

    def ip(request: Request) -> str:
        """The address that counts for the limits. Behind a proxy every request comes from the proxy: with
        TM_PROXY_HOPS the address is the one the outermost trusted proxy wrote down."""
        chain = [x.strip() for x in request.headers.get("x-forwarded-for", "").split(",") if x.strip()] if hops else []
        if len(chain) >= hops > 0:
            return chain[-hops][:60]
        return request.client.host if request.client else "?"

    def page(request: Request, name: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        s = session(request)
        if not demo and not s.who:  # nobody has logged in: nothing about the books
            return templates.TemplateResponse(request, "plain.html", {"version": __version__, **ctx}, status_code=status)
        b = books(request)
        flash, s.flash = s.flash, []
        common = {
            "path": request.url.path,
            "demo": demo,
            "who": s.who,
            "version": __version__,
            "csrf": token(s),
            "flash": flash,
            "changed": s.books is not None,
            "shop": b.settings.name,
            "n_asks": console.ask_count(b),
            "n_alerts": len(b.alerts),
            "as_of": b.world.as_of,
            "ties": b.result.ties,
            "origin": current().origin,
            "log_problem": b.log_problem,
            "outside": b.outside,
            "unread": console.unread(b),
            "excluded": len(b.world.excluded),
            "can_dismiss": live is None or not live.url,
        }
        return templates.TemplateResponse(request, name, {**common, **ctx}, status_code=status)

    def oops(request: Request, code: int, message: str) -> HTMLResponse:
        return page(request, "error.html", code, code=code, message=message, back=came_from(request))

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        text = exc.detail if not (exc.status_code == 404 and exc.detail == "Not Found") else "There is no page at this address."
        if exc.status_code == 405:
            text = "This address does not accept that."
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": text}, exc.status_code)
        return oops(request, exc.status_code, text)

    @app.exception_handler(RequestValidationError)
    async def bad_input(request: Request, exc: RequestValidationError) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "invalid parameter"}, 400)
        return oops(request, 400, "The address or the form has a value that cannot be read.")

    @app.exception_handler(Refused)
    async def refused(request: Request, exc: Refused) -> Response:
        return oops(request, 409, str(exc))

    # ── reading ──────────────────────────────────────────────────────────────────────────────────

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request) -> HTMLResponse:
        b = books(request)
        br = b.bridge()
        asks = console.ask_rows(b)
        first = asks[0] if asks else None
        return page(
            request,
            "home.html",
            s=b.summary(),
            bridge=br,
            split=console.question_split(b),
            p=console.portion(b),
            costs=cost_by_meaning(b.alerts),
            alerts=b.alerts[:4],
            first=first,
            says=console.says(b, first[0]) if first else None,
            asks=asks[1:5],
        )

    @app.get("/matches", response_class=HTMLResponse)
    def matches(request: Request, leg: str = "", kind: str = "", status: str = "", q: str = "", page_n: int = 1) -> HTMLResponse:
        leg = leg if leg in LEGS else ""
        kind = kind if kind in console.KIND_NAME else ""
        status = status if status in ("auto", CONFIRMED) else ""
        q = q[:80]
        rows = console.match_rows(books(request), leg, kind, status, q)
        return listing(request, "matches.html", rows, page_n, {"leg": leg, "kind": kind, "status": status, "q": q})

    def listing(request: Request, name: str, rows: list[Any], page_n: int, f: dict[str, str], **ctx: Any) -> HTMLResponse:
        pages = max(1, math.ceil(len(rows) / PAGE))
        page_n = min(max(1, page_n), pages)
        params = {k: v for k, v in f.items() if v}
        return page(
            request,
            name,
            rows=rows[(page_n - 1) * PAGE : page_n * PAGE],
            total=len(rows),
            page_n=page_n,
            pages=pages,
            f=f,
            qs=lambda **kw: "?" + urlencode({**params, **kw}),
            **ctx,
        )

    @app.get("/matches/{key}", response_class=HTMLResponse)
    def match(request: Request, key: str) -> HTMLResponse:
        return match_page(request, key)

    def match_page(
        request: Request, key: str, status: int = 200, error: str = "", given: dict[str, str] | None = None
    ) -> HTMLResponse:
        b = books(request)
        try:
            m = b.find_match(key)
        except Refused as exc:
            if error:
                return oops(request, status, error)
            raise HTTPException(404, str(exc)) from None
        lg = b.result.legs[m.leg]
        return page(
            request,
            "match.html",
            status,
            error=error,
            given=given or {},
            m_=m,
            lg=lg,
            left=[(lg.items[a.item], a) for a in m.left],
            right=[(lg.items[a.item], a) for a in m.right],
            left_sum=total(a.base for a in m.left),
            right_sum=total(a.base for a in m.right) + total(c.base for c in m.components),
            about=[lg.items[i] for i in m.about if i in lg.items],
            confirmed=m.status == CONFIRMED,
            own=any(w.startswith("Picked by a person") for w in m.why),
        )

    @app.get("/lines/{leg}/{item_id:path}", response_class=HTMLResponse)
    def line(request: Request, leg: str, item_id: str) -> HTMLResponse:
        b = books(request)
        if leg not in LEGS or item_id not in b.result.legs[leg].items:
            raise HTTPException(404, "There is no line with this number.")
        lg = b.result.legs[leg]
        others = [n for n in LEGS if n != leg and item_id in b.result.legs[n].items]
        return page(
            request,
            "line.html",
            i=lg.items[item_id],
            lg=lg,
            leg=leg,
            matches=lg.by_item.get(item_id, []),
            ask=lg.asks.get(item_id),
            about=[m for m in lg.matches if item_id in m.about],
            others=others,
            parked=b.parked().get((leg, item_id)),
        )

    def ask_filter(leg: str, reason: str, q: str) -> dict[str, str]:
        """The filter of the list of questions: it travels with the person from question to question."""
        return {"leg": leg if leg in LEGS else "", "reason": reason if reason in console.REASON_NAME else "", "q": q[:80]}

    def query(f: dict[str, str]) -> str:
        params = {k: v for k, v in f.items() if v}
        return "?" + urlencode(params) if params else ""

    def pair_params(f: dict[str, str]) -> list[tuple[str, str]]:
        """The filter of the list of questions, as it travels through the page where a person finds a document."""
        return [("f_" + k, v) for k, v in f.items() if v]

    def pair_query(f: dict[str, str]) -> str:
        return "?" + urlencode(pair_params(f)) if pair_params(f) else ""

    def unusual(p: Any) -> dict[str, str]:
        """A remark for the ways to name a difference that would be unusual for one this large: a bank charge or a
        discount of more than a tenth of the larger sum. A part payment named by the person gets no remark."""
        if p is None or p.problem or not p.gap:
            return {}
        larger = max(abs(p.line_sum), abs(p.docs_sum))
        if not larger or abs(p.gap) * 10 <= larger:
            return {}
        share = int(abs(p.gap) * 100 / larger)
        return dict.fromkeys(("charge", "discount"), f"Unusual for a difference this large: it is {share}% of the larger sum.")

    @app.get("/questions", response_class=HTMLResponse)
    def questions(request: Request, leg: str = "", reason: str = "", q: str = "", page_n: int = 1) -> HTMLResponse:
        b = books(request)
        f = ask_filter(leg, reason, q)
        rows = console.ask_rows(b, f["leg"], f["reason"], f["q"])
        counts = Counter(a.reason for a in b.result.asks)
        return listing(request, "questions.html", rows, page_n, f, counts=counts, keep=query(f), split=console.question_split(b))

    @app.get("/questions/{key}", response_class=HTMLResponse)
    def question(request: Request, key: str, leg: str = "", reason: str = "", q: str = "") -> HTMLResponse:
        return question_page(request, key, ask_filter(leg, reason, q))

    def question_page(
        request: Request, key: str, f: dict[str, str], status: int = 200, error: str = "", given: dict[str, str] | None = None
    ) -> HTMLResponse:
        b = books(request)
        try:
            a = b.find_ask(key)
        except Refused as exc:
            if error:  # the form was about a question that is no more: say what went wrong, not "not found"
                return oops(request, status, error)
            raise HTTPException(404, str(exc)) from None
        lg = b.result.legs[a.leg]
        s = session(request)
        if key not in s.suggestions:
            s.suggestions[key] = suggest(b.result, a, budget)
        order = [x[0].key for x in console.ask_rows(b, f["leg"], f["reason"], f["q"])]
        if key not in order:  # opened from elsewhere: the filter does not hold it, so the whole list counts
            f = ask_filter("", "", "")
            order = [x[0].key for x in console.ask_rows(b)]
        n = order.index(key)
        v = console.verdict(b, a)  # heading, sentence and first answer from one reading; the overview's sentence
        return page(
            request,
            "question.html",
            status,
            a=a,
            lg=lg,
            i=lg.items[a.pivot],
            v=v,
            p=console.portion(b, n),
            suggestion=s.suggestions[key],
            answers=[(c, [(lg.items[i], x) for i, x in c.left], [(lg.items[i], x) for i, x in c.right]) for c in v["answers"]],
            # an answer that books money as owed back: say first where else the money may belong
            elsewhere=console.same_name_open(b, a)[:3]
            if any(k.kind in ("duplicate", "overpayment") for c in a.candidates for k in c.components)
            else [],
            pair_keep=pair_query(f),
            before=order[n - 1] if n else "",
            after=order[n + 1] if n + 1 < len(order) else "",
            at=n + 1,
            of=len(order),
            all_n=console.ask_count(b),
            f=f,
            keep=query(f),
            error=error,
            given=given or {},
        )

    def pair_page(
        request: Request,
        leg: str,
        item_id: str,
        q: str,
        docs: list[str],
        status: int = 200,
        error: str = "",
        given: dict[str, str] | None = None,
        f: dict[str, str] | None = None,
    ) -> HTMLResponse:
        b = books(request)
        if leg not in LEGS or item_id not in b.result.legs[leg].items:
            if error:
                return oops(request, status, error)
            raise HTTPException(404, "There is no line with this number.")
        lg = b.result.legs[leg]
        f = f or ask_filter("", "", "")
        picked = tuple(d for d in dict.fromkeys(docs) if d in lg.items and d != item_id)[: MAX_PICKED + 1]
        rows, found = console.doc_rows(b, leg, item_id, q[:80], picked)
        here = f"/pair/{leg}/{quote(item_id, safe='')}"

        def link(docs_: tuple[str, ...], text: str = q[:80]) -> str:
            params = [*([("q", text)] if text else []), *(("doc", d) for d in docs_), *pair_params(f)]
            return here + ("?" + urlencode(params) if params else "")

        p = b.pairing(leg, item_id, picked) if picked else None
        return page(
            request,
            "pair.html",
            status,
            i=lg.items[item_id],
            lg=lg,
            leg=leg,
            ask=lg.asks.get(item_id),
            picked=[lg.items[d] for d in picked],
            p=p,
            doubts=console.name_doubts(b, leg, item_id, picked),
            unusual=unusual(p),
            f=f,
            keep=query(f),
            rows=rows,
            found=found,
            q=q[:80],
            here=here,
            add=lambda d: link((*picked, d)),
            drop=lambda d: link(tuple(x for x in picked if x != d)),
            clear=link(picked, ""),
            parked=b.parked().get((leg, item_id)),
            error=error,
            given=given or {},
        )

    @app.get("/pair/{leg}/{item_id:path}", response_class=HTMLResponse)
    def pair_form(
        request: Request,
        leg: str,
        item_id: str,
        q: str = "",
        doc: Annotated[list[str] | None, Query()] = None,
        f_leg: str = "",
        f_reason: str = "",
        f_q: str = "",
    ) -> HTMLResponse:
        return pair_page(request, leg, item_id, q, doc or [], f=ask_filter(f_leg, f_reason, f_q))

    @app.get("/open", response_class=HTMLResponse)
    def open_(request: Request, leg: str = "", kind: str = "", page_n: int = 1) -> HTMLResponse:
        b = books(request)
        leg = leg if leg in LEGS else ""
        every = console.open_rows(b, leg)
        counts = Counter(r.item.kind for r in every)
        kind = kind if kind in counts else ""
        rows = [r for r in every if not kind or r.item.kind == kind]
        return listing(
            request, "open.html", rows, page_n, {"leg": leg, "kind": kind}, counts=counts, bands=console.age_bands(rows)
        )

    @app.get("/alerts", response_class=HTMLResponse)
    def alerts(request: Request) -> HTMLResponse:
        b = books(request)
        return page(request, "alerts.html", alerts=b.alerts, costs=cost_by_meaning(b.alerts))

    @app.get("/alerts/{alert_id}", response_class=HTMLResponse)
    def alert(request: Request, alert_id: str) -> HTMLResponse:
        a = console.alert_by_id(books(request), alert_id)
        if a is None:
            raise HTTPException(404, "This alert is not raised (any more).")
        return page(request, "alert.html", a=a)

    @app.get("/proof", response_class=HTMLResponse)
    def proof(request: Request) -> HTMLResponse:
        b = books(request)
        return page(
            request,
            "proof.html",
            proofs=b.result.proofs,
            s=b.summary(),
            not_converted=b.world.excluded,
            bank=console.bank_split(b),
            bridge=b.bridge(),
            fall=console.waterfall(b.bridge().steps),
            kinds=console.kinds(b),
        )

    @app.get("/sales", response_class=HTMLResponse)
    def sales(request: Request) -> HTMLResponse:
        b = books(request)
        ws = console.weeks(b)
        platforms = sorted(b.settings.platforms)
        tip = "{:%d %b}: {} in orders, {} orders"
        chart = console.columns(
            [(f"{w['week']:%d %b}", [w["sales"]], tip.format(w["week"], show(w["sales"], "EUR"), w["orders"])) for w in ws]
        )
        ads = console.columns(
            [
                (
                    f"{w['week']:%d %b}",
                    [w["ads"].get(p, Decimal(0)) for p in platforms],
                    f"{w['week']:%d %b}: " + ", ".join(f"{p} {show(w['ads'].get(p, Decimal(0)), 'EUR')}" for p in platforms),
                )
                for w in ws
            ]
        )
        return page(
            request,
            "sales.html",
            weeks=ws,
            chart=chart,
            ads=ads,
            platforms=platforms,
            channels=console.channels(b),
            fees=console.fees(b),
        )

    @app.get("/loads", response_class=HTMLResponse)
    def loads(request: Request) -> HTMLResponse:
        return loads_page(request)

    def loads_page(request: Request, status: int = 200, error: str = "", given: dict[str, str] | None = None) -> HTMLResponse:
        b = books(request)
        uploads = [r for r in console.log_rows(b) if r.e.action == "upload"]
        waiting = {w["id"]: (x["origin"], w) for x in b.outside["rejected"] for w in x["what"]}
        known = {r.get("id") for r in current().loads["rejects"]}
        mine_ = [  # rows that files added here lost: the list of the last run does not know them
            {"source": x["source"], "row": w["row"], "reason": w["reason"], "raw": "", "resolved": "", "id": w["id"]}
            for x in b.outside["rejected"]
            for w in x["what"]
            if w["id"] not in known
        ]
        return page(
            request,
            "loads.html",
            status,
            loads=current().loads,
            uploads=uploads,
            counts={s: len(r) for s, r in b.rows.items()},
            waiting=waiting,
            dealt={
                str(e.payload.get("id", "")): (e.who, str(e.payload.get("reason", "")))
                for e in b.log.entries()
                if e.action == "resolve"
            },
            added=mine_,
            error=error,
            given=given or {},
        )

    @app.get("/quality", response_class=HTMLResponse)
    def quality(request: Request) -> HTMLResponse:
        get = snapshot.evals_file
        return page(
            request,
            "quality.html",
            ev=get("latest.json"),
            blind=get("blind-1-first-run.json"),
            blind2=get("blind-2-first-run.json"),
            speed=get("speed.json"),
            sim=get("simulation.json"),
            xl=get("xlsx.json"),
        )

    @app.get("/audit", response_class=HTMLResponse)
    def audit(request: Request) -> HTMLResponse:
        return audit_page(request)

    def audit_page(request: Request, status: int = 200, error: str = "", given: dict[str, str] | None = None) -> HTMLResponse:
        b = books(request)
        broken = b.log_problem
        return page(
            request,
            "audit.html",
            status,
            entries=console.log_rows(b),
            ok=not broken,
            head=broken or b.log.head()[1],
            error=error,
            given=given or {},
        )

    @app.get("/about", response_class=HTMLResponse)
    def about(request: Request) -> HTMLResponse:
        return page(request, "about.html")

    # ── changing ─────────────────────────────────────────────────────────────────────────────────

    @app.post("/questions/{key}")
    def answer(
        request: Request,
        key: str,
        csrf: Annotated[str, Form()] = "",
        choice: Annotated[str, Form()] = "",
        who: Annotated[str, Form()] = "",
        reason: Annotated[str, Form()] = "",
        f_leg: Annotated[str, Form()] = "",
        f_reason: Annotated[str, Form()] = "",
        f_q: Annotated[str, Form()] = "",
    ) -> Response:
        f = ask_filter(f_leg, f_reason, f_q)
        s = session(request)
        try:
            guard(request, csrf)
            b = mine(request)
            if demo:
                s.who = " ".join(who.split())[:60]
            if not choice:
                raise Refused("Choose one of the answers, or leave it open.")
            a = b.find_ask(key)
            line = b.result.legs[a.leg].items[a.pivot]
            order = [x[0].key for x in console.ask_rows(b, f["leg"], f["reason"], f["q"])]
            n = order.index(key) if key in order else 0
            m = b.answer(key, choice, s.who if demo else s.who or who, reason)
        except (Refused, HTTPException) as exc:
            status, text = told(exc)
            return question_page(request, key, f, status, text, {"choice": choice, "reason": reason, "who": who})
        rest = [x[0].key for x in console.ask_rows(b, f["leg"], f["reason"], f["q"])]
        every = len(b.result.asks)
        left = f"{every} questions left" if len(rest) == every else f"{len(rest)} left of this kind, {every} in all"
        seq = next((k for k, d in reversed(b.log.live().items()) if d.leg == a.leg and d.pivot == a.pivot), 0)
        again = {"seq": seq, "back": f"/questions/{key}{query(f)}", "why": "Taken back right after answering"}
        what = f"{describe(line)}, {show(line.amount, line.currency)}"
        if m is not None:
            name = console.KIND_NAME.get(m.kind, m.kind).lower()
            s.flash.append(("ok", f"Recorded as {name}: {what}. {left}; everything still ties.", again))
        else:
            s.flash.append(("ok", f"Left open, with your reason: {what}. {left}.", again))
        if rest:
            return RedirectResponse(f"/questions/{rest[min(n, len(rest) - 1)]}{query(f)}", 303)
        if every:
            s.flash.append(("ok", "That was the last question of this kind. These are the others."))
        return RedirectResponse("/questions", 303)

    @app.post("/pair/{leg}/{item_id:path}")
    def pair(
        request: Request,
        leg: str,
        item_id: str,
        csrf: Annotated[str, Form()] = "",
        doc: Annotated[list[str] | None, Form()] = None,
        how: Annotated[str, Form()] = "",
        who: Annotated[str, Form()] = "",
        reason: Annotated[str, Form()] = "",
        q: Annotated[str, Form()] = "",
        f_leg: Annotated[str, Form()] = "",
        f_reason: Annotated[str, Form()] = "",
        f_q: Annotated[str, Form()] = "",
    ) -> Response:
        s = session(request)
        docs = doc or []
        f = ask_filter(f_leg, f_reason, f_q)
        try:
            guard(request, csrf)
            b = mine(request)
            if demo:
                s.who = " ".join(who.split())[:60]
            lg = b.result.legs.get(leg)
            ask = lg.asks.get(item_id) if lg is not None else None
            order = [x[0].key for x in console.ask_rows(b, f["leg"], f["reason"], f["q"])]
            if ask is not None and ask.key not in order:  # opened from elsewhere: the whole list counts
                f = ask_filter("", "", "")
                order = [x[0].key for x in console.ask_rows(b)]
            n = order.index(ask.key) if ask is not None and ask.key in order else -1
            m = b.pair(leg, item_id, docs, how, s.who if demo else s.who or who, reason)
        except (Refused, HTTPException) as exc:
            status, text = told(exc)
            given = {"how": how, "reason": reason, "who": who}
            return pair_page(request, leg, item_id, q, docs, status, text, given, f)
        line = b.result.legs[leg].items[item_id]
        seq = next((k for k, d in reversed(b.log.live().items()) if d.leg == leg and d.pivot == item_id), 0)
        back = f"/pair/{leg}/{quote(item_id, safe='')}"
        back += "?" + urlencode([*(("doc", d) for d in docs), *pair_params(f)]) if docs or pair_params(f) else ""
        name = console.KIND_NAME.get(m.kind, m.kind).lower() if m is not None else "your own match"
        again = {"seq": seq, "back": back, "why": "Taken back right after recording"}
        rest = [x[0].key for x in console.ask_rows(b, f["leg"], f["reason"], f["q"])]
        every = console.ask_count(b)
        left = f"{every} questions left" if len(rest) == every else f"{len(rest)} left in your filter, {every} in all"
        s.flash.append(("ok", f"Recorded as {name}, picked by you: {describe(line)}. {left}; everything still ties.", again))
        if n >= 0 and rest:
            return RedirectResponse(f"/questions/{rest[min(n, len(rest) - 1)]}{query(f)}", 303)
        if n >= 0 and every:
            s.flash.append(("ok", "That was the last question in your filter. These are the others."))
            return RedirectResponse("/questions", 303)
        return RedirectResponse(f"/lines/{leg}/{quote(item_id, safe='')}", 303)

    @app.post("/matches/{key}/undo")
    def undo(
        request: Request,
        key: str,
        csrf: Annotated[str, Form()] = "",
        who: Annotated[str, Form()] = "",
        reason: Annotated[str, Form()] = "",
    ) -> Response:
        s = session(request)
        try:
            guard(request, csrf)
            b = mine(request)
            b.undo(key, s.who or who, reason)
        except (Refused, HTTPException) as exc:
            status, text = told(exc)
            return match_page(request, key, status, text, {"reason": reason, "who": who})
        s.flash.append(("ok", "Taken apart and written to the history. What it held is a question or open again."))
        return RedirectResponse("/audit", 303)

    @app.post("/audit/{seq}/revoke")
    def revoke(
        request: Request,
        seq: int,
        csrf: Annotated[str, Form()] = "",
        who: Annotated[str, Form()] = "",
        reason: Annotated[str, Form()] = "",
        back: Annotated[str, Form()] = "",
    ) -> Response:
        s = session(request)
        try:
            guard(request, csrf)
            b = mine(request)
            b.revoke(seq, s.who or who, reason)
        except (Refused, HTTPException) as exc:
            status, text = told(exc)
            return audit_page(request, status, text, {"seq": str(seq), "reason": reason})
        s.flash.append(("ok", f"Entry {seq} is no longer in force. The history keeps both."))
        return RedirectResponse(local(back) or "/audit", 303)

    @app.post("/loads/{ident}/done")
    def dismiss(
        request: Request,
        ident: str,
        csrf: Annotated[str, Form()] = "",
        who: Annotated[str, Form()] = "",
        reason: Annotated[str, Form()] = "",
    ) -> Response:
        s = session(request)
        try:
            guard(request, csrf)
            if live is not None and live.url:
                raise Refused(f"With a warehouse this is said on the command line: totals-match resolve {ident[:12]}")
            mine(request).dismiss(ident, s.who or who, reason)
        except (Refused, HTTPException) as exc:
            status, text = told(exc)
            return loads_page(request, status, text, {"id": ident, "reason": reason})
        s.flash.append(("ok", "Noted in the history. The row is off the list of what is in no sum."))
        return RedirectResponse("/loads", 303)

    def upload_page(request: Request, status: int = 200, **ctx: Any) -> HTMLResponse:
        base: dict[str, Any] = {"look": None, "result": None, "source": "bank_lines", "error": "", "runs_to": None}
        return page(request, "upload.html", status, **{**base, **ctx})

    @app.get("/upload", response_class=HTMLResponse)
    def upload_form(request: Request) -> HTMLResponse:
        return upload_page(request)

    @app.post("/upload", response_class=HTMLResponse)
    async def upload(
        request: Request,
        file: Annotated[UploadFile, File()],
        csrf: Annotated[str, Form()] = "",
        source: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        """Reads the file and shows what it would do. Nothing is written until the person says so."""
        source = source if source in SOURCES else ""
        try:
            guard(request, csrf)
        except HTTPException as exc:
            status, text = told(exc)
            return upload_page(request, status, source=source or "bank_lines", error=text + " Choose the file again.")
        if not source:
            return upload_page(request, 400, error="Choose what the file holds.")
        data = await file.read(MAX_BODY)
        if not data.strip():
            return upload_page(request, 400, source=source, error="This file is empty. Choose one that has rows.")
        from starlette.concurrency import run_in_threadpool

        b = mine(request)
        try:
            room(b)
        except Refused as exc:
            return upload_page(request, 409, source=source, error=str(exc))
        look = await run_in_threadpool(b.look, source, file.filename or "upload.csv", data)
        if not look["ok"]:  # refused whole: name the rows a person has to correct
            look["rejects"] = [r if r["row"] else r | {"reason": console.which_rows(r["reason"], data)} for r in look["rejects"]]
        runs_to = date.fromisoformat(look["last_day"]) if look["last_day"] else None
        return upload_page(request, 200 if look["ok"] else 422, source=source, look=look, runs_to=runs_to)

    def room(b: Books) -> None:
        if sum(len(up.rows) for up in b.uploads) > MAX_UPLOADED:
            raise Refused("These books already hold 60 000 uploaded rows. Take a file back before adding another.")

    @app.post("/upload/write", response_class=HTMLResponse)
    def upload_write(request: Request, csrf: Annotated[str, Form()] = "", ticket: Annotated[str, Form()] = "") -> HTMLResponse:
        s = session(request)
        try:
            guard(request, csrf)
            b = mine(request)
            room(b)
            result = b.write_staged(ticket, s.who or "visitor")
        except (Refused, HTTPException) as exc:
            status, text = told(exc)
            return upload_page(request, status, error=text)
        return upload_page(request, result=result, source=result["source"])

    @app.post("/upload/{seq}/back")
    def upload_back(
        request: Request,
        seq: int,
        csrf: Annotated[str, Form()] = "",
        who: Annotated[str, Form()] = "",
        reason: Annotated[str, Form()] = "",
    ) -> Response:
        s = session(request)
        try:
            guard(request, csrf)
            out = mine(request).unload(seq, s.who or who or "visitor", reason)
        except (Refused, HTTPException) as exc:
            status, text = told(exc)
            return loads_page(request, status, text, {"seq": str(seq), "reason": reason})
        rows = f"{out['rows']} row{'' if out['rows'] == 1 else 's'}"
        s.flash.append(("ok", f"{out['file']} is taken back: {rows} left the books. The history keeps both entries."))
        return RedirectResponse("/loads", 303)

    @app.get("/sample/late-bank-lines.csv")
    def sample() -> Response:
        path = HOME / "data" / "late" / "bank_lines-late.csv"
        if not path.exists():
            raise HTTPException(404, "The sample file is not part of this installation.")
        return Response(
            path.read_bytes(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="bank_lines-late.csv"'},
        )

    @app.post("/reset")
    def reset(request: Request, csrf: Annotated[str, Form()] = "") -> Response:
        guard(request, csrf)
        if not demo:
            raise HTTPException(403, "Real books are not reset; take answers back one by one.")
        s = session(request)
        s.books = None
        s.flash.append(("ok", "Your copy of the books is as at the start."))
        return RedirectResponse("/", 303)

    # ── files and JSON ───────────────────────────────────────────────────────────────────────────

    @app.get("/export.xlsx")
    def export(request: Request) -> Response:
        if not heavy.allow(ip(request)):
            raise HTTPException(429, "Too many exports in a short time. Try again in a few minutes.")
        b = books(request)
        if b is untouched:
            with files_lock:
                data = files.get("xlsx") or workbook(b)
                files["xlsx"] = data
        else:
            data = workbook(b)
        return Response(
            data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="reconciliation-{b.world.as_of}.xlsx"'},
        )

    @app.get("/report", response_class=HTMLResponse)
    def report_page(request: Request) -> HTMLResponse:
        return HTMLResponse(report.html(books(request)))

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": shared().result.ties, "version": __version__}

    @app.get("/api/summary")
    def api_summary(request: Request) -> Any:
        b = books(request)
        br = b.bridge()
        return {**jsonable(b.summary()), "bridge_ties": br.ties, "bridge": [[s.label, f"{s.amount:f}"] for s in br.steps]}

    @app.get("/api/questions")
    def api_questions(request: Request) -> Any:
        return [
            {
                "key": a.key,
                "leg": a.leg,
                "reason": a.reason,
                "question": a.question,
                "eur": f"{v:f}",
                "answers": len(a.candidates),
            }
            for a, _, v in console.ask_rows(books(request))
        ]

    @app.get("/api/alerts")
    def api_alerts(request: Request) -> Any:
        return [
            {
                "kind": a.kind,
                "severity": a.severity,
                "title": a.title,
                "cost_eur": f"{a.cost:f}",
                "means": a.cost_means,
                "lines": len(a.rows),
            }
            for a in books(request).alerts
        ]

    # ── access, outside the demo ─────────────────────────────────────────────────────────────────

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request) -> Response:
        if demo:
            return RedirectResponse("/", 303)
        return templates.TemplateResponse(
            request, "login.html", {"csrf": token(session(request)), "error": "", "version": __version__}
        )

    @app.post("/login", response_class=HTMLResponse)
    def login(
        request: Request,
        csrf: Annotated[str, Form()] = "",
        who: Annotated[str, Form()] = "",
        access: Annotated[str, Form()] = "",
    ) -> Response:
        if demo:
            raise HTTPException(404)
        guard(request, csrf)
        s = session(request)
        error = ""
        if not logins.allow(ip(request)):
            error = "Too many attempts. Try again in ten minutes."
        elif not hmac.compare_digest(access.encode(), code.encode()):
            error = "The access code is not right."
        elif not who.strip():
            error = "Say who you are: the log needs a name."
        if error:
            ctx = {"csrf": token(s), "error": error, "version": __version__}
            return templates.TemplateResponse(request, "login.html", ctx, status_code=403)
        sessions.drop(s)  # a new session id after login
        new = sessions.new()
        new.who = " ".join(who.split())[:60]
        sessions.keep(new)
        resp = RedirectResponse("/", 303)
        resp.set_cookie(SESSION, new.id, httponly=True, samesite="strict", secure=secure, max_age=sessions.ttl_s)
        return resp

    @app.post("/logout")
    def logout(request: Request, csrf: Annotated[str, Form()] = "") -> Response:
        guard(request, csrf)
        sessions.drop(session(request))
        return RedirectResponse("/login" if not demo else "/", 303)

    return app


def main() -> None:
    import uvicorn

    uvicorn.run("totalsmatch.web:create_app", factory=True, host="127.0.0.1", port=int(os.environ.get("PORT", "8164")))


if __name__ == "__main__":
    main()
