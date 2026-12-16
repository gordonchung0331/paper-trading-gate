"""Tests: fee model, risk manager, kill switch, gate, broker stub, replay.
Run: python3 tests/test_bot.py   (or pytest tests/)"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from futu_sim.broker import FutuBroker, MockBroker
from futu_sim.config import BENCH, Config
from futu_sim.data import SyntheticFeed
from futu_sim.engine import Engine
from futu_sim.fees import order_fee_usd, round_trip_fee_hkd, round_trip_fee_usd
from futu_sim.journal import Journal
from futu_sim.risk import RiskManager
from futu_sim.strategy import Bar, Candidate, Context, economics, evaluate


def test_fee_model():
    assert order_fee_usd(1) == 1.99            # minimums bind
    assert order_fee_usd(100) == 0.99 + 1.00   # still minimums
    assert order_fee_usd(1000) == 4.90 + 5.00  # per-share above minimums
    assert round_trip_fee_usd(1) == 3.98
    assert abs(round_trip_fee_hkd(1, 7.8333) - 31.18) < 0.01
    assert order_fee_usd(0) == 0.0


def _cand(max_loss=50.0, shares=5):
    return Candidate("NVDA", "long", {}, 8, 100.0, 98.0, 103.6, shares,
                     {"max_loss_hkd": max_loss, "pass": True}, True)


def test_risk_manager():
    cfg = Config()
    cfg.kill_switch_file = "/nonexistent/KILL"
    rm = RiskManager(cfg)
    rm.new_day("2026-12-16")
    ok, _ = rm.approve_entry(_cand())
    assert ok
    ok, reason = rm.approve_entry(_cand(max_loss=150.0))
    assert not ok and "cap" in reason
    rm.on_entry({"symbol": "NVDA"})
    ok, reason = rm.approve_entry(_cand())
    assert not ok and "already open" in reason
    rm.on_exit(-60.0)
    rm.on_entry({"symbol": "NVDA"})
    rm.on_exit(-200.0)  # realised -260 <= -250 daily stop
    ok, reason = rm.approve_entry(_cand())
    assert not ok and ("daily stop" in reason or "trades/day" in reason)


def test_kill_switch():
    cfg = Config()
    with tempfile.TemporaryDirectory() as d:
        cfg.kill_switch_file = os.path.join(d, "KILL")
        rm = RiskManager(cfg)
        rm.new_day("2026-12-16")
        ok, _ = rm.approve_entry(_cand())
        assert ok
        open(cfg.kill_switch_file, "w").close()
        ok, reason = rm.approve_entry(_cand())
        assert not ok and "kill switch" in reason


def test_economics_respects_risk_cap():
    cfg = Config()
    for price, atr30 in [(15, 0.2), (135, 1.5), (590, 4.0), (22, 0.05)]:
        e = economics(cfg, price, atr30)
        if e["shares"] >= 1:
            assert e["max_loss_hkd"] <= cfg.risk_per_trade_hkd + 0.01, e


def test_economics_fee_cap_blocks_orcl_20261215():
    # Journal regression 2026-12-15: ORCL long 2 sh, gross target
    # HK$82.75, round-trip fees HK$31.18 = 37.7% of target. Under the
    # old 40% cap this passed and lost HK$39.15 (80% fees); the 20%
    # cap must reject it.
    cfg = Config()
    e = economics(cfg, 109.49, 2.9344 / cfg.stop_atr_mult)
    assert e["shares"] == 2 and e["fee_pct_of_gross_target"] == 37.7, e
    assert not e["pass"], e


def test_gate_structure_mandatory():
    cfg = Config()
    # flat bars: price never breaks opening range -> no entry
    bars = []
    for d in range(70):
        for i in range(13):
            bars.append(Bar(f"2026-{(d // 28) + 1:02d}-{(d % 28) + 1:02d} "
                            f"{9 + (30 + i * 30) // 60:02d}:{(30 + i * 30) % 60:02d}",
                            100, 100.1, 99.9, 100, 1_000_000))
    daily = [100.0] * 70
    cands = evaluate(cfg, "NVDA", bars, daily, 0.0, Context())
    assert all(not c.is_entry for c in cands)
    assert all(not c.checks["structure"] for c in cands)


def test_mock_broker_slippage_and_fees():
    b = MockBroker(slippage_bps=10)
    f = b.market_order("NVDA", "buy", 10, 100.0, "t")
    assert f.price_usd == 100.10 and f.fee_usd == 1.99
    f = b.market_order("NVDA", "sell", 10, 100.0, "t")
    assert f.price_usd == 99.90


def test_futu_broker_stub():
    try:
        FutuBroker()
        raise AssertionError("FutuBroker must raise NotImplementedError")
    except NotImplementedError as e:
        assert "OpenD" in str(e)


def test_replay_runs_and_logs():
    cfg = Config()
    cfg.kill_switch_file = "/nonexistent/KILL"
    feed = SyntheticFeed(cfg.watchlist + [BENCH], replay_days=10, seed=7)
    with tempfile.TemporaryDirectory() as d:
        journal = Journal(os.path.join(d, "j.jsonl"))
        engine = Engine(cfg, feed, MockBroker(cfg.slippage_bps), journal)
        summary = engine.run_replay()
        journal.close()
        assert summary["trades"] == len(engine.trades)
        assert engine.position is None  # no overnight left open
        for t in engine.trades:
            assert t["exit_reason"] in ("stop", "target", "eod_no_overnight")
            assert "pnl_hkd" in t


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
