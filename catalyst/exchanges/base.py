from __future__ import annotations

import abc
from dataclasses import dataclass, field


@dataclass
class Ticker:
    symbol: str
    last_price: float
    bid: float | None
    ask: float | None
    volume_24h: float = 0.0
    # 24h-ago reference price (Bybit prevPrice24h). 0.0 = unknown; consumers
    # must guard. Used by Module D's move-spent gate.
    prev_price_24h: float = 0.0


@dataclass
class Orderbook:
    """Order book snapshot. `asks` and `bids` are lists of (price, size) tuples,
    asks sorted ascending, bids descending. Both in *base unit* size."""
    symbol: str
    asks: list[tuple[float, float]] = field(default_factory=list)
    bids: list[tuple[float, float]] = field(default_factory=list)

    def best_ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None

    def best_bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    def vwap_buy(self, quote_amount_usd: float) -> tuple[float | None, float]:
        """Walk the ask side to consume `quote_amount_usd` worth. Returns
        (vwap_price, base_quantity_filled). vwap_price is None if not enough depth."""
        if not self.asks or quote_amount_usd <= 0:
            return None, 0.0
        remaining_usd = quote_amount_usd
        base_filled = 0.0
        cost = 0.0
        for px, sz in self.asks:
            level_value = px * sz
            if level_value >= remaining_usd:
                take_base = remaining_usd / px
                base_filled += take_base
                cost += take_base * px
                remaining_usd = 0
                break
            cost += level_value
            base_filled += sz
            remaining_usd -= level_value
        if remaining_usd > 0.001:
            return None, base_filled   # not enough depth in this book to fill notional
        return cost / base_filled if base_filled > 0 else None, base_filled

    def vwap_buy_base(self, base_quantity: float) -> tuple[float | None, float]:
        """Walk the ask side to buy a fixed `base_quantity` (covering a short).
        Returns (vwap_price, quote_cost_usd). vwap_price is None if not enough depth."""
        if not self.asks or base_quantity <= 0:
            return None, 0.0
        remaining = base_quantity
        cost = 0.0
        for px, sz in self.asks:
            take = min(remaining, sz)
            cost += take * px
            remaining -= take
            if remaining <= 1e-9:
                break
        if remaining > 1e-6:
            return None, cost   # not enough depth
        return cost / base_quantity if base_quantity > 0 else None, cost

    def vwap_sell(self, base_quantity: float) -> tuple[float | None, float]:
        """Walk the bid side to sell `base_quantity` units. Returns
        (vwap_price, quote_received_usd)."""
        if not self.bids or base_quantity <= 0:
            return None, 0.0
        remaining = base_quantity
        quote = 0.0
        for px, sz in self.bids:
            take = min(remaining, sz)
            quote += take * px
            remaining -= take
            if remaining <= 1e-9:
                break
        if remaining > 1e-6:
            return None, quote   # not enough depth
        return quote / base_quantity if base_quantity > 0 else None, quote


@dataclass
class OrderResult:
    ok: bool
    order_id: str | None = None      # exchange's order id (None in shadow mode)
    filled_qty: float = 0.0           # base units actually filled
    avg_price: float = 0.0
    quote_spent: float = 0.0          # USD-equivalent spent (cost)
    msg: str = ""                     # human-readable status / error


class ExchangeBase(abc.ABC):
    """Read-only and order-placing operations. Implementations talk to a real
    exchange API. Shadow-mode execution lives elsewhere (executor.py) and uses
    *real* read methods + simulated order placement."""

    name: str = "abstract"

    @abc.abstractmethod
    def get_ticker(self, symbol: str) -> Ticker | None: ...

    @abc.abstractmethod
    def get_orderbook(self, symbol: str, depth: int = 50) -> Orderbook | None: ...

    @abc.abstractmethod
    def has_symbol(self, symbol: str) -> bool: ...

    @abc.abstractmethod
    def place_market_buy(self, symbol: str, quote_amount_usd: float) -> OrderResult: ...

    @abc.abstractmethod
    def place_market_sell(self, symbol: str, base_quantity: float) -> OrderResult: ...

    def place_market_buy_base(self, symbol: str, base_quantity: float,
                              reduce_only: bool = False) -> OrderResult:
        """Buy a fixed base quantity (perp-short cover). Not abstract: only the
        perp-using path needs it, and shadow never calls it. Concrete exchanges
        that support perps override this."""
        raise NotImplementedError(f"{self.name} does not implement place_market_buy_base")

    @abc.abstractmethod
    def get_balance(self, asset: str = "USDT") -> float: ...
