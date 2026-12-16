"""Live-sim runner: real Futu quotes + 7/10 gate + paper/dry-run orders.

Modes:
- dry_run=True (default): would-be orders are journalled and filled by an
  in-memory MockBroker. Nothing is sent to Futu, not even paper orders.
- dry_run=False: orders go to FutuSimBroker, which hard-codes
  TrdEnv.SIMULATE and refuses to trade without a SIMULATE stock account.
  There is no path to real-money trading in this code.

Session guard (US regular session only):
- Entries only 10:00-15:30 ET (first 30-min opening range must complete;
  no new entries in the last 30 minutes).
- Force-flat at/after 15:55 ET. No overnight positions, ever.
- Outside the session: no entries; if a position is somehow open after
  the close, one exit attempt is made, then the runner stops.
- Stale quotes (>10 min old during the session) block entries.
- Kill switch file is checked before every order. It blocks entries;
  exits still proceed because closing reduces risk (and is journalled).

Macro/event/liquidity checks are real (futu_sim/context_checks.py):
earnings calendar (static file or Finnhub via env key) fail-closed when
missing/stale, VIX/SPY-volatility regime, Futu snapshot order book.
Data-quality guards: bad-tick filter, halt detection (unchanged
quote+volume across polls), recent split/dividend jump block,
snapshot reconnect with exponential backoff. Every poll journals a
scan_decision with the best candidate's per-check results and sources
for post-trade attribution.

Known limits: half-day early closes are not in the calendar below; the
stale-quote guard is the backstop. See README for the full audit list.
"""
import os
import time
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from .broker import MockBroker
from .context_checks import (corp_action_status, evaluate_borrow,
                             evaluate_event, evaluate_liquidity,
                             evaluate_macro, evaluate_quote_quality)
from .journal import summarise
from .risk import RiskManager
from .strategy import Bar, Context, evaluate

ET = ZoneInfo("America/New_York")
HKT = ZoneInfo("Asia/Hong_Kong")
OPEN_T = dtime(9, 30)
ENTRY_START_T = dtime(10, 0)
ENTRY_END_T = dtime(15, 30)
FORCE_FLAT_T = dtime(15, 55)
CLOSE_T = dtime(16, 0)
STALE_QUOTE_SECONDS = 600
BAR_REFRESH_SECONDS = 300        # re-pull 30-min bars at most every 5 min


def session_phase(now_et):
    """'pre' | 'entry' | 'late' | 'force_flat' | 'closed' for an ET datetime."""
    if now_et.weekday() >= 5:
        return "closed"
    t = now_et.time()
    if t < OPEN_T:
        return "pre"
    if t < ENTRY_START_T:
        return "open_no_entry"
    if t <= ENTRY_END_T:
        return "entry"
    if t < FORCE_FLAT_T:
        return "late"
    if t < CLOSE_T:
        return "force_flat"
    return "closed"


def session_phase_hk(now_hkt):
    """HK session: 09:30-12:00, 13:00-16:00 HKT.
    Entries 10:00-12:00 and 13:00-15:30 (opening range complete,
    no lunch entries, no entries last 30 min); lunch = hold only
    (market closed, exits impossible); force-flat 15:55-16:00."""
    if now_hkt.weekday() >= 5:
        return "closed"
    t = now_hkt.time()
    if t < dtime(9, 30):
        return "pre"
    if t < dtime(10, 0):
        return "open_no_entry"
    if t < dtime(12, 0):
        return "entry"
    if t < dtime(13, 0):
        return "lunch"
    if t <= dtime(15, 30):
        return "entry"
    if t < dtime(15, 55):
        return "late"
    if t < dtime(16, 0):
        return "force_flat"
    return "closed"


def _parse_update_time(s):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except (ValueError, TypeError):
            continue
    return None


class LiveSimRunner:
    def __init__(self, cfg, feed, broker, journal, dry_run=True,
                 poll_seconds=60, ctx=None, now_fn=None, sleep_fn=None,
                 print_fn=print, calendar=None,
                 allow_missing_calendar=False, fred=None,
                 calendar_note="", fred_note=""):
        self.cfg = cfg
        self.feed = feed
        self.journal = journal
        self.dry_run = dry_run
        # Dry-run fills are simulated locally even if a real paper broker
        # was passed in: nothing may reach Futu in dry-run mode.
        self.broker = MockBroker(cfg.slippage_bps,
                                 market=getattr(cfg, 'market', 'US'),
                                 stamp_exempt=getattr(cfg, 'stamp_exempt', frozenset())) if dry_run else broker
        self.poll_seconds = poll_seconds
        # ctx is only a fallback for tests/offline injection; the live
        # path builds a real per-symbol Context every poll (see
        # _context_for). calendar=None => event check fail-closed.
        self.ctx = ctx
        self.calendar = calendar
        self.allow_missing_calendar = allow_missing_calendar
        self.fred = fred or {}
        self.calendar_note = calendar_note
        self.fred_note = fred_note
        self.market = getattr(cfg, 'market', 'US')
        self.platform = getattr(cfg, 'platform', 'futu')
        self.bench = getattr(cfg, 'bench', 'SPY')
        self.bench_label = 'HSI(2800 proxy)' if self.market == 'HK' else 'SPY'
        self.now_fn = now_fn or (lambda: datetime.now(
            HKT if self.market == 'HK' else ET))
        self.sleep_fn = sleep_fn or time.sleep
        self.print = print_fn
        self.risk = RiskManager(cfg)
        self.bars = {}
        self.daily = {}
        self.trades = []
        self.position = None
        self._last_bar_refresh = None
        self._wait_logged = None
        self._prev_quotes = {}
        self._quality_prev = {}
        self._unchanged_polls = {}
        self._snapshot_failures = 0
        self._vix = None
        self._vix_source = None
        self._vix_retry_in = 0
        self._corp_jumps = {}

    # -- setup ------------------------------------------------------------
    def load_warmup(self):
        for s in self.feed.symbols():
            bars, daily = self.feed.warmup(s)
            self.bars[s] = list(bars)
            self.daily[s] = list(daily)
        for s in self.feed.symbols():
            status = corp_action_status(self.bars[s])
            if status["jumps"]:
                self._corp_jumps[s] = status
                self.journal.log({"type": "corp_action_jumps",
                                  "symbol": s, "jumps": status["jumps"],
                                  "post_jump_bars":
                                      status["post_jump_bars"],
                                  "blocked": status["blocked"],
                                  "note": "split/dividend-like jumps in "
                                          "warm-up bars (unadjusted); "
                                          "indicators use post-jump "
                                          "segment only, entries blocked "
                                          "until enough post-jump bars"})
        self.journal.log({
            "type": "live_sim_start", "dry_run": self.dry_run,
            "platform": self.platform,
            "market": self.market, "bench": self.bench,
            "symbols": self.feed.symbols(),
            "warmup_bars": {s: len(self.bars[s]) for s in self.bars},
            "kill_switch_file": self.cfg.kill_switch_file,
            "context_note": "macro/event/liquidity checks real, "
                            "fail-closed on missing data",
            "calendar_source": (self.calendar.source if self.calendar
                                else None),
            "calendar_note": self.calendar_note,
            "allow_missing_calendar": self.allow_missing_calendar,
            "fred_note": self.fred_note,
            "fred_series": sorted(self.fred)})
        self.print(f"warm-up loaded: "
                   + ", ".join(f"{s}={len(self.bars[s])} bars"
                               for s in self.feed.symbols()))

    # -- helpers ------------------------------------------------------------
    def _kill_switch_active(self):
        return os.path.exists(self.cfg.kill_switch_file)

    def _refresh_bars_if_due(self, now_et):
        if (self._last_bar_refresh is not None
                and (now_et - self._last_bar_refresh).total_seconds()
                < BAR_REFRESH_SECONDS):
            return
        for s in self.feed.symbols():
            try:
                bars = self.feed.refresh_bars(s)
            except Exception as e:  # keep last good bars, journal it
                self.journal.log({"type": "bar_refresh_error",
                                  "symbol": s, "error": str(e)})
                continue
            if bars:
                self.bars[s] = bars
                status = corp_action_status(bars)
                if status["jumps"]:
                    self._corp_jumps[s] = status
                else:
                    self._corp_jumps.pop(s, None)
        self._last_bar_refresh = now_et

    def _forming_bars(self, symbol, quote, today):
        """Completed bars + a forming bar from the live snapshot."""
        bars = [b for b in self.bars[symbol]]
        sess = [b for b in bars if b.t[:10] == today]
        last = quote["last"]
        if sess and bars[-1].t[:10] == today:
            cur = bars[-1]
            # snapshot volume is cumulative for the day; the forming bar
            # gets whatever volume is not in earlier completed bars
            prior_vol = sum(b.v for b in sess[:-1])
            forming = Bar(t=cur.t, o=cur.o,
                          h=max(cur.h, last), l=min(cur.l, last),
                          c=last,
                          v=max(cur.v, quote["volume"] - prior_vol))
            return bars[:-1] + [forming]
        # no bar for today yet (just after open): synthesise from snapshot
        o = quote["open"] or last
        return bars + [Bar(t=f"{today} 09:30", o=o,
                           h=max(quote["high"] or last, last),
                           l=min(quote["low"] or last, last),
                           c=last, v=quote["volume"])]

    def _spy_ret_pct(self, quotes):
        spy = quotes.get(self.bench) or {}
        if spy.get("open") and spy.get("last"):
            return (spy["last"] / spy["open"] - 1) * 100
        return 0.0

    # -- orders -------------------------------------------------------------
    def _place(self, symbol, side, shares, ref_price, ts, purpose):
        """Single choke point for every order. Kill switch checked here."""
        kill = self._kill_switch_active()
        self.journal.log({
            "type": "order_attempt", "time": ts, "purpose": purpose,
            "symbol": symbol, "side": side, "shares": shares,
            "ref_price_usd": ref_price, "ref_price": ref_price,
            "market": self.market, "platform": self.platform,
            "currency": "HKD" if self.market == "HK" else "USD",
            "dry_run": self.dry_run,
            "kill_switch_active": kill,
            "order_placed": not self.dry_run})
        if kill and purpose == "entry":
            raise RuntimeError("kill switch active: entry order blocked")
        return self.broker.market_order(symbol, side, shares, ref_price, ts)

    def _maybe_exit(self, ts, quotes, force=False):
        pos = self.position
        quote = quotes.get(pos["symbol"]) or {}
        price = quote.get("last") or 0
        if price <= 0:
            return False
        long = pos["direction"] == "long"
        reason = None
        if long and price <= pos["stop_usd"]:
            reason = "stop"
        elif long and price >= pos["target_usd"]:
            reason = "target"
        elif not long and price >= pos["stop_usd"]:
            reason = "stop"
        elif not long and price <= pos["target_usd"]:
            reason = "target"
        elif force:
            reason = "force_flat_no_overnight"
        if reason is None:
            return False
        side = "sell" if long else "buy"
        fill = self._place(pos["symbol"], side, pos["shares"], price, ts,
                           purpose="exit")
        gross = (fill.price_usd - pos["entry_fill_usd"]) * pos["shares"] \
            * (1 if long else -1)
        pnl_ccy = gross - pos["entry_fee_usd"] - fill.fee_usd
        # HK: prices/fees already HKD, no FX. US: convert at cfg rate.
        pnl_hkd = round(pnl_ccy if self.market == "HK"
                        else pnl_ccy * self.cfg.fx_usd_hkd, 2)
        trade = {**pos, "platform": self.platform,
                 "exit_time": ts, "exit_reason": reason,
                 "exit_fill_usd": fill.price_usd,
                 "exit_fee_usd": fill.fee_usd, "pnl_hkd": pnl_hkd,
                 "dry_run": self.dry_run}
        self.trades.append(trade)
        self.journal.log({"type": "exit", **trade})
        self.risk.on_exit(pnl_hkd)
        self.position = None
        self.print(f"EXIT {trade['symbol']} {reason} @ {fill.price_usd} "
                   f"P&L HK${pnl_hkd:+.2f}"
                   f"{' (dry-run)' if self.dry_run else ' (paper)'}")
        return True

    def _fetch_vix(self):
        """US.VIX snapshot when the account has index permission.
        Failure is not fatal: macro falls back to FRED VIXCLS, then
        SPY realized vol. Retries at most every 15 polls."""
        if self._vix_retry_in > 0:
            self._vix_retry_in -= 1
            return self._vix, self._vix_source
        try:
            q = self.feed.snapshot_codes(["VIX"]).get("VIX") or {}
            last = q.get("last") or 0
            if last > 0:
                self._vix, self._vix_source = last, "futu_vix_quote"
                return self._vix, self._vix_source
            raise RuntimeError("VIX quote empty (no index permission?)")
        except Exception as e:
            self._vix, self._vix_source = None, None
            self._vix_retry_in = 15
            self.journal.log({"type": "vix_unavailable", "error": str(e),
                              "note": "macro falls back to FRED VIXCLS / "
                                      "SPY realized vol"})
            return None, None

    def _indicator_bars(self, symbol, bars):
        """Bars/daily closes for indicators: post-jump segment only
        when a corp-action jump is present, so SMA/EMA/RSI/Hurst are
        never computed across an unadjusted split/dividend jump."""
        status = corp_action_status(bars)
        if not status["jumps"]:
            return bars, self.daily[symbol], status
        post = [b for b in bars if b.t[:10] >= status["truncate_from"]]
        by_day = {}
        for b in post:
            by_day[b.t[:10]] = b.c
        days = sorted(by_day)
        daily = [by_day[d] for d in days[:-1]] if len(days) > 1 else []
        return post, daily, status

    def _context_for(self, symbol, quote, today_date, spy_ret, vix,
                     vix_source):
        """Real per-symbol Context: macro + event + liquidity + quality."""
        if self.ctx is not None:      # injected context (tests/offline)
            return self.ctx
        _bpd = 11 if self.market == "HK" else 13  # 30-min bars/day
        macro_long = evaluate_macro("long", spy_ret, vix=vix,
                                    vix_source=vix_source,
                                    spy_bars=self.bars.get(self.bench),
                                    fred=self.fred,
                                    bench_label=self.bench_label,
                                    bars_per_day=_bpd)
        macro_short = evaluate_macro("short", spy_ret, vix=vix,
                                     vix_source=vix_source,
                                     spy_bars=self.bars.get(self.bench),
                                     fred=self.fred,
                                     bench_label=self.bench_label,
                                     bars_per_day=_bpd)
        fail_closed = []
        if self.calendar is not None:
            event = evaluate_event(symbol, today_date, self.calendar,
                                   allow_missing=
                                   self.allow_missing_calendar)
            if not event.evaluated and not self.allow_missing_calendar:
                fail_closed.append("event_background_fail_closed")
            elif not event.passed and event.evaluated and \
                    "fail-closed" in event.reason:
                fail_closed.append("event_background_fail_closed")
        else:
            from .context_checks import CheckResult
            event = CheckResult(
                False, "no_calendar",
                "no earnings calendar loaded"
                + (" but --allow-missing-calendar set: event check "
                   "waived (unevaluated, excluded from score)"
                   if self.allow_missing_calendar
                   else ": event check fail-closed"),
                {"calendar_stale": True, "earnings_distance_days": None},
                evaluated=False)
            if not self.allow_missing_calendar:
                fail_closed.append("event_background_fail_closed")
        if macro_long.source == "macro_no_data":
            fail_closed.append("macro_regime_fail_closed")
        borrow = evaluate_borrow(symbol, quote,
                                 getattr(self.cfg, "borrow_allowlist", ()))
        liq_long = evaluate_liquidity(quote, "long")
        liq_short = evaluate_liquidity(quote, "short")
        quality = evaluate_quote_quality(quote,
                                         self._quality_prev.get(symbol))
        halted = self._unchanged_polls.get(symbol, 0) >= 5
        corp = corp_action_status(self.bars.get(symbol, []))
        corp_blocked = corp["blocked"]
        quality_pass = quality.passed and not halted and not corp_blocked
        details = {
            "check_sources": {
                "macro_regime": macro_long.source,
                "event_background": event.source,
                "liquidity": liq_long.source,
                "borrow": borrow.source,
                "data_quality": quality.source},
            "macro": macro_long.as_dict(),
            "event": event.as_dict(),
            "liquidity_long": liq_long.as_dict(),
            "liquidity_short": liq_short.as_dict(),
            "borrow": borrow.as_dict(),
            "data_quality": {**quality.as_dict(), "halted": halted,
                             "unchanged_polls":
                                 self._unchanged_polls.get(symbol, 0),
                             "corp_action": corp,
                             "corp_action_blocked": corp_blocked},
            "vix": macro_long.detail.get("vix"),
            "spread_pct": liq_long.detail.get("spread_pct"),
            "earnings_distance_days":
                event.detail.get("earnings_distance_days"),
        }
        return Context(
            macro_pass_long=macro_long.passed,
            macro_pass_short=macro_short.passed,
            macro_evaluated_long=macro_long.evaluated,
            macro_evaluated_short=macro_short.evaluated,
            borrow_pass=borrow.passed,
            fail_closed_blockers=tuple(fail_closed),
            event_pass=event.passed,
            event_evaluated=event.evaluated,
            note="real checks: macro/event/liquidity/quality, "
                 "fail-closed on missing data",
            liquidity_pass_long=liq_long.passed,
            liquidity_pass_short=liq_short.passed,
            quality_pass=quality_pass,
            details=details)

    def _maybe_enter(self, ts, today, quotes):
        spy_ret = self._spy_ret_pct(quotes)
        vix, vix_source = (None, None) if (self.ctx is not None
                                           or self.market == "HK"
                                           or self.platform == "alpaca_paper") \
            else self._fetch_vix()
        today_date = datetime.strptime(today, "%Y-%m-%d").date()
        best = None
        best_seen = None
        best_seen_cand = None
        for sym in self.cfg.watchlist:
            quote = quotes.get(sym) or {}
            if not quote.get("last"):
                continue
            bars = self._forming_bars(sym, quote, today)
            bars, daily, _corp = self._indicator_bars(sym, bars)
            if len(bars) < 2:
                continue
            ctx = self._context_for(sym, quote, today_date, spy_ret,
                                    vix, vix_source)
            for cand in evaluate(self.cfg, sym, bars, daily,
                                 spy_ret, ctx):
                if best_seen is None or cand.checks_passed > best_seen[1]:
                    best_seen = (sym, cand.checks_passed, cand.direction)
                    best_seen_cand = cand
                if cand.is_entry and (best is None
                                      or cand.checks_passed
                                      > best.checks_passed):
                    best = cand
        # Per-poll attribution record (additive journal fields; old
        # record types unchanged).
        if best_seen_cand is not None:
            c = best_seen_cand
            self.journal.log({
                "type": "scan_decision", "time": ts, "symbol": c.symbol,
                "instrument_type": c.instrument_type,
                "market": self.market, "platform": self.platform,
                "direction": c.direction,
                "checks_passed": f"{c.checks_passed}/{c.checks_total}",
                "checks": c.checks, "blockers": c.blockers,
                "unevaluated": c.unevaluated,
                "economics": c.economics,
                "is_entry": c.is_entry, "details": c.details,
                "dry_run": self.dry_run})
        if best is None:
            if best_seen:
                self.print(f"no entry signal (best {best_seen[0]} "
                           f"{best_seen[2]} {best_seen[1]}/{best_seen_cand.checks_total}, need "
                           f">=7/10 + structure + economics + liquidity"
                           f"{'; blockers: ' + ','.join(best_seen_cand.blockers) if best_seen_cand and best_seen_cand.blockers else ''})")
            return
        approved, reason = self.risk.approve_entry(best)
        self.journal.log({
            "type": "entry_decision", "time": ts, "symbol": best.symbol,
            "instrument_type": best.instrument_type,
            "market": self.market, "platform": self.platform,
            "direction": best.direction,
            "checks_passed": f"{best.checks_passed}/{best.checks_total}",
            "checks": best.checks, "blockers": best.blockers,
            "unevaluated": best.unevaluated,
            "entry_usd": best.entry_usd,
            "stop_usd": best.stop_usd, "target_usd": best.target_usd,
            "shares": best.shares, "economics": best.economics,
            "context_note": "real checks, fail-closed on missing data",
            "details": best.details,
            "check_sources": best.details.get("check_sources"),
            "vix": best.details.get("vix"),
            "spread_pct": best.details.get("spread_pct"),
            "earnings_distance_days":
                best.details.get("earnings_distance_days"),
            "approved": approved,
            "risk_reason": reason, "dry_run": self.dry_run,
            "would_place_order": approved and self.dry_run})
        if not approved:
            self.print(f"signal {best.symbol} {best.checks_passed}/{best.checks_total} "
                       f"BLOCKED by risk: {reason}")
            return
        side = "buy" if best.direction == "long" else "sell"
        fill = self._place(best.symbol, side, best.shares, best.entry_usd,
                           ts, purpose="entry")
        self.position = {"symbol": best.symbol,
                         "instrument_type": best.instrument_type,
                         "direction": best.direction,
                         "shares": best.shares, "entry_time": ts,
                         "entry_fill_usd": fill.price_usd,
                         "entry_fee_usd": fill.fee_usd,
                         "stop_usd": best.stop_usd,
                         "target_usd": best.target_usd,
                         "checks_passed": best.checks_passed,
                         "entry_checks": best.checks,
                         "entry_details": best.details}
        self.risk.on_entry(self.position)
        self.print(f"{'WOULD BUY (dry-run, nothing sent)' if self.dry_run else 'PAPER BUY'} "
                   f"{best.symbol} x{best.shares} @ {fill.price_usd} "
                   f"stop {best.stop_usd} target {best.target_usd} "
                   f"({best.checks_passed}/{best.checks_total})")

    # -- main loop ------------------------------------------------------------
    def step(self):
        """One poll cycle. Returns False when the runner should stop."""
        now_et = self.now_fn()
        phase = (session_phase_hk(now_et) if self.market == "HK"
                 else session_phase(now_et))
        ts = now_et.strftime("%Y-%m-%d %H:%M:%S "
                             + ("HKT" if self.market == "HK" else "ET"))
        today = now_et.strftime("%Y-%m-%d")
        self.risk.new_day(today)

        if phase in ("pre", "closed"):
            if self.position is not None:
                # Should not happen (force-flat runs first), but never
                # carry a position overnight without one exit attempt.
                try:
                    quotes = self.feed.snapshot()
                    self._maybe_exit(ts, quotes, force=True)
                except Exception as e:
                    self.journal.log({"type": "after_close_exit_error",
                                      "error": str(e)})
                    self.print(f"WARNING: position still open after close "
                               f"and exit failed: {e}. Check Futu paper "
                               f"account manually.")
            if self._wait_logged != phase:
                self.print(f"{ts} market {phase}: no trading. "
                           + ("HK session 09:30-12:00, 13:00-16:00 HKT."
                              if self.market == "HK" else
                              "US regular session 09:30-16:00 ET."))
                self.journal.log({"type": "waiting", "time": ts,
                                  "phase": phase})
                self._wait_logged = phase
            return phase == "pre"   # stop after close; wait before open

        self._wait_logged = None
        try:
            quotes = self.feed.snapshot()
            self._snapshot_failures = 0
        except Exception as e:
            # OpenD disconnect / transient failure: exponential backoff,
            # keep trying (position exits resume when quotes return).
            self._snapshot_failures += 1
            backoff = min(300, self.poll_seconds
                          * (2 ** min(self._snapshot_failures, 4)))
            self.journal.log({"type": "snapshot_error", "time": ts,
                              "error": str(e),
                              "consecutive_failures":
                                  self._snapshot_failures,
                              "backoff_seconds": backoff,
                              "position_open": self.position is not None})
            self.print(f"{ts} snapshot failed ({e}); reconnect backoff "
                       f"{backoff:.0f}s "
                       f"(failure #{self._snapshot_failures})")
            if self.position is not None:
                self.print("WARNING: position open while quotes are "
                           "down; stop/target cannot be checked until "
                           "OpenD reconnects.")
            self.sleep_fn(backoff)
            return True
        # halt tracking: unchanged last+volume+update_time across polls
        self._quality_prev = self._prev_quotes
        for sym, q in quotes.items():
            prev = self._prev_quotes.get(sym)
            if prev and q.get("last") == prev.get("last") \
                    and q.get("volume") == prev.get("volume") \
                    and q.get("update_time") == prev.get("update_time"):
                self._unchanged_polls[sym] = \
                    self._unchanged_polls.get(sym, 0) + 1
            else:
                self._unchanged_polls[sym] = 0
        self._prev_quotes = dict(quotes)

        spy = quotes.get(self.bench) or {}
        upd = _parse_update_time(spy.get("update_time", ""))
        stale = False
        if upd is not None:
            # update_time is ET wall time from OpenD
            age = (now_et.replace(tzinfo=None) - upd).total_seconds()
            stale = age > STALE_QUOTE_SECONDS
        cal_src = self.calendar.source if self.calendar else "none"
        self.print(f"{ts} phase={phase} {self.bench_label}={spy.get('last')} "
                   f"quote_time={spy.get('update_time')}"
                   f"{' STALE' if stale else ''} "
                   f"VIX={self._vix if self._vix is not None else 'fallback'} "
                   f"cal={cal_src} "
                   f"position={self.position['symbol'] if self.position else 'none'} "
                   f"{'[DRY-RUN]' if self.dry_run else '[PAPER ORDERS]'}")

        if phase == "lunch":
            # HK lunch break: market closed. Hold position, no entries,
            # no exit attempts until 13:00 reopen.
            if self._wait_logged != "lunch":
                self.print(f"{ts} HK lunch break: holding, no trading "
                           f"until 13:00 HKT.")
                self.journal.log({"type": "waiting", "time": ts,
                                  "phase": "lunch", "market": "HK",
                                  "position_open":
                                      self.position is not None})
                self._wait_logged = "lunch"
            return True
        if self.position is not None:
            self._maybe_exit(ts, quotes,
                             force=phase in ("force_flat",))
            return True
        if phase != "entry":
            return True
        if stale:
            self.journal.log({"type": "entry_blocked_stale_quote",
                              "time": ts,
                              "spy_update_time": spy.get("update_time"),
                              "bench": self.bench})
            self.print("entries blocked: stale quote (market may be "
                       "closed / half-day / OpenD disconnected)")
            return True
        self._refresh_bars_if_due(now_et)
        self._maybe_enter(ts, today, quotes)
        return True

    def run(self, max_steps=None):
        self.load_warmup()
        steps = 0
        try:
            while True:
                keep_going = self.step()
                steps += 1
                if not keep_going:
                    break
                if max_steps and steps >= max_steps:
                    break
                self.sleep_fn(self.poll_seconds)
        except KeyboardInterrupt:
            self.print("\nCtrl+C received.")
            if self.position is not None:
                self.print("position open: attempting force-flat before exit")
                try:
                    ts = self.now_fn().strftime("%Y-%m-%d %H:%M:%S "
                                            + ("HKT" if self.market == "HK" else "ET"))
                    self._maybe_exit(ts, self.feed.snapshot(), force=True)
                except Exception as e:
                    self.journal.log({"type": "interrupt_exit_error",
                                      "error": str(e)})
                    self.print(f"WARNING: force-flat failed: {e}. "
                               f"Check Futu paper account manually.")
        summary = summarise(self.trades)
        summary.update({"dry_run": self.dry_run, "market": self.market,
                        "platform": self.platform,
                        "steps": steps,
                        "open_position": bool(self.position)})
        self.journal.log({"type": "live_sim_summary", **summary})
        return summary
