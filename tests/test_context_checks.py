"""Macro/event/liquidity/quality check tests. No network, no OpenD:
Finnhub/FRED fetchers get fake openers. Run:
python3 tests/test_context_checks.py
"""
import io
import math
import json
import os
import sys
import tempfile
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from futu_sim.config import Config  # noqa: E402
from futu_sim.context_checks import (  # noqa: E402
    EarningsCalendar, corp_action_jumps, corp_action_status,
    evaluate_borrow, evaluate_event, evaluate_liquidity,
    evaluate_macro, evaluate_quote_quality, load_calendar, load_fred,
    trading_days_between)
from futu_sim.strategy import Bar, Context, evaluate  # noqa: E402

TODAY = date(2026, 12, 16)  # Wednesday


def _cal(earnings=None, updated="2026-12-15", events=None):
    return EarningsCalendar(data={
        "updated_at": updated,
        "earnings": earnings if earnings is not None
        else {"NVDA": [], "PFE": []},
        "major_events": events or []})


def test_trading_days():
    assert trading_days_between(TODAY, TODAY) == 0
    assert trading_days_between(TODAY, date(2026, 12, 18)) == 2  # Fri
    assert trading_days_between(TODAY, date(2026, 12, 21)) == 3  # Mon
    assert trading_days_between(TODAY, date(2026, 12, 15)) == -1


def test_earnings_block_window():
    cal = _cal({"NVDA": ["2026-12-18"], "PFE": ["2027-02-02"]})
    r = evaluate_event("NVDA", TODAY, cal)
    assert not r.passed and r.detail["earnings_distance_days"] == 2
    r = evaluate_event("PFE", TODAY, cal)
    assert r.passed and r.detail["next_earnings"] == "2027-02-02"
    # earnings yesterday still blocks (post-earnings volatility)
    cal = _cal({"NVDA": ["2026-12-15"]})
    assert not evaluate_event("NVDA", TODAY, cal).passed
    # major event tomorrow blocks everyone
    cal = _cal(events=[{"date": "2026-12-17", "label": "FOMC",
                        "symbols": []}])
    r = evaluate_event("NVDA", TODAY, cal)
    assert not r.passed and "FOMC" in r.reason


def test_stale_calendar_fail_closed_and_flag():
    stale = _cal(updated="2026-12-01")          # 15 days old
    r = evaluate_event("NVDA", TODAY, stale)
    assert not r.passed and "fail-closed" in r.reason
    r = evaluate_event("NVDA", TODAY, stale, allow_missing=True)
    assert not r.passed and not r.evaluated and "waived" in r.reason
    missing = EarningsCalendar(path="/nonexistent/earnings_calendar.json")
    assert not evaluate_event("NVDA", TODAY, missing).passed
    # symbol absent from a fresh calendar is missing data, not a pass
    cal = _cal({"PFE": []})
    assert not evaluate_event("NVDA", TODAY, cal).passed
    r = evaluate_event("NVDA", TODAY, cal, allow_missing=True)
    assert not r.passed and not r.evaluated
    # shipped template: no real dates, all watchlist symbols present,
    # updated_at null => stale/fail-closed until the user fills it in
    here = os.path.join(os.path.dirname(__file__), "..",
                        "earnings_calendar.example.json")
    shipped = EarningsCalendar(path=here)
    assert all(shipped.earnings_dates(s) is not None
               for s in Config().watchlist)
    assert shipped.staleness(TODAY) is not None


def test_finnhub_overlay_and_fallback():
    payload = {"earningsCalendar": [
        {"symbol": "NVDA", "date": "2026-12-17"},
        {"symbol": "XXXX", "date": "2026-12-17"}]}

    def opener(url):
        assert "finnhub.io" in url
        return io.BytesIO(json.dumps(payload).encode())

    with tempfile.TemporaryDirectory() as d:
        cal, note = load_calendar(
            os.path.join(d, "none.json"), ["NVDA", "PFE"], TODAY,
            cache_dir=d, env={"FINNHUB_API_KEY": "test-key"},
            opener=opener)
        assert cal.source == "finnhub", note
        assert not evaluate_event("NVDA", TODAY, cal).passed
        assert evaluate_event("PFE", TODAY, cal).passed
        # second load hits the daily cache, no network needed
        cal2, _ = load_calendar(
            os.path.join(d, "none.json"), ["NVDA", "PFE"], TODAY,
            cache_dir=d, env={"FINNHUB_API_KEY": "test-key"},
            opener=lambda u: (_ for _ in ()).throw(OSError("down")))
        assert cal2.source == "finnhub_cache"
        # fetch failure with no cache falls back to static, loudly
        cal3, note3 = load_calendar(
            os.path.join(d, "none.json"), ["NVDA"], TODAY,
            cache_dir=os.path.join(d, "sub"),
            env={"FINNHUB_API_KEY": "test-key"},
            opener=lambda u: (_ for _ in ()).throw(OSError("down")))
        assert cal3.source == "static_file" and "fell back" in note3
    # no key => static file, note says how to enable
    cal, note = load_calendar("/nonexistent/x.json", ["NVDA"], TODAY,
                              env={})
    assert cal.source == "static_file" and "FINNHUB_API_KEY" in note


def _spy_bars(vol=0.001):
    bars, price = [], 600.0
    for d in range(1, 10):
        for i in range(13):
            price *= (1 + (vol if i % 2 else -vol))
            bars.append(Bar(f"2026-12-{d:02d} 10:00", price, price,
                            price, price, 1000))
    return bars


def test_macro_vix_and_spy_move():
    assert evaluate_macro("long", 0.5, vix=18).passed
    r = evaluate_macro("long", 0.5, vix=40)
    assert not r.passed and r.detail["vix"] == 40
    # SPY crashing blocks longs, not shorts (vol calm)
    assert not evaluate_macro("long", -3.0, vix=20).passed
    assert evaluate_macro("short", -3.0, vix=20).passed
    assert not evaluate_macro("short", 3.0, vix=20).passed
    # no VIX quote: FRED VIXCLS next
    fred = {"VIXCLS": {"value": 38.0, "date": "2026-12-15"},
            "DGS10": {"value": 4.2, "date": "2026-12-15"}}
    r = evaluate_macro("long", 0.0, fred=fred)
    assert not r.passed and r.source == "fred_vixcls_daily"
    assert r.detail["fred_dgs10"] == 4.2
    # no VIX, no FRED: SPY realized vol fallback pass is DEGRADED:
    # waived from the score, never counted as a pass (2026-12-16 fix)
    r = evaluate_macro("long", 0.0, spy_bars=_spy_bars())
    assert not r.passed and not r.evaluated
    assert r.source == "spy_realized_vol_fallback"
    assert "waived" in r.reason
    # fallback FAIL stays evaluated and blocks
    r = evaluate_macro("long", 0.0, spy_bars=_spy_bars(vol=0.01))
    assert not r.passed and r.evaluated
    r = evaluate_macro("long", -3.0, spy_bars=_spy_bars())
    assert not r.passed and r.evaluated  # SPY move against direction
    # nothing at all: fail closed, unevaluated
    r = evaluate_macro("long", 0.0)
    assert not r.passed and not r.evaluated


def test_fred_load_and_fallback():
    def opener(url):
        assert "stlouisfed.org" in url
        body = {"observations": [{"date": "2026-12-15", "value": "18.5"}]}
        return io.BytesIO(json.dumps(body).encode())

    with tempfile.TemporaryDirectory() as d:
        values, note = load_fred(TODAY, cache_dir=d,
                                 env={"FRED_API_KEY": "k"}, opener=opener)
        assert values["VIXCLS"]["value"] == 18.5, note
        values2, _ = load_fred(
            TODAY, cache_dir=d, env={"FRED_API_KEY": "k"},
            opener=lambda u: (_ for _ in ()).throw(OSError("down")))
        assert values2["VIXCLS"]["value"] == 18.5  # daily cache
    values, note = load_fred(TODAY, env={})
    assert values == {} and "not configured" in note


def test_liquidity_spread_imbalance_missing():
    good = {"bid": 99.99, "ask": 100.01, "bid_size": 500,
            "ask_size": 500}
    assert evaluate_liquidity(good, "long").passed
    wide = {"bid": 99.80, "ask": 100.20, "bid_size": 500,
            "ask_size": 500}
    r = evaluate_liquidity(wide, "long")
    assert not r.passed and r.detail["spread_pct"] > 0.15
    # ask-heavy book: blocks long, fine for short
    skewed = {"bid": 99.99, "ask": 100.01, "bid_size": 100,
              "ask_size": 1000}
    assert not evaluate_liquidity(skewed, "long").passed
    assert evaluate_liquidity(skewed, "short").passed
    # missing book data fails, never assumed
    assert not evaluate_liquidity({"last": 100}, "long").passed
    assert not evaluate_liquidity({}, "long").passed
    assert not evaluate_liquidity(
        {"bid": 100, "ask": 100.01, "bid_size": 0, "ask_size": 0},
        "long").passed


def test_quote_quality_and_corp_jumps():
    assert evaluate_quote_quality({"last": 100, "bid": 99.99,
                                   "ask": 100.01}).passed
    assert not evaluate_quote_quality({"last": 0}).passed
    # last far from book mid = bad tick
    assert not evaluate_quote_quality(
        {"last": 110, "bid": 99.99, "ask": 100.01}).passed
    # huge jump, no volume change = bad tick; with volume = real move
    prev = {"last": 100, "volume": 1000}
    assert not evaluate_quote_quality(
        {"last": 112, "volume": 1000}, prev).passed
    assert evaluate_quote_quality(
        {"last": 112, "volume": 5000}, prev).passed
    bars = [Bar("2026-12-14 15:30", 100, 100, 100, 100, 1),
            Bar("2026-12-15 15:30", 50, 50, 50, 50, 1),   # 2:1 split
            Bar("2026-12-16 15:30", 51, 51, 51, 51, 1)]
    jumps = corp_action_jumps(bars)
    assert len(jumps) == 1 and jumps[0]["pct"] == -50.0


def test_gate_liquidity_quality_mandatory():
    """A candidate passing 7/10 + structure + economics is still not
    an entry when liquidity or data quality fails."""
    cfg = Config()
    bars = []
    price = 100.0
    for d in range(1, 29):
        for i in range(13):
            price *= 1.001
            bars.append(Bar(f"2026-11-{d:02d} {9 + (30 + i * 30) // 60:02d}"
                            f":{(30 + i * 30) % 60:02d}",
                            price, price * 1.001, price * 0.999, price,
                            2_000_000))
    daily = [100.0] * 60
    base = Context(macro_pass_long=True, event_pass=True,
                   liquidity_pass_long=True, quality_pass=True,
                   details={"check_sources": {"macro_regime": "test"}})
    cands = evaluate(cfg, "NVDA", bars, daily, 0.0, base)
    long_cand = [c for c in cands if c.direction == "long"][0]
    assert long_cand.details["check_sources"]["macro_regime"] == "test"
    for bad in (Context(macro_pass_long=True, event_pass=True,
                        liquidity_pass_long=False, quality_pass=True),
                Context(macro_pass_long=True, event_pass=True,
                        liquidity_pass_long=True, quality_pass=False)):
        cand = [c for c in evaluate(cfg, "NVDA", bars, daily, 0.0, bad)
                if c.direction == "long"][0]
        assert not cand.is_entry
        assert ("liquidity" in cand.blockers
                or "data_quality" in cand.blockers)



class _FakeFeed:
    """Minimal feed: warmup bars + snapshot with book data."""
    def __init__(self, book=True, fail_snapshots=0):
        self.book = book
        self.fail_snapshots = fail_snapshots
        self.snapshot_calls = 0

    def symbols(self):
        return Config().watchlist + ["SPY"]

    def warmup(self, symbol):
        bars, price = [], 100.0
        for d in range(1, 29):
            for i in range(13):
                price *= 1.001
                bars.append(Bar(
                    f"2026-11-{d:02d} {9 + (30 + i * 30) // 60:02d}"
                    f":{(30 + i * 30) % 60:02d}",
                    price, price * 1.001, price * 0.999, price,
                    2_000_000))
        # today (2026-12-16) opening range bar
        bars.append(Bar("2026-12-16 09:30", price, price * 1.001,
                        price * 0.999, price, 2_000_000))
        return bars, [100.0] * 60

    def snapshot(self):
        self.snapshot_calls += 1
        if self.snapshot_calls <= self.fail_snapshots:
            raise RuntimeError("OpenD disconnected (fake)")
        out = {}
        for sym in self.symbols():
            q = {"last": 145.0, "open": 144.0, "high": 146.0,
                 "low": 143.0, "volume": 5_000_000,
                 "update_time": "2026-12-16 11:00:00"}
            if self.book:
                q.update({"bid": 144.99, "ask": 145.01,
                          "bid_size": 800, "ask_size": 700})
            out[sym] = q
        return out

    def snapshot_codes(self, symbols):
        return {s: {"last": 0} for s in symbols}  # no VIX permission

    def refresh_bars(self, symbol):
        return self.warmup(symbol)[0]


def _live_runner(calendar, feed=None, allow_missing=False):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from futu_sim.broker import MockBroker
    from futu_sim.journal import Journal
    from futu_sim.live import LiveSimRunner
    cfg = Config()
    cfg.kill_switch_file = "/nonexistent/KILL"
    tmp = tempfile.TemporaryDirectory()
    journal = Journal(os.path.join(tmp.name, "j.jsonl"))
    now = datetime(2026, 12, 16, 11, 0,
                   tzinfo=ZoneInfo("America/New_York"))
    runner = LiveSimRunner(cfg, feed or _FakeFeed(), MockBroker(5),
                           journal, dry_run=True, poll_seconds=0,
                           now_fn=lambda: now, sleep_fn=lambda s: None,
                           print_fn=lambda *a: None, calendar=calendar,
                           allow_missing_calendar=allow_missing)
    runner._tmp = tmp
    return runner, journal


def test_live_event_block_and_attribution_journal():
    # NVDA earnings tomorrow: event check must fail in the real
    # context, and every poll journals scan_decision attribution.
    cal = _cal({s: (["2026-12-17"] if s == "NVDA" else [])
                for s in Config().watchlist})
    runner, journal = _live_runner(cal)
    runner.run(max_steps=1)
    journal.close()
    scans = [r for r in journal.records if r["type"] == "scan_decision"]
    assert scans, "no scan_decision attribution record"
    start = [r for r in journal.records
             if r["type"] == "live_sim_start"][0]
    assert start["calendar_source"] == "static_file"
    assert "assumed" not in start["context_note"]
    # context builder directly: NVDA event fails, PFE passes,
    # liquidity from book passes, macro via SPY realized vol
    ctx = runner._context_for("NVDA", _FakeFeed().snapshot()["NVDA"],
                              TODAY, 0.5, None, None)
    assert ctx.event_pass is False
    assert ctx.details["earnings_distance_days"] == 1
    assert ctx.liquidity_pass_long is True
    assert ctx.details["check_sources"]["event_background"] == \
        "static_file"
    ctx = runner._context_for("PFE", _FakeFeed().snapshot()["PFE"],
                              TODAY, 0.5, None, None)
    assert ctx.event_pass is True


def test_live_missing_book_and_stale_calendar_block():
    runner, journal = _live_runner(_cal(updated="2026-12-01"),
                                   feed=_FakeFeed(book=False))
    runner.load_warmup()
    ctx = runner._context_for("NVDA", {"last": 145.0}, TODAY, 0.0,
                              None, None)
    journal.close()
    assert ctx.event_pass is False          # stale calendar
    assert ctx.liquidity_pass_long is False  # no book data
    runner, journal = _live_runner(_cal(updated="2026-12-01"),
                                   allow_missing=True)
    runner.load_warmup()
    ctx = runner._context_for("NVDA", _FakeFeed().snapshot()["NVDA"],
                              TODAY, 0.0, None, None)
    journal.close()
    assert ctx.event_pass is False          # waived != pass
    assert ctx.event_evaluated is False     # waived: excluded from score


def test_live_snapshot_backoff_reconnect():
    feed = _FakeFeed(fail_snapshots=2)
    runner, journal = _live_runner(_cal({s: [] for s in
                                         Config().watchlist}),
                                   feed=feed)
    runner.run(max_steps=3)   # 2 failures with backoff, then success
    journal.close()
    errors = [r for r in journal.records
              if r["type"] == "snapshot_error"]
    assert len(errors) == 2
    assert errors[0]["backoff_seconds"] <= errors[1]["backoff_seconds"]
    assert runner._snapshot_failures == 0   # reset after reconnect


def _rising_bars(days=28, start=100.0):
    bars, price = [], start
    for d in range(1, days + 1):
        for i in range(13):
            price *= 1.001
            bars.append(Bar(f"2026-11-{d:02d} {9 + (30 + i * 30) // 60:02d}"
                            f":{(30 + i * 30) % 60:02d}",
                            price, price * 1.001, price * 0.999, price,
                            2_000_000))
    return bars


def test_waived_checks_excluded_from_score():
    """2026-12-15 journal: event waived + macro fallback counted as
    passes (7/10 was really 5/8). Waived checks must leave both
    numerator and denominator; gate still needs >=7 evaluated."""
    cfg = Config()
    bars, daily = _rising_bars(), [100.0] * 60
    ctx = Context(macro_pass_long=False, macro_evaluated_long=False,
                  event_pass=False, event_evaluated=False,
                  liquidity_pass_long=True, quality_pass=True)
    cand = [c for c in evaluate(cfg, "NVDA", bars, daily, 0.0, ctx)
            if c.direction == "long"][0]
    assert cand.checks_total == 8, cand
    assert set(cand.unevaluated) == {"macro_regime", "event_background"}
    assert cand.checks_passed <= 8
    assert not cand.checks["macro_regime"]
    assert not cand.checks["event_background"]
    # fail-closed (no waiver) blocks outright regardless of score
    ctx2 = Context(macro_pass_long=True, event_pass=False,
                   event_evaluated=False, liquidity_pass_long=True,
                   quality_pass=True,
                   fail_closed_blockers=("event_background_fail_closed",))
    cand2 = [c for c in evaluate(cfg, "NVDA", bars, daily, 0.0, ctx2)
             if c.direction == "long"][0]
    assert not cand2.is_entry
    assert "event_background_fail_closed" in cand2.blockers


def test_borrow_confirmation_gate():
    # unknown borrow: blocked, clearly journalled reason
    r = evaluate_borrow("NVDA", {"last": 100})
    assert not r.passed and r.source == "borrow_not_confirmed"
    # verified Futu fields, all NaN (a paper account 2026-12-16): block
    nan = float("nan")
    r = evaluate_borrow("NVDA", {"enable_short_sell": nan,
                                 "short_sell_rate": nan,
                                 "short_available_volume": nan})
    assert not r.passed and r.source == "borrow_not_confirmed"
    assert r.detail["enable_short_sell"] == "nan"
    assert r.detail["short_available_volume"] == "nan"
    assert "borrow_not_confirmed" in r.reason and "nan" in r.reason
    json.dumps(r.as_dict())  # journal-safe: no bare NaN
    # enable + sufficient volume confirms; rate journalled
    r = evaluate_borrow("NVDA", {"enable_short_sell": True,
                                 "short_available_volume": 500,
                                 "short_sell_rate": 0.5},
                        required_shares=100)
    assert r.passed and r.detail["short_sell_rate"] == 0.5
    assert evaluate_borrow("NVDA", {"enable_short_sell": 1,
                                    "short_available_volume": 100},
                           required_shares=100).passed
    # enable without volume (NaN or missing): fail-closed
    assert not evaluate_borrow("NVDA", {"enable_short_sell": True,
                                        "short_available_volume": nan}).passed
    assert not evaluate_borrow("NVDA", {"enable_short_sell": True}).passed
    # volume insufficient / disabled / legacy unverified flag: block
    assert not evaluate_borrow("NVDA", {"enable_short_sell": True,
                                        "short_available_volume": 50},
                               required_shares=100).passed
    assert not evaluate_borrow("NVDA", {"enable_short_sell": False,
                                        "short_available_volume": 500}).passed
    assert not evaluate_borrow("NVDA", {"shortable": True}).passed
    # snapshot NaN overrides allowlist (fail-closed)
    assert not evaluate_borrow("NVDA", {"enable_short_sell": nan,
                                        "short_available_volume": nan},
                               allowlist=("NVDA",)).passed
    # operator allowlist (default empty)
    assert evaluate_borrow("NVDA", {}, allowlist=("NVDA",)).passed
    assert not evaluate_borrow("PFE", {}, allowlist=("NVDA",)).passed
    # strategy: allow_shorts alone is not enough without borrow
    cfg = Config()
    cfg.allow_shorts = True
    bars, daily = _rising_bars(), [100.0] * 60
    ctx = Context(liquidity_pass_short=True, quality_pass=True,
                  borrow_pass=False)
    short = [c for c in evaluate(cfg, "NVDA", bars, daily, 0.0, ctx)
             if c.direction == "short"][0]
    assert not short.is_entry
    assert any("borrow_not_confirmed" in b for b in short.blockers)
    # default config: shorts disabled outright
    short = [c for c in evaluate(Config(), "NVDA", bars, daily, 0.0, ctx)
             if c.direction == "short"][0]
    assert not short.is_entry
    assert any("shorts disabled" in b for b in short.blockers)


def test_corp_action_status_and_truncation():
    # INTC-style -28.6% jump, then only a few post-jump bars: blocked
    bars = [Bar(f"2026-10-{d:02d} 15:30", 100, 100, 100, 100, 1)
            for d in range(20, 30)]
    bars.append(Bar("2026-10-30 15:30", 71.4, 71.4, 71.4, 71.4, 1))
    bars.append(Bar("2026-10-31 15:30", 72, 72, 72, 72, 1))
    st = corp_action_status(bars)
    assert st["jumps"][0]["pct"] == -28.6
    assert st["post_jump_bars"] == 2 and st["blocked"]
    # enough post-jump bars: unblocked, indicators use post segment
    bars += [Bar(f"2026-11-{(i % 28) + 1:02d} 10:00", 72, 72, 72, 72, 1)
             for i in range(70)]
    st = corp_action_status(bars)
    assert not st["blocked"] and st["truncate_from"] == "2026-10-30"
    runner, journal = _live_runner(_cal({s: [] for s in
                                         Config().watchlist}))
    runner.bars["NVDA"] = bars
    post, daily, status = runner._indicator_bars("NVDA", bars)
    journal.close()
    assert all(b.t[:10] >= "2026-10-30" for b in post)
    assert all(c < 80 for c in daily)  # no pre-jump 100s in daily closes
    # no jump: untouched
    clean = _rising_bars()
    assert corp_action_status(clean)["blocked"] is False


def test_economics_fee_cap_blocker_reason():
    """ORCL 2026-12-15 economics must surface as a journalled blocker
    with numbers, not a bare 'economics'."""
    cfg = Config()
    bars, daily = _rising_bars(), [100.0] * 60
    # scale bars to ORCL-like price/ATR via evaluate on real bars is
    # indirect; assert the blocker format from a forced-fee config
    cfg.max_fee_pct_of_gross_target = 0.01  # 1% cap: fees must breach
    cand = [c for c in evaluate(cfg, "ORCL", bars, daily, 0.0, Context())
            if c.direction == "long"][0]
    assert not cand.checks["economics"] and not cand.is_entry
    assert any(b.startswith("economics_fee_cap:") and "HK$" in b
               and "% of gross target" in b for b in cand.blockers), \
        cand.blockers


if __name__ == "__main__":
    tests = [(k, v) for k, v in sorted(globals().items())
             if k.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
