from __future__ import annotations

import httpx

from ..base import RawEvent, SignalSource

# pump.fun discovery source (2026-07-15). Purpose: replace the condemned
# DexScreener boost feed (pay-to-promote, ~3% hit rate, 63/65 to zero) with
# DEMAND-ranked raw material for Module B and the daily Scout report.
#
# Two stages, both organic-traction signals rather than paid placement:
#   - "curve":     still on the bonding curve with progress >= CURVE_MIN_PROGRESS
#                  — pre-market with proven buying (progress only advances via
#                  real SOL inflow).
#   - "graduated": completed the curve and got a real DEX pool — the
#                  pre-market -> market transition moment.
#
# advanced-api-v2.pump.fun is keyless and reachable from the VPS (verified
# 2026-07-15; the older frontend-api.pump.fun is Cloudflare-530 here).
# Field notes from live calibration:
#   - marketCap / volume are denominated in SOL, not USD
#   - creationTime / graduationDate are epoch MILLISECONDS
#   - percentage fields are raw percent scale and can exceed 100 on junk
#     coins (bad upstream data) — treat as advisory, never trust blindly
# The real tradeability screen (USD liquidity/volume via DexScreener lookup,
# RugCheck/GoPlus forensics, deployer reputation) happens downstream in
# Module B / Scout. Source-level filters only skim off obvious dust so we
# don't flood the events table.
_BASE = "https://advanced-api-v2.pump.fun"
_CHAIN = "solana"

CURVE_MIN_PROGRESS = 60.0   # % of bonding curve completed
CURVE_MIN_HOLDERS = 30
GRAD_MIN_HOLDERS = 40
MAX_SNIPER_PCT = 40.0       # skip coins where snipers own an absurd share


class PumpFun(SignalSource):
    name = "pumpfun"
    poll_interval_s = 90.0   # keyless third-party API — be polite

    def __init__(self) -> None:
        self._client = httpx.Client(
            timeout=20.0,
            headers={"accept": "application/json",
                     "user-agent": "Mozilla/5.0 (X11; Linux x86_64)"},
        )

    def _get_coins(self, path: str) -> list[dict]:
        try:
            r = self._client.get(f"{_BASE}/{path}")
            if r.status_code != 200:
                return []
            return (r.json() or {}).get("coins") or []
        except Exception:
            return []

    @staticmethod
    def _num(coin: dict, key: str) -> float:
        v = coin.get(key)
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    def _event(self, coin: dict, stage: str) -> RawEvent | None:
        mint = coin.get("coinMint") or ""
        if not mint:
            return None
        ticker = coin.get("ticker") or mint[:8]
        holders = int(self._num(coin, "numHolders"))
        progress = self._num(coin, "bondingCurveProgress")
        mcap_sol = self._num(coin, "marketCap")
        return RawEvent(
            source=self.name,
            # Stage is part of the dedup key: the same mint re-appearing as
            # "graduated" after being seen on the curve is a NEW event (the
            # stage change IS the signal), but re-polls within a stage collapse
            # via DB UNIQUE(source, source_id).
            source_id=f"{mint}:{stage}",
            title=f"pump.fun {stage}: {ticker} (holders={holders}, mcap={mcap_sol:.0f} SOL)",
            body=(f"{coin.get('name') or ticker} — stage={stage}, "
                  f"curve={progress:.0f}%, holders={holders}, "
                  f"kols={int(self._num(coin, 'numKolsTraded'))}, "
                  f"sniper%={self._num(coin, 'sniperOwnedPercentage'):.1f}, "
                  f"dev%={self._num(coin, 'devHoldingsPercentage'):.1f}"),
            url=f"https://pump.fun/coin/{mint}",
            # chainId + tokenAddress mirror the dexscreener shape Module B and
            # the Scout read; the rest is pump.fun's own forensic material.
            raw={"chainId": _CHAIN, "tokenAddress": mint,
                 "source_detail": f"pumpfun_{stage}", "stage": stage,
                 "ticker": ticker, "name": coin.get("name"),
                 "market_cap_sol": mcap_sol,
                 "volume_sol": self._num(coin, "volume"),
                 "bonding_curve_pct": progress,
                 "num_holders": holders,
                 "num_kols_traded": int(self._num(coin, "numKolsTraded")),
                 "sniper_owned_pct": self._num(coin, "sniperOwnedPercentage"),
                 "dev_holdings_pct": self._num(coin, "devHoldingsPercentage"),
                 "top_holders_pct": self._num(coin, "topHoldersPercentage"),
                 "twitter_reuse_count": int(self._num(coin, "twitterReuseCount")),
                 "has_social": bool(coin.get("hasSocial")),
                 "creation_time_ms": coin.get("creationTime"),
                 "graduation_date_ms": coin.get("graduationDate")},
        )

    def fetch(self) -> list[RawEvent]:
        out: list[RawEvent] = []
        # Fresh graduates: traction proven (completed the curve), now on a DEX.
        for coin in self._get_coins("coins/graduated"):
            if int(self._num(coin, "numHolders")) < GRAD_MIN_HOLDERS:
                continue
            if self._num(coin, "sniperOwnedPercentage") > MAX_SNIPER_PCT:
                continue
            ev = self._event(coin, "graduated")
            if ev:
                out.append(ev)
        # Pre-market: curve coins with real demand behind them.
        for coin in self._get_coins("coins/list?sortBy=creationTime"):
            if self._num(coin, "bondingCurveProgress") < CURVE_MIN_PROGRESS:
                continue
            if int(self._num(coin, "numHolders")) < CURVE_MIN_HOLDERS:
                continue
            if self._num(coin, "sniperOwnedPercentage") > MAX_SNIPER_PCT:
                continue
            ev = self._event(coin, "curve")
            if ev:
                out.append(ev)
        return out
