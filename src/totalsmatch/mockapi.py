# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""A mock REST API of a shop and its processors, with the manners of a real one: pages, rate limits with
Retry-After, errors that pass, pages cut off in transit, rows repeated at page borders, rows that appear
days late, and a schema that changes on a date (``total`` becomes ``total_amount`` and a field is added).

    python -m totalsmatch.mockapi --port 8169          # serves the demo world
"""

from __future__ import annotations

import argparse
import base64
import json
import threading
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from totalsmatch.synth import Synth, make

RESOURCES = ("orders", "order_refunds", "processor_txns", "payouts")
KEY = "demo-key"  # nosec B105 - the mock's public demo key


class Manners:
    """How badly it behaves. Deterministic: counted per request, not random."""

    def __init__(self, burst: int = 25, error_every: int = 17, cut_every: int = 29) -> None:
        self.burst, self.error_every, self.cut_every = burst, error_every, cut_every
        self.n = 0
        self.since_wait = 0
        self.lock = threading.Lock()

    def next(self) -> str:
        with self.lock:
            self.n += 1
            self.since_wait += 1
            if self.burst and self.since_wait > self.burst:
                self.since_wait = 0
                return "limit"
            if self.error_every and self.n % self.error_every == 0:
                return "error"
            if self.cut_every and self.n % self.cut_every == 0:
                return "cut"
            return "ok"


def create_api(
    world: Synth,
    today: Callable[[], date],
    manners: Manners | None = None,
    schema_change: date | None = None,
    retry_after: str = "0.05",
) -> FastAPI:
    app = FastAPI(title="Mock shop and processor API", docs_url=None, redoc_url=None, openapi_url=None)
    how = manners or Manners()

    @app.get("/v1/{resource}")
    def page(
        resource: str,
        request: Request,
        updated_since: date = date(1970, 1, 1),
        limit: int = 100,
        cursor: str = "",
        authorization: str = Header(""),
    ) -> Response:
        if resource not in RESOURCES:
            raise HTTPException(404)
        if authorization != f"Bearer {KEY}":
            raise HTTPException(401)
        mood = how.next()
        if mood == "limit":
            return JSONResponse({"error": "slow down"}, 429, {"Retry-After": retry_after})
        if mood == "error":
            return JSONResponse({"error": "try again"}, 503)
        limit = min(max(1, limit), 500)
        rows = [
            (r, v) for r, v in zip(world.rows[resource], world.visible[resource], strict=True) if updated_since <= v <= today()
        ]
        try:
            start = int(base64.urlsafe_b64decode(cursor.encode()).decode()) if cursor else 0
        except ValueError:
            raise HTTPException(400, "bad cursor") from None
        # the last row of a page is sent again as the first of the next, as offset paging does when rows are inserted
        chunk = rows[max(0, start - 1) : start + limit] if start else rows[:limit]
        data = [with_schema(resource, r, v, schema_change) for r, v in chunk]
        end = start + limit
        nxt = base64.urlsafe_b64encode(str(end).encode()).decode() if end < len(rows) else None
        body = json.dumps({"data": data, "next_cursor": nxt})
        if mood == "cut":
            body = body[: len(body) // 2]
        return Response(body, media_type="application/json")

    return app


def with_schema(resource: str, row: dict[str, str], seen: date, change: date | None) -> dict[str, Any]:
    out: dict[str, Any] = dict(row)
    if resource == "orders" and change and seen >= change:
        out["total_amount"] = out.pop("total")
        out["tax_included"] = True
    return out


def main(argv: list[str] | None = None) -> None:  # pragma: no cover
    import uvicorn

    ap = argparse.ArgumentParser(description="Mock shop and processor API over the demo world.")
    ap.add_argument("--port", type=int, default=8169)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--today", type=date.fromisoformat, default=None)
    a = ap.parse_args(argv)
    world = make(a.seed)
    day = a.today or world.end
    app = create_api(world, lambda: day, schema_change=world.start + timedelta(days=120), retry_after="1")
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
