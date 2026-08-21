from __future__ import annotations

from .exchanges.base import ExchangeBase, OrderResult
from .log import Logger


class Executor:
    """Decides shadow vs live, runs the order. In shadow mode it walks the real
    order book to compute an honest VWAP fill — same lesson learned the hard way
    on the polymarket bot, where dry-run lied and live got destroyed.

    Note: shadow fills are still optimistic vs live because:
      1. Our own order's market impact isn't modeled (book unchanged)
      2. Race with faster bots not modeled (we always 'win' the level)
    But it's much closer to live than a constant-slippage model."""

    def __init__(self, exchange: ExchangeBase, log: Logger, mode: str = "shadow") -> None:
        if mode not in ("shadow", "live"):
            raise ValueError(f"mode must be 'shadow' or 'live', got {mode!r}")
        self.exchange = exchange
        self.log = log
        self.mode = mode

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    # ---------- buys ----------

    def market_buy_quote(self, symbol: str, quote_amount_usd: float,
                        force_live: bool | None = None) -> OrderResult:
        """Buy at market, spending up to `quote_amount_usd` of USDT.
        Returns OrderResult with avg_price, filled_qty, quote_spent populated.

        `force_live`: for CLOSING an existing position, pass the trade's own
        recorded mode (tr["mode"] == "live") instead of relying on this
        Executor's current mode. A position must execute for real or in
        shadow according to how it was OPENED, never according to whatever
        the bot's mode happens to be at exit time — the bot can be restarted
        or re-armed between open and close. Leave None when OPENING a new
        position (that correctly follows the bot's current mode)."""
        live = self.is_live if force_live is None else force_live
        ob = self.exchange.get_orderbook(symbol, depth=50)
        if ob is None or not ob.asks:
            return OrderResult(ok=False, msg=f"{symbol}: no orderbook / empty asks")
        vwap, qty = ob.vwap_buy(quote_amount_usd)
        if vwap is None:
            return OrderResult(ok=False,
                               msg=f"{symbol}: insufficient ask depth for ${quote_amount_usd:.2f}")
        if live:
            r = self.exchange.place_market_buy(symbol, quote_amount_usd)
            if not r.ok:
                return r
            # Live fill stats come from the exchange's response; we'll fetch them
            # in a later poll if needed. For now use simulated VWAP as best estimate.
            r.avg_price = vwap
            r.filled_qty = qty
            r.quote_spent = quote_amount_usd
            self.log.trade(
                f"[LIVE-BUY] {symbol} ${quote_amount_usd:.2f} -> {qty:.6f} @ ~{vwap:.6f} "
                f"(order_id={r.order_id})"
            )
            return r
        # shadow
        self.log.trade(
            f"[SHADOW-BUY] {symbol} ${quote_amount_usd:.2f} -> {qty:.6f} @ {vwap:.6f} "
            f"(book-walk VWAP)"
        )
        return OrderResult(ok=True, order_id=None, filled_qty=qty, avg_price=vwap,
                           quote_spent=quote_amount_usd, msg="shadow_fill")

    def market_buy_base(self, symbol: str, base_quantity: float,
                        force_live: bool | None = None) -> OrderResult:
        """Buy a fixed `base_quantity` at market (covering a short). Returns
        avg_price and quote_spent (the cover cost). See `force_live` note on
        market_buy_quote — always pass the trade's own mode when closing."""
        live = self.is_live if force_live is None else force_live
        ob = self.exchange.get_orderbook(symbol, depth=50)
        if ob is None or not ob.asks:
            return OrderResult(ok=False, msg=f"{symbol}: no orderbook / empty asks")
        vwap, cost = ob.vwap_buy_base(base_quantity)
        if vwap is None:
            return OrderResult(ok=False,
                               msg=f"{symbol}: insufficient ask depth for {base_quantity:.6f}")
        if live:
            # Covering a perp short = a base-quantity Buy with reduceOnly, NOT a
            # quote-denominated spot buy. Using place_market_buy (marketUnit=
            # quoteCoin) here would be a category error on linear.
            r = self.exchange.place_market_buy_base(symbol, base_quantity, reduce_only=True)
            if not r.ok:
                return r
            r.avg_price = vwap
            # Keep r.filled_qty as the EXCHANGE reported it (rounded to lot
            # size) — overwriting with the raw requested base_quantity here
            # was the bug: it silently discarded the lot-size rounding done in
            # place_market_buy_base, so trade records would show a quantity
            # that was never actually filled.
            r.quote_spent = cost
            self.log.trade(
                f"[LIVE-COVER] {symbol} {base_quantity:.6f} -> ${cost:.2f} @ ~{vwap:.6f}"
            )
            return r
        self.log.trade(
            f"[SHADOW-COVER] {symbol} {base_quantity:.6f} -> ${cost:.2f} @ {vwap:.6f}"
        )
        return OrderResult(ok=True, order_id=None, filled_qty=base_quantity,
                           avg_price=vwap, quote_spent=cost, msg="shadow_fill")

    # ---------- sells ----------

    def market_sell_base(self, symbol: str, base_quantity: float,
                        force_live: bool | None = None) -> OrderResult:
        """Sell `base_quantity` units at market. Returns avg_price and quote_received.
        See `force_live` note on market_buy_quote — always pass the trade's own
        mode when closing (Module A exits); OPENING a short (Module D entry)
        correctly leaves this None to follow the bot's current mode."""
        live = self.is_live if force_live is None else force_live
        ob = self.exchange.get_orderbook(symbol, depth=50)
        if ob is None or not ob.bids:
            return OrderResult(ok=False, msg=f"{symbol}: no orderbook / empty bids")
        vwap, quote = ob.vwap_sell(base_quantity)
        if vwap is None:
            return OrderResult(ok=False,
                               msg=f"{symbol}: insufficient bid depth for {base_quantity:.6f}")
        if live:
            r = self.exchange.place_market_sell(symbol, base_quantity)
            if not r.ok:
                return r
            r.avg_price = vwap
            # See market_buy_base note above — keep the exchange-reported,
            # lot-size-rounded filled_qty; don't overwrite with the raw ask.
            r.quote_spent = quote
            self.log.trade(
                f"[LIVE-SELL] {symbol} {base_quantity:.6f} -> ${quote:.2f} @ ~{vwap:.6f}"
            )
            return r
        # shadow
        self.log.trade(
            f"[SHADOW-SELL] {symbol} {base_quantity:.6f} -> ${quote:.2f} @ {vwap:.6f}"
        )
        return OrderResult(ok=True, order_id=None, filled_qty=base_quantity,
                           avg_price=vwap, quote_spent=quote, msg="shadow_fill")
