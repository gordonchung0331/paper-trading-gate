"""Main loop: replay mode and live-sim mode share the same core.

Per step (one 30-min bar):
  1. If a position is open: check stop / target / end-of-day exit.
  2. Else: score every symbol with the 7/10 gate, take the best entry
     candidate, ask the risk manager, fill via the broker.
Every decision (entry, rejection of best candidate, exit) is journalled
with gate scores and economics. No overnight positions: force-close at
the last bar of the day.
"""
import time

from .journal import summarise
from .risk import RiskManager
from .strategy import Context, evaluate


class Engine:
    def __init__(self, cfg, feed, broker, journal, ctx=None):
        self.cfg = cfg
        self.feed = feed
        self.broker = broker
        self.journal = journal
        self.ctx = ctx or Context()
        self.risk = RiskManager(cfg)
        self.bars = {}
        self.daily = {}
        for s in feed.symbols():
            bars, daily = feed.warmup(s)
            self.bars[s] = list(bars)
            self.daily[s] = list(daily)
        self.trades = []
        self.position = None

    # --- exits ---
    def _maybe_exit(self, ts, bar_map, last_of_day):
        pos = self.position
        bar = bar_map[pos["symbol"]]
        long = pos["direction"] == "long"
        reason = exit_ref = None
        if long:
            if bar.l <= pos["stop_usd"]:
                reason, exit_ref = "stop", pos["stop_usd"]
            elif bar.h >= pos["target_usd"]:
                reason, exit_ref = "target", pos["target_usd"]
        else:
            if bar.h >= pos["stop_usd"]:
                reason, exit_ref = "stop", pos["stop_usd"]
            elif bar.l <= pos["target_usd"]:
                reason, exit_ref = "target", pos["target_usd"]
        if reason is None and last_of_day:
            reason, exit_ref = "eod_no_overnight", bar.c
        if reason is None:
            return
        side = "sell" if long else "buy"
        fill = self.broker.market_order(pos["symbol"], side, pos["shares"],
                                        exit_ref, ts)
        gross_usd = (fill.price_usd - pos["entry_fill_usd"]) * pos["shares"] \
            * (1 if long else -1)
        pnl_usd = gross_usd - pos["entry_fee_usd"] - fill.fee_usd
        pnl_hkd = round(pnl_usd * self.cfg.fx_usd_hkd, 2)
        trade = {**pos, "exit_time": ts, "exit_reason": reason,
                 "exit_fill_usd": fill.price_usd, "exit_fee_usd": fill.fee_usd,
                 "pnl_hkd": pnl_hkd}
        self.trades.append(trade)
        self.journal.log({"type": "exit", **trade})
        self.risk.on_exit(pnl_hkd)
        self.position = None

    # --- entries ---
    def _maybe_enter(self, ts, spy_ret):
        best = None
        for sym in self.cfg.watchlist:
            for cand in evaluate(self.cfg, sym, self.bars[sym],
                                 self.daily[sym], spy_ret, self.ctx):
                if cand.is_entry and (best is None
                                      or cand.checks_passed > best.checks_passed):
                    best = cand
        if best is None:
            return
        approved, reason = self.risk.approve_entry(best)
        record = {"type": "entry_decision", "time": ts, "symbol": best.symbol,
                  "direction": best.direction,
                  "checks_passed": f"{best.checks_passed}/{best.checks_total}",
                  "checks": best.checks, "entry_usd": best.entry_usd,
                  "stop_usd": best.stop_usd, "target_usd": best.target_usd,
                  "shares": best.shares, "economics": best.economics,
                  "blockers": best.blockers, "details": best.details,
                  "context_note": self.ctx.note,
                  "approved": approved, "risk_reason": reason}
        self.journal.log(record)
        if not approved:
            return
        side = "buy" if best.direction == "long" else "sell"
        fill = self.broker.market_order(best.symbol, side, best.shares,
                                        best.entry_usd, ts)
        self.position = {"symbol": best.symbol, "direction": best.direction,
                         "shares": best.shares, "entry_time": ts,
                         "entry_fill_usd": fill.price_usd,
                         "entry_fee_usd": fill.fee_usd,
                         "stop_usd": best.stop_usd, "target_usd": best.target_usd,
                         "checks_passed": best.checks_passed}
        self.risk.on_entry(self.position)

    def run_replay(self):
        for ts, bar_map, last_of_day in self.feed.steps():
            self.risk.new_day(ts[:10])
            for s, bar in bar_map.items():
                self.bars[s].append(bar)
            spy_bars = self.bars.get("SPY", [])
            spy_ret = 0.0
            if spy_bars:
                sess = [b for b in spy_bars if b.t[:10] == ts[:10]]
                if sess:
                    spy_ret = (sess[-1].c / sess[0].o - 1) * 100
            if self.position is not None:
                self._maybe_exit(ts, bar_map, last_of_day)
            elif not last_of_day:
                # no new entries on the last bar: cannot hold overnight
                self._maybe_enter(ts, spy_ret)
            if last_of_day:
                for s in bar_map:
                    self.daily[s].append(bar_map[s].c)
        return summarise(self.trades)

    def run_live_sim(self, poll_seconds=60, max_steps=None):
        """Same loop, but sleeps between steps. With the synthetic feed this
        is just slow replay; plug a real quote feed in for live-sim."""
        steps = 0
        for ts, bar_map, last_of_day in self.feed.steps():
            self.risk.new_day(ts[:10])
            for s, bar in bar_map.items():
                self.bars[s].append(bar)
            if self.position is not None:
                self._maybe_exit(ts, bar_map, last_of_day)
            elif not last_of_day:
                self._maybe_enter(ts, 0.0)
            if last_of_day:
                for s in bar_map:
                    self.daily[s].append(bar_map[s].c)
            steps += 1
            if max_steps and steps >= max_steps:
                break
            time.sleep(poll_seconds)
        return summarise(self.trades)
