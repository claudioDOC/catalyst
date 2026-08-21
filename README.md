<p align="center">
  <img src="docs/banner.svg" alt="Catalyst — event-driven crypto trading research bot" width="100%">
</p>

<p align="center">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue">
  <img alt="Status: research" src="https://img.shields.io/badge/status-research-orange">
  <img alt="Tests" src="https://img.shields.io/badge/tests-18%20suites-brightgreen">
  <img alt="Live safety" src="https://img.shields.io/badge/live-two--key%20armed-red">
</p>

---

**Catalyst reads crypto exchange announcements and news, has an LLM label what happened, and lets deterministic rules decide whether to trade it.** Delistings and hacks get faded on the short side; cross-venue listings get sniped on the long side.

It is a **research framework**, not a money printer. Read the next section before anything else.

## Honest status

This bot does not have a proven edge. It is published because the *method* is worth sharing, not because the results are.

- **No module is validated.** One strategy family looks marginally positive over a few dozen trades — well inside noise. The others are flat or negative.
- **Two strategies were built, tested, and retired** after the data said no: a funding-carry module (no harvestable carry regime exists — the high rates live exclusively in perp-only listings with no spot leg) and a memecoin module (stop losses cannot bound losses on illiquid graduates).
- **Two more were killed before a line of trading code was written**, by backtesting the thesis first. That is the point of the `research/` directory.
- A built-in scorecard prints a blunt `NOT READY for real money` verdict until net PnL and recent-window PnL both turn positive. It has never printed anything else.

If you are looking for a bot that makes money out of the box, this is not it, and you should be suspicious of any repo that claims to be.

## How it works

```mermaid
flowchart LR
  S["11 sources<br/>exchange announcements,<br/>news feeds, DEX, pump.fun"] --> A[Aggregator<br/>dedup + persist]
  A --> C["Classifier (LLM)<br/>type · tokens · confidence"]
  C --> D{"Module rules<br/>deterministic"}
  D --> R["RiskManager<br/>caps · halts · blocklists"]
  R --> E["Executor<br/>shadow or live"]
  E --> DB[(SQLite)]
  DB --> C
```

The split in the middle is the whole design. **The LLM classifies; it never decides.** It turns free text into a structured label, and hand-written rules — with vetoes, blocklists and caps that are auditable and testable — decide what happens next. An LLM that could place orders directly on what it reads would be trivially manipulable by anyone who can publish text it reads.

Every veto in the codebase traces to a specific incident, and says so in a comment. A few examples:

| Guard | Why it exists |
|---|---|
| Maintenance-notice veto | Routine wallet-maintenance notices were classified as delistings and shorted. |
| Spot/margin pair-pruning veto | *"Exchange to delist 7 spot pairs including X/BTC"* is not an asset delisting. |
| Ticker-collision guard | A hack at *Coreum* was traded as `CORE` — an unrelated project. |
| Pump veto | Shorting into a live squeeze, +62% above the 24h reference. |
| Large-cap blocklist | Single-venue bad news does not move deep-liquidity majors. |
| Symbol cooldown | A venue republished one announcement, and the bot re-entered forever. |

## Modules

| | Module | Side | Thesis | State |
|---|---|---|---|---|
| **A** | Event Sniper | long | Another venue lists a token you can already buy here | live-capable |
| **B** | Memecoin Lottery | long | Solana graduates, filtered by on-chain forensics | retired to shadow |
| **C** | Funding Carry | neutral | Spot long + perp short harvesting funding | disabled — no regime |
| **D** | Event Fader | **short** | Hacks and delistings keep bleeding for hours | live-capable |
| **E** | Bounce Buyer | long | Capitulation overshoots and mean-reverts | shadow only |

Module D is the design's centre of gravity: fading bad news tolerates minutes of latency, so it fits a polling architecture instead of fighting colocated bots for milliseconds.

## Safety model

Trading real money requires **two independent keys**, and neither alone does anything:

```bash
CAT_MODE=live          # key 1
CAT_LIVE_ARMED=true    # key 2
```

On top of that:

- **`preflight.py`** — read-only go/no-go check. Verifies the API key works, *can* trade, and critically **has no withdrawal permission**, that funds are present and that markets resolve. Exit code 0 means go.
- **Per-module live gates** (`CAT_B_LIVE`, `CAT_E_LIVE`) so an unproven module can build a shadow track record while the rest of the bot trades for real.
- **Hard per-trade ceiling** (`CAT_LIVE_MAX_TRADE_USD`), independent of allocation maths.
- **Drawdown circuit breakers** — daily halt and weekly review, computed from **live trades only**. Shadow PnL contaminating that calculation is a bug this project has already had and fixed.
- **Shadow mode is the default everywhere**, and a trade always exits in the mode it was opened in.

## Research before code

`research/` holds the scripts that decide whether a module gets built. The pattern:

1. Test only entry rules that are **computable in real time** — no peeking at the future to pick an entry.
2. Deduplicate events. The same hack arrives from four outlets; counting it four times fakes both sample size and edge.
3. Subtract realistic costs (fees + slippage) from every result.
4. Check outlier dependence — trimmed means, drop-the-best-N.
5. **Run a control group.** This is the one people skip. If the same rule pays equally well on random windows with no event, the event contributes nothing and the strategy is dip-buying in a costume.
6. Report the standard error. A positive mean at n=40 with a 6pp standard deviation is not an edge, it is a hint.

The bounce study in `research/` ends with *"promising, NOT significant — do not put live capital on this yet"*, which is why Module E ships shadow-only.

## Quickstart

```bash
git clone https://github.com/<you>/catalyst.git && cd catalyst
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

cp .env.example .env      # defaults are safe: shadow mode, all modules off
$EDITOR .env              # add an ANTHROPIC_API_KEY, enable a module or two

.venv/bin/python -m catalyst.main
```

Watch it think without risking anything:

```bash
tail -f catalyst.log      # events, classifications, why each was skipped
./status.sh               # positions, PnL by day, funnel counters
.venv/bin/python scorecard.py   # the blunt go/no-go verdict
```

Run the tests — they encode the incidents above, so they are the real documentation:

```bash
for t in tests/test_*.py; do .venv/bin/python -m tests.$(basename $t .py); done
```

Only after a shadow track record you actually believe:

```bash
.venv/bin/python preflight.py   # must exit 0
# then set CAT_MODE=live and CAT_LIVE_ARMED=true, and restart
```

## Operating it

| Script | Purpose |
|---|---|
| `status.sh` | Snapshot: process, recent log, positions, PnL by day |
| `preflight.py` | Read-only live-readiness check (never places an order) |
| `scorecard.py` | Objective go/no-go on real money |
| `watchdog.sh` | Restarts via systemd if the service is down and no `STOP` file exists |
| `auto_resume.py` | Clears a weekly halt once losses roll out of the window |
| `db_backup.sh` | Nightly online SQLite backup, verified, 7-slot rotation |
| `clock_check.sh` | Warns on clock drift — drift breaks exchange request signing |

Create a file named `STOP` in the project root and the bot exits cleanly within a second. The watchdog respects it.

## Layout

```
catalyst/
  main.py            wiring, lifecycle, health logging
  classifier.py      LLM event classification (structured output + cost cap)
  risk.py            caps, halts, module gates — every order passes here
  executor.py        shadow/live execution boundary
  ticker_guard.py    shared mis-derived-ticker guard
  modules/           A/B/C/D/E strategies
  signals/sources/   one file per data source
research/            backtests that decide whether a module gets built
tests/               18 suites, incident-driven
```

## Contributing

Two house rules, both learned the hard way:

1. **A veto needs a documented incident or a backtest.** Comments explain *why*, not *what*.
2. **New strategies get tested in `research/` — with a control group — before they get a module.**

## Disclaimer

Trading cryptocurrency risks total loss of capital. This software is provided for research and education. It has no demonstrated profitability, it will contain bugs, and running it with real money is entirely at your own risk. Nothing here is financial advice.

Use a dedicated exchange key with **trading permission only and withdrawal disabled**, and a Solana wallet holding only what you are prepared to lose.

## License

MIT — see [LICENSE](LICENSE).
