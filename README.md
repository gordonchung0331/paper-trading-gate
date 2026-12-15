# Paper-Trading Gate

A paper-trading research system that tests whether a rule-based entry gate survives transaction costs. **Simulation only — no real orders, strategy edge unproven.**

## Why I built it

I am a Decision Analytics student at HKUST. I wanted to test modelling claims against fees, slippage, stale data, earnings events and hard risk limits instead of trusting a clean backtest. The system is designed to produce an honest paper record — including the answer "this does not work" if that is what the evidence says.

## How it works

Every candidate must pass a deterministic confirmation gate:

- 10 checks: price structure (opening-range breakout), VWAP position/z-score, momentum (EMA + RSI), relative volume, daily trend, Hurst regime, relative strength vs SPY, macro regime, event background, and after-fee economics.
- At least **7 of 10** checks must pass.
- **Structure and economics are mandatory** — a high score cannot compensate for either failing.
- Stop distance is **1.5× ATR**; target is **1.8R**.
- Additional fail-closed blockers sit outside the score: earnings/major-event blackout, VIX/macro stress, wide bid–ask spread or one-sided book, bad ticks, halted/stale quotes, and recent corporate-action jumps. Missing or stale context data blocks entries rather than being assumed safe.

There is no LLM in the decision path. The gate is ordinary deterministic code, so every decision can be replayed and attributed check by check.

## Risk controls

- Simulated capital: HK$5,000.
- Maximum loss per trade: **HK$100** (2%), including modelled fees.
- Daily stop: **HK$250** (5%).
- Maximum 1 open position and 2 trades per day.
- No overnight positions; force-flat before the close.
- Kill switch: creating a `KILL` file blocks new entries while still allowing exits.
- Broker adapters are paper-only by construction: the Futu adapter hard-codes the SIMULATE environment and refuses to trade unless a simulated stock account is visible; the Alpaca adapter is locked to the paper host. There is no real-money code path, and credentials are never stored in this repository.

## What the evidence says so far

The paper sample is small and **expectancy is not established**. Nothing in this repository demonstrates profitability. The offline synthetic replay exists only to prove the plumbing — gate, sizing, fees, journal and exits — and its numbers must not be read as strategy performance. A credible verdict needs weeks of paper records and dozens of trades, measured after fees.

## Engineering notes

- Per-check journal attribution: each scan records which checks passed, which blockers fired, and what data source each context check used.
- Mock-based tests cover the gate, risk caps, kill switch, fail-closed calendar/macro/liquidity checks, paper-only broker refusal, session guards and reconnect behaviour.
- Data-quality guards for bad ticks, stale/halted quotes and corporate-action jumps.
- Optional context sources (Finnhub earnings, FRED macro) are read from environment variables only and cached; without them the system falls back to a local calendar template and realised-volatility checks, still fail-closed.

## Limitations

- Polling (default 60s) is not tick-level execution; stops cannot react between polls.
- Slippage is a fixed assumption (5 bps per fill), not measured market impact.
- No half-day market calendar; session guards use regular hours.
- The watchlist is hand-picked, so universe/survivorship bias is present.
- Thresholds are prior values, not fitted or validated parameters.
- Paper fills do not prove real fills, borrow availability, or queue position.

See [docs/LIMITATIONS.md](docs/LIMITATIONS.md) and [docs/DESIGN.md](docs/DESIGN.md).

## Run it

Offline synthetic demo (no credentials, no network):

```bash
python3 main.py replay --days 20 --seed 42
python3 examples/synthetic_replay.py
```

Run the tests:

```bash
for f in tests/test_*.py; do python3 "$f"; done
```

Optional paper modes (Futu OpenD simulated account, or Alpaca paper) default to **dry-run**: would-be orders are logged and nothing is sent. Placing even paper orders requires an explicit flag. Before any paper run, copy `earnings_calendar.example.json` to `earnings_calendar.json`, fill in verified earnings/major-event dates for your watchlist, and set `updated_at` to today — a missing or stale calendar fails closed by design.

Never connect this code to a real-money account. It is a research and learning system, not investment advice and not a trading product.

## About me

HKUST BEng Decision Analytics student interested in optimisation, quantitative modelling and applied AI. Related project: [human-ai-qa-workflow-optimization](https://github.com/gordonchung0331/human-ai-qa-workflow-optimization).
