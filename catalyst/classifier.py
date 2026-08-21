from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass

from .db import DB
from .llm import DailyCapExceeded, LLMClient, parse_json_object
from .log import Logger

# Event types the classifier emits. Anything outside this set gets normalized to "noise"
# so downstream modules can rely on a closed vocabulary.
EVENT_TYPES = (
    "listing",            # exchange announces a new tradeable token
    "delisting",          # exchange will remove a token (negative signal)
    "hack_exploit",       # protocol/exchange/wallet hack disclosure
    "partnership",        # major integration or partnership
    "regulatory",         # government/SEC/regulator action
    "roadmap",            # exchange roadmap addition (e.g. Coinbase roadmap)
    "memecoin_launch",    # new low-cap token freshly available on a DEX
    "noise",              # blog post, opinion, marketing, irrelevant
)

# Event types some module can act on (high confidence + tradeable side).
# "delisting" added 2026-07-03 for Module D (event fader): a delisting notice
# is a sell/short signal, not noise — it was previously marked skip because
# only long-side Module A existed.
TRADEABLE_TYPES = ("listing", "hack_exploit", "roadmap", "memecoin_launch", "delisting")


_SYSTEM = """You are a crypto event classifier for a trading bot.

You will receive ONE announcement (title + body + source). Decide what kind of \
event it is, which tokens it concerns, which exchanges, and how confident you are.

Output STRICT JSON with these exact keys (no other text, no markdown fences):
{
  "event_type": "<one of: listing, delisting, hack_exploit, partnership, regulatory, roadmap, memecoin_launch, noise>",
  "tokens": ["TICKER1", "TICKER2"],
  "exchanges": ["bybit", "coinbase", "binance", "upbit", "kraken", "okx", ...],
  "confidence": <integer 0-100>,
  "reasoning": "<one sentence why>"
}

Rules:
- "listing" requires an exchange explicitly committing to list a token. \
"We're considering X" is NOT a listing — that's "roadmap".
- "delisting" covers BOTH the actual removal notice AND its precursors: \
Upbit "거래 유의 종목 지정" (trading caution designation) or "유의 촉구" and \
similar investment-warning designations on any exchange are delisting-class \
events (they precede removal and dump the token the same way). \
EXCEPTION: a notice that a caution designation was LIFTED/cancelled \
("지정 해제") is positive news — classify as "noise", never "delisting". \
"거래지원 종료" (trading support termination) is always "delisting". \
CRITICAL EXCEPTION (2026-07-24, cost real money): temporary DEPOSIT/\
WITHDRAWAL SUSPENSION notices — "입출금 일시 중지", "출금 일시 중지", \
"입금 일시 중지" or any wallet-maintenance/network-upgrade pause — are \
ROUTINE OPERATIONS, not delistings. The token keeps trading normally. \
Always classify these as "noise". Same for removals of MARGIN or \
leveraged trading PAIRS only (e.g. "delists margin trading pairs"): \
spot trading continues, no price impact — "noise", not "delisting".
- "memecoin_launch" is for fresh DEX tokens (Solana/Base/etc.) seen on \
DexScreener-like sources. Do NOT mark a CEX listing as memecoin_launch.
- Use uppercase tickers in `tokens` (e.g. "BTC", "ETH", "BLEND"). Strip dollar signs.
- For hack_exploit: `tokens` = the token whose PRICE the event impacts — the \
hacked protocol's own token (e.g. Summer.fi exploited -> "SUMMER"). NEVER the \
stolen/loot asset (if $6M in DAI was drained from protocol X, the token is X's, \
not "DAI") and never the chain's coin just because the protocol runs on it.
- Use lowercase exchange names. Use the canonical name (coinbase not "Coinbase Exchange").
- If you can't extract any token, return an empty `tokens` list — don't guess.
- confidence: 90+ for unambiguous listings/hacks. 60-80 for clear but slightly noisy. \
<60 for marketing-style language or unclear intent.
- Be terse in "reasoning" — one sentence.
"""

_USER_TEMPLATE = """ANNOUNCEMENT
source: {source}
title: {title}
body: {body}
url: {url}

Classify."""


@dataclass
class Classification:
    event_type: str
    tokens: list[str]
    exchanges: list[str]
    confidence: int
    reasoning: str

    @property
    def tradeable(self) -> bool:
        return self.confidence >= 60 and self.event_type in TRADEABLE_TYPES

    def to_dict(self) -> dict:
        d = asdict(self)
        d["tradeable"] = self.tradeable
        return d


def parse_classification(raw: str) -> Classification:
    """Convert LLM raw text into a Classification. Tolerates wrapped JSON, missing
    fields, weird types — always returns a valid Classification (falls back to 'noise')."""
    obj = parse_json_object(raw) or {}
    et = str(obj.get("event_type") or "").strip().lower()
    if et not in EVENT_TYPES:
        et = "noise"
    tokens = obj.get("tokens") or []
    if not isinstance(tokens, list):
        tokens = []
    tokens = [str(t).strip().upper().lstrip("$") for t in tokens if str(t).strip()]
    exchanges = obj.get("exchanges") or []
    if not isinstance(exchanges, list):
        exchanges = []
    exchanges = [str(e).strip().lower() for e in exchanges if str(e).strip()]
    try:
        conf = int(obj.get("confidence", 0))
    except (TypeError, ValueError):
        conf = 0
    conf = max(0, min(100, conf))
    reasoning = str(obj.get("reasoning") or "").strip()[:300]
    return Classification(event_type=et, tokens=tokens, exchanges=exchanges,
                          confidence=conf, reasoning=reasoning)


class Classifier:
    """Background worker that polls DB for unclassified events, classifies via LLM,
    writes results back. Runs in its own daemon thread.

    Operational properties:
    - Picks up to `batch_size` unclassified events per tick
    - Processes them serially (cheap, easy to debug; can parallelize later if volume warrants)
    - On LLM error: marks event with action='llm_error' so it isn't retried forever
    - On daily-cap exhaustion: stops processing for the day, resumes next UTC day
    """

    def __init__(self, db: DB, log: Logger, llm: LLMClient,
                 batch_size: int = 10, tick_interval_s: float = 5.0,
                 excluded_sources: tuple[str, ...] = ("dexscreener", "geckoterminal_trending",
                                                      "pumpfun")) -> None:
        self.db = db
        self.log = log
        self.llm = llm
        self.batch_size = batch_size
        self.tick_interval_s = tick_interval_s
        # Sources whose events should NOT be sent to the LLM. Currently dexscreener
        # because Module B reads those events directly without classifier output.
        # Excluded events are marked with action='skip_source' so they leave the
        # unclassified queue cheaply (no API call).
        self.excluded_sources = set(excluded_sources)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.processed = 0
        self.errors = 0
        self.skipped_no_classify = 0
        self.cap_exhausted = False

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self._thread:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="classifier")
        self._thread.start()
        self.log.info(f"[CLS] classifier started (model={self.llm.model}, batch={self.batch_size})")

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        self._thread = None

    # ---------- per-event processing (public for testing) ----------

    def classify_event(self, event_id: int, source: str, title: str, body: str,
                        url: str) -> Classification | None:
        user = _USER_TEMPLATE.format(source=source, title=title[:500],
                                      body=body[:1500], url=url[:300])
        try:
            result = self.llm.call(_SYSTEM, user, max_tokens=300, event_id=event_id)
        except DailyCapExceeded:
            self.cap_exhausted = True
            return None
        except Exception as exc:
            self.errors += 1
            self.log.warn(f"[CLS] llm error on event {event_id}: {exc}")
            self.db.mark_event_classified(
                event_id,
                {"event_type": "error", "error": str(exc)[:200]},
                action="llm_error",
            )
            return None
        cls = parse_classification(result.text)
        action = "shadow_consider" if cls.tradeable else "skip"
        self.db.mark_event_classified(event_id, cls.to_dict(), action=action)
        self.processed += 1
        self.log.info(
            f"[CLS] event={event_id} type={cls.event_type} conf={cls.confidence} "
            f"tokens={cls.tokens} action={action}"
        )
        return cls

    # ---------- loop ----------

    def _run(self) -> None:
        while not self._stop.is_set():
            if self.cap_exhausted:
                # Sleep longer; cap resets at UTC midnight via per-day kv key
                if self.llm.daily_spend() < self.llm.daily_cap_usd:
                    self.cap_exhausted = False
                else:
                    self._stop.wait(60.0)
                    continue
            try:
                rows = self.db.get_unclassified_events(limit=self.batch_size)
            except Exception as exc:
                self.log.warn(f"[CLS] db read fail: {exc}")
                self._stop.wait(self.tick_interval_s)
                continue
            if not rows:
                self._stop.wait(self.tick_interval_s)
                continue
            for row in rows:
                if self._stop.is_set():
                    break
                # Cheap path first: excluded sources get marked classified with a
                # 'skip_source' tag and never hit the API.
                if row["source"] in self.excluded_sources:
                    self.db.mark_event_classified(
                        row["id"],
                        {"event_type": "noise", "skipped_source": row["source"],
                         "reasoning": "source excluded from LLM classification"},
                        action="skip_source",
                    )
                    self.skipped_no_classify += 1
                    continue
                self.classify_event(
                    event_id=row["id"],
                    source=row["source"],
                    title=row["title"] or "",
                    body=row["body"] or "",
                    url=row["url"] or "",
                )
            # Brief breather between batches
            self._stop.wait(0.5)

    # ---------- introspection ----------

    def stats_summary(self) -> str:
        return (
            f"processed={self.processed} skipped_src={self.skipped_no_classify} "
            f"errors={self.errors} cap_exhausted={self.cap_exhausted} "
            f"spend_today=${self.llm.daily_spend():.4f}"
        )
