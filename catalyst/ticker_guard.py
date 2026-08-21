"""Shared guard against mis-derived tickers in classifier output.

Born in Module D (2026-08-12, trade 177): the Coreum bridge hack was rendered
as token "CORE" — Core DAO, an unrelated project — and D live-shorted the
wrong asset. Module A hit the same class on 2026-08-17 (trade 182): OKX
announced ENSO ("ENSOUSD") and A bought ENS, Ethereum Name Service. The guard
lived only in D, so A had no protection; hence this shared module.

The rule: if the ticker never appears as a standalone word in the event text,
but some word in the text merely EXTENDS it (Coreum ⊃ CORE, ENSOUSD ⊃ ENS),
treat the extraction as mis-derived and stand aside.

Legit extractions survive because they hit the word-boundary match: pair
notation ("APT/BTC"), cashtags, plain mentions. Asymmetry that justifies the
default: a false skip costs a missed trade, a false pass costs real money in
the wrong project.
"""
from __future__ import annotations

import re

# Tickers that are legitimately a prefix of their own project name. For these
# the extending word CONFIRMS the extraction instead of refuting it — Ronin's
# token really is RON, and "Ronin Network exploited" contains RON only inside
# "Ronin". Without this allowlist the guard falsely skipped RON twice on
# 2026-08-13.
TICKER_PROJECT_NAMES: dict[str, frozenset[str]] = {
    "RON": frozenset({"RONIN"}),
    "APT": frozenset({"APTOS"}),
    "ARB": frozenset({"ARBITRUM"}),
    "OP": frozenset({"OPTIMISM"}),
    "POL": frozenset({"POLYGON"}),
    "PENGU": frozenset({"PENGUIN", "PENGUINS"}),
}
# Deliberately absent: ENS. "ENSO" is a DIFFERENT project, not a long form of
# ENS, so an ENSO mention must never confirm an ENS extraction — that is the
# trade-182 bug this guard exists to stop. Only add an entry here when the
# longer word is genuinely the same project's name.


def is_suspect_ticker(token: str, text: str) -> bool:
    """True if `token` looks mis-derived from `text` and should not be traded.

    Fail-open: when nothing in the text extends the ticker, the extraction is
    accepted even if the ticker itself is absent (many feeds carry the asset
    name only in a field we don't see)."""
    if not token:
        return False
    if re.search(rf"\b{re.escape(token)}\b", text, re.IGNORECASE):
        return False
    words = set(re.findall(r"[A-Za-z0-9]+", text.upper()))
    extenders = {w for w in words if w != token and w.startswith(token)}
    if not extenders:
        return False
    return not (extenders & TICKER_PROJECT_NAMES.get(token, frozenset()))
