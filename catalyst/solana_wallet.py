"""Solana wallet + PumpPortal execution for Module B live trading (2026-07-15).

Design constraints, in order:
  1. Keys never leave the box — PumpPortal's *local* endpoint returns an
     UNSIGNED transaction; we sign with solders locally and submit straight
     to the Solana RPC. (Their "Lightning" API wants the key server-side —
     never use it.)
  2. Fail closed, never guess: any RPC/HTTP/parse failure returns ok=False
     and the caller keeps the position open / doesn't record a fill.
  3. Fills are measured, not assumed: PumpPortal returns no fill info, so
     token/SOL deltas are read from the chain (pre/post balances after
     confirmation). Sells always use amount="100%" so exits can never fail
     on quantity precision (the Bybit fee-on-buy lesson, c97734d).

Reachability verified from this VPS 2026-07-15: pumpportal.fun answers,
api.mainnet-beta.solana.com healthy. No geoblock (unlike Binance/Polymarket).

Run standalone as the Module-B live preflight:
    .venv/bin/python -m catalyst.solana_wallet
prints wallet address, SOL balance, RPC + PumpPortal health — read-only.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

from .log import Logger

PUMPPORTAL_URL = "https://pumpportal.fun/api/trade-local"
# Primary + fallback RPCs. 2026-07-18: ALL live buys had failed with
# BlockhashNotFound — api.mainnet-beta.solana.com lags the cluster tip
# (measured 31 slots ≈ 12s behind publicnode from this VPS), so it rejected
# every PumpPortal-built tx in preflight simulation. publicnode (keyless)
# is better-synced and is now first; mainnet-beta stays as fallback.
DEFAULT_RPC = "https://solana-rpc.publicnode.com,https://api.mainnet-beta.solana.com"
LAMPORTS = 1_000_000_000


@dataclass
class TradeResult:
    ok: bool
    signature: str = ""
    sol_delta: float = 0.0      # SOL received (sell) / spent incl. fees (buy)
    tokens_delta: float = 0.0   # tokens received (buy) / sold (sell), ui units
    msg: str = ""


class SolanaWallet:
    def __init__(self, private_key_b58: str, log: Logger,
                 rpc_url: str = DEFAULT_RPC, timeout_s: float = 20.0) -> None:
        self.keypair = Keypair.from_base58_string(private_key_b58)
        self.pubkey = str(self.keypair.pubkey())
        # Comma-separated list; tried in order per call. The defaults are
        # always appended as fallbacks so a user-supplied single RPC can't
        # silently become a single point of failure again.
        urls = [u.strip() for u in (rpc_url or DEFAULT_RPC).split(",") if u.strip()]
        for d in DEFAULT_RPC.split(","):
            if d not in urls:
                urls.append(d)
        self.rpc_urls = urls
        self.log = log
        self._client = httpx.Client(timeout=timeout_s)
        # Serializes trade execution. Fills are MEASURED via pre/post balance
        # snapshots — a concurrent buy (signal thread) and sell (exit thread)
        # would pollute each other's SOL deltas and corrupt the recorded cost
        # basis / proceeds. One trade at a time, always.
        self._trade_lock = threading.Lock()

    # ---------- RPC plumbing ----------

    def _rpc(self, method: str, params: list) -> dict | None:
        """Try each RPC in order until one answers without error. Safe for
        sendTransaction too: a JSON-error response means the node did NOT
        forward the tx, and re-broadcasting an identical signed tx to another
        node is idempotent by signature anyway."""
        last_err = None
        for url in self.rpc_urls:
            try:
                r = self._client.post(url, json={
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                if r.status_code != 200:
                    last_err = f"HTTP {r.status_code}"
                    continue
                body = r.json()
                if "error" in body:
                    last_err = body["error"]
                    self.log.warn(f"[SOL] rpc {method} error ({url.split('//')[1].split('/')[0]}): {body['error']}")
                    continue
                return body.get("result")
            except Exception as exc:
                last_err = exc
                continue
        self.log.warn(f"[SOL] rpc {method} failed on all {len(self.rpc_urls)} RPCs: {last_err}")
        return None

    def sol_balance(self) -> float | None:
        # commitment=confirmed (2026-07-19): the default (finalized) lags the
        # confirmation level we trade at — post-trade balance reads saw the
        # PRE-trade state and recorded a $0 cost basis on the first live buy.
        res = self._rpc("getBalance", [self.pubkey, {"commitment": "confirmed"}])
        if res is None:
            return None
        return float(res.get("value", 0)) / LAMPORTS

    def token_balance(self, mint: str) -> float | None:
        """Total ui-amount of `mint` across this wallet's token accounts."""
        res = self._rpc("getTokenAccountsByOwner",
                        [self.pubkey, {"mint": mint},
                         {"encoding": "jsonParsed", "commitment": "confirmed"}])
        if res is None:
            return None
        total = 0.0
        for acc in res.get("value", []):
            try:
                amt = (acc["account"]["data"]["parsed"]["info"]
                       ["tokenAmount"]["uiAmount"])
                total += float(amt or 0.0)
            except (KeyError, TypeError, ValueError):
                continue
        return total

    def all_token_balances(self) -> dict[str, float] | None:
        """All SPL token holdings of this wallet: mint -> ui amount (>0 only).
        Used by the dashboard to value open positions and to surface ORPHAN
        tokens (holdings without a matching open trade — e.g. a buy that
        confirmed after its timeout window). Read-only.

        Queries BOTH token programs (2026-07-19): pump.fun mints these days
        use Token-2022, and the classic-SPL-only query was blind to them —
        the first real live position was invisible to the dashboard."""
        out: dict[str, float] = {}
        for program in ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",   # classic SPL
                        "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"):  # Token-2022
            res = self._rpc("getTokenAccountsByOwner",
                            [self.pubkey, {"programId": program},
                             {"encoding": "jsonParsed", "commitment": "confirmed"}])
            if res is None:
                return None
            for acc in res.get("value", []):
                try:
                    info = acc["account"]["data"]["parsed"]["info"]
                    amt = float(info["tokenAmount"]["uiAmount"] or 0.0)
                    if amt > 0:
                        out[info["mint"]] = out.get(info["mint"], 0.0) + amt
                except (KeyError, TypeError, ValueError):
                    continue
        return out

    def deposits_total_sol(self, cache_path, max_age_s: float = 0.0) -> float | None:
        """Cumulative SOL deposited into this wallet from OUTSIDE (dashboard
        'eingezahlt' figure). Walks getSignaturesForAddress incrementally —
        a small JSON cache remembers the last-seen signature so repeated
        dashboard polls don't re-fetch the whole history every time.

        `max_age_s` > 0: if the cache is newer than this, return it WITHOUT
        any RPC calls. Deposits change on a human timescale — re-walking the
        chain every 45s dashboard poll made the probe outrun the dashboard's
        subprocess timeout (2026-07-21: money "disappeared" from the UI).

        Heuristic: a tx counts as a deposit if (a) our wallet's SOL balance
        rose in it, and (b) our wallet was NOT the fee payer (accountKeys[0])
        — our own PumpPortal buys/sells always pay their own fee, so this
        cleanly separates "someone sent me SOL" from "I traded." Good enough
        for a personal wallet; would need refinement for a busier one.
        """
        cache_path = Path(cache_path)
        try:
            cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
        except Exception:
            cache = {}
        total = float(cache.get("total_sol") or 0.0)
        last_sig = cache.get("last_sig")
        if max_age_s > 0 and cache and time.time() - float(cache.get("ts") or 0) < max_age_s:
            return total  # fresh enough — skip all RPC work

        params = [self.pubkey, {"limit": 1000}]
        if last_sig:
            params[1]["until"] = last_sig
        sigs = self._rpc("getSignaturesForAddress", params)
        if sigs is None:
            return total if cache else None  # RPC down: return last-known, or unknown if never computed
        if not sigs:
            return total
        # Oldest first, so `last_sig` always advances monotonically forward.
        for entry in reversed(sigs):
            if entry.get("err") is not None:
                continue
            sig = entry["signature"]
            tx = self._rpc("getTransaction", [sig, {"encoding": "jsonParsed",
                                                     "maxSupportedTransactionVersion": 0}])
            if tx is None:
                continue
            try:
                keys = tx["transaction"]["message"]["accountKeys"]
                idx = next(i for i, k in enumerate(keys)
                          if (k.get("pubkey") if isinstance(k, dict) else k) == self.pubkey)
                pre = tx["meta"]["preBalances"][idx]
                post = tx["meta"]["postBalances"][idx]
                fee_payer = keys[0].get("pubkey") if isinstance(keys[0], dict) else keys[0]
            except (KeyError, IndexError, StopIteration, TypeError):
                continue
            delta = (post - pre) / LAMPORTS
            if delta > 0 and fee_payer != self.pubkey:
                total += delta
        newest_sig = sigs[0]["signature"]
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps({"total_sol": total, "last_sig": newest_sig,
                                              "ts": time.time()}))
        except Exception as exc:
            self.log.warn(f"[SOL] deposit-cache write failed: {exc}")
        return total

    def _confirm(self, signature: str, timeout_s: float = 75.0) -> bool:
        """Poll until the tx is confirmed/finalized without an error."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            res = self._rpc("getSignatureStatuses", [[signature]])
            if res is not None:
                st = (res.get("value") or [None])[0]
                if st is not None:
                    if st.get("err") is not None:
                        self.log.warn(f"[SOL] tx {signature[:16]}… failed on-chain: {st['err']}")
                        return False
                    if st.get("confirmationStatus") in ("confirmed", "finalized"):
                        return True
            time.sleep(2.0)
        self.log.warn(f"[SOL] tx {signature[:16]}… not confirmed within {timeout_s:.0f}s")
        return False

    # ---------- PumpPortal ----------

    def _trade_local(self, payload: dict) -> bytes | None:
        """Fetch an unsigned serialized tx from PumpPortal's local endpoint."""
        try:
            r = self._client.post(PUMPPORTAL_URL, json=payload)
            if r.status_code != 200:
                self.log.warn(f"[SOL] pumpportal {r.status_code}: {r.text[:200]}")
                return None
            return r.content
        except Exception as exc:
            self.log.warn(f"[SOL] pumpportal request failed: {exc}")
            return None

    def _sign_and_send(self, tx_bytes: bytes) -> str | None:
        try:
            unsigned = VersionedTransaction.from_bytes(tx_bytes)
            signed = VersionedTransaction(unsigned.message, [self.keypair])
            b64 = base64.b64encode(bytes(signed)).decode()
        except Exception as exc:
            self.log.warn(f"[SOL] tx sign failed: {exc}")
            return None
        # skipPreflight=True (2026-07-18): preflight simulates against the
        # receiving node's own (possibly lagging) view of recent blockhashes —
        # that exact lag rejected 6/6 live buys with BlockhashNotFound. The
        # confirm step still catches genuinely failing txs on-chain; worst
        # case is a lost priority fee, not a lost entry.
        res = self._rpc("sendTransaction",
                        [b64, {"encoding": "base64", "skipPreflight": True,
                               "maxRetries": 3}])
        return res if isinstance(res, str) else None

    def _execute(self, payload: dict, mint: str) -> TradeResult:
        """Shared buy/sell path: snapshot balances, send, confirm, measure.
        Held under the trade lock — see __init__ for why."""
        with self._trade_lock:
            return self._execute_inner(payload, mint)

    def _execute_inner(self, payload: dict, mint: str) -> TradeResult:
        pre_sol = self.sol_balance()
        pre_tok = self.token_balance(mint)
        if pre_sol is None or pre_tok is None:
            return TradeResult(ok=False, msg="pre-trade balance read failed")
        tx = self._trade_local(payload)
        if tx is None:
            return TradeResult(ok=False, msg="pumpportal build failed")
        sig = self._sign_and_send(tx)
        if sig is None:
            # Send rejected by every RPC — most likely the blockhash in the
            # PumpPortal-built tx aged out. ONE full rebuild (fresh blockhash)
            # and re-send; safe because the first tx was never forwarded.
            self.log.warn(f"[SOL] send failed for {mint[:12]}… — rebuilding tx once")
            tx = self._trade_local(payload)
            if tx is None:
                return TradeResult(ok=False, msg="pumpportal rebuild failed")
            sig = self._sign_and_send(tx)
            if sig is None:
                return TradeResult(ok=False, msg="send failed (after rebuild)")
        if not self._confirm(sig):
            # NOT ok — but the tx *may* still land later. Caller must re-check
            # balances before retrying a buy (see Module B's dup guard).
            return TradeResult(ok=False, signature=sig, msg="unconfirmed")
        # Post-trade measurement. Every real trade moves SOL (a buy spends,
        # a sell receives) — an unchanged SOL balance right after confirmation
        # means the queried node hasn't applied the tx yet (the exact race
        # that booked a $0 cost basis on the first live buy). Re-read a few
        # times before accepting the numbers.
        post_sol = post_tok = None
        for attempt in range(4):
            post_sol = self.sol_balance()
            post_tok = self.token_balance(mint)
            if post_sol is not None and abs(post_sol - pre_sol) > 1e-9:
                break
            self.log.warn(f"[SOL] post-trade SOL delta still zero "
                          f"(attempt {attempt + 1}/4) — node lagging, re-reading")
            time.sleep(2.0)
        if post_sol is None or post_tok is None:
            return TradeResult(ok=False, signature=sig,
                               msg="confirmed but post-trade balance read failed")
        return TradeResult(ok=True, signature=sig,
                           sol_delta=post_sol - pre_sol,
                           tokens_delta=post_tok - pre_tok)

    def buy(self, mint: str, sol_amount: float, slippage_pct: float = 15.0,
            priority_fee_sol: float = 0.0003, pool: str = "auto") -> TradeResult:
        """Market-buy `mint` spending `sol_amount` SOL. tokens_delta = received."""
        res = self._execute({
            "publicKey": self.pubkey, "action": "buy", "mint": mint,
            "amount": sol_amount, "denominatedInSol": "true",
            "slippage": slippage_pct, "priorityFee": priority_fee_sol,
            "pool": pool,
        }, mint)
        if res.ok and res.tokens_delta <= 0:
            # Confirmed but nothing arrived — treat as failure, don't book it.
            return TradeResult(ok=False, signature=res.signature,
                               sol_delta=res.sol_delta,
                               msg="confirmed but zero tokens received")
        if res.ok and -res.sol_delta < sol_amount * 0.5:
            # Measured spend implausibly small even after re-reads: never book
            # a ~$0 cost basis. Fall back to the EXPECTED cost (amount + fees
            # + token-account rent) — slightly conservative, loudly flagged.
            expected = sol_amount + priority_fee_sol + 0.00204
            self.log.warn(f"[SOL] buy {mint[:12]}… measured spend "
                          f"{-res.sol_delta:.6f} SOL implausible (expected ~{expected:.6f}) "
                          "— booking expected cost basis instead")
            res = TradeResult(ok=True, signature=res.signature,
                              sol_delta=-expected, tokens_delta=res.tokens_delta,
                              msg="cost basis estimated (measurement raced)")
        if res.ok:
            self.log.trade(f"[SOL-BUY] {mint[:12]}… spent {-res.sol_delta:.5f} SOL "
                           f"-> {res.tokens_delta:.4f} tokens (sig {res.signature[:16]}…)")
        return res

    def sell_all(self, mint: str, slippage_pct: float = 15.0,
                 priority_fee_sol: float = 0.0003, pool: str = "auto") -> TradeResult:
        """Sell 100% of wallet holdings of `mint`. Percentage sizing means a
        fee-shaved balance can never brick the exit. sol_delta = SOL received."""
        res = self._execute({
            "publicKey": self.pubkey, "action": "sell", "mint": mint,
            "amount": "100%", "denominatedInSol": "false",
            "slippage": slippage_pct, "priorityFee": priority_fee_sol,
            "pool": pool,
        }, mint)
        if res.ok:
            self.log.trade(f"[SOL-SELL] {mint[:12]}… sold {-res.tokens_delta:.4f} tokens "
                           f"-> {res.sol_delta:+.5f} SOL (sig {res.signature[:16]}…)")
        return res


def preflight() -> int:
    """Read-only GO/NO-GO for Module B live: key, RPC, balance, PumpPortal."""
    from .config import Config
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    log = Logger(root / "data" / "solana_preflight.log")
    cfg = Config.load(root / ".env")
    print("=== Module B / Solana live preflight (read-only) ===")
    if not cfg.sol_private_key:
        print("NO-GO: SOL_PRIVATE_KEY missing in .env")
        return 1
    try:
        w = SolanaWallet(cfg.sol_private_key, log, rpc_url=cfg.sol_rpc_url)
    except Exception as exc:
        print(f"NO-GO: key invalid: {exc}")
        return 1
    print(f"wallet:  {w.pubkey}")
    bal = w.sol_balance()
    if bal is None:
        print("NO-GO: RPC unreachable / balance read failed")
        return 1
    print(f"balance: {bal:.5f} SOL")
    try:
        r = httpx.post(PUMPPORTAL_URL, json={"publicKey": "x"}, timeout=10)
        pp = f"reachable (HTTP {r.status_code})"
    except Exception as exc:
        pp = f"UNREACHABLE: {exc}"
        print(f"pumpportal: {pp}")
        return 1
    print(f"pumpportal: {pp}")
    need = 0.05
    if bal < need:
        print(f"NO-GO (yet): balance < {need} SOL — fund the wallet address above; "
              "the armed bot picks it up automatically, no restart needed.")
        return 1
    print("GO: Module B live execution is ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(preflight())
