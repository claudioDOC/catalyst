from __future__ import annotations

import time
from dataclasses import dataclass, field

import httpx

# On-chain rug forensics for Module B (2026-06-12). Motivation: VOAF rugged
# -$39.94 with liquidity pulled inside one poll — no exit rule helps once the
# pool is gone. The defense has to happen BEFORE entry: refuse tokens whose
# mechanics permit a rug (active mint/freeze authority, unlocked LP in the
# deepest pool, honeypot mechanics), and give the LLM the holder/creator
# evidence sub-second sniper bots never read.
#
# Sources (both free, verified working from this VPS 2026-06-12):
#   Solana: RugCheck  https://api.rugcheck.xyz/v1/tokens/{mint}/report
#   EVM:    GoPlus    https://api.gopluslabs.io/api/v1/token_security/{chain_id}
_RUGCHECK_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"
_GOPLUS_URL = "https://api.gopluslabs.io/api/v1/token_security/{chain_id}"

# Chains DexScreener feeds us mapped to GoPlus numeric chain ids.
_EVM_CHAIN_IDS = {
    "ethereum": "1",
    "base": "8453",
    "bsc": "56",
    "arbitrum": "42161",
    "polygon": "137",
}


@dataclass
class ForensicsReport:
    """Chain-agnostic rug-risk dossier. danger_flags are mechanical rug enablers
    (module hard-rejects on any); warn_flags are evidence for the LLM to weigh."""
    chain: str
    token_address: str
    danger_flags: list[str] = field(default_factory=list)
    warn_flags: list[str] = field(default_factory=list)
    top10_holder_pct: float | None = None     # supply share of 10 largest non-pool holders
    lp_locked_pct: float | None = None        # locked/burned share of LP in the DEEPEST pool
    creator_token_count: int | None = None    # prior tokens by the same deployer (serial-rugger signal)
    risk_score: int | None = None             # RugCheck score_normalised 0-100, higher = riskier
    # Deployer track record (Solana/RugCheck only). The deployer wallet is the
    # single best rug predictor no retail sniper reads. creatorTokens carries each
    # prior token's marketCap, so we get the whole history for free: a deployer
    # who launched many tokens that ALL stayed tiny is a spam/rug farm; one whose
    # priors include a real hit has shown they can ship something that grows.
    deployer_address: str | None = None
    deployer_best_prior_mcap: float | None = None   # max marketCap across this deployer's prior tokens

    def summary_for_llm(self) -> str:
        """Compact text block for the scorer prompt."""
        lines = []
        lines.append(f"danger_flags: {self.danger_flags or 'none'}")
        lines.append(f"warn_flags: {self.warn_flags or 'none'}")
        if self.top10_holder_pct is not None:
            lines.append(f"top10_holders_supply_pct: {self.top10_holder_pct:.1f}")
        if self.lp_locked_pct is not None:
            lines.append(f"lp_locked_pct_deepest_pool: {self.lp_locked_pct:.0f}")
        if self.creator_token_count is not None:
            lines.append(f"deployer_prior_token_count: {self.creator_token_count}")
        if self.deployer_best_prior_mcap is not None:
            lines.append(f"deployer_best_prior_token_marketcap_usd: {self.deployer_best_prior_mcap:,.0f}")
        if self.risk_score is not None:
            lines.append(f"rugcheck_risk_score_0to100_higher_is_riskier: {self.risk_score}")
        return "\n".join(lines)


class ForensicsClient:
    """Shared rug-forensics fetcher with TTL cache, same shape as DexInfoClient.
    Returns None when the relevant API is down/unparseable — caller decides
    whether missing data blocks the trade (Module B: it does, fail-closed)."""

    def __init__(self, ttl_seconds: float = 600.0) -> None:
        self._client = httpx.Client(timeout=15.0)
        self._cache: dict[str, tuple[float, ForensicsReport | None]] = {}
        self.ttl = ttl_seconds

    def get_report(self, chain: str, token_address: str) -> ForensicsReport | None:
        key = f"{chain}:{token_address}"
        hit = self._cache.get(key)
        now = time.time()
        if hit and now - hit[0] < self.ttl:
            return hit[1]
        chain_l = chain.lower()
        if chain_l == "solana":
            report = self._fetch_rugcheck(chain_l, token_address)
        elif chain_l in _EVM_CHAIN_IDS:
            report = self._fetch_goplus(chain_l, token_address)
        else:
            # Unknown chain — no forensics source. Distinct from "API down":
            # return an empty report flagged unsupported so callers can choose.
            report = ForensicsReport(chain=chain_l, token_address=token_address,
                                     warn_flags=["no_forensics_source_for_chain"])
        # Don't cache failures for the full TTL — a transient API blip
        # shouldn't blind us for 10 minutes on a fresh token.
        self._cache[key] = (now if report is not None else now - self.ttl + 30.0, report)
        return report

    # ---------- Solana / RugCheck ----------

    def _fetch_rugcheck(self, chain: str, mint: str) -> ForensicsReport | None:
        try:
            r = self._client.get(_RUGCHECK_URL.format(mint=mint))
            r.raise_for_status()
            d = r.json() or {}
        except Exception:
            return None
        rep = ForensicsReport(chain=chain, token_address=mint)
        # Active authorities are mechanical rug enablers: mint = infinite
        # supply, freeze = your tokens can be frozen (sell-side honeypot).
        if d.get("mintAuthority"):
            rep.danger_flags.append("mint_authority_active")
        if d.get("freezeAuthority"):
            rep.danger_flags.append("freeze_authority_active")
        for risk in d.get("risks") or []:
            name = str(risk.get("name") or "unknown_risk").lower().replace(" ", "_")
            level = risk.get("level")
            if level == "danger":
                rep.danger_flags.append(name)
            elif level == "warn":
                rep.warn_flags.append(name)
        holders = d.get("topHolders") or []
        if holders:
            rep.top10_holder_pct = float(sum(h.get("pct") or 0 for h in holders[:10]))
        # LP lock of the DEEPEST market — that's the pool a rugger would drain.
        # (A 100%-locked stale bonding curve must not mask an unlocked DEX pool.)
        markets = d.get("markets") or []
        if markets:
            def _depth(m: dict) -> float:
                lp = m.get("lp") or {}
                return float(lp.get("baseUSD") or 0) + float(lp.get("quoteUSD") or 0)
            deepest = max(markets, key=_depth)
            lp = deepest.get("lp") or {}
            if lp.get("lpLockedPct") is not None:
                rep.lp_locked_pct = float(lp["lpLockedPct"])
        rep.deployer_address = d.get("creator") or None
        prior = d.get("creatorTokens")
        if prior is not None:
            rep.creator_token_count = len(prior)
            mcaps = [float(t.get("marketCap") or 0) for t in prior if isinstance(t, dict)]
            if mcaps:
                rep.deployer_best_prior_mcap = max(mcaps)
            if rep.creator_token_count >= 3:
                rep.warn_flags.append(f"serial_deployer_{rep.creator_token_count}_prior_tokens")
        if d.get("graphInsidersDetected"):
            rep.warn_flags.append(f"insider_network_{d['graphInsidersDetected']}_wallets")
        if d.get("score_normalised") is not None:
            try:
                rep.risk_score = int(d["score_normalised"])
            except (TypeError, ValueError):
                pass
        return rep

    # ---------- EVM / GoPlus ----------

    def _fetch_goplus(self, chain: str, token_address: str) -> ForensicsReport | None:
        try:
            r = self._client.get(
                _GOPLUS_URL.format(chain_id=_EVM_CHAIN_IDS[chain]),
                params={"contract_addresses": token_address},
            )
            r.raise_for_status()
            d = r.json() or {}
        except Exception:
            return None
        result = d.get("result") or {}
        # GoPlus keys the result by (case-mangled) address — take the entry.
        entry = next(iter(result.values()), None)
        if not isinstance(entry, dict):
            return None  # token unknown to GoPlus = no evidence, treat as unavailable
        rep = ForensicsReport(chain=chain, token_address=token_address)

        def _is(k: str) -> bool:
            return str(entry.get(k) or "0") == "1"

        for key, flag in [
            ("is_honeypot", "honeypot"),
            ("is_mintable", "mintable"),
            ("hidden_owner", "hidden_owner"),
            ("can_take_back_ownership", "ownership_recallable"),
            ("owner_change_balance", "owner_can_edit_balances"),
            ("selfdestruct", "selfdestruct_present"),
            ("transfer_pausable", "transfers_pausable"),
        ]:
            if _is(key):
                rep.danger_flags.append(flag)
        try:
            sell_tax = float(entry.get("sell_tax") or 0)
            if sell_tax >= 0.10:
                rep.danger_flags.append(f"sell_tax_{sell_tax:.0%}")
            elif sell_tax >= 0.05:
                rep.warn_flags.append(f"sell_tax_{sell_tax:.0%}")
        except ValueError:
            pass
        if str(entry.get("is_open_source") or "1") == "0":
            rep.warn_flags.append("unverified_contract")
        try:
            creator_pct = float(entry.get("creator_percent") or 0) * 100
            if creator_pct >= 20:
                rep.warn_flags.append(f"creator_holds_{creator_pct:.0f}pct")
        except ValueError:
            pass
        holders = entry.get("holders") or []
        if holders:
            try:
                rep.top10_holder_pct = float(
                    sum(float(h.get("percent") or 0) for h in holders[:10])) * 100
            except (TypeError, ValueError):
                pass
        lp_holders = entry.get("lp_holders") or []
        if lp_holders:
            try:
                locked = sum(float(h.get("percent") or 0) for h in lp_holders
                             if str(h.get("is_locked") or "0") == "1")
                rep.lp_locked_pct = locked * 100
            except (TypeError, ValueError):
                pass
        return rep
