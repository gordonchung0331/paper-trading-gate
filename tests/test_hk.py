"""HK parallel paper mode tests. Run: python3 tests/test_hk.py

Proves: HK fee model (platform/commission/stamp/levies, ETF exempt),
board-lot sizing + risk/capital blocks with journal reasons, HK
session phases incl. lunch + force-flat, HK config separation.
No OpenD needed.
"""
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from futu_sim.config import Config, HK_WATCHLIST
from futu_sim.fees import hk_order_fee_hkd, hk_round_trip_fee_hkd
from futu_sim.live import session_phase_hk
from futu_sim.strategy import Context, economics_hk, evaluate, Bar

HKT = ZoneInfo("Asia/Hong_Kong")


def test_hk_fee_model():
    # ETF exempt: 1200 x HK$3.52 = HK$4,224
    # platform 15 + commission max(0.03%*4224=1.27, 3) + levies
    # 0.0127%*4224 = 0.54 -> 18.54 one way
    assert hk_order_fee_hkd(1200, 3.52, stamp_exempt=True) == 18.54
    # Stock (not exempt): stamp ceil(0.1%*4224)=ceil(4.224)=5 on top
    assert hk_order_fee_hkd(1200, 3.52, stamp_exempt=False) == 23.54
    assert hk_round_trip_fee_hkd(1200, 3.52, True) == 37.08
    assert hk_order_fee_hkd(0, 3.52) == 0.0
    print("PASS test_hk_fee_model")


def test_hk_lot_sizing_and_blocks():
    cfg = Config.hk()
    # 3033 lot 200 @3.52, atr30 0.03: stop 0.045, sizing in whole lots,
    # max loss incl fees <= HK$100, value <= HK$5,000
    e = economics_hk(cfg, "3033", 3.52, 0.03)
    assert e["shares"] % 200 == 0 and e["shares"] > 0, e
    assert e["max_loss_hkd"] <= 100.0, e
    assert e["shares"] * 3.52 <= 5000, e
    # Fee gate honesty: HK$15x2 platform makes fees >20% of the
    # risk-capped gross target at this size -> economics fails.
    assert e["fee_pct_of_gross_target"] > 20.0 and not e["pass"], e
    # One lot exceeds capital: 2840 lot 1 @ HK$6,000 > HK$5,000
    e2 = economics_hk(cfg, "2840", 6000.0, 10.0)
    assert e2["shares"] == 0
    assert "lot_exceeds_capital" in e2["lot_block_reason"], e2
    # One lot exceeds risk cap: 2822 lot 200, huge ATR
    e3 = economics_hk(cfg, "2822", 13.56, 1.0)
    assert e3["shares"] == 0
    assert "lot_exceeds_risk_cap" in e3["lot_block_reason"], e3
    # Unknown lot size fails closed
    e4 = economics_hk(cfg, "0700", 387.0, 2.0)
    assert e4["shares"] == 0
    assert "lot_size_unknown" in e4["lot_block_reason"], e4
    print("PASS test_hk_lot_sizing_and_blocks")


def test_hk_session_phases():
    def at(h, m):
        return session_phase_hk(datetime(2026, 12, 16, h, m, tzinfo=HKT))
    assert at(9, 0) == "pre"
    assert at(9, 45) == "open_no_entry"
    assert at(10, 0) == "entry"
    assert at(11, 59) == "entry"
    assert at(12, 0) == "lunch"
    assert at(12, 59) == "lunch"
    assert at(13, 0) == "entry"
    assert at(15, 30) == "entry"
    assert at(15, 31) == "late"
    assert at(15, 55) == "force_flat"
    assert at(16, 0) == "closed"
    # Saturday closed
    assert session_phase_hk(
        datetime(2026, 12, 19, 10, 0, tzinfo=HKT)) == "closed"
    print("PASS test_hk_session_phases")


def test_hk_config_separation():
    hk, us = Config.hk(), Config()
    assert hk.market == "HK" and us.market == "US"
    assert hk.watchlist == HK_WATCHLIST and hk.bench == "2800"
    assert hk.capital_hkd == us.capital_hkd == 5000
    assert hk.risk_per_trade_hkd == us.risk_per_trade_hkd == 100
    assert hk.daily_stop_hkd == us.daily_stop_hkd == 250
    assert hk.max_fee_pct_of_gross_target == 0.20
    assert hk.allow_shorts is False and hk.borrow_allowlist == ()
    assert hk.kill_switch_file != us.kill_switch_file
    assert all(hk.lot_sizes[s] >= 1 for s in hk.watchlist)
    print("PASS test_hk_config_separation")


def test_hk_evaluate_lot_blocker_journalled():
    cfg = Config.hk()
    bars = [Bar(t=f"2026-12-15 {9 + i // 2:02d}:{(i % 2) * 30:02d}",
                o=13.5, h=13.7, l=13.4, c=13.56, v=100000)
            for i in range(80)]
    daily = [13.5] * 60
    cands = evaluate(cfg, "2822", bars, daily, 0.0, Context())
    assert cands and all(not c.is_entry for c in cands)
    print("PASS test_hk_evaluate_lot_blocker_journalled")


if __name__ == "__main__":
    test_hk_fee_model()
    test_hk_lot_sizing_and_blocks()
    test_hk_session_phases()
    test_hk_config_separation()
    test_hk_evaluate_lot_blocker_journalled()
    print("5/5 passed")
