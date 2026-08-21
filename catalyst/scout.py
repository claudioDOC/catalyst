"""Scout — daily crypto-project discovery report (2026-07-15).

Answers one question every morning: "Which new/pre-market tokens with real
traction showed up in the last 24h, and would they survive our own gates?"

Pipeline (read-mostly, places NO trades):
  1. Pull last-24h candidates from the events table (pumpfun / geckoterminal /
     dexscreener) — the aggregator already collected them around the clock.
  2. Enrich via DexScreener (USD liquidity/volume/age) — drops dust.
  3. Rule pre-score: turnover, freshness, multi-source hits, KOL count,
     holder base; penalties for sniper/dev concentration.
  4. Forensics (RugCheck/GoPlus) on the shortlist — danger flags drop a
     candidate outright (same hard gate Module B trades by).
  5. Optional LLM pass (one call, existing daily cap): score + one-liner per
     finalist.
  6. Write data/scout/report-YYYY-MM-DD.md + latest.json (dashboard reads the
     JSON). Exit code 0 even on partial failure — a thinner report beats none.

Run: .venv/bin/python -m catalyst.scout        (cron: daily 08:00)
Shadow-trading the same stream is Module B's job; the Scout only informs.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

from .config import Config
from .db import DB
from .llm import LLMClient, parse_json_object
from .log import Logger
from .signals.dex_info import DexInfoClient, TokenInfo
from .signals.forensics import ForensicsClient, ForensicsReport

SCOUT_DIR = ROOT / "data" / "scout"
SOURCES = ("pumpfun", "geckoterminal_trending", "dexscreener")
LOOKBACK_H = 24
MIN_LIQ_USD = 10_000.0     # report floor — softer than Module B's trade gate
MIN_VOL24_USD = 20_000.0
MAX_ENRICH = 60            # DexScreener lookups per run
MAX_FORENSICS = 12
MAX_LLM = 8
TOP_N = 10

_TZ = timezone.utc   # report timestamps in UTC, like every other timestamp here


def _collect_candidates(db: DB, log: Logger) -> dict[str, dict]:
    """Unique last-24h candidate mints with merged per-source metadata."""
    src_sql = ",".join("?" for _ in SOURCES)
    rows = db._conn().execute(
        f"""SELECT source, raw_json, fetched_at FROM events
            WHERE source IN ({src_sql}) AND fetched_at >= ?
            ORDER BY fetched_at DESC""",
        (*SOURCES, time.time() - LOOKBACK_H * 3600),
    ).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        try:
            raw = json.loads(r["raw_json"] or "{}")
        except Exception:
            continue
        chain, mint = raw.get("chainId"), raw.get("tokenAddress")
        if not chain or not mint or chain != "solana":
            continue
        c = out.setdefault(mint, {"chain": chain, "mint": mint, "sources": set(),
                                  "pumpfun": None})
        c["sources"].add(r["source"])
        if r["source"] == "pumpfun" and c["pumpfun"] is None:
            c["pumpfun"] = raw   # holders/kols/sniper%/stage etc.
    log.info(f"[SCOUT] events -> {len(out)} unique candidate mints")
    return out


def _prescore(info: TokenInfo, cand: dict) -> float:
    """Rule-based ranking score. Not a trade signal — an attention ranking."""
    s = 0.0
    # Real turnover is the core traction signal (vol relative to liquidity).
    turnover = info.volume_h24_usd / max(info.liquidity_usd, 1.0)
    s += min(turnover, 10.0) * 6.0                      # up to 60
    s += min(info.liquidity_usd / 100_000.0, 3.0) * 8.0  # depth, up to 24
    if info.age_minutes <= 48 * 60:
        s += 12.0                                        # freshness bonus
    if len(cand["sources"]) >= 2:
        s += 15.0                                        # independent confirmation
    pf = cand.get("pumpfun") or {}
    s += min(float(pf.get("num_kols_traded") or 0), 5.0) * 4.0
    holders = float(pf.get("num_holders") or 0)
    if holders >= 300:
        s += 8.0
    sniper = float(pf.get("sniper_owned_pct") or 0)
    dev = float(pf.get("dev_holdings_pct") or 0)
    s -= max(sniper - 10.0, 0.0) * 0.8                   # sniper-heavy = exit bait
    s -= max(dev - 10.0, 0.0) * 0.8
    if pf.get("stage") == "curve":
        s += 5.0                                         # pre-market earliness
    if not (info.socials or info.websites) and not pf.get("has_social"):
        s -= 10.0
    return round(s, 1)


def _llm_notes(cfg: Config, db: DB, log: Logger, finalists: list[dict]) -> None:
    """One batched LLM call: 0-100 score + one-liner per finalist. Mutates in
    place; silently degrades to rule-score-only on any failure."""
    if not cfg.anthropic_api_key or not finalists:
        return
    try:
        llm = LLMClient(cfg.anthropic_api_key, cfg.llm_model,
                        cfg.llm_max_daily_usd, db, log)
        blocks = []
        for f in finalists[:MAX_LLM]:
            pf = f["cand"].get("pumpfun") or {}
            forensics = f.get("forensics")
            blocks.append(
                f"### {f['ticker']} ({f['mint']})\n"
                f"stage={pf.get('stage', 'dex')}, sources={sorted(f['cand']['sources'])}\n"
                f"liq=${f['liq_usd']:,.0f}, vol24=${f['vol24_usd']:,.0f}, "
                f"age_h={f['age_h']:.1f}, fdv=${f['fdv_usd']:,.0f}\n"
                f"holders={pf.get('num_holders')}, kols={pf.get('num_kols_traded')}, "
                f"sniper%={pf.get('sniper_owned_pct')}, dev%={pf.get('dev_holdings_pct')}\n"
                + (forensics.summary_for_llm() if forensics else "forensics: unavailable")
            )
        res = llm.call(
            system=(
                "You are a skeptical memecoin/new-listing scout. For each candidate, "
                "rate 0-100 how interesting it is as a HIGH-RISK speculative watch "
                "(traction, distribution, rug risk) and write one blunt sentence. "
                "Most candidates deserve <40. Reply ONLY with JSON: "
                '{"<mint>": {"score": <int>, "note": "<one sentence>"}, ...}'
            ),
            user="\n\n".join(blocks), max_tokens=800,
        )
        parsed = parse_json_object(res.text) or {}
        for f in finalists:
            hit = parsed.get(f["mint"]) or {}
            f["llm_score"] = hit.get("score")
            f["llm_note"] = hit.get("note")
    except Exception as exc:
        log.warn(f"[SCOUT] LLM pass skipped: {exc}")


def _fmt_row(f: dict) -> str:
    pf = f["cand"].get("pumpfun") or {}
    fr: ForensicsReport | None = f.get("forensics")
    parts = [
        f"**{f['ticker']}** ({pf.get('stage', 'dex')}, {'+'.join(sorted(f['cand']['sources']))})",
        f"score {f['score']}" + (f" | LLM {f['llm_score']}" if f.get("llm_score") is not None else ""),
        f"liq ${f['liq_usd']:,.0f} | vol24 ${f['vol24_usd']:,.0f} | age {f['age_h']:.0f}h",
    ]
    if pf:
        parts.append(f"holders {pf.get('num_holders')} | KOLs {pf.get('num_kols_traded')} "
                     f"| sniper {float(pf.get('sniper_owned_pct') or 0):.0f}%")
    if fr:
        lp = f"LP {fr.lp_locked_pct:.0f}%" if fr.lp_locked_pct is not None else "LP ?"
        t10 = f"top10 {fr.top10_holder_pct:.0f}%" if fr.top10_holder_pct is not None else "top10 ?"
        parts.append(f"{lp} | {t10} | warns {len(fr.warn_flags)}")
    if f.get("llm_note"):
        parts.append(f"_{f['llm_note']}_")
    links = f"[pump.fun](https://pump.fun/coin/{f['mint']}) · [DexScreener](https://dexscreener.com/solana/{f['mint']})"
    return "- " + "\n  ".join(parts + [links])


def run() -> int:
    SCOUT_DIR.mkdir(parents=True, exist_ok=True)
    log = Logger(SCOUT_DIR / "scout.log")
    cfg = Config.load(ROOT / ".env")
    db = DB(ROOT / "data" / "catalyst.db")
    now = datetime.now(_TZ)

    cands = _collect_candidates(db, log)
    dex = DexInfoClient()
    enriched: list[dict] = []
    dropped_danger: list[str] = []
    for mint, cand in list(cands.items())[:MAX_ENRICH]:
        info = dex.get_token(cand["chain"], mint)
        if info is None or info.liquidity_usd < MIN_LIQ_USD or info.volume_h24_usd < MIN_VOL24_USD:
            continue
        enriched.append({
            "cand": cand, "mint": mint, "chain": cand["chain"],
            "ticker": info.symbol or (cand.get("pumpfun") or {}).get("ticker") or mint[:6],
            "name": info.name, "price_usd": info.price_usd,
            "liq_usd": info.liquidity_usd, "vol24_usd": info.volume_h24_usd,
            "fdv_usd": info.fdv_usd, "age_h": info.age_minutes / 60.0,
            "score": _prescore(info, cand),
        })
    enriched.sort(key=lambda f: f["score"], reverse=True)

    forensics = ForensicsClient()
    finalists: list[dict] = []
    for f in enriched:
        if len(finalists) >= MAX_FORENSICS:
            break
        rep = forensics.get_report(f["chain"], f["mint"])
        if rep is not None and rep.danger_flags:
            dropped_danger.append(f"{f['ticker']} ({', '.join(rep.danger_flags)})")
            continue
        f["forensics"] = rep
        finalists.append(f)

    _llm_notes(cfg, db, log, finalists)
    finalists.sort(key=lambda f: (f.get("llm_score") or 0) + f["score"], reverse=True)
    top = finalists[:TOP_N]

    date_s = now.strftime("%Y-%m-%d")
    md = [
        f"# Scout Report — {date_s} ({now.strftime('%H:%M')} UTC)",
        "",
        f"Last {LOOKBACK_H}h: **{len(cands)}** candidates seen, "
        f"**{len(enriched)}** with real liquidity (>=${MIN_LIQ_USD:,.0f}) "
        f"and volume (>=${MIN_VOL24_USD:,.0f}), **{len(top)}** top picks after "
        f"forensics. Sources: pump.fun (bonding curve = pre-market, graduation "
        f"= market entry), GeckoTerminal, DexScreener.",
        "",
        "> Watchlist, not a buy recommendation. Module B shadow-trades the same "
        "stream through the hard gates; only its scorecard decides on real "
        "money.",
        "",
        "## Top-Picks",
        "",
    ]
    md += [_fmt_row(f) for f in top] or ["(no candidates above the thresholds)"]
    if dropped_danger:
        md += ["", "## Dropped by forensics (danger flags)", ""]
        md += [f"- {d}" for d in dropped_danger]
    (SCOUT_DIR / f"report-{date_s}.md").write_text("\n".join(md) + "\n")

    latest = {
        "generated_at": now.isoformat(), "date": date_s,
        "candidates_seen": len(cands), "enriched": len(enriched),
        "dropped_danger": dropped_danger,
        "top": [{k: v for k, v in f.items() if k not in ("cand", "forensics")}
                | {"stage": (f["cand"].get("pumpfun") or {}).get("stage", "dex"),
                   "sources": sorted(f["cand"]["sources"]),
                   "holders": (f["cand"].get("pumpfun") or {}).get("num_holders"),
                   "kols": (f["cand"].get("pumpfun") or {}).get("num_kols_traded"),
                   "lp_locked_pct": f["forensics"].lp_locked_pct if f.get("forensics") else None,
                   "top10_pct": f["forensics"].top10_holder_pct if f.get("forensics") else None}
                for f in top],
    }
    (SCOUT_DIR / "latest.json").write_text(json.dumps(latest, default=str, indent=1))
    log.info(f"[SCOUT] report {date_s}: {len(cands)} seen -> {len(enriched)} liquid "
             f"-> {len(top)} picks ({len(dropped_danger)} danger-dropped)")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
