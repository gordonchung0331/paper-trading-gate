"""Futu live-sim tests with a mocked futu module. No live OpenD needed.
Run: python3 tests/test_futu_live.py

Proves: feed parsing + subscription quota, dry-run places nothing,
--place-paper-orders path only ever calls SIMULATE, kill switch blocks
entries, session guard blocks out-of-hours entries and force-flats
before the close.
"""
import os
import sys
import tempfile
import types
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# --- fake futu SDK (extend if another test file installed one first) -----
fake = sys.modules.get("futu") or types.ModuleType("futu")
fake.RET_OK = 0
fake.TrdEnv = types.SimpleNamespace(SIMULATE="SIMULATE", REAL="REAL")
fake.TrdSide = types.SimpleNamespace(BUY="BUY", SELL="SELL")
fake.OrderType = types.SimpleNamespace(MARKET="MARKET", NORMAL="NORMAL")
fake.TrdMarket = types.SimpleNamespace(US="US")
fake.SubType = types.SimpleNamespace(QUOTE="QUOTE", K_30M="K_30M")
fake.KLType = types.SimpleNamespace(K_30M="K_30M")
fake.OpenQuoteContext = object
fake.OpenSecTradeContext = object
sys.modules["futu"] = fake

from futu_sim.config import BENCH, Config  # noqa: E402
from futu_sim.futu_broker import FutuSimBroker  # noqa: E402
from futu_sim.futu_feed import (FutuQuoteFeed, daily_closes_from_bars,  # noqa: E402
                                parse_kline_rows, parse_snapshot_rows)
from futu_sim.journal import Journal  # noqa: E402
from futu_sim.live import LiveSimRunner, session_phase  # noqa: E402
from futu_sim.strategy import Bar, Candidate  # noqa: E402
import futu_sim.live as live_mod  # noqa: E402

ET = ZoneInfo("America/New_York")


class FakeFrame:
    def __init__(self, rows):
        self.rows = rows

    def to_dict(self, orient):
        return self.rows

    def __getitem__(self, col):
        return [r[col] for r in self.rows]


class FakeQuoteCtx:
    def __init__(self):
        self.subscribed = []

    def subscribe(self, codes, subtypes, subscribe_push=False):
        self.subscribed.append((list(codes), list(subtypes)))
        return 0, "ok"

    def get_global_state(self):
        return 0, {"market_us": "AFTERNOON", "qot_logined": True}

    def get_market_snapshot(self, codes):
        return 0, FakeFrame([
            {"code": c, "last_price": 100.0, "open_price": 99.0,
             "high_price": 101.0, "low_price": 98.5, "volume": 123456,
             "update_time": "2026-12-16 11:00:00"} for c in codes])

    def get_cur_kline(self, code, num, ktype):
        rows = []
        for d in range(1, 6):
            for i in range(13):
                rows.append({
                    "code": code,
                    "time_key": f"2026-12-{d:02d} {9 + (30 + i * 30) // 60:02d}:"
                                f"{(30 + i * 30) % 60:02d}:00",
                    "open": 99.0, "high": 100.5, "low": 98.5,
                    "close": 100.0 + d, "volume": 10000})
        return 0, FakeFrame(rows)

    def close(self):
        pass


class FakeTradeCtx:
    def __init__(self):
        self.placed = []

    def get_acc_list(self):
        return 0, FakeFrame([{"trd_env": "SIMULATE",
                              "sim_acc_type": "STOCK_AND_OPTION"}])

    def place_order(self, **kw):
        self.placed.append(kw)
        return 0, FakeFrame([{"order_id": "999"}])

    def order_list_query(self, order_id, trd_env):
        assert trd_env == "SIMULATE"
        return 0, FakeFrame([{"dealt_qty": 4, "dealt_avg_price": 100.10,
                              "order_status": "FILLED_ALL"}])

    def close(self):
        pass


def test_feed_parsing_and_quota():
    snap = parse_snapshot_rows([{"code": "US.NVDA", "last_price": 131.5,
                                 "open_price": 130.0, "high_price": 132.0,
                                 "low_price": 129.5, "volume": 999,
                                 "update_time": "2026-12-16 11:00:00"}])
    assert snap["NVDA"]["last"] == 131.5
    # verified borrow/margin fields pass through verbatim, incl. NaN
    nan = float("nan")
    snap2 = parse_snapshot_rows([{"code": "US.NVDA", "last_price": 131.5,
                                  "enable_short_sell": nan,
                                  "short_sell_rate": nan,
                                  "short_available_volume": nan,
                                  "enable_margin": nan,
                                  "mortgage_ratio": nan,
                                  "long_margin_initial_ratio": nan,
                                  "short_margin_initial_ratio": nan}])
    for f in ("enable_short_sell", "short_sell_rate",
              "short_available_volume", "enable_margin", "mortgage_ratio",
              "long_margin_initial_ratio", "short_margin_initial_ratio"):
        assert f in snap2["NVDA"] and snap2["NVDA"][f] != snap2["NVDA"][f]
    bars = parse_kline_rows([{"time_key": "2026-12-16 10:00:00",
                              "open": 1, "high": 2, "low": 0.5,
                              "close": 1.5, "volume": 10}])
    assert bars[0].t == "2026-12-16 10:00" and bars[0].c == 1.5

    cfg = Config()
    feed = FutuQuoteFeed(cfg.watchlist + [BENCH], quote_ctx=FakeQuoteCtx(),
                         pace_seconds=0)
    feed.subscribe()
    total_subs = sum(len(codes) for codes, _ in feed._ctx.subscribed)
    assert total_subs == 30 and total_subs <= 100, total_subs  # 14 watchlist (incl SH/PSQ) + SPY, x2
    bars, daily = feed.warmup("NVDA")
    assert len(bars) == 65 and len(daily) == 4  # latest day excluded
    assert daily_closes_from_bars(bars, exclude_date="2026-12-05") == daily
    # quota refusal: 60 symbols x 2 > 100
    big = FutuQuoteFeed([f"S{i}" for i in range(60)],
                        quote_ctx=FakeQuoteCtx(), pace_seconds=0)
    try:
        big.subscribe()
        raise AssertionError("should refuse beyond quota")
    except RuntimeError as e:
        assert "quota" in str(e)


def _entry_candidate():
    return Candidate("NVDA", "long", {"structure": True, "economics": True},
                     8, 100.0, 98.0, 103.6, 4,
                     {"max_loss_hkd": 50.0, "pass": True}, True)


def _runner(dry_run, now, kill_file="/nonexistent/KILL"):
    cfg = Config()
    cfg.kill_switch_file = kill_file
    feed = FutuQuoteFeed(cfg.watchlist + [BENCH], quote_ctx=FakeQuoteCtx(),
                         pace_seconds=0)
    trade_ctx = FakeTradeCtx()
    broker = FutuSimBroker(trade_ctx=trade_ctx, poll_seconds=0)
    tmp = tempfile.TemporaryDirectory()
    journal = Journal(os.path.join(tmp.name, "j.jsonl"))
    runner = LiveSimRunner(cfg, feed, broker, journal, dry_run=dry_run,
                           poll_seconds=0, now_fn=lambda: now,
                           sleep_fn=lambda s: None,
                           print_fn=lambda *a: None)
    runner._tmp = tmp
    return runner, trade_ctx, journal


def _with_forced_entry(fn):
    orig = live_mod.evaluate
    live_mod.evaluate = lambda *a, **k: [_entry_candidate()] \
        if a[1] == "NVDA" else []
    try:
        return fn()
    finally:
        live_mod.evaluate = orig


def test_dry_run_places_nothing():
    now = datetime(2026, 12, 16, 11, 0, tzinfo=ET)  # Wednesday, entry window
    runner, trade_ctx, journal = _runner(dry_run=True, now=now)
    _with_forced_entry(lambda: runner.run(max_steps=1))
    journal.close()
    assert trade_ctx.placed == [], "dry-run sent an order to Futu!"
    assert runner.position is not None  # simulated locally instead
    recs = [r for r in journal.records if r["type"] == "order_attempt"]
    assert recs and recs[0]["dry_run"] is True
    assert recs[0]["order_placed"] is False


def test_paper_orders_simulate_only():
    now = datetime(2026, 12, 16, 11, 0, tzinfo=ET)
    runner, trade_ctx, journal = _runner(dry_run=False, now=now)
    _with_forced_entry(lambda: runner.run(max_steps=1))
    journal.close()
    assert len(trade_ctx.placed) == 1
    assert trade_ctx.placed[0]["trd_env"] == "SIMULATE"
    assert all(o["trd_env"] != "REAL" for o in trade_ctx.placed)


def test_kill_switch_blocks_entry():
    now = datetime(2026, 12, 16, 11, 0, tzinfo=ET)
    with tempfile.TemporaryDirectory() as d:
        kill = os.path.join(d, "KILL")
        open(kill, "w").close()
        runner, trade_ctx, journal = _runner(dry_run=False, now=now,
                                             kill_file=kill)
        _with_forced_entry(lambda: runner.run(max_steps=1))
        journal.close()
        assert trade_ctx.placed == []
        assert runner.position is None
        decisions = [r for r in journal.records
                     if r["type"] == "entry_decision"]
        assert decisions and decisions[0]["approved"] is False
        assert "kill switch" in decisions[0]["risk_reason"]


def test_session_guard():
    wed = lambda h, m: datetime(2026, 12, 16, h, m, tzinfo=ET)
    assert session_phase(wed(9, 0)) == "pre"
    assert session_phase(wed(9, 45)) == "open_no_entry"
    assert session_phase(wed(11, 0)) == "entry"
    assert session_phase(wed(15, 45)) == "late"
    assert session_phase(wed(15, 57)) == "force_flat"
    assert session_phase(wed(16, 5)) == "closed"
    assert session_phase(datetime(2026, 12, 19, 11, 0, tzinfo=ET)) == "closed"

    # out of hours: no entry even with a forced signal, runner stops
    runner, trade_ctx, journal = _runner(
        dry_run=False, now=datetime(2026, 12, 16, 17, 0, tzinfo=ET))
    _with_forced_entry(lambda: runner.run(max_steps=3))
    journal.close()
    assert trade_ctx.placed == [] and runner.position is None

    # force-flat before close: open position exits at 15:57 ET
    runner, trade_ctx, journal = _runner(dry_run=True, now=wed(15, 57))
    runner.load_warmup()
    runner.position = {"symbol": "NVDA", "direction": "long", "shares": 4,
                       "entry_time": "t", "entry_fill_usd": 100.0,
                       "entry_fee_usd": 1.99, "stop_usd": 90.0,
                       "target_usd": 120.0, "checks_passed": 8}
    runner.risk.on_entry(runner.position)
    runner.step()
    journal.close()
    assert runner.position is None
    assert runner.trades and \
        runner.trades[0]["exit_reason"] == "force_flat_no_overnight"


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
