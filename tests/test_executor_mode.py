"""Tests for Executor's force_live override — the fix for a real bug found
2026-07-08: a position must execute (open AND close) according to the mode
it was OPENED under, never according to the bot's CURRENT mode. Without
this, restarting the bot into live while a shadow position is still open
sends real close orders for a position that was never real (harmless but
broken); restarting back into shadow while a REAL position is open would be
far worse — it would silently mark a real position "closed" in the DB
without ever sending the real order, orphaning live exposure on the exchange.

Run: .venv/bin/python -m tests.test_executor_mode
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.exchanges.base import ExchangeBase, Orderbook, OrderResult, Ticker
from catalyst.executor import Executor
from catalyst.log import Logger


class FakeExchange(ExchangeBase):
    name = "fake"

    def __init__(self) -> None:
        self.real_order_calls = 0

    def get_ticker(self, symbol: str) -> Ticker | None:
        return Ticker(symbol=symbol, last_price=1.0, bid=0.999, ask=1.001)

    def get_orderbook(self, symbol: str, depth: int = 50) -> Orderbook | None:
        asks = [(1.001 + 0.001 * i, 100000.0) for i in range(5)]
        bids = [(0.999 - 0.001 * i, 100000.0) for i in range(5)]
        return Orderbook(symbol=symbol, asks=asks, bids=bids)

    def has_symbol(self, symbol: str) -> bool:
        return True

    def place_market_buy(self, symbol: str, quote_amount_usd: float) -> OrderResult:
        self.real_order_calls += 1
        return OrderResult(ok=True, order_id="real1", quote_spent=quote_amount_usd)

    def place_market_sell(self, symbol: str, base_quantity: float) -> OrderResult:
        self.real_order_calls += 1
        return OrderResult(ok=True, order_id="real2", filled_qty=base_quantity)

    def place_market_buy_base(self, symbol: str, base_quantity: float,
                              reduce_only: bool = False) -> OrderResult:
        self.real_order_calls += 1
        return OrderResult(ok=True, order_id="real3", filled_qty=base_quantity)

    def get_balance(self, asset: str = "USDT") -> float:
        return 1000.0


def test_shadow_trade_closes_in_shadow_even_when_bot_now_live():
    """The bug as observed: bot restarted into live, but an old SHADOW
    position hits its exit condition. force_live=False must keep it shadow —
    no real order, regardless of the executor's own (now-live) construction."""
    log = Logger(Path("/tmp/exec_mode_test.log"))
    ex = FakeExchange()
    executor = Executor(exchange=ex, log=log, mode="live")   # bot is NOW live
    r = executor.market_buy_base("XUSDT", 100.0, force_live=False)  # trade was shadow
    assert r.ok and r.msg == "shadow_fill"
    assert ex.real_order_calls == 0, "a shadow-origin position must never send a real order"
    print("OK: shadow-origin position closes in shadow even though the bot is now live")


def test_live_trade_closes_live_even_if_bot_reverted_to_shadow():
    """The dangerous direction: bot reverted to shadow, but a REAL position is
    still open. force_live=True must still send the real order — silently
    'shadow closing' it would orphan real exposure on the exchange."""
    log = Logger(Path("/tmp/exec_mode_test.log"))
    ex = FakeExchange()
    executor = Executor(exchange=ex, log=log, mode="shadow")   # bot is NOW shadow
    r = executor.market_sell_base("XUSDT", 100.0, force_live=True)  # trade was live
    assert r.ok and r.order_id == "real2"
    assert ex.real_order_calls == 1, "a live-origin position must always really close"
    print("OK: live-origin position force-closes for real even though the bot reverted to shadow")


def test_force_live_none_preserves_open_behavior():
    """Opening a NEW position (force_live=None, the default) must still just
    follow the executor's current mode — this is the correct, unchanged path."""
    log = Logger(Path("/tmp/exec_mode_test.log"))
    ex_live = FakeExchange()
    live_executor = Executor(exchange=ex_live, log=log, mode="live")
    r = live_executor.market_buy_quote("XUSDT", 50.0)
    assert r.ok and ex_live.real_order_calls == 1

    ex_shadow = FakeExchange()
    shadow_executor = Executor(exchange=ex_shadow, log=log, mode="shadow")
    r2 = shadow_executor.market_buy_quote("XUSDT", 50.0)
    assert r2.ok and r2.msg == "shadow_fill" and ex_shadow.real_order_calls == 0
    print("OK: opening a new position still follows the bot's current mode (unaffected)")


if __name__ == "__main__":
    test_shadow_trade_closes_in_shadow_even_when_bot_now_live()
    test_live_trade_closes_live_even_if_bot_reverted_to_shadow()
    test_force_live_none_preserves_open_behavior()
    print("\nALL EXECUTOR-MODE TESTS PASSED")
