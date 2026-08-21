from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import anthropic

from .db import DB
from .log import Logger

# Per-MTok prices (USD). Conservative — actual Haiku 4.5 is cheaper but we'd
# rather over-budget than overspend. Update when actual pricing is confirmed.
_PRICING = {
    # model_id_prefix: (input_per_mtok, output_per_mtok)
    "claude-haiku-4": (1.00, 5.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-opus-4": (15.00, 75.00),
}


def _price_for(model: str) -> tuple[float, float]:
    for prefix, p in _PRICING.items():
        if model.startswith(prefix):
            return p
    # Unknown model — assume Sonnet-class pricing to be safe
    return _PRICING["claude-sonnet-4"]


@dataclass
class LLMResult:
    text: str                # raw response content
    input_tokens: int
    output_tokens: int
    cost_usd: float
    model: str


class DailyCapExceeded(Exception):
    """Raised by LLMClient.call when today's spend would exceed the configured cap."""


class LLMClient:
    """Anthropic API wrapper with hard daily spend cap. Every call is logged to
    `llm_calls` table for audit and cost review.

    The spend cap is the *only* thing protecting us from a runaway loop hammering
    the API. If a classifier bug calls 10/s, the cap kicks in within minutes."""

    def __init__(self, api_key: str, model: str, daily_cap_usd: float,
                 db: DB, log: Logger) -> None:
        if not api_key:
            raise ValueError("LLMClient requires a non-empty api_key")
        self._client = anthropic.Anthropic(api_key=api_key)
        self.model = model
        self.daily_cap_usd = daily_cap_usd
        self.db = db
        self.log = log
        self._cap_warning_logged = False

    # ---------- spend tracking ----------

    def _today_key(self) -> str:
        return f"llm_spend_{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"

    def daily_spend(self) -> float:
        return float(self.db.kv_get(self._today_key(), "0") or 0)

    def _add_spend(self, amount: float) -> None:
        new = self.daily_spend() + amount
        self.db.kv_set(self._today_key(), f"{new:.6f}")

    def _check_cap(self) -> None:
        spend = self.daily_spend()
        if spend >= self.daily_cap_usd:
            if not self._cap_warning_logged:
                self.log.warn(
                    f"[LLM-CAP] daily spend ${spend:.4f} >= cap ${self.daily_cap_usd:.2f}. "
                    f"All further LLM calls will be rejected until UTC midnight."
                )
                self._cap_warning_logged = True
            raise DailyCapExceeded(f"daily LLM spend cap ${self.daily_cap_usd:.2f} reached")
        # Reset warning flag when spend rolls over (new UTC day)
        if spend < 0.0001:
            self._cap_warning_logged = False

    # ---------- the call ----------

    def call(self, system: str, user: str, *, max_tokens: int = 400,
             event_id: int | None = None, retry: int = 2) -> LLMResult:
        """Make a single LLM call. Raises DailyCapExceeded if cap hit.
        Records cost + classification in `llm_calls` table on every successful call."""
        self._check_cap()
        last_exc: Exception | None = None
        for attempt in range(retry + 1):
            try:
                resp = self._client.messages.create(
                    model=self.model,
                    max_tokens=max_tokens,
                    system=system,
                    messages=[{"role": "user", "content": user}],
                )
                # Extract text from response (content is list of blocks)
                text_parts = []
                for block in resp.content:
                    if getattr(block, "type", None) == "text":
                        text_parts.append(block.text)
                text = "".join(text_parts).strip()
                in_tok = getattr(resp.usage, "input_tokens", 0)
                out_tok = getattr(resp.usage, "output_tokens", 0)
                in_p, out_p = _price_for(self.model)
                cost = (in_tok * in_p + out_tok * out_p) / 1_000_000.0
                self._add_spend(cost)
                self.db.log_llm_call(
                    model=self.model,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cost_usd=cost,
                    event_id=event_id,
                    classification=text[:500],
                )
                return LLMResult(text=text, input_tokens=in_tok, output_tokens=out_tok,
                                 cost_usd=cost, model=self.model)
            except anthropic.RateLimitError as exc:
                last_exc = exc
                # Linear backoff is enough at our volume
                time.sleep(2.0 * (attempt + 1))
            except anthropic.APIStatusError as exc:
                last_exc = exc
                if exc.status_code and 500 <= exc.status_code < 600:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise
        assert last_exc is not None
        raise last_exc


def parse_json_object(text: str) -> dict | None:
    """Tolerant JSON extractor. LLMs sometimes wrap JSON in fenced blocks or add
    a stray sentence. We try strict parse first, then look for the first { ... }
    balanced block. Returns None if no valid object found."""
    text = text.strip()
    if text.startswith("```"):
        # Strip code fence (```json ... ``` or ``` ... ```)
        lines = text.split("\n")
        text = "\n".join(lines[1:] if not lines[0].startswith("{") else lines)
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3].rstrip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Find first balanced { ... }
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    return None
    return None
