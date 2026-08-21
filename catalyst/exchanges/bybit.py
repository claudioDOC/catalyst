from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from pybit.unified_trading import HTTP

from ..log import Logger
from .base import ExchangeBase, Orderbook, OrderResult, Ticker


@dataclass
class FundingInfo:
    """Snapshot of a perpetual contract's funding rate. Predicted funding is the
    rate that will be applied at the next funding event (every 8h on Bybit)."""
    symbol: str
    funding_rate: float        # current/predicted, e.g. 0.0005 = 0.05% per 8h
    next_funding_ts: int       # unix seconds
    annualized_pct: float      # 3 settlements/day * 365 * rate * 100
    mark_price: float
    open_interest_usd: float


def _annualize_8h(rate: float) -> float:
    # 3 funding settlements per day, 365 days, expressed in %.
    return rate * 3 * 365 * 100


class BybitExchange(ExchangeBase):
    """Bybit V5 unified API wrapper. Only the surface Catalyst actually uses:
    - get_ticker, get_orderbook, has_symbol — public, no auth needed
    - get_balance, place_market_buy, place_market_sell — auth required (UNIFIED account)

    All public read methods work from any IP. Auth methods require valid keys with
    spot trade permission (NEVER enable withdraw permission for the bot)."""

    name = "bybit"

    def __init__(self, log: Logger, api_key: str = "", api_secret: str = "",
                 testnet: bool = False, category: str = "spot",
                 symbol_cache_ttl_s: float = 30 * 60) -> None:
        self.log = log
        self.api_key = api_key
        self.api_secret = api_secret
        self.testnet = testnet
        self.category = category
        # pybit constructs a client even without keys; private methods just fail.
        # That's fine — Module A only calls them in live mode.
        self._client = HTTP(
            testnet=testnet,
            api_key=api_key or None,
            api_secret=api_secret or None,
        )
        # Cache of known symbols. TTL'd so newly-listed tokens become visible
        # without restarting the bot. 30 min is a reasonable balance: doesn't
        # hammer the API, but a new listing is tradeable within half an hour
        # (and the listing event itself usually appears in the aggregator faster
        # than the spot pair on Bybit anyway).
        self._symbols_cache: set[str] | None = None
        self._symbols_cache_loaded_at: float = 0.0
        self._symbol_cache_ttl_s = symbol_cache_ttl_s
        # Lot-size (qtyStep/minOrderQty) per symbol. Discovered 2026-07-09:
        # base-quantity orders (short-open, perp-cover) were sent with raw
        # float quantities (e.g. USD/price) that don't respect each contract's
        # step size — Bybit rejects them outright ("Qty invalid", ErrCode
        # 10001). 1000BONKUSDT requires multiples of 100; ADAUSDT requires
        # whole numbers. Every live short attempt failed on this before the
        # fix. Cached indefinitely per symbol; instrument specs essentially
        # never change intraday and a bot restart re-populates it anyway.
        self._lot_size_cache: dict[str, tuple[float, float, int]] = {}  # sym -> (step, min_qty, decimals)

    # ---------- public reads ----------

    def get_ticker(self, symbol: str) -> Ticker | None:
        try:
            r = self._client.get_tickers(category=self.category, symbol=symbol)
        except Exception as exc:
            self.log.warn(f"[BYBIT] get_ticker({symbol}) exc: {exc}")
            return None
        if r.get("retCode") != 0:
            return None
        lst = (r.get("result") or {}).get("list") or []
        if not lst:
            return None
        t = lst[0]
        try:
            return Ticker(
                symbol=t.get("symbol", symbol),
                last_price=float(t.get("lastPrice") or 0),
                bid=float(t.get("bid1Price") or 0) or None,
                ask=float(t.get("ask1Price") or 0) or None,
                volume_24h=float(t.get("volume24h") or 0),
                prev_price_24h=float(t.get("prevPrice24h") or 0),
            )
        except (TypeError, ValueError):
            return None

    def get_orderbook(self, symbol: str, depth: int = 50) -> Orderbook | None:
        try:
            r = self._client.get_orderbook(category=self.category, symbol=symbol,
                                            limit=min(200, max(1, depth)))
        except Exception as exc:
            self.log.warn(f"[BYBIT] get_orderbook({symbol}) exc: {exc}")
            return None
        if r.get("retCode") != 0:
            return None
        res = r.get("result") or {}
        asks_raw = res.get("a") or []
        bids_raw = res.get("b") or []
        try:
            asks = [(float(p), float(s)) for p, s in asks_raw]
            bids = [(float(p), float(s)) for p, s in bids_raw]
        except (TypeError, ValueError):
            return None
        asks.sort(key=lambda x: x[0])
        bids.sort(key=lambda x: -x[0])
        return Orderbook(symbol=symbol, asks=asks, bids=bids)

    def _load_symbols(self) -> set[str]:
        import time as _time
        now = _time.time()
        if self._symbols_cache is not None and \
                (now - self._symbols_cache_loaded_at) < self._symbol_cache_ttl_s:
            return self._symbols_cache
        symbols: set[str] = set()
        try:
            r = self._client.get_instruments_info(category=self.category)
            if r.get("retCode") == 0:
                for s in (r.get("result") or {}).get("list") or []:
                    sym = s.get("symbol")
                    if sym:
                        symbols.add(sym)
        except Exception as exc:
            self.log.warn(f"[BYBIT] _load_symbols exc: {exc}")
            # On fetch failure return the existing cache (stale > empty)
            if self._symbols_cache is not None:
                return self._symbols_cache
        if symbols:
            self._symbols_cache = symbols
            self._symbols_cache_loaded_at = now
            self.log.info(f"[BYBIT] refreshed {len(symbols)} {self.category} symbols")
        return self._symbols_cache or symbols

    def has_symbol(self, symbol: str) -> bool:
        return symbol in self._load_symbols()

    def _lot_size(self, symbol: str) -> tuple[float, float, int] | None:
        """(qty_step, min_order_qty, decimal_places) for `symbol`, or None if
        the instrument lookup fails (caller must fail closed, not guess)."""
        cached = self._lot_size_cache.get(symbol)
        if cached is not None:
            return cached
        try:
            r = self._client.get_instruments_info(category=self.category, symbol=symbol)
        except Exception as exc:
            self.log.warn(f"[BYBIT] lot-size lookup exc {symbol}: {exc}")
            return None
        if r.get("retCode") != 0:
            return None
        lst = (r.get("result") or {}).get("list") or []
        if not lst:
            return None
        lot = lst[0].get("lotSizeFilter") or {}
        # Linear/inverse perps report qtyStep. SPOT instruments have NO
        # qtyStep field at all — they report basePrecision instead (same
        # role: smallest base-asset increment, e.g. "0.1" = 1 decimal place).
        # Missing this fallback made every spot sell fail closed with "lot-size
        # lookup failed" — caught live on Module A's first-ever real exit
        # (DATAUSDT, trade 110) on 2026-07-09.
        step_str = str(lot.get("qtyStep") or lot.get("basePrecision") or "0")
        try:
            step = float(step_str)
            min_qty = float(lot.get("minOrderQty") or step)
        except (TypeError, ValueError):
            return None
        if step <= 0:
            return None
        decimals = len(step_str.split(".")[1]) if "." in step_str else 0
        result = (step, min_qty, decimals)
        self._lot_size_cache[symbol] = result
        return result

    def _round_qty(self, symbol: str, qty: float) -> tuple[float, str] | None:
        """Floor `qty` to the exchange's step size and format it as the exact
        string Bybit expects. Returns None (caller must reject the order) if
        lot-size data is unavailable or the floored qty is below the exchange
        minimum — sending an un-stepped raw float is what caused every live
        short to fail with 'Qty invalid' before this existed."""
        lot = self._lot_size(symbol)
        if lot is None:
            return None
        step, min_qty, decimals = lot
        stepped = math.floor(qty / step) * step
        if stepped < min_qty:
            return None
        return stepped, f"{stepped:.{decimals}f}"

    # ---------- private (auth-required) ----------

    def get_balance(self, asset: str = "USDT") -> float:
        if not self.api_key:
            return 0.0
        try:
            r = self._client.get_wallet_balance(accountType="UNIFIED", coin=asset)
        except Exception as exc:
            self.log.warn(f"[BYBIT] get_balance({asset}) exc: {exc}")
            return 0.0
        if r.get("retCode") != 0:
            return 0.0
        lst = (r.get("result") or {}).get("list") or []
        for acct in lst:
            for c in acct.get("coin") or []:
                if c.get("coin") == asset:
                    try:
                        # Bybit returns walletBalance (held) vs availableToWithdraw (free).
                        # For trading we care about free balance.
                        return float(c.get("availableToWithdraw") or c.get("walletBalance") or 0)
                    except (TypeError, ValueError):
                        return 0.0
        return 0.0

    def place_market_buy(self, symbol: str, quote_amount_usd: float) -> OrderResult:
        """Bybit spot market buy: qty is the QUOTE asset amount (USD) for spot Market Buy
        when marketUnit=quoteCoin. We use that so caller specifies $ to spend."""
        if not self.api_key:
            return OrderResult(ok=False, msg="no api credentials")
        try:
            r = self._client.place_order(
                category=self.category,
                symbol=symbol,
                side="Buy",
                orderType="Market",
                qty=str(round(quote_amount_usd, 4)),
                marketUnit="quoteCoin",   # spot only — interprets qty as USDT amount
            )
        except Exception as exc:
            return OrderResult(ok=False, msg=f"exc: {exc}")
        if r.get("retCode") != 0:
            return OrderResult(ok=False, msg=f"ret={r.get('retCode')}: {r.get('retMsg')}")
        order_id = (r.get("result") or {}).get("orderId")
        return OrderResult(ok=True, order_id=order_id,
                           quote_spent=quote_amount_usd,
                           msg="submitted")

    def place_market_sell(self, symbol: str, base_quantity: float) -> OrderResult:
        # Spot: sell base for USDT (Module A exit). Linear: Sell opens/increases
        # a short (Module D entry) in one-way mode. Same call shape works for
        # both — qty is base units in each. (No reduceOnly: D's sell OPENS.)
        if not self.api_key:
            return OrderResult(ok=False, msg="no api credentials")
        # Base-quantity orders must be stepped to the exchange's lot size —
        # a raw float (e.g. USD/price) is rejected outright ("Qty invalid").
        rounded = self._round_qty(symbol, base_quantity)
        if rounded is None:
            return OrderResult(ok=False,
                               msg=f"{symbol}: qty {base_quantity:.6f} below exchange "
                                   f"minimum or lot-size lookup failed")
        qty_val, qty_str = rounded
        try:
            r = self._client.place_order(
                category=self.category,
                symbol=symbol,
                side="Sell",
                orderType="Market",
                qty=qty_str,
            )
        except Exception as exc:
            return OrderResult(ok=False, msg=f"exc: {exc}")
        if r.get("retCode") != 0:
            return OrderResult(ok=False, msg=f"ret={r.get('retCode')}: {r.get('retMsg')}")
        order_id = (r.get("result") or {}).get("orderId")
        return OrderResult(ok=True, order_id=order_id,
                           filled_qty=qty_val,
                           msg="submitted")

    def place_market_buy_base(self, symbol: str, base_quantity: float,
                              reduce_only: bool = False) -> OrderResult:
        """Base-quantity market Buy. Used to COVER a linear short (reduce_only=
        True). qty is in base/contract units — never quoteCoin. Only valid for
        the linear category; spot buys go through place_market_buy (quote)."""
        if not self.api_key:
            return OrderResult(ok=False, msg="no api credentials")
        if self.category == "spot":
            return OrderResult(ok=False, msg="place_market_buy_base is perp-only; "
                                            "use place_market_buy for spot")
        # Covering an existing short: its stored quantity should already sit on
        # a step boundary (it was stepped when opened), but re-round defensively
        # against float drift from DB round-trips — flooring an exact multiple
        # is a no-op, so this is always safe.
        rounded = self._round_qty(symbol, base_quantity)
        if rounded is None:
            return OrderResult(ok=False,
                               msg=f"{symbol}: qty {base_quantity:.6f} below exchange "
                                   f"minimum or lot-size lookup failed")
        qty_val, qty_str = rounded
        try:
            r = self._client.place_order(
                category=self.category,
                symbol=symbol,
                side="Buy",
                orderType="Market",
                qty=qty_str,
                reduceOnly=reduce_only,
            )
        except Exception as exc:
            return OrderResult(ok=False, msg=f"exc: {exc}")
        if r.get("retCode") != 0:
            return OrderResult(ok=False, msg=f"ret={r.get('retCode')}: {r.get('retMsg')}")
        order_id = (r.get("result") or {}).get("orderId")
        return OrderResult(ok=True, order_id=order_id,
                           filled_qty=qty_val,
                           msg="submitted")

    # ---------- perpetual extras (used by Module C) ----------

    def list_linear_funding(self, min_abs_apr_pct: float = 50.0) -> list[FundingInfo]:
        """Scan all USDT-linear perp tickers and return those with absolute
        annualized funding > min_abs_apr_pct. Public endpoint, no auth.

        Bybit's get_tickers for linear includes fundingRate and nextFundingTime."""
        out: list[FundingInfo] = []
        try:
            r = self._client.get_tickers(category="linear")
        except Exception as exc:
            self.log.warn(f"[BYBIT] list_linear_funding exc: {exc}")
            return out
        if r.get("retCode") != 0:
            return out
        for t in (r.get("result") or {}).get("list") or []:
            try:
                rate = float(t.get("fundingRate") or 0)
                annual = _annualize_8h(rate)
                if abs(annual) < min_abs_apr_pct:
                    continue
                out.append(FundingInfo(
                    symbol=t.get("symbol") or "",
                    funding_rate=rate,
                    next_funding_ts=int(int(t.get("nextFundingTime") or 0) / 1000),
                    annualized_pct=annual,
                    mark_price=float(t.get("markPrice") or 0),
                    open_interest_usd=float(t.get("openInterestValue") or 0),
                ))
            except (TypeError, ValueError):
                continue
        return out

    def get_funding(self, symbol: str) -> FundingInfo | None:
        try:
            r = self._client.get_tickers(category="linear", symbol=symbol)
        except Exception:
            return None
        if r.get("retCode") != 0:
            return None
        lst = (r.get("result") or {}).get("list") or []
        if not lst:
            return None
        t = lst[0]
        try:
            rate = float(t.get("fundingRate") or 0)
            return FundingInfo(
                symbol=t.get("symbol") or symbol,
                funding_rate=rate,
                next_funding_ts=int(int(t.get("nextFundingTime") or 0) / 1000),
                annualized_pct=_annualize_8h(rate),
                mark_price=float(t.get("markPrice") or 0),
                open_interest_usd=float(t.get("openInterestValue") or 0),
            )
        except (TypeError, ValueError):
            return None

    def has_linear_symbol(self, symbol: str) -> bool:
        """Whether `symbol` is a tradeable linear (USDT-margined perp) on Bybit."""
        try:
            r = self._client.get_instruments_info(category="linear", symbol=symbol)
        except Exception:
            return False
        if r.get("retCode") != 0:
            return False
        return bool((r.get("result") or {}).get("list"))
