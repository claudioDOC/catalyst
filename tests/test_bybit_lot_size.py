"""Tests for Bybit lot-size (qtyStep) rounding on base-quantity orders.

Bug found live 2026-07-09: Module D's first two real short attempts (BONK,
ADA) both failed with "Qty invalid" (ErrCode 10001) — the bot sent a raw
float quantity (USD / price) that doesn't respect each contract's step size
(1000BONKUSDT requires multiples of 100; ADAUSDT requires whole numbers).
Every live short was DOA until this was fixed.

Run: .venv/bin/python -m tests.test_bybit_lot_size
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.exchanges.bybit import BybitExchange
from catalyst.log import Logger


def make_ex(qty_step: str, min_qty: str) -> BybitExchange:
    log = Logger(Path("/tmp/bybit_lot_test.log"))
    ex = BybitExchange(log=log, api_key="k", api_secret="s", category="linear")
    ex._client = MagicMock()
    ex._client.get_instruments_info.return_value = {
        "retCode": 0,
        "result": {"list": [{"lotSizeFilter": {"qtyStep": qty_step, "minOrderQty": min_qty}}]},
    }
    ex._client.place_order.return_value = {
        "retCode": 0, "result": {"orderId": "o1"},
    }
    return ex


def test_integer_step_floors_and_formats_no_decimals():
    """1000BONKUSDT-style: qtyStep=100 -> whole hundreds, no decimal point."""
    ex = make_ex("100", "100")
    r = ex.place_market_sell("1000BONKUSDT", 6250.7)
    assert r.ok
    sent_qty = ex._client.place_order.call_args.kwargs["qty"]
    assert sent_qty == "6200", f"expected floored '6200', got {sent_qty!r}"
    assert r.filled_qty == 6200.0
    print("OK: qtyStep=100 floors 6250.7 -> '6200' (no decimals)")


def test_whole_number_step_rejects_fractional_but_formats_clean():
    """ADAUSDT-style: qtyStep=1 -> whole ADA, no decimal point."""
    ex = make_ex("1", "1")
    r = ex.place_market_buy_base("ADAUSDT", 41.67, reduce_only=True)
    assert r.ok
    sent_qty = ex._client.place_order.call_args.kwargs["qty"]
    assert sent_qty == "41", f"expected '41', got {sent_qty!r}"
    assert ex._client.place_order.call_args.kwargs["reduceOnly"] is True
    assert r.filled_qty == 41.0
    print("OK: qtyStep=1 floors 41.67 -> '41' (reduceOnly preserved)")


def test_decimal_step_preserves_precision():
    """A finer-grained contract: qtyStep=0.001 -> 3 decimals, never '6.0'."""
    ex = make_ex("0.001", "0.001")
    r = ex.place_market_sell("BTCUSDT", 0.15789)
    assert r.ok
    sent_qty = ex._client.place_order.call_args.kwargs["qty"]
    assert sent_qty == "0.157", f"expected '0.157', got {sent_qty!r}"
    print("OK: qtyStep=0.001 floors 0.15789 -> '0.157'")


def test_spot_uses_base_precision_not_qty_step():
    """SPOT instruments report NO qtyStep at all — only basePrecision (same
    role: smallest base-asset increment). Missing this fallback made every
    spot sell fail closed ('lot-size lookup failed') — caught live on
    Module A's first-ever real exit (DATAUSDT, trade 110, 2026-07-09)."""
    log = Logger(Path("/tmp/bybit_lot_test.log"))
    ex = BybitExchange(log=log, api_key="k", api_secret="s", category="spot")
    ex._client = MagicMock()
    ex._client.get_instruments_info.return_value = {
        "retCode": 0,
        "result": {"list": [{"lotSizeFilter": {
            "basePrecision": "0.1", "minOrderQty": "0.1", "minOrderAmt": "5",
        }}]},
    }
    ex._client.place_order.return_value = {"retCode": 0, "result": {"orderId": "o1"}}
    r = ex.place_market_sell("DATAUSDT", 28.345070)
    assert r.ok, "spot sell must succeed via basePrecision fallback"
    sent_qty = ex._client.place_order.call_args.kwargs["qty"]
    assert sent_qty == "28.3", f"expected '28.3', got {sent_qty!r}"
    print("OK: spot lotSizeFilter (basePrecision, no qtyStep) rounds correctly")


def test_below_min_qty_rejected_before_hitting_the_exchange():
    """A qty that floors below the exchange minimum must fail CLEANLY, not
    get sent as a near-zero order."""
    ex = make_ex("100", "100")
    r = ex.place_market_sell("1000BONKUSDT", 50.0)   # floors to 0, below min 100
    assert not r.ok
    assert ex._client.place_order.call_count == 0, "must not hit the exchange with an invalid qty"
    print("OK: qty below exchange minimum rejected before ever calling place_order")


def test_lot_size_lookup_failure_fails_closed():
    """If the exchange can't tell us the lot size, we must NOT guess and send
    the raw float anyway — that's the exact bug this fixes."""
    log = Logger(Path("/tmp/bybit_lot_test.log"))
    ex = BybitExchange(log=log, api_key="k", api_secret="s", category="linear")
    ex._client = MagicMock()
    ex._client.get_instruments_info.return_value = {"retCode": 10001, "result": {}}
    r = ex.place_market_sell("WEIRDUSDT", 123.456)
    assert not r.ok
    assert ex._client.place_order.call_count == 0
    print("OK: lot-size lookup failure fails closed (no guessed raw-float order)")


def test_lot_size_cached_after_first_lookup():
    """Don't hammer instruments-info on every order for the same symbol."""
    ex = make_ex("1", "1")
    ex.place_market_sell("ADAUSDT", 10.0)
    ex.place_market_sell("ADAUSDT", 20.0)
    assert ex._client.get_instruments_info.call_count == 1
    print("OK: lot-size cached after first lookup, not refetched per order")


if __name__ == "__main__":
    test_integer_step_floors_and_formats_no_decimals()
    test_whole_number_step_rejects_fractional_but_formats_clean()
    test_decimal_step_preserves_precision()
    test_spot_uses_base_precision_not_qty_step()
    test_below_min_qty_rejected_before_hitting_the_exchange()
    test_lot_size_lookup_failure_fails_closed()
    test_lot_size_cached_after_first_lookup()
    print("\nALL BYBIT LOT-SIZE TESTS PASSED")
