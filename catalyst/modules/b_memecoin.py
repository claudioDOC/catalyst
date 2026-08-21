from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass

from ..config import Config
from ..db import DB
from ..llm import DailyCapExceeded, LLMClient
from ..log import Logger
from ..risk import RiskManager, TradeIntent
from ..signals.dex_info import DexInfoClient, TokenInfo
from ..signals.forensics import ForensicsClient, ForensicsReport
from ..signals.deployer import DeployerReputation


@dataclass
class BSettings:
    """Module B trading rules. THESIS PIVOT 2026-06-15 (data-grounded): was a
    fresh-snipe lottery (buy anything 2-240min old, hope for a 10-100x). 3-day
    shadow data killed the naive version: of 1186 candidates, 7 passed the rule
    filter and forensics rejected all 7 for unlocked LP — 6 of those 7 then rugged.

    Investigated the candidate SOURCE before re-tuning: the DexScreener boost feed
    is structurally a FRESH-token stream — sampled 40 live candidates, median
    liquidity $1.7k, max $57k, ZERO above $100k. Mature deep-liquidity 'survivors'
    simply do not appear here, so requiring maturity = zero trades. The edge has to
    come from FORENSICS, not age: play fresh tokens that (a) show REAL volume and
    (b) pass the strict rug gate, then SIZE by forensic conviction. Validated on
    live data: token RIP (LP 100% locked, risk score 1, $443k vol) passes while
    OLIVER/TREX (94% holder concentration) are correctly rejected. Fewer, rug-
    screened, conviction-sized bets — not spray-and-pray."""
    # Which aggregator sources may TRIGGER entries (others keep polling for
    # research only). History: geckoterminal removed 07-03 (0/5, -$147),
    # dexscreener boost feed condemned 07-06 (~3% hit rate, paid promotion).
    # pumpfun (2026-07-15) is demand-ranked — the quality-source retry.
    entry_sources: tuple[str, ...] = ("pumpfun",)
    # Per-position size as fraction of module allocation. 1/15 of the $600 alloc
    # = ~$40 base bet, scaled by conviction (LLM score x forensics quality).
    position_fraction: float = 1.0 / 15.0
    # Hard safety filter (NO LLM call below this — saves cost on obvious junk).
    # RECALIBRATED 2026-07-17 for the pumpfun source: the old $30k floor was
    # measured against the boost feed's actively-traded tokens, but freshly
    # graduated PumpSwap pools START at $3k-26k liquidity by construction —
    # replayed on 40 real graduates, 35 were liq-rejected (incl. one with
    # $677k daily volume) → 1179 seen / 1 passed in 2.5 days. Same failure
    # mode as the documented "higher floors starved the module to zero".
    # $10k keeps a $10 live trade at ~0.1% pool impact; the real rug screen
    # remains forensics (danger flags / LP / holders), not the liq floor.
    min_liquidity_usd: float = 10_000.0
    max_age_minutes: float = 72 * 60.0       # wide + harmless; real screen is forensics, not age
    min_age_minutes: float = 2.0             # but not the literal first 2 min (sniper bots dominate)
    # Activity gate is sustained 24h volume, NOT last-hour buys: an older quality
    # token has a calm h1 but real h24 turnover, while a fresh rug spikes h1 then
    # dies. Volume is the age-robust "real trading is happening" signal.
    min_volume_h24_usd: float = 50_000.0
    min_buys_h1: int = 5                     # just "still alive in the last hour"
    min_buy_sell_ratio: float = 0.8          # not entirely sell pressure
    # Exit triggers — ASYMMETRIC by design (2026-06-09). The strategy's whole
    # edge is the right tail (WCpigeon 75x, PDEX cut at 2.3x by the old fixed
    # 24h time-stop while still climbing). So: losers die on schedule, winners
    # get room to run with a stop that ratchets up behind the peak price.
    # EXIT PROFILE RE-TUNED 2026-07-15 (user directive: "bei sauberem Gewinn
    # raus vor dem Dump"). The old lottery profile (TP 25x / trail 40%) was
    # built for the boost-feed moonshot thesis; the pump.fun graduation flow
    # is a base-hit game — most winners spike within hours and round-trip if
    # unharvested. Base hits, harvested: TP 3x is a clean cash-out, the 30%
    # trail locks profit once peak >= 1.43x entry, losers die at 12h.
    # (WCpigeon-75x nostalgia noted and rejected: that was the old source.)
    take_profit_x: float = 3.0               # clean-win cash-out
    # Floor stop tightened 50 -> 35 with the v3 anti-chase entries (2026-07-03):
    # the -50% floor existed to survive entries made INTO a vertical candle. Once
    # we stop buying verticals, a token dropping 35% below a calm entry is a dead
    # thesis, not noise. 46-trade autopsy: every <1h death exited at 0.5-0.65x.
    stop_loss_pct: float = 35.0              # floor stop: -35% from entry
    trail_pct: float = 30.0                  # ratchet: exit if price falls 30% off its peak
    hold_max_seconds: float = 60 * 60 * 12   # at 12h close ONLY if below entry (dead thesis)
    hold_hard_max_seconds: float = 60 * 60 * 48  # absolute cap
    # ---- LIVE execution (PumpPortal) parameters. Slippage is high by design:
    # fresh graduates move faster than a confirmation; a rejected tx costs the
    # entry entirely (missed move), a few % slippage costs basis points of EV.
    live_slippage_pct: float = 15.0
    live_priority_fee_sol: float = 0.0003
    # A live sell that keeps failing must retry (60s tick) but not forever —
    # after this many fails the rug path may book the loss with the tokens
    # still in the wallet (visible via solana_wallet preflight).
    live_sell_max_fails_for_rug: int = 10
    # LLM scoring gate (set to False to skip LLM and use rule-filter only).
    # Threshold history:
    #   55 (initial) -> rejected literally everything in 8 days
    #   40 (2026-05-21) -> 1 trade in 4 more days (and it was a loser)
    #   30 (2026-05-26) -> data-driven choice based on 84-call histogram:
    #     median LLM score ~22-25, threshold 30 admits ~15-20% of candidates.
    #     Strategy needs trade volume for one moonshot to compensate the 80%
    #     losers (cf WCpigeon 75x). Stricter = sterile.
    use_llm_scoring: bool = True
    min_llm_score: int = 30
    # LLM score as SIZE lever is dead (2026-07-03 autopsy): the score-58 bucket
    # was 22 trades / -$120.37 — the modal "sounds fine" answer — yet the old
    # tiered sizing put 2.0x on it. The score keeps its VETO role (min_llm_score
    # rejects genuine junk per the 84-call histogram) but no longer scales bets.
    llm_sizing_enabled: bool = False
    # ---- v3 ANTI-CHASE ENTRY (2026-07-03). The 46-trade autopsy was unambiguous:
    # trades that died <1h after entry were 15 trades / 2 winners / -$322.13
    # (avg exit 0.64x) — we bought tokens mid-vertical-candle (that's WHY they
    # were boosted) and ate the immediate retrace. Everything that survived >1h:
    # 31 trades / 15 winners / +$330.58. So: never buy a vertical. A candidate
    # that is currently spiking goes on a WATCHLIST instead, and we buy the
    # pullback if/when it comes — the same dump that used to be our loss becomes
    # our entry. Params:
    max_entry_chg_m5: float = 15.0    # % — spiking right now -> not an entry
    max_entry_chg_h1: float = 50.0    # % — vertical last hour -> watchlist
    min_entry_chg_h1: float = -40.0   # % — knife falling -> no entry either
    watch_enabled: bool = True
    watch_pullback_pct: float = 20.0  # enter at >=20% below watchlist price...
    watch_stabilize_m5_pct: float = -5.0  # ...once the 5-min dump has paused
    watch_expiry_s: float = 6 * 3600  # unfilled watch entries die after 6h
    watch_max: int = 40
    # ---- v3 REGIME GATE. Memecoin longs are a levered SOL beta — when SOL
    # dumps hard they all die together. No new entries while SOL 24h < -5%.
    # Off by default so unit tests stay offline; main.py enables it.
    regime_gate_enabled: bool = False
    regime_min_sol_24h_pct: float = -5.0
    regime_cache_s: float = 300.0
    # An LLM rejection sticks: the same token may re-arrive minutes later via a
    # different DexScreener event kind, and re-scoring a noisy judge until it
    # says yes is adverse selection (CAINYABEL: scored 18 "whale dumps imminent",
    # re-scored 35 ten minutes later, bought, lost). Cooldown is in-memory.
    reject_cooldown_seconds: float = 12 * 3600
    # Conviction-tiered sizing: marginal scores get half a ticket, strong
    # scores get 1.5x. Every rug so far scored exactly at the 30-35 margin.
    solid_score: int = 40                    # below this -> half size
    strong_score: int = 55                   # at/above this -> 1.5x size
    size_mult_marginal: float = 0.5
    size_mult_strong: float = 1.5
    # On-chain forensics gates (2026-06-12, after VOAF rug -$39.94). These are
    # MECHANICAL rug enablers — no LLM judgement involved, hard reject:
    #   - any danger flag (active mint/freeze authority, honeypot mechanics, ...)
    #   - unlocked LP in the deepest pool (the exact mechanism that killed VOAF)
    #   - extreme holder concentration
    # require_forensics=True is fail-CLOSED: no forensics data -> no bet. The
    # lottery never needs any specific ticket; missing evidence = pass. If the
    # forensics_unavailable counter climbs in shadow stats, revisit.
    # NOTE min_lp_locked_pct may over-filter CLMM-style pools that RugCheck
    # reports as 0%-locked — watch forensics_rejects vs filter_pass for a week.
    require_forensics: bool = True
    min_lp_locked_pct: float = 50.0
    max_top10_holder_pct: float = 80.0
    # Positive-conviction grade (2026-06-15): the forensics dossier is rich enough
    # to SIZE by quality, not just pass/fail. A token clearing the hard gate is
    # graded STRONG / OK / WEAK and the bet is scaled accordingly. STRONG = the
    # survival signature (deep LP lock, dispersed holders, low RugCheck risk, no
    # warn flags, deployer not a serial launcher). This is the "fewer but bigger"
    # half of the pivot — concentrate size on the rare clean token.
    strong_lp_locked_pct: float = 90.0       # LP effectively all locked/burned
    strong_max_top10_pct: float = 40.0       # holders genuinely dispersed
    strong_max_risk_score: int = 25          # RugCheck normalised risk, low
    weak_max_top10_pct: float = 65.0         # above this (but under hard 80) = WEAK -> half
    forensics_mult_strong: float = 1.5
    forensics_mult_weak: float = 0.5
    # STRONG-only gate (2026-06-19, data-driven). First 16 pivot trades: STRONG
    # = 11 trades, 4 winners, +$37.88; OK+WEAK = 5 trades, 0 winners, -$52.60.
    # The non-STRONG tiers are pure bleed, so we stop trading them — reject OK/WEAK
    # BEFORE the LLM call. Keeps ~2/3 of volume (STRONG was 11/16). If tier_rejects
    # climbs while opened goes to ~0, the STRONG bar (top10<=40) is too tight for
    # the live token mix — loosen strong_max_top10_pct before disabling this.
    require_strong_forensics: bool = True
    # Concurrency
    max_open_positions: int = 15
    # Loop intervals
    tick_interval_s: float = 8.0
    position_check_interval_s: float = 60.0
    # A just-graduated pump.fun token may not be indexed by DexScreener for
    # the first minutes of its DEX life — exactly the earliest buyable moment.
    # Instead of permanently burying such events in _considered on the first
    # miss (2026-07-17 replay: 4/40 graduates lost this way), retry for a
    # bounded window: 40 ticks x 8s ≈ 5 minutes, then give up for real.
    dex_index_max_retries: int = 40
    # Rug detection: if DexScreener has been unable to return token info for this
    # many seconds, assume the token has been delisted (typically a rug pull) and
    # close the shadow position at -95% of entry. Raised 6h -> 24h on 2026-05-21
    # after WCpigeon: it was missing for 53h then came back at 75x of entry. The
    # 6h threshold would have closed it at -95% for -$15.84 vs the actual +$1233.65.
    # Tying it to the 24h time-stop window is the cleanest rule: any position has
    # a full normal hold-cycle to recover before we declare it dead.
    rug_detection_seconds: float = 24 * 3600


_SCORER_SYSTEM = """You are a quality scorer for a memecoin strategy that hunts the
RARE surviving winner. Candidates are either (a) tokens past their launch frenzy
or (b) freshly GRADUATED pump.fun tokens — ones that completed the bonding curve
through real buying and just earned a DEX pool. In both cases the bet is the
structural profile of a survivor that keeps climbing — novelty itself is never
the thesis.

You'll get token metadata plus an ON-CHAIN FORENSICS section (holder concentration,
LP lock status, deployer history, audit flags). The forensics is the strongest
evidence you have — weigh it above narrative:
  - High LP lock + dispersed holders + low risk score + clean deployer = the
    survival signature; reward survival_prob strongly.
  - Any warn flag, concentrated holders, or a serial deployer = rug-shaped; cut
    survival_prob hard even if the token looks lively.
  - Sustained 24h volume relative to liquidity signals a real, tradeable token
    (not a one-candle pump that already died).
Score TWO things on 0-100 scales:
  survival_prob: chance the token doesn't go to ~zero (rug, abandon, dump) in 24h
  pump_prob: chance the token does 5x+ in 24h

Output STRICT JSON only, no markdown. Keep it SHORT — at most 2 brief items per
flag list and one short reasoning sentence, so the response never gets truncated:
{
  "survival_prob": <int 0-100>,
  "pump_prob": <int 0-100>,
  "combined": <int 0-100, your weighted view>,
  "reasoning": "<one short sentence>",
  "red_flags": ["..."],
  "green_flags": ["..."]
}

Rules:
- Tokens with no socials or only Telegram are usually rugs (-30 survival)
- Judge liquidity RELATIVE to age and venue, not as an absolute number: a
  token that is hours-to-days old and STILL under $100k liquidity is
  rug-shaped, but a freshly graduated pump.fun token (age under ~2h)
  structurally starts at $5-30k — for those, do NOT penalize the absolute
  liquidity; judge volume-to-liquidity turnover, holder distribution and
  whether buying is sustained past the graduation candle instead.
- Tokens with extreme h1 sell pressure (>2x buys) are dying
- Established team / verified contract / real product / strong twitter → bonus to both
- Be skeptical. Default to low scores. Only score >65 when there's clear evidence of legitimacy.
"""

_SCORER_USER_TEMPLATE = """TOKEN METADATA
chain: {chain}
symbol: {symbol}
name: {name}
address: {address}
pair_address: {pair_address}
liquidity_usd: {liquidity_usd}
volume_h24_usd: {volume_h24_usd}
fdv_usd: {fdv_usd}
age_minutes: {age_minutes:.1f}
buys_h1: {buys_h1}
sells_h1: {sells_h1}
socials: {socials}
websites: {websites}

ON-CHAIN FORENSICS
{forensics}

Score this token."""


@dataclass
class MemeScore:
    survival_prob: int
    pump_prob: int
    combined: int
    red_flags: list[str]
    green_flags: list[str]
    reasoning: str


def _parse_score(raw: str) -> MemeScore:
    import re
    from ..llm import parse_json_object
    obj = parse_json_object(raw) or {}
    def _int(k):
        # Primary: parsed JSON object. Fallback: regex straight off the raw text,
        # so a truncated/unclosed JSON response (e.g. verbose flag arrays blowing
        # past max_tokens) can't silently zero out a real score. The numeric
        # fields are emitted first, so they survive truncation even when the
        # trailing arrays don't.
        v = obj.get(k)
        if v is None:
            m = re.search(rf'"{k}"\s*:\s*(-?\d+)', raw)
            if m:
                v = m.group(1)
        try: return max(0, min(100, int(v)))
        except (TypeError, ValueError): return 0
    return MemeScore(
        survival_prob=_int("survival_prob"),
        pump_prob=_int("pump_prob"),
        combined=_int("combined"),
        red_flags=list(obj.get("red_flags") or [])[:5],
        green_flags=list(obj.get("green_flags") or [])[:5],
        reasoning=str(obj.get("reasoning") or "")[:300],
    )


class MemecoinLottery:
    """Module B. Watches DB for new DexScreener events, runs safety filter +
    optional LLM scorer, opens small shadow positions tracked against real prices.

    Two background threads:
      - signal thread: poll DB for new candidate tokens, evaluate
      - exit thread: poll DexScreener for prices on open positions, exit on TP/SL/timeout

    Shadow mode operates entirely off public DexScreener data — no Solana wallet
    needed until live. For live, a Jupiter aggregator integration is needed
    (deferred to a later phase)."""

    name = "B"

    def __init__(self, cfg: Config, db: DB, log: Logger, risk: RiskManager,
                 dex: DexInfoClient, llm: LLMClient | None = None,
                 settings: BSettings | None = None,
                 forensics: ForensicsClient | None = None,
                 deployer: DeployerReputation | None = None,
                 sol: "SolanaWallet | None" = None) -> None:
        self.cfg = cfg
        self.db = db
        self.log = log
        self.risk = risk
        self.dex = dex
        self.llm = llm
        self.forensics = forensics
        self.deployer = deployer
        # Live execution wallet (PumpPortal). None = shadow-only, the default.
        self.sol = sol
        self.s = settings or BSettings()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._considered: set[int] = set()
        # Bounded retries for events whose token DexScreener hasn't indexed
        # yet (fresh graduates). event_id -> attempts so far.
        self._dex_retry: dict[int, int] = {}
        self._rejected_until: dict[str, float] = {}
        # v3 watchlist: candidates that passed the rule filter but were mid-spike
        # at first sight. Keyed by "chain:addr"; we buy the pullback or expire.
        # Persisted in kv (2026-07-17): with the pumpfun source most graduates
        # arrive mid-spike, so the watchlist IS the main entry path — losing it
        # on every restart/deploy silently emptied the pipeline for hours.
        self._watchlist: dict[str, dict] = self._load_watchlist()
        self._watch_last_check = 0.0
        self._regime_cache: tuple[float, float | None] = (0.0, None)  # (ts, sol_24h_pct)
        # Stats
        self.signals_seen = 0
        self.passed_filter = 0
        self.positions_opened = 0
        self.positions_closed = 0
        self.live_opened = 0
        self.live_buy_fails = 0
        self.live_sell_fails = 0
        self.llm_skipped_cap = 0
        self.cooldown_skips = 0
        self.forensics_rejects = 0
        self.forensics_unavailable = 0
        self.deployer_rejects = 0
        self.tier_rejects = 0
        self.chase_watchlisted = 0
        self.watch_entries = 0
        self.watch_expired = 0
        self.regime_skips = 0

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self._threads:
            return
        self.db.set_module_state(self.name, "active")
        t1 = threading.Thread(target=self._signal_loop, daemon=True, name="mod-b-signal")
        t2 = threading.Thread(target=self._exit_loop, daemon=True, name="mod-b-exit")
        t1.start()
        t2.start()
        self._threads = [t1, t2]
        scorer = "LLM-scored" if (self.s.use_llm_scoring and self.llm) else "rule-only"
        self.log.info(
            f"[MOD-B] started ({scorer}) | alloc=${self.cfg.alloc_usd('B'):.0f} "
            f"per_pos_frac={self.s.position_fraction:.3f} (~${self.cfg.alloc_usd('B')*self.s.position_fraction:.2f}) "
            f"TP={self.s.take_profit_x}x SL=-{self.s.stop_loss_pct}% trail=-{self.s.trail_pct}%-off-peak "
            f"loser_stop={self.s.hold_max_seconds/3600:.0f}h hard_cap={self.s.hold_hard_max_seconds/3600:.0f}h "
            f"max_open={self.s.max_open_positions}"
        )

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=timeout)
        self._threads = []

    # ---------- signal handling ----------

    def _signal_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._check_watchlist()
                self._process_new_signals()
            except Exception as exc:
                self.log.warn(f"[MOD-B] signal loop err: {exc}")
            self._stop.wait(self.s.tick_interval_s)

    def _process_new_signals(self) -> None:
        # We don't require classifier-tagging for Module B — entry-source events
        # are already pre-filtered to memecoin-chain tokens by the sources. We
        # act on raw events directly. Entry-source history (all data-driven):
        #   - geckoterminal_trending removed 2026-07-03: 5 trades 0-for-5
        #     -$147.20. "Trending" is late by construction — by the time a
        #     token ranks, the move that ranked it is over.
        #   - dexscreener (boost feed) condemned 2026-07-06/07: pay-to-promote,
        #     ~3% hit rate, 63/65 watchlist tokens to ~zero, first pullback
        #     entry -97.7%. Paid placement = exit-liquidity ads.
        #   - pumpfun added 2026-07-15: demand-ranked (bonding-curve progress
        #     only advances via real SOL inflow; graduation = completed curve).
        #     The machinery (forensics/anti-chase/deployer) was never the
        #     problem — the paid source was. This is the quality-source retry
        #     the 07-07 verdict explicitly left the door open for.
        # (Non-entry sources keep polling in the aggregator for research.)
        src_sql = ",".join("?" for _ in self.s.entry_sources)
        conn = self.db._conn()
        cur = conn.execute(
            f"""SELECT * FROM events
               WHERE source IN ({src_sql})
                 AND id NOT IN (SELECT event_id FROM trades WHERE module = ? AND event_id IS NOT NULL)
               ORDER BY fetched_at DESC
               LIMIT 30""",
            (*self.s.entry_sources, self.name),
        )
        rows = cur.fetchall()
        # Cap concurrent considerations
        open_count = len(self.db.open_trades(module=self.name))
        if open_count >= self.s.max_open_positions:
            return
        for row in rows:
            if self._stop.is_set():
                return
            event_id = row["id"]
            if event_id in self._considered:
                continue
            self._considered.add(event_id)
            # Retried (not-yet-indexed) events were already counted once.
            if event_id not in self._dex_retry:
                self.signals_seen += 1
            self._evaluate_candidate(event_id, row)
            if len(self.db.open_trades(module=self.name)) >= self.s.max_open_positions:
                return

    def _evaluate_candidate(self, event_id: int, row: sqlite3.Row) -> None:
        # Parse the raw payload to extract chain + token_address
        try:
            raw = json.loads(row["raw_json"] or "{}")
        except json.JSONDecodeError:
            return
        chain = (raw.get("chainId") or "").lower()
        token_addr = raw.get("tokenAddress") or ""
        # pump.fun events carry a lifecycle stage; live entries are restricted
        # to "graduated" (real DEX pool). Other sources have no stage -> None.
        stage = raw.get("stage")
        if not chain or not token_addr:
            return
        # DEDUP per token: DexScreener returns the same token via multiple "kind"s
        # (boost, profile, ...) which arrive as different events. If we already
        # hold this exact token, refuse to stack a second position on it.
        if self._token_already_held(chain, token_addr):
            self.log.debug(f"[MOD-B] dedup-skip {chain}:{token_addr[:10]} already held")
            return
        # Rejection cooldown: a recent LLM "no" on this token still stands.
        cd_key = f"{chain}:{token_addr}"
        if time.time() < self._rejected_until.get(cd_key, 0):
            self.cooldown_skips += 1
            self.log.debug(f"[MOD-B] cooldown-skip {cd_key[:24]} (recent llm rejection)")
            return
        if cd_key in self._watchlist:
            return  # already watching this token for a pullback entry
        # Fetch detail
        info = self.dex.get_token(chain, token_addr)
        if info is None or info.price_usd <= 0:
            # Fresh graduates may not be on DexScreener yet — un-consider and
            # retry for a bounded window instead of losing the entry forever.
            n = self._dex_retry.get(event_id, 0) + 1
            if n <= self.s.dex_index_max_retries:
                self._dex_retry[event_id] = n
                self._considered.discard(event_id)
            else:
                self._dex_retry.pop(event_id, None)
                self.log.debug(f"[MOD-B] gave up on unindexed event={event_id} "
                               f"{chain}:{token_addr[:10]} after {n-1} retries")
            return
        self._dex_retry.pop(event_id, None)
        # Rule filter (fast, free — gates LLM calls)
        reject = self._rule_filter(info)
        if reject:
            self.log.debug(f"[MOD-B] reject event={event_id} {info.symbol}: {reject}")
            return
        self.passed_filter += 1
        # v3 anti-chase: a candidate that is going vertical RIGHT NOW is not an
        # entry — it's the reason the token got boosted, and buying it was the
        # documented -$322 failure mode. Watchlist it and buy the pullback.
        chase = self._chase_check(info)
        if chase:
            # Spikes get a watchlist slot (the retrace becomes our entry).
            # Knives do NOT: a token down 40%+ in an hour is usually a rug in
            # progress — "buy the reload" only applies to strength, not collapse.
            if not chase.startswith("knife"):
                self._watchlist_add(cd_key, event_id, chain, token_addr, info, chase,
                                    stage=stage)
            else:
                self.log.debug(f"[MOD-B] skip {info.symbol}: {chase}")
            return
        self._gates_and_open(event_id, chain, token_addr, cd_key, info,
                             entry_via="direct", stage=stage)

    def _chase_check(self, info: TokenInfo) -> str:
        """Return a non-empty reason if the token is mid-spike (or knife-falling)
        and must not be bought at this instant."""
        if info.chg_m5 > self.s.max_entry_chg_m5:
            return f"spiking_now m5={info.chg_m5:+.1f}%"
        if info.chg_h1 > self.s.max_entry_chg_h1:
            return f"vertical_h1 {info.chg_h1:+.1f}%"
        if info.chg_h1 < self.s.min_entry_chg_h1:
            return f"knife_h1 {info.chg_h1:+.1f}%"
        return ""

    def _load_watchlist(self) -> dict[str, dict]:
        try:
            raw = self.db.kv_get("b_watchlist")
            if not raw:
                return {}
            wl = json.loads(raw)
            # Entries carry expires_at; drop anything already stale on load.
            now = time.time()
            wl = {k: v for k, v in wl.items()
                  if isinstance(v, dict) and float(v.get("expires_at") or 0) > now}
            if wl:
                self.log.info(f"[MOD-B] watchlist restored: {len(wl)} candidates "
                              f"({', '.join(v.get('symbol', '?') for v in wl.values())})")
            return wl
        except Exception as exc:
            self.log.warn(f"[MOD-B] watchlist restore failed (starting empty): {exc}")
            return {}

    def _save_watchlist(self) -> None:
        try:
            self.db.kv_set("b_watchlist", json.dumps(self._watchlist, default=str))
        except Exception as exc:
            self.log.warn(f"[MOD-B] watchlist persist failed: {exc}")

    def _watchlist_add(self, cd_key: str, event_id: int, chain: str,
                       token_addr: str, info: TokenInfo, reason: str,
                       stage: str | None = None) -> None:
        if not self.s.watch_enabled or len(self._watchlist) >= self.s.watch_max:
            return
        self._watchlist[cd_key] = {
            "event_id": event_id, "chain": chain, "token_addr": token_addr,
            "symbol": info.symbol, "first_seen_price": info.price_usd,
            "expires_at": time.time() + self.s.watch_expiry_s,
            "stage": stage,
        }
        self._save_watchlist()
        self.chase_watchlisted += 1
        self.log.info(
            f"[MOD-B] watchlist {info.symbol} ({reason}) @ ${info.price_usd:.8f} — "
            f"will buy a {self.s.watch_pullback_pct:.0f}% pullback within "
            f"{self.s.watch_expiry_s/3600:.0f}h, or drop it"
        )

    def _check_watchlist(self) -> None:
        """Buy-the-reload leg: enter watchlisted tokens once the spike has
        retraced and stabilized. Throttled to ~2 checks/min."""
        if not self._watchlist:
            return
        now = time.time()
        if now - self._watch_last_check < 30:
            return
        self._watch_last_check = now
        for cd_key, w in list(self._watchlist.items()):
            if self._stop.is_set():
                return
            if now > w["expires_at"]:
                del self._watchlist[cd_key]
                self._save_watchlist()
                self.watch_expired += 1
                self.log.info(f"[MOD-B] watch-expired {w['symbol']} (no pullback came)")
                continue
            if time.time() < self._rejected_until.get(cd_key, 0):
                del self._watchlist[cd_key]   # rejected via another path meanwhile
                self._save_watchlist()
                continue
            info = self.dex.get_token(w["chain"], w["token_addr"])
            if info is None or info.price_usd <= 0:
                continue  # transient; expiry handles a real disappearance
            trigger = w["first_seen_price"] * (1 - self.s.watch_pullback_pct / 100)
            if info.price_usd > trigger:
                continue  # not enough pullback yet
            if info.chg_m5 < self.s.watch_stabilize_m5_pct:
                continue  # still knife-falling this minute — wait for the pause
            if self._rule_filter(info):
                continue  # liquidity/volume decayed below the bar; keep waiting or expire
            if len(self.db.open_trades(module=self.name)) >= self.s.max_open_positions:
                return
            del self._watchlist[cd_key]
            self._save_watchlist()
            opened = self._gates_and_open(
                w["event_id"], w["chain"], w["token_addr"], cd_key, info,
                entry_via="pullback", first_seen_price=w["first_seen_price"],
                stage=w.get("stage"),
            )
            if opened:
                self.watch_entries += 1

    def _gates_and_open(self, event_id: int, chain: str, token_addr: str,
                        cd_key: str, info: TokenInfo, entry_via: str,
                        first_seen_price: float | None = None,
                        stage: str | None = None) -> bool:
        """Forensics -> STRONG tier -> deployer -> LLM -> risk -> open.
        Returns True if a position was opened."""
        # Regime gate: memecoin longs are levered SOL beta. When SOL is dumping
        # hard, the whole board bleeds — stand aside instead of donating.
        if not self._regime_ok():
            self.regime_skips += 1
            self.log.info(f"[MOD-B] regime-skip {info.symbol} (SOL 24h below "
                          f"{self.s.regime_min_sol_24h_pct:+.0f}%)")
            return False
        # On-chain forensics — mechanical rug gates BEFORE spending an LLM call.
        report: ForensicsReport | None = None
        if self.forensics is not None:
            report = self.forensics.get_report(chain, token_addr)
            if report is None:
                # API down/unparseable. Fail-closed: a lottery never needs any
                # specific ticket, and "couldn't check" is not "checked clean".
                self.forensics_unavailable += 1
                if self.s.require_forensics:
                    self.log.info(f"[MOD-B] forensics-unavailable {info.symbol} — skip (fail-closed)")
                    return False
            else:
                why = self._forensics_filter(report)
                if why:
                    self.forensics_rejects += 1
                    self._rejected_until[cd_key] = time.time() + self.s.reject_cooldown_seconds
                    self.log.info(
                        f"[MOD-B] forensics-rejected {info.symbol}: {why} "
                        f"(cooldown {self.s.reject_cooldown_seconds/3600:.0f}h)"
                    )
                    return False
        # Forensics conviction tier — and the STRONG-only gate. OK/WEAK tiers were
        # 0-for-5 / -$52.60 over the first 16 pivot trades, so we stop trading them
        # here, before spending an LLM call. (Computed once; reused at sizing.)
        forensics_mult, forensics_tier = self._forensics_conviction(report)
        if self.s.require_strong_forensics and report is not None and forensics_tier != "STRONG":
            self.tier_rejects += 1
            self._rejected_until[cd_key] = time.time() + self.s.reject_cooldown_seconds
            self.log.info(
                f"[MOD-B] tier-rejected {info.symbol}: forensics={forensics_tier} "
                f"(require STRONG; cooldown {self.s.reject_cooldown_seconds/3600:.0f}h)"
            )
            return False
        # Deployer reputation — the orthogonal rug signal forensics can't see.
        # A structurally-clean token from a serial rug farm still gets rejected
        # here, before we spend an LLM call.
        verdict = self.deployer.assess(report) if self.deployer is not None else None
        if verdict is not None and verdict.hard_avoid:
            self.deployer_rejects += 1
            self._rejected_until[cd_key] = time.time() + self.s.reject_cooldown_seconds
            self.log.info(
                f"[MOD-B] deployer-rejected {info.symbol}: {verdict.note} "
                f"(cooldown {self.s.reject_cooldown_seconds/3600:.0f}h)"
            )
            return False
        # LLM score (optional) — the deployer verdict rides along in the dossier.
        score: MemeScore | None = None
        if self.s.use_llm_scoring and self.llm:
            deployer_note = verdict.note if verdict is not None else None
            score = self._score_with_llm(event_id, info, report, deployer_note)
            if score is None:
                return False  # cap exhausted or error
            if score.combined < self.s.min_llm_score:
                self._rejected_until[cd_key] = time.time() + self.s.reject_cooldown_seconds
                self.log.info(
                    f"[MOD-B] llm-rejected {info.symbol} combined={score.combined} "
                    f"< {self.s.min_llm_score} (cooldown {self.s.reject_cooldown_seconds/3600:.0f}h) "
                    f"| {score.reasoning}"
                )
                return False
        # Size the position. v3: the LLM score no longer scales size (its modal
        # bucket carried zero information but got max size — see BSettings note);
        # it remains a veto above. Size = forensics quality x deployer memory.
        llm_mult = 1.0
        if self.s.llm_sizing_enabled and score is not None:
            if score.combined < self.s.solid_score:
                llm_mult = self.s.size_mult_marginal
            elif score.combined >= self.s.strong_score:
                llm_mult = self.s.size_mult_strong
        # forensics_mult / forensics_tier already computed above (tier gate).
        deployer_mult = verdict.conviction_mult if verdict is not None else 1.0
        size_mult = min(2.0, llm_mult * forensics_mult * deployer_mult)
        # LIVE vs SHADOW decision happens BEFORE sizing/risk so the risk check
        # sees the true notional. Live only for pump.fun GRADUATED tokens (a
        # real DEX pool exists; curve-stage stays research) via _live_entry_ok
        # — which also requires live_active + CAT_B_LIVE + a funded wallet.
        go_live = self._live_entry_ok(stage, info)
        if go_live:
            # Flat live size: on-chain fixed costs make conviction-scaled
            # micro-bets structurally unprofitable (see Config.b_live_trade_usd).
            intended_usd = self.cfg.b_live_trade_usd
        else:
            intended_usd = self.cfg.alloc_usd(self.name) * self.s.position_fraction * size_mult
        exchange_label = "pumpfun-live" if go_live else "dex-shadow"
        symbol_id = f"{chain}:{info.symbol}:{token_addr[:10]}"  # synthetic symbol id
        decision = self.risk.check(TradeIntent(
            module=self.name, symbol=symbol_id, exchange=exchange_label,
            side="long", quantity_usd=intended_usd,
            metadata={"event_id": event_id, "chain": chain, "token_addr": token_addr},
        ))
        if not decision.approved:
            self.log.info(f"[MOD-B] risk-rejected {info.symbol}: {decision.reason}")
            return False
        final_usd = decision.capped_quantity_usd or intended_usd
        if final_usd < 2.0:
            return False
        res = None  # TradeResult of the live buy; stays None on shadow fills
        if go_live:
            # REAL buy via PumpPortal. Fill is measured from chain balances —
            # entry price = actual cost basis (incl. fees/slippage), never the
            # quoted price. A failed buy books NOTHING (no shadow fallback for
            # a failed live order — that would mix streams invisibly).
            sol_usd = info.native_usd or 0.0
            sol_amount = final_usd / sol_usd
            res = self.sol.buy(token_addr, sol_amount,
                               slippage_pct=self.s.live_slippage_pct,
                               priority_fee_sol=self.s.live_priority_fee_sol)
            if not res.ok:
                self.live_buy_fails += 1
                self.log.warn(f"[MOD-B] LIVE buy fail {info.symbol}: {res.msg} "
                              f"(sig {res.signature[:16]}…)" if res.signature else
                              f"[MOD-B] LIVE buy fail {info.symbol}: {res.msg}")
                # A pure BUILD failure means nothing was ever signed or sent —
                # retrying the event later is double-buy-safe. Send/confirm
                # failures are NOT event-retried (the tx may still land; the
                # orphan check in the dashboard probe surfaces that case).
                if res.msg == "pumpportal build failed":
                    n = self._dex_retry.get(event_id, 0) + 1
                    if n <= self.s.dex_index_max_retries:
                        self._dex_retry[event_id] = n
                        self._considered.discard(event_id)
                return False
            qty = res.tokens_delta
            cost_usd = -res.sol_delta * sol_usd
            entry_price = cost_usd / qty
            mode = "live"
        else:
            # Shadow "fill" at current quoted price. NEVER label these live:
            # simulated fills in the pure live-PnL kill-switch feed was bug
            # family cb64fdb. Only the real PumpPortal path above books live.
            qty = final_usd / info.price_usd
            entry_price = info.price_usd
            mode = "shadow"
        trade_id = self.db.insert_trade(
            module=self.name,
            mode=mode,
            symbol=symbol_id,
            exchange=exchange_label,
            side="long",
            quantity=qty,
            entry_price=entry_price,
            event_id=event_id,
            metadata={
                "stage": stage,
                "live_tx_buy": res.signature if go_live else None,
                "live_sol_spent": -res.sol_delta if go_live else None,
                "live_sol_usd_entry": sol_usd if go_live else None,
                "chain": chain,
                "token_addr": token_addr,
                "token_symbol": info.symbol,
                "token_name": info.name,
                "quote_spent_usd": final_usd,
                "llm_score": score.combined if score else None,
                "llm_survival": score.survival_prob if score else None,
                "llm_pump": score.pump_prob if score else None,
                # Forensics snapshot at entry — for rug postmortems.
                "forensics_lp_locked_pct": report.lp_locked_pct if report else None,
                "forensics_top10_pct": report.top10_holder_pct if report else None,
                "forensics_warns": report.warn_flags if report else None,
                "forensics_risk_score": report.risk_score if report else None,
                "forensics_tier": forensics_tier,
                "size_mult": round(size_mult, 3),
                # Deployer wallet — recorded so the outcome compounds reputation.
                "deployer_addr": verdict.deployer if verdict else None,
                # v3 entry context — price-action state at fill, so the next
                # autopsy doesn't have to infer entry timing from hold times.
                "entry_via": entry_via,
                "first_seen_price": first_seen_price,
                "entry_chg_m5": info.chg_m5,
                "entry_chg_h1": info.chg_h1,
                "entry_chg_h6": info.chg_h6,
                "entry_chg_h24": info.chg_h24,
                "tp_x": self.s.take_profit_x,
                "sl_pct": self.s.stop_loss_pct,
                "hold_max_s": self.s.hold_max_seconds,
                "hold_hard_max_s": self.s.hold_hard_max_seconds,
            },
        )
        self.positions_opened += 1
        if go_live:
            self.live_opened += 1
        score_str = f" llm={score.combined}" if score else ""
        dep_str = f" dep_x{deployer_mult:g}" if deployer_mult != 1.0 else ""
        live_str = " *** LIVE ***" if go_live else ""
        self.log.trade(
            f"[MOD-B] OPEN{live_str} trade_id={trade_id} {info.symbol} ({chain}) qty={qty:.4f} "
            f"@ ${entry_price:.8f} (${qty * entry_price:.2f}) liq=${info.liquidity_usd:,.0f} "
            f"age={info.age_minutes/60:.1f}h forensics={forensics_tier}{score_str}{dep_str} "
            f"size_mult={size_mult:.2f} via={entry_via}"
        )
        return True

    def _live_entry_ok(self, stage: str | None, info: TokenInfo) -> bool:
        """All conditions for a REAL PumpPortal buy. Every False is loud enough
        to explain later why a given entry stayed shadow."""
        if self.sol is None or not (self.cfg.live_active and self.cfg.b_live):
            return False
        if stage != "graduated":
            # Curve-stage: virtual liquidity, no real pool — research only.
            return False
        open_live = [t for t in self.db.open_trades(module=self.name)
                     if t["mode"] == "live"]
        if len(open_live) >= self.cfg.b_live_max_open:
            self.log.info(f"[MOD-B] live-skip {info.symbol}: "
                          f"{len(open_live)}/{self.cfg.b_live_max_open} live slots full")
            return False
        sol_usd = info.native_usd
        if sol_usd is None or sol_usd < 1.0:
            self.log.warn(f"[MOD-B] live-skip {info.symbol}: no sane SOL/USD "
                          f"from pair (native_usd={sol_usd})")
            return False
        bal = self.sol.sol_balance()
        if bal is None:
            self.log.warn(f"[MOD-B] live-skip {info.symbol}: RPC balance read failed")
            return False
        need = self.cfg.b_live_trade_usd / sol_usd + 0.01  # + fees/rent margin
        if bal < need:
            self.log.warn(f"[MOD-B] live-skip {info.symbol}: wallet {bal:.4f} SOL "
                          f"< need {need:.4f} — fund {self.sol.pubkey} to go live; "
                          "taking the trade in shadow")
            return False
        return True

    def _regime_ok(self) -> bool:
        """SOL 24h trend gate (fail-open: a regime FILTER must never brick the
        module when the API hiccups — it's about market state, not token risk)."""
        if not self.s.regime_gate_enabled:
            return True
        now = time.time()
        ts, cached = self._regime_cache
        if now - ts > self.s.regime_cache_s:
            cached = self._fetch_sol_24h_pct()
            self._regime_cache = (now, cached)
        if cached is None:
            return True
        return cached >= self.s.regime_min_sol_24h_pct

    def _fetch_sol_24h_pct(self) -> float | None:
        try:
            import httpx
            r = httpx.get("https://api.bybit.com/v5/market/tickers",
                          params={"category": "linear", "symbol": "SOLUSDT"},
                          timeout=5.0)
            r.raise_for_status()
            rows = (((r.json() or {}).get("result") or {}).get("list") or [])
            if not rows:
                return None
            return float(rows[0].get("price24hPcnt") or 0) * 100.0
        except Exception as exc:
            self.log.debug(f"[MOD-B] regime fetch err (fail-open): {exc}")
            return None

    def _token_already_held(self, chain: str, token_addr: str) -> bool:
        """True if Module B already has an open position on this exact (chain, address)."""
        for tr in self.db.open_trades(module=self.name):
            try:
                m = json.loads(tr["metadata_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if (m.get("chain") or "").lower() == chain.lower() and \
               (m.get("token_addr") or "") == token_addr:
                return True
        return False

    def _rule_filter(self, info: TokenInfo) -> str:
        """Return rejection reason string, or empty string if pass."""
        if info.liquidity_usd < self.s.min_liquidity_usd:
            return f"low_liquidity ${info.liquidity_usd:,.0f}"
        if info.age_minutes < self.s.min_age_minutes:
            return f"too_fresh {info.age_minutes:.1f}min"
        if info.age_minutes > self.s.max_age_minutes:
            return f"too_old {info.age_minutes:.0f}min"
        # Sustained-trading gate (age-robust). Older quality tokens have real h24
        # turnover even when the last hour is calm; fresh rugs spike then die.
        if info.volume_h24_usd < self.s.min_volume_h24_usd:
            return f"low_volume_h24 ${info.volume_h24_usd:,.0f}"
        if info.buys_h1 < self.s.min_buys_h1:
            return f"dead_last_hour buys_h1={info.buys_h1}"
        if info.buys_h1 > 0 and info.sells_h1 > 0:
            ratio = info.buys_h1 / max(1, info.sells_h1)
            if ratio < self.s.min_buy_sell_ratio:
                return f"sell_pressure ratio={ratio:.2f}"
        # Light social heuristic: at least one social presence required
        if not info.socials and not info.websites:
            return "no_socials_no_website"
        return ""

    def _forensics_conviction(self, report: ForensicsReport | None) -> tuple[float, str]:
        """Grade a forensics report that already CLEARED the hard gate into a size
        multiplier. STRONG = the survival signature (deep LP lock, dispersed
        holders, low risk score, no warn flags). WEAK = clears the hard gate but
        still concentrated/flagged. Returns (multiplier, tier_label).

        No report (forensics disabled / data absent but allowed) is neutral — we
        don't upsize on evidence we don't have."""
        if report is None:
            return 1.0, "none"
        lp = report.lp_locked_pct
        top10 = report.top10_holder_pct
        risk = report.risk_score
        strong = (
            (lp is not None and lp >= self.s.strong_lp_locked_pct)
            and (top10 is not None and top10 <= self.s.strong_max_top10_pct)
            and (risk is None or risk <= self.s.strong_max_risk_score)
            and not report.warn_flags
        )
        if strong:
            return self.s.forensics_mult_strong, "STRONG"
        weak = (top10 is not None and top10 > self.s.weak_max_top10_pct) or bool(report.warn_flags)
        if weak:
            return self.s.forensics_mult_weak, "WEAK"
        return 1.0, "OK"

    def _forensics_filter(self, report: ForensicsReport) -> str:
        """Return rejection reason string, or empty string if pass. Gates only on
        evidence that is PRESENT — a None field means the source didn't cover it,
        and the LLM sees that absence in the dossier instead."""
        if report.danger_flags:
            return f"danger_flags={report.danger_flags}"
        if report.lp_locked_pct is not None and report.lp_locked_pct < self.s.min_lp_locked_pct:
            return f"lp_unlocked ({report.lp_locked_pct:.0f}% < {self.s.min_lp_locked_pct:.0f}%)"
        if report.top10_holder_pct is not None and report.top10_holder_pct > self.s.max_top10_holder_pct:
            return f"holder_concentration (top10={report.top10_holder_pct:.0f}% > {self.s.max_top10_holder_pct:.0f}%)"
        return ""

    def _score_with_llm(self, event_id: int, info: TokenInfo,
                        report: ForensicsReport | None = None,
                        deployer_note: str | None = None) -> MemeScore | None:
        if self.llm is None:
            return None
        forensics_txt = report.summary_for_llm() if report else "unavailable (no on-chain data)"
        if deployer_note:
            forensics_txt += f"\ndeployer_reputation: {deployer_note}"
        user = _SCORER_USER_TEMPLATE.format(
            chain=info.chain, symbol=info.symbol, name=info.name,
            address=info.token_address, pair_address=info.pair_address,
            liquidity_usd=f"{info.liquidity_usd:,.0f}",
            volume_h24_usd=f"{info.volume_h24_usd:,.0f}",
            fdv_usd=f"{info.fdv_usd:,.0f}",
            age_minutes=info.age_minutes,
            buys_h1=info.buys_h1, sells_h1=info.sells_h1,
            socials=info.socials, websites=info.websites,
            forensics=forensics_txt,
        )
        try:
            result = self.llm.call(_SCORER_SYSTEM, user, max_tokens=500, event_id=event_id)
        except DailyCapExceeded:
            self.llm_skipped_cap += 1
            return None
        except Exception as exc:
            self.log.warn(f"[MOD-B] llm err on {info.symbol}: {exc}")
            return None
        return _parse_score(result.text)

    # ---------- exit handling ----------

    def _exit_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._check_exits()
            except Exception as exc:
                self.log.warn(f"[MOD-B] exit loop err: {exc}")
            self._stop.wait(self.s.position_check_interval_s)

    def _check_exits(self) -> None:
        for tr in self.db.open_trades(module=self.name):
            if self._stop.is_set():
                return
            try:
                meta = json.loads(tr["metadata_json"] or "{}")
            except json.JSONDecodeError:
                continue
            self._maybe_close(tr, meta)

    def _maybe_close(self, tr: sqlite3.Row, meta: dict) -> None:
        chain = meta.get("chain") or ""
        token_addr = meta.get("token_addr") or ""
        if not chain or not token_addr:
            return
        info = self.dex.get_token(chain, token_addr)
        now = time.time()
        if info is None or info.price_usd <= 0:
            # DexScreener doesn't know about this token right now. Could be:
            #   - Transient API failure (will resolve on next tick)
            #   - Token rugged and delisted (price is effectively zero)
            # Track first-missed timestamp in metadata; close at -95% only after
            # rug_detection_seconds of consecutive misses.
            first_miss = float(meta.get("dex_miss_since") or 0)
            if first_miss == 0:
                meta["dex_miss_since"] = now
                self._update_metadata(tr["id"], meta)
                self.log.warn(
                    f"[MOD-B] dex-miss start trade_id={tr['id']} {meta.get('token_symbol','?')} "
                    f"({chain}:{token_addr[:10]}) — will close as rugged if persists "
                    f"> {self.s.rug_detection_seconds/3600:.0f}h"
                )
                return
            miss_duration = now - first_miss
            if miss_duration < self.s.rug_detection_seconds:
                return  # not yet long enough to be confident in rug
            # Rug detected — close at -95% of entry
            entry = float(tr["entry_price"])
            qty = float(tr["quantity"])
            exit_price = entry * 0.05
            residual_note = ""
            if tr["mode"] == "live":
                # A LIVE position must never be DB-closed without attempting a
                # real sell (bug family 33d2a88: marking closed without sending
                # the order = orphaned on-chain exposure). Try to salvage; only
                # after repeated failed sells book the loss with the tokens
                # still in the wallet (they're visibly there via preflight).
                sold = self._live_sell(tr, meta)
                if sold is not None:
                    exit_price = sold / qty if qty > 0 else 0.0
                elif int(meta.get("live_sell_fails") or 0) < self.s.live_sell_max_fails_for_rug:
                    return  # keep retrying next tick before writing anything off
                else:
                    residual_note = " (sell unrecoverable — residual tokens remain in wallet)"
            proceeds = qty * exit_price
            cost = qty * entry
            pnl = proceeds - cost
            self.db.close_trade(tr["id"], exit_price=exit_price, pnl_usd=pnl)
            self.risk.record_trade_closed(self.name, pnl)
            self._record_deployer_outcome(meta, pnl)
            self.positions_closed += 1
            self.log.trade(
                f"[MOD-B] CLOSE-RUGGED trade_id={tr['id']} {meta.get('token_symbol','?')} "
                f"entry=${entry:.8f} dex-missed for {miss_duration/3600:.1f}h "
                f"-> pnl=${pnl:+.2f}{residual_note}"
            )
            return
        # Token came back — clear any miss tracking
        if meta.get("dex_miss_since"):
            self.log.info(
                f"[MOD-B] dex-miss cleared trade_id={tr['id']} {meta.get('token_symbol','?')}"
            )
            meta.pop("dex_miss_since", None)
            self._update_metadata(tr["id"], meta)
        entry = float(tr["entry_price"])
        qty = float(tr["quantity"])
        cur = info.price_usd
        x = cur / entry
        held_s = now - float(tr["entry_at"])

        tp_x = float(meta.get("tp_x", self.s.take_profit_x))
        sl_pct = float(meta.get("sl_pct", self.s.stop_loss_pct))
        hold_max = float(meta.get("hold_max_s", self.s.hold_max_seconds))
        hard_max = float(meta.get("hold_hard_max_s", self.s.hold_hard_max_seconds))

        # Peak tracking for the trailing stop. Persisted so restarts don't
        # reset the ratchet (a reset peak would loosen an already-tight stop).
        peak = max(float(meta.get("peak_price") or entry), cur)
        if peak > float(meta.get("peak_price") or 0):
            meta["peak_price"] = peak
            self._update_metadata(tr["id"], meta)

        # Stop ratchet: never below the -SL floor, rises to peak*(1-trail) as
        # the position runs. At peak >= 1.67x entry the trail is above entry,
        # i.e. profit is locked in.
        floor_stop = entry * (1 - sl_pct / 100)
        trail_stop = peak * (1 - self.s.trail_pct / 100)
        stop_price = max(floor_stop, trail_stop)

        exit_reason: str | None = None
        if x >= tp_x:
            exit_reason = f"take-profit ({x:.2f}x)"
        elif cur <= stop_price:
            kind = "trailing-stop" if trail_stop > floor_stop else "stop-loss"
            exit_reason = (f"{kind} ({(x-1)*100:+.1f}%, peak was {peak/entry:.2f}x)")
        elif held_s >= hold_max and x < 1.0:
            exit_reason = f"time-stop loser (held {held_s/3600:.1f}h, x={x:.2f})"
        elif held_s >= hard_max:
            exit_reason = f"hard time-cap (held {held_s/3600:.1f}h, x={x:.2f})"
        if not exit_reason:
            return
        if tr["mode"] == "live":
            # REAL sell first — the trade row only closes on a confirmed fill,
            # measured from chain balances (sell_all uses "100%" so a fee-shaved
            # token balance can never brick the exit — Bybit lesson c97734d).
            # A failed sell keeps the row open and retries next tick (60s),
            # bounded + loud via live_sell_fails.
            proceeds = self._live_sell(tr, meta)
            if proceeds is None:
                return
            exit_price = proceeds / qty if qty > 0 else 0.0
        else:
            # Shadow exit at quoted price (real DEX has slippage at this size —
            # mimic roughly with a 2% haircut so dry results aren't optimistic).
            exit_price = cur * 0.98
            proceeds = qty * exit_price
        cost = qty * entry
        pnl = proceeds - cost
        self.db.close_trade(tr["id"], exit_price=exit_price, pnl_usd=pnl)
        self.risk.record_trade_closed(self.name, pnl)
        self._record_deployer_outcome(meta, pnl)
        self.positions_closed += 1
        live_str = " *** LIVE ***" if tr["mode"] == "live" else ""
        self.log.trade(
            f"[MOD-B] CLOSE{live_str} trade_id={tr['id']} {meta.get('token_symbol','?')} "
            f"entry=${entry:.8f} exit=${exit_price:.8f} pnl=${pnl:+.2f} ({(x-1)*100:+.1f}%) — {exit_reason}"
        )

    def _live_sell(self, tr: sqlite3.Row, meta: dict) -> float | None:
        """Sell 100% of the position's mint for real. Returns USD proceeds on a
        confirmed fill, None on failure (caller keeps the trade open)."""
        if self.sol is None:
            # Live trade open but no wallet wired (e.g. key removed + restart).
            # NEVER silently DB-close it — scream instead.
            self.log.warn(f"[MOD-B] LIVE trade {tr['id']} needs a sell but no "
                          "wallet is configured — position is UNMANAGED on-chain")
            return None
        token_addr = meta.get("token_addr") or ""
        # Escalate the priority fee with each failed attempt: repeated sell
        # failures are most often congestion, and a stuck EXIT is the one
        # place where paying up beats waiting (capped at 5x base).
        prev_fails = int(meta.get("live_sell_fails") or 0)
        fee = self.s.live_priority_fee_sol * min(1 + prev_fails, 5)
        res = self.sol.sell_all(token_addr,
                                slippage_pct=self.s.live_slippage_pct,
                                priority_fee_sol=fee)
        if not res.ok:
            self.live_sell_fails += 1
            fails = int(meta.get("live_sell_fails") or 0) + 1
            meta["live_sell_fails"] = fails
            self._update_metadata(tr["id"], meta)
            self.log.warn(f"[MOD-B] LIVE sell fail #{fails} trade={tr['id']} "
                          f"{meta.get('token_symbol','?')}: {res.msg}")
            return None
        # SOL/USD at exit: prefer the pair's own quote; fall back to the rate
        # captured at entry (stale but sane) rather than guessing.
        info = self.dex.get_token(meta.get("chain") or "solana", token_addr)
        sol_usd = (info.native_usd if info else None) or \
                  float(meta.get("live_sol_usd_entry") or 0.0)
        if sol_usd <= 0:
            self.log.warn(f"[MOD-B] LIVE sell trade={tr['id']}: no SOL/USD rate, "
                          "booking proceeds at entry rate 0 — check manually")
        meta["live_tx_sell"] = res.signature
        meta["live_sol_received"] = res.sol_delta
        meta.pop("live_sell_fails", None)
        self._update_metadata(tr["id"], meta)
        return res.sol_delta * sol_usd

    def _record_deployer_outcome(self, meta: dict, pnl: float) -> None:
        """Feed a closed trade's outcome back into deployer reputation so it
        compounds. Keyed by the deployer wallet captured at entry."""
        if self.deployer is None:
            return
        dep = meta.get("deployer_addr")
        token_addr = meta.get("token_addr") or ""
        if dep:
            try:
                self.deployer.record(dep, token_addr, pnl)
            except Exception as exc:
                self.log.warn(f"[MOD-B] deployer record err: {exc}")

    def _update_metadata(self, trade_id: int, meta: dict) -> None:
        conn = self.db._conn()
        conn.execute("UPDATE trades SET metadata_json = ? WHERE id = ?",
                     (json.dumps(meta, default=str), trade_id))

    # ---------- introspection ----------

    def stats_summary(self) -> str:
        return (
            f"seen={self.signals_seen} filter_pass={self.passed_filter} "
            f"opened={self.positions_opened} closed={self.positions_closed} "
            f"cooldown_skips={self.cooldown_skips} "
            f"forensics_rej={self.forensics_rejects} forensics_na={self.forensics_unavailable} "
            f"tier_rej={self.tier_rejects} deployer_rej={self.deployer_rejects} | "
            f"watchlisted={self.chase_watchlisted} watching={len(self._watchlist)} "
            f"watch_entries={self.watch_entries} watch_expired={self.watch_expired} "
            f"regime_skips={self.regime_skips} | "
            f"live_opened={self.live_opened} live_buy_fails={self.live_buy_fails} "
            f"live_sell_fails={self.live_sell_fails}"
        )
