# Limitations

- **Edge unproven.** The paper sample is small; expectancy after fees is not established. Synthetic replay numbers are a plumbing test, not performance.
- **Polling execution.** Quotes are polled (default every 60 seconds). Stops and targets cannot react between polls, unlike tick-level execution.
- **Fixed slippage assumption.** 5 bps adverse slippage per fill is assumed, not measured. Real impact varies by symbol, spread and volatility.
- **No half-day calendar.** Session guards assume regular market hours; early-close days are not modelled.
- **Universe bias.** The watchlist is hand-picked liquid names. Results do not generalise to other universes, and survivorship bias is not corrected.
- **Unvalidated thresholds.** Gate thresholds (7/10, 1.5× ATR stop, 1.8R target, VIX and spread cut-offs) are prior values chosen for discipline, not fitted or walk-forward validated.
- **Paper-fill realism.** Simulated fills do not prove real fills, borrow availability for shorts, queue position, or partial-fill behaviour.
- **Context-data quality.** Earnings dates from third parties can move; the calendar must be refreshed weekly and fails closed when stale.
- **Correlation.** Watchlist names are correlated through the index, so paper trades are not independent samples.
