# Design notes

## Why a deterministic gate?

The research question is whether a transparent rule set survives fees and risk limits. A deterministic gate makes every entry decision reproducible: the same inputs always produce the same checks, blockers and journal record. That makes post-trade attribution possible — if the paper record is poor, the journal shows which checks were passing on losing trades.

## Why fail-closed?

Context data (earnings dates, macro regime, order-book quality) is where paper systems quietly cheat: missing data gets treated as "probably fine". Here, missing or stale context blocks entries. The cost is fewer trades; the benefit is that the paper record is not flattered by unexamined event risk.

## Why mandatory structure + economics?

Averaging lets strong momentum compensate for a broken price structure or for fees that eat the target. Making those two checks mandatory encodes the actual hypothesis: only take clean breakouts whose after-fee payoff justifies the risk.

## Why paper-only adapters?

The broker layer refuses real-money environments by construction rather than by configuration. A config flag can be flipped by accident; a hard-coded simulated environment and a pre-trade account check cannot.
