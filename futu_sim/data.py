"""Quote sources. Default is synthetic so everything runs offline.

Synthetic data proves plumbing only. It says nothing about edge.
A live-sim source can be plugged in later (e.g. polling a quote API or
Futu OpenD simulated quotes) by implementing the same interface:
  symbols() -> list[str]
  history(symbol) -> (intraday_bars, daily_closes)   # warm-up data
  steps() -> iterator of (timestamp, {symbol: Bar})  # replay/live ticks
"""
import math
import random
from datetime import date, timedelta

from .strategy import Bar

BASE_PRICES = {"WMT": 95, "PYPL": 70, "INTC": 22, "NVDA": 135, "UBER": 75,
               "PFE": 26, "BAC": 45, "ORCL": 170, "SOFI": 15, "NKE": 72,
               "SMCI": 33, "HOOD": 38, "SPY": 590}
BARS_PER_DAY = 13  # 30-min bars, 09:30-16:00 ET


def _business_days(start, n):
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


class SyntheticFeed:
    """Deterministic seeded random-walk with per-day drift regimes."""

    def __init__(self, symbols, warmup_days=60, replay_days=20, seed=42):
        self._symbols = list(symbols)
        self.warmup_days = warmup_days
        self.replay_days = replay_days
        self.rng = random.Random(seed)
        self._generate()

    def _generate(self):
        rng = self.rng
        total_days = self.warmup_days + self.replay_days
        days = _business_days(date(2026, 9, 1), total_days)
        self.bars = {s: [] for s in self._symbols}
        self.daily = {s: [] for s in self._symbols}
        for s in self._symbols:
            price = float(BASE_PRICES.get(s, 100))
            vol = 0.004 if s == "SPY" else rng.uniform(0.005, 0.011)
            for di, day in enumerate(days):
                # regime drift: trending days exist so the gate can fire
                drift = rng.choice([-1, -0.4, 0, 0.4, 1, 1.4]) * vol * 0.55
                day_open = price
                for bi in range(BARS_PER_DAY):
                    o = price
                    shock = rng.gauss(drift, vol)
                    c = o * math.exp(shock)
                    h = max(o, c) * (1 + abs(rng.gauss(0, vol * 0.4)))
                    l = min(o, c) * (1 - abs(rng.gauss(0, vol * 0.4)))
                    # volume ramps on trend days (rel-volume check can pass)
                    base_v = 1_000_000 * (1 + abs(drift) / vol)
                    v = base_v * rng.uniform(0.6, 1.6)
                    hh = 9 + (30 + bi * 30) // 60
                    mm = (30 + bi * 30) % 60
                    self.bars[s].append(Bar(f"{day} {hh:02d}:{mm:02d}",
                                            round(o, 4), round(h, 4),
                                            round(l, 4), round(c, 4), round(v)))
                    price = c
                self.daily[s].append(round(price, 4))
                _ = day_open
        self.days = days

    def symbols(self):
        return list(self._symbols)

    def warmup(self, symbol):
        n = self.warmup_days * BARS_PER_DAY
        return self.bars[symbol][:n], self.daily[symbol][:self.warmup_days]

    def steps(self):
        """Yield (timestamp, {symbol: Bar}, is_last_bar_of_day)."""
        start = self.warmup_days * BARS_PER_DAY
        total = len(self.bars[self._symbols[0]])
        for i in range(start, total):
            ts = self.bars[self._symbols[0]][i].t
            yield ts, {s: self.bars[s][i] for s in self._symbols}, \
                (i % BARS_PER_DAY == BARS_PER_DAY - 1)
