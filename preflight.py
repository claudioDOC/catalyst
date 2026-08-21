#!/usr/bin/env python3
"""Live-readiness preflight for Catalyst. Run BEFORE arming live.

    .venv/bin/python preflight.py

Read-only: it never places an order. It answers one question — if I flip
CAT_LIVE_ARMED=true right now, will real trading work AND is it safe?
Checks, in order:
  1. Config sanity (mode/armed/caps/allocations)
  2. Bybit API key valid + reachable
  3. Key is NOT read-only (can trade) and — critically — has NO withdraw
     permission (the bot must never be able to move funds off the exchange)
  4. Real balance is actually present (money is funded)
  5. A representative perp symbol resolves (execution path can find markets)

Exit code 0 = GO, non-zero = NO-GO with reasons.
"""
from __future__ import annotations

import sys
from pathlib import Path

from catalyst.config import Config
from catalyst.log import Logger
from catalyst.exchanges.bybit import BybitExchange

GO, NOGO, WARN = "\033[92mGO\033[0m", "\033[91mNO-GO\033[0m", "\033[93mWARN\033[0m"


def main() -> int:
    cfg = Config.load()
    log = Logger(Path("/tmp/catalyst_preflight.log"))
    problems: list[str] = []
    warns: list[str] = []

    print("=" * 64)
    print("  CATALYST LIVE-READINESS PREFLIGHT (read-only)")
    print("=" * 64)

    # 1. Config
    print(f"\n[1] Config")
    print(f"    CAT_MODE               = {cfg.mode}")
    print(f"    CAT_LIVE_ARMED         = {cfg.live_armed}")
    print(f"    effective mode         = {cfg.effective_mode()}")
    print(f"    live per-trade cap     = ${cfg.live_max_trade_usd:.2f}")
    print(f"    bankroll               = ${cfg.bankroll_usd:.0f}")
    print(f"    modules enabled        = "
          f"A={cfg.module_a_enabled} B={cfg.module_b_enabled} "
          f"C={cfg.module_c_enabled} D={cfg.module_d_enabled}")
    print(f"    alloc A/B/C/D          = "
          f"${cfg.alloc_usd('A'):.0f}/${cfg.alloc_usd('B'):.0f}/"
          f"${cfg.alloc_usd('C'):.0f}/${cfg.alloc_usd('D'):.0f}")
    if cfg.live_max_trade_usd <= 0:
        warns.append("live_max_trade_usd is 0 (per-trade safety cap disabled)")
    if cfg.live_max_trade_usd > cfg.bankroll_usd * 0.5:
        warns.append("live_max_trade_usd is > 50% of bankroll — large for a first run")

    # 2-4. Bybit auth + permissions + balance
    print(f"\n[2] Bybit API")
    if not (cfg.bybit_api_key and cfg.bybit_api_secret):
        problems.append("BYBIT_API_KEY / BYBIT_API_SECRET missing")
        print(f"    {NOGO} no credentials in .env")
    else:
        ex = BybitExchange(log=log, api_key=cfg.bybit_api_key,
                           api_secret=cfg.bybit_api_secret,
                           testnet=cfg.bybit_testnet, category="linear")
        try:
            r = ex._client.get_api_key_information()
        except Exception as e:
            r = {"retCode": -1, "retMsg": str(e)}
        if r.get("retCode") != 0:
            problems.append(f"API key check failed: {r.get('retMsg')}")
            print(f"    {NOGO} key invalid/unreachable: {r.get('retMsg')}")
        else:
            res = r.get("result") or {}
            perms = res.get("permissions") or {}
            read_only = res.get("readOnly") in (1, True)
            wallet_perms = perms.get("Wallet") or []
            spot_perms = perms.get("Spot") or []
            deriv_perms = perms.get("Derivatives") or perms.get("ContractTrade") or []
            has_withdraw = any("Withdraw" in str(p) for p in wallet_perms)
            print(f"    key valid              = yes")
            print(f"    readOnly               = {read_only}")
            print(f"    Spot perms             = {spot_perms}")
            print(f"    Derivatives perms      = {deriv_perms}")
            print(f"    Wallet perms           = {wallet_perms}")
            if read_only:
                problems.append("API key is READ-ONLY — cannot place orders")
            if has_withdraw:
                problems.append("API key has WITHDRAW permission — REVOKE IT before live "
                                "(the bot must never be able to move funds off-exchange)")
            if not deriv_perms:
                warns.append("no Derivatives/ContractTrade permission — Module D (perp "
                             "shorts) will fail to place orders")

        # 4. Balance
        print(f"\n[3] Funding")
        for coin in ("USDT", "USDC"):
            bal = ex.get_balance(coin)
            print(f"    {coin} available        = {bal}")
        usdt = ex.get_balance("USDT")
        if usdt < 10:
            warns.append(f"USDT balance is {usdt} — fund the account before arming "
                         f"(need at least the live per-trade cap ${cfg.live_max_trade_usd:.0f})")

        # 5. Perp symbol resolution
        print(f"\n[4] Execution path")
        ok_syms = [s for s in ("BTCUSDT", "SOLUSDT") if ex.has_symbol(s)]
        print(f"    linear symbols resolve = {ok_syms or 'NONE'}")
        if not ok_syms:
            problems.append("could not resolve any linear perp symbol (market data path broken)")

    # Verdict
    print("\n" + "-" * 64)
    for w in warns:
        print(f"  {WARN} {w}")
    if problems:
        print(f"\n  VERDICT: {NOGO} — do NOT arm live yet:")
        for p in problems:
            print(f"    - {p}")
        print("-" * 64)
        return 1
    print(f"\n  VERDICT: {GO} — live path is safe to arm.")
    print(f"  To go live: set CAT_LIVE_ARMED=true in .env, then restart.")
    print(f"  First trades are capped at ${cfg.live_max_trade_usd:.2f} each.")
    print("-" * 64)
    return 0


if __name__ == "__main__":
    sys.exit(main())
