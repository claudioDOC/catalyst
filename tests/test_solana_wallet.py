"""SolanaWallet tests — fake RPC + fake PumpPortal, no network.

Run: .venv/bin/python -m tests.test_solana_wallet
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.system_program import transfer
from solders.transaction import VersionedTransaction

from catalyst.log import Logger
from catalyst.solana_wallet import SolanaWallet, LAMPORTS

KP = Keypair()


def _dummy_tx_bytes() -> bytes:
    """A structurally valid tx whose fee payer is our test keypair, so the
    wallet's re-sign path works exactly like on a real PumpPortal response."""
    ix = transfer({"from_pubkey": KP.pubkey(), "to_pubkey": KP.pubkey(), "lamports": 1})
    msg = MessageV0.try_compile(KP.pubkey(), [ix], [], Hash.default())
    return bytes(VersionedTransaction(msg, [KP]))


class _Resp:
    def __init__(self, status_code=200, json_body=None, content=b""):
        self.status_code = status_code
        self._json = json_body
        self.content = content
        self.text = str(json_body)[:200]

    def json(self):
        return self._json


class FakeNet:
    """Routes wallet HTTP: pumpportal POSTs return tx bytes; RPC methods are
    scripted. Balances step through a list so pre/post deltas are exercised."""

    def __init__(self):
        self.sol_balances = [1.0, 0.9]        # pre, post (SOL)
        self.token_balances = [0.0, 5000.0]   # pre, post (ui tokens)
        self._sol_i = 0
        self._tok_i = 0
        self.confirm_status = "confirmed"
        self.confirm_err = None
        self.pumpportal_status = 200
        self.sent: list[dict] = []
        # Failure injection for the RPC-lag regression tests
        self.fail_sends = 0            # next N sendTransaction calls error out
        self.fail_first_rpc_sends = False  # primary RPC (publicnode) rejects sends
        self.send_params: list[dict] = []
        self.pumpportal_calls = 0
        self.token_accounts: list[tuple[str, float]] = []       # classic SPL
        self.token_accounts_2022: list[tuple[str, float]] = []  # Token-2022

    def post(self, url, json=None, **kw):
        if "pumpportal" in url:
            if self.pumpportal_status != 200:
                return _Resp(self.pumpportal_status, json_body={"err": "x"})
            self.sent.append(json)
            self.pumpportal_calls += 1
            return _Resp(200, content=_dummy_tx_bytes())
        method = json["method"]
        if method == "getBalance":
            v = self.sol_balances[min(self._sol_i, len(self.sol_balances) - 1)]
            self._sol_i += 1
            return _Resp(200, {"jsonrpc": "2.0", "result": {"value": int(v * LAMPORTS)}})
        if method == "getTokenAccountsByOwner":
            pid = (json["params"][1] or {}).get("programId")
            if pid:
                accounts = (self.token_accounts_2022 if pid.startswith("Tokenz")
                            else self.token_accounts)
                return _Resp(200, {"jsonrpc": "2.0", "result": {"value": [
                    {"account": {"data": {"parsed": {"info": {
                        "mint": mint, "tokenAmount": {"uiAmount": amt}}}}}}
                    for mint, amt in accounts
                ]}})
            v = self.token_balances[min(self._tok_i, len(self.token_balances) - 1)]
            self._tok_i += 1
            return _Resp(200, {"jsonrpc": "2.0", "result": {"value": [
                {"account": {"data": {"parsed": {"info": {"tokenAmount": {"uiAmount": v}}}}}}
            ]}})
        if method == "sendTransaction":
            self.send_params.append(json["params"][1])
            if self.fail_sends > 0:
                self.fail_sends -= 1
                return _Resp(200, {"jsonrpc": "2.0",
                                   "error": {"code": -32002, "message": "Blockhash not found"}})
            if self.fail_first_rpc_sends and "publicnode" in url:
                return _Resp(200, {"jsonrpc": "2.0",
                                   "error": {"code": -32002, "message": "node behind"}})
            return _Resp(200, {"jsonrpc": "2.0", "result": "5igNature1111"})
        if method == "getSignatureStatuses":
            return _Resp(200, {"jsonrpc": "2.0", "result": {"value": [
                {"confirmationStatus": self.confirm_status, "err": self.confirm_err}
            ]}})
        return _Resp(500, {})


def _wallet(net: FakeNet) -> SolanaWallet:
    td = Path(tempfile.mkdtemp())
    w = SolanaWallet(str(KP), Logger(td / "log"))
    w._client = net
    return w


def test_buy_measures_fill_from_chain():
    net = FakeNet()
    w = _wallet(net)
    res = w.buy("MintXYZ", sol_amount=0.1, slippage_pct=12.0)
    assert res.ok, res.msg
    assert res.tokens_delta == 5000.0          # measured, not assumed
    assert abs(res.sol_delta - (-0.1)) < 1e-9  # spent incl. fees
    p = net.sent[0]
    assert p["action"] == "buy" and p["denominatedInSol"] == "true"
    assert p["amount"] == 0.1 and p["slippage"] == 12.0 and p["pool"] == "auto"
    print("OK: buy signs pumpportal tx, fill measured from balance deltas")


def test_sell_always_100_percent():
    net = FakeNet()
    net.sol_balances = [0.5, 0.62]
    net.token_balances = [5000.0, 0.0]
    w = _wallet(net)
    res = w.sell_all("MintXYZ")
    assert res.ok
    assert abs(res.sol_delta - 0.12) < 1e-9
    p = net.sent[0]
    assert p["action"] == "sell" and p["amount"] == "100%" \
        and p["denominatedInSol"] == "false"
    print("OK: sell uses amount=100% (immune to fee-shaved balances)")


def test_onchain_error_fails_closed():
    net = FakeNet()
    net.confirm_err = {"InstructionError": [0, "Custom"]}
    w = _wallet(net)
    res = w.buy("MintXYZ", 0.1)
    assert not res.ok and "unconfirmed" in res.msg or not res.ok
    print("OK: on-chain tx error -> ok=False (caller books nothing)")


def test_zero_tokens_received_is_failure():
    net = FakeNet()
    net.token_balances = [100.0, 100.0]  # nothing arrived
    w = _wallet(net)
    res = w.buy("MintXYZ", 0.1)
    assert not res.ok and "zero tokens" in res.msg
    print("OK: confirmed-but-empty buy is a failure, not a fill")


def test_pumpportal_down_fails_closed():
    net = FakeNet()
    net.pumpportal_status = 503
    w = _wallet(net)
    res = w.buy("MintXYZ", 0.1)
    assert not res.ok and "pumpportal" in res.msg
    print("OK: pumpportal outage -> ok=False")


# ---------- deposit-history tracking (dashboard "eingezahlt" figure) ----------

OTHER = Keypair()


class DepositNet(FakeNet):
    """Scripts getSignaturesForAddress/getTransaction for deposit-history tests."""
    def __init__(self):
        super().__init__()
        self.history: list[dict] = []  # oldest first as authored; served newest-first

    def add_incoming(self, sig: str, sol_amount: float, from_external: bool = True):
        """External sender pays their own fee; both accounts appear in the tx
        (real Solana tx shape) so our wallet's balance delta is at index 1."""
        self.history.append({
            "signature": sig, "err": None,
            "account_keys": [str(OTHER.pubkey()), str(KP.pubkey())],
            "pre": [5_000_000, 0], "post": [4_995_000, int(sol_amount * LAMPORTS)],
        })

    def add_own_trade(self, sig: str, sol_delta: float):
        """Our own PumpPortal buy/sell: we ARE the fee payer (accountKeys[0])."""
        self.history.append({
            "signature": sig, "err": None,
            "account_keys": [str(KP.pubkey())],
            "pre": [1_000_000_000], "post": [1_000_000_000 + int(sol_delta * LAMPORTS)],
        })

    def post(self, url, json=None, **kw):
        if json and json.get("method") == "getSignaturesForAddress":
            until = json["params"][1].get("until")
            newest_first = list(reversed(self.history))
            if until:
                idx = next((i for i, h in enumerate(newest_first)
                           if h["signature"] == until), len(newest_first))
                newest_first = newest_first[:idx]
            return _Resp(200, {"jsonrpc": "2.0", "result": [
                {"signature": h["signature"], "err": h["err"]} for h in newest_first]})
        if json and json.get("method") == "getTransaction":
            sig = json["params"][0]
            h = next(x for x in self.history if x["signature"] == sig)
            return _Resp(200, {"jsonrpc": "2.0", "result": {
                "meta": {"preBalances": h["pre"], "postBalances": h["post"]},
                "transaction": {"message": {"accountKeys": h["account_keys"]}},
            }})
        return super().post(url, json=json, **kw)


def _wallet_kp(net) -> SolanaWallet:
    td = Path(tempfile.mkdtemp())
    w = SolanaWallet(str(KP), Logger(td / "log"))
    w._client = net
    return w


def test_all_token_balances_lists_positive_holdings():
    net = FakeNet()
    net.token_accounts = [("MintA", 5000.0), ("MintB", 0.0), ("MintA", 12.5)]
    # pump.fun-era mints live under Token-2022 — regression for the invisible
    # first live position (soljak, 2026-07-19)
    net.token_accounts_2022 = [("Mint2022", 104434.2)]
    w = _wallet(net)
    got = w.all_token_balances()
    assert got == {"MintA": 5012.5, "Mint2022": 104434.2}, got
    print("OK: all_token_balances covers classic SPL AND Token-2022, drops empties")


def test_buy_implausible_spend_books_expected_cost():
    """Regression (first live buy): node lag made the measured SOL spend ~0 —
    a $0 cost basis must never be booked; fall back to expected cost."""
    net = FakeNet()
    net.sol_balances = [1.0, 1.0]          # post == pre: measurement raced
    net.token_balances = [0.0, 5000.0]     # tokens did arrive
    w = _wallet(net)
    res = w.buy("MintXYZ", 0.1, priority_fee_sol=0.0003)
    assert res.ok
    expected = 0.1 + 0.0003 + 0.00204
    assert abs(-res.sol_delta - expected) < 1e-9, \
        f"must book expected cost {expected}, got {-res.sol_delta}"
    assert "estimated" in res.msg
    print("OK: implausible measured spend falls back to expected cost basis")


def test_deposits_sums_external_incoming_only():
    net = DepositNet()
    net.add_incoming("sigA", 1.0, from_external=True)
    net.add_own_trade("sigB", -0.05)   # our own buy: we're fee payer, must NOT count
    w = _wallet_kp(net)
    cache = Path(tempfile.mkdtemp()) / "deposits.json"
    total = w.deposits_total_sol(cache)
    assert total == 1.0, f"expected 1.0 (own trade excluded), got {total}"
    print("OK: deposits_total_sol counts external inflow, ignores own trades")


def test_send_failure_rebuilds_fresh_tx_once():
    """BlockhashNotFound regression (2026-07-18): if every RPC rejects the
    send, the wallet must fetch a FRESH tx from PumpPortal (new blockhash)
    and try once more — not lose the entry."""
    net = FakeNet()
    w = _wallet(net)
    # Fail the ENTIRE first send round (every fallback RPC too) so only the
    # rebuild path can recover.
    net.fail_sends = len(w.rpc_urls)
    res = w.buy("MintXYZ", 0.1)
    assert res.ok, f"rebuild retry must recover the entry: {res.msg}"
    assert net.pumpportal_calls == 2, "must rebuild the tx via PumpPortal exactly once"
    print("OK: failed send rebuilds a fresh tx and recovers")


def test_send_uses_skip_preflight_and_rpc_fallback():
    """The lagging-node failure mode: primary RPC errors, fallback succeeds —
    and sends must skip preflight simulation (the source of the lag bug)."""
    net = FakeNet()
    net.fail_first_rpc_sends = True
    w = _wallet(net)
    # Wallet must carry at least 2 RPCs (defaults auto-appended)
    assert len(w.rpc_urls) >= 2, f"expected fallback RPCs, got {w.rpc_urls}"
    res = w.buy("MintXYZ", 0.1)
    assert res.ok, f"fallback RPC must recover the send: {res.msg}"
    assert net.send_params[0]["skipPreflight"] is True
    print("OK: sends skip preflight and fail over to the fallback RPC")


def test_concurrent_trades_serialize():
    """Fills are measured via pre/post balance snapshots — two trades running
    concurrently would pollute each other's SOL deltas. The trade lock must
    force strict serialization: all RPC calls of trade 1 complete before any
    call of trade 2 starts."""
    import threading
    import time as _t

    net = FakeNet()
    net.sol_balances = [1.0, 0.9, 0.9, 0.8]      # two buys' pre/post
    net.token_balances = [0.0, 5000.0, 0.0, 5000.0]
    call_log = []
    orig_post = net.post

    def slow_post(url, json=None, **kw):
        call_log.append(threading.current_thread().name)
        _t.sleep(0.01)
        return orig_post(url, json=json, **kw)

    net.post = slow_post
    w = _wallet(net)
    results = {}

    def run(tag, mint):
        results[tag] = w.buy(mint, 0.1)

    t1 = threading.Thread(target=run, args=("a", "MintA"), name="trade-a")
    t2 = threading.Thread(target=run, args=("b", "MintB"), name="trade-b")
    t1.start(); t2.start(); t1.join(); t2.join()
    assert results["a"].ok and results["b"].ok
    # Strict serialization: once the second trade's thread appears in the log,
    # the first thread must never appear again (no interleaving).
    first_thread = call_log[0]
    switched = False
    for name in call_log:
        if name != first_thread:
            switched = True
        elif switched:
            raise AssertionError(f"interleaved trade execution: {call_log}")
    print("OK: concurrent buy/sell serialize under the trade lock")


def test_deposits_incremental_cache_avoids_reprocessing():
    net = DepositNet()
    net.add_incoming("sigA", 1.0, from_external=True)
    w = _wallet_kp(net)
    cache = Path(tempfile.mkdtemp()) / "deposits.json"
    first = w.deposits_total_sol(cache)
    assert first == 1.0
    # A second deposit arrives later; incremental call must add just the delta.
    net.add_incoming("sigC", 0.5, from_external=True)
    second = w.deposits_total_sol(cache)
    assert second == 1.5, f"expected 1.5 after incremental update, got {second}"
    cached = json.loads(cache.read_text())
    assert cached["last_sig"] == "sigC"
    print("OK: incremental deposit scan advances the cache instead of re-summing history")


if __name__ == "__main__":
    test_buy_measures_fill_from_chain()
    test_sell_always_100_percent()
    test_onchain_error_fails_closed()
    test_zero_tokens_received_is_failure()
    test_pumpportal_down_fails_closed()
    test_all_token_balances_lists_positive_holdings()
    test_buy_implausible_spend_books_expected_cost()
    test_deposits_sums_external_incoming_only()
    test_send_failure_rebuilds_fresh_tx_once()
    test_send_uses_skip_preflight_and_rpc_fallback()
    test_concurrent_trades_serialize()
    test_deposits_incremental_cache_avoids_reprocessing()
    print("\nALL SOLANA WALLET TESTS PASSED")
