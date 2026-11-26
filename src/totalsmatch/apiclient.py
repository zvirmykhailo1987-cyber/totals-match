# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""A polite client for a paged REST API: waits out rate limits, retries what can pass, stops when it cannot."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx

RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_PAGES = 20_000
MAX_BODY = 20_000_000


class ApiError(RuntimeError):
    """The API did not answer after all retries, or answered something that is not a page."""


class ApiClient:
    def __init__(
        self,
        http: httpx.Client,
        key: str = "",
        page_size: int = 200,
        attempts: int = 6,
        max_wait: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.http, self.page_size, self.attempts, self.max_wait, self.sleep = http, page_size, attempts, max_wait, sleep
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.stats = {"requests": 0, "retries": 0, "rate_limited": 0, "waited_s": 0.0}

    def get(self, path: str, params: dict[str, str]) -> Any:
        last = ""
        for n in range(self.attempts):
            wait = min(self.max_wait, 0.5 * 2**n)
            self.stats["requests"] += 1
            try:
                r, body = self._read(path, params)
            except httpx.TransportError as exc:
                last = type(exc).__name__
            else:
                if r.status_code == 200:
                    try:
                        return json.loads(body)
                    except ValueError:
                        last = "a page that is not JSON"  # cut off in transit: ask again
                elif r.status_code in RETRY_STATUS:
                    last = f"HTTP {r.status_code}"
                    if r.status_code == 429:
                        self.stats["rate_limited"] += 1
                        wait = self._retry_after(r, wait)
                else:
                    raise ApiError(f"HTTP {r.status_code} for {path}")
            if n + 1 < self.attempts:
                self.stats["retries"] += 1
                self.stats["waited_s"] += wait
                self.sleep(wait)
        raise ApiError(f"{path}: gave up after {self.attempts} attempts, last: {last}")

    def _read(self, path: str, params: dict[str, str]) -> tuple[httpx.Response, bytes]:
        """The body, read piece by piece and given up as soon as it is too large. Nothing packed is accepted: a packed
        page can be a thousand times larger than what comes over the wire."""
        body = bytearray()
        with self.http.stream("GET", path, params=params, headers={**self.headers, "Accept-Encoding": "identity"}) as r:
            if r.headers.get("content-encoding", "identity").lower() != "identity":
                raise ApiError("the page is packed although that was not asked for")
            for chunk in r.iter_bytes(1 << 16):
                body += chunk
                if len(body) > MAX_BODY:
                    raise ApiError("the page is too large")
        return r, bytes(body)

    def _retry_after(self, r: httpx.Response, default: float) -> float:
        try:
            return min(self.max_wait, max(0.0, float(r.headers.get("retry-after", ""))))
        except ValueError:
            return default

    def pages(self, resource: str, since: str, cursor: str = "") -> Iterator[tuple[list[dict[str, Any]], str]]:
        """(records, next cursor) until there is no next cursor; a cursor that comes back twice is an error."""
        seen = {cursor}
        for _ in range(MAX_PAGES):
            params = {"updated_since": since, "limit": str(self.page_size)}
            if cursor:
                params["cursor"] = cursor
            body = self.get(f"/v1/{resource}", params)
            if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                raise ApiError(f"{resource}: the answer is not a page")
            records = body["data"]
            if not all(isinstance(x, dict) for x in records):
                raise ApiError(f"{resource}: a record is not an object")
            nxt = str(body.get("next_cursor") or "")
            yield records, nxt
            if not nxt:
                return
            if nxt in seen:
                raise ApiError(f"{resource}: the cursor repeats")
            seen.add(nxt)
            cursor = nxt
        raise ApiError(f"{resource}: more than {MAX_PAGES} pages")
