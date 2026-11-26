# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The one place that may talk to a model: text in, schema-valid JSON out, every answer kept, spend capped.

Off unless ``TM_MODEL=1`` and the SDK finds a key in the environment. Answers live in a cassette
(``evals/llm_cache``), so a run can be replayed without a key. No published number of this project comes
from a model: the layer is built and tested with fakes only.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from totalsmatch.paths import HOME

DEFAULT_MODEL = os.environ.get("TM_MODEL_NAME", "claude-haiku-5-5")
CASSETTE = Path(os.environ.get("TM_CASSETTE", HOME / "evals" / "llm_cache"))
# USD per million tokens (input, output), first-party API list prices, Nov 2026
PRICES = {
    "claude-opus-5-5": (Decimal("4"), Decimal("20")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
}
_DROP = {"default", "maxLength", "minLength", "title", "examples", "minimum", "maximum"}


class LLMUnavailable(RuntimeError):
    """Off, no key, over the cap, no network, a refusal or a malformed answer: the question stays as it was."""


class Budget:
    """A spend cap for the life of the process."""

    def __init__(self, max_usd: Decimal) -> None:
        self.max_usd, self.spent = max_usd, Decimal(0)
        self.lock = threading.Lock()

    def check(self) -> None:
        with self.lock:
            if self.spent >= self.max_usd:
                raise LLMUnavailable(f"the cap of {self.max_usd} USD is reached")

    def add(self, usd: Decimal) -> None:
        with self.lock:
            self.spent += usd


def strict_schema(schema: Any) -> Any:
    if isinstance(schema, list):
        return [strict_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: strict_schema(v) for k, v in schema.items() if k not in _DROP}
    if out.get("type") == "object" and "properties" in out:
        out["additionalProperties"] = False
        out["required"] = list(out["properties"])
    return out


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> Decimal:
    pin, pout = PRICES.get(model, PRICES["claude-opus-5-5"])
    return (Decimal(input_tokens) * pin + Decimal(output_tokens) * pout) / Decimal(1_000_000)


def cache_path(purpose: str, version: str, model: str, text: str, folder: Path | None = None) -> Path:
    digest = hashlib.sha256(f"{purpose}|{version}|{model}|{text}".encode()).hexdigest()[:24]
    return (folder or CASSETTE) / purpose / f"{digest}.json"


def client() -> Any:
    import anthropic

    return anthropic.Anthropic(max_retries=2, timeout=40.0)


def call_json(
    *,
    purpose: str,
    version: str,
    system: str,
    text: str,
    schema: dict[str, Any],
    budget: Budget,
    model: str | None = None,
    max_tokens: int = 700,
    cassette: Path | None = None,
    make_client: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(answer, meta); meta has tokens, ms, cost and whether it came from the cassette."""
    model = model or DEFAULT_MODEL
    path = cache_path(purpose, version, model, text, cassette)
    if path.exists():
        hit = json.loads(path.read_text(encoding="utf-8"))
        return hit["answer"], {**hit["meta"], "cached": True}
    if os.environ.get("TM_MODEL") != "1":
        raise LLMUnavailable("model calls are off")
    budget.check()
    t0 = time.perf_counter()
    try:
        msg = (make_client or client)().messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": text}],
            output_config={"format": {"type": "json_schema", "schema": strict_schema(schema)}},
        )
    except Exception as exc:
        raise LLMUnavailable(f"{type(exc).__name__}: {str(exc)[:160]}") from exc
    usd = cost_usd(model, msg.usage.input_tokens, msg.usage.output_tokens)
    budget.add(usd)
    if msg.stop_reason != "end_turn":
        raise LLMUnavailable(f"the answer stopped with {msg.stop_reason}")
    try:
        answer = json.loads("".join(b.text for b in msg.content if b.type == "text"))
    except ValueError as exc:
        raise LLMUnavailable("the answer is not JSON") from exc
    if not isinstance(answer, dict):
        raise LLMUnavailable("the answer is not an object")
    meta = {
        "model": model,
        "input_tokens": msg.usage.input_tokens,
        "output_tokens": msg.usage.output_tokens,
        "ms": int((time.perf_counter() - t0) * 1000),
        "cost_usd": f"{usd:f}",
        "cached": False,
    }
    try:  # a read-only disk must not lose a paid answer
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {"purpose": purpose, "version": version, "answer": answer, "meta": meta}
        path.write_text(json.dumps(body, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    except OSError:
        meta["cassette"] = "not written"
    return answer, meta
