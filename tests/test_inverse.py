"""Tests: -1x inverse ETFs (SH/PSQ) as long candidates, leveraged
blocklist, ETF event check, sizing at inverse-ETF prices.
Run: python3 tests/test_inverse.py   (or pytest tests/)"""
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from futu_sim.config import Config, INVERSE_ETFS, validate_watchlist
from futu_sim.context_checks import EarningsCalendar, evaluate_event
from futu_sim.strategy import Bar, Context, economics, evaluate


def _rising_bars(price=36.0, days=25, bars_per_day=13):
    """Steady uptrend bars ending today-ish; volume rising on last day."""
    bars = []
    p = price * 0.9
    for d in range(days):
        day = (date(2026, 11, 16) + timedelta(days=d)).isoformat()
        for i in range(bars_per_day):
            o = p
            p *= 1.0015
            vol = 200000 if d == days - 1 else 100000
            bars.append(Bar(t=f"{day} {9 + i // 2:02d}:{(i % 2) * 30:02d}",
                            o=o, h=p * 1.001, l=o * 0.999, c=p, v=vol))
    return bars


def _ctx(macro_long=True, macro_short=True):
    return Context(macro_pass_long=macro_long,
                   macro_pass_short=macro_short,
                   event_pass=True, liquidity_pass_long=True,
                   liquidity_pass_short=True, quality_pass=True)


def test_inverse_evaluated_long_only_tagged():
    cfg = Config()
    assert "SH" in cfg.watchlist and "PSQ" in cfg.watchlist
    bars = _rising_bars()
    daily = [b.c for b in bars[::13]]
    cands = evaluate(cfg, "SH", bars, daily, spy_session_ret_pct=-1.0,
                     ctx=_ctx())
    assert len(cands) == 1 and cands[0].direction == "long"
    assert cands[0].instrument_type == "inverse_etf"
    assert cands[0].details["inverse_etf"] is True
    assert cands[0].details["inverse_underlying"] == "S&P 500"
    # ordinary stock still gets both directions, untagged
    stock = evaluate(cfg, "NVDA", bars, daily, -1.0, _ctx())
    assert [c.direction for c in stock] == ["long", "short"]
    assert stock[0].instrument_type == "stock"


def test_inverse_macro_uses_short_direction():
    cfg = Config()
    bars = _rising_bars()
    daily = [b.c for b in bars[::13]]
    # Bench rallying hard: long macro passes, short macro fails.
    # Inverse long must FAIL macro (rally is against it).
    c = evaluate(cfg, "PSQ", bars, daily, 3.0,
                 _ctx(macro_long=True, macro_short=False))[0]
    assert c.checks["macro_regime"] is False
    # Bench falling: short macro passes even if long macro fails.
    c = evaluate(cfg, "PSQ", bars, daily, -3.0,
                 _ctx(macro_long=False, macro_short=True))[0]
    assert c.checks["macro_regime"] is True


def test_leveraged_tickers_rejected():
    for bad in ("SQQQ", "SPXU", "7500", "TQQQ"):
        try:
            validate_watchlist(["NVDA", bad])
            raise AssertionError(f"{bad} not rejected")
        except ValueError:
            pass
        try:
            Config(watchlist=["NVDA", bad])
            raise AssertionError(f"Config accepted {bad}")
        except ValueError:
            pass
    cfg = Config()
    try:
        evaluate(cfg, "SQQQ", _rising_bars(), [36.0] * 60, 0.0, _ctx())
        raise AssertionError("evaluate accepted SQQQ")
    except ValueError:
        pass
    # HK mode carries no inverse ETFs and no blocked tickers
    hk = Config.hk()
    assert hk.inverse_etfs == {}
    assert not (set(hk.watchlist) & {"7300", "7500", "SH", "PSQ"})


def test_inverse_etf_event_check_no_earnings_major_blocks():
    cal = EarningsCalendar(data={
        "updated_at": "2026-12-10",
        "earnings": {"SH": [], "PSQ": []},
        "major_events": [{"date": "2026-12-16",
                          "label": "FOMC decision", "symbols": []}]})
    ok = evaluate_event("SH", date(2026, 12, 14), cal)
    assert ok.passed and ok.evaluated
    blocked = evaluate_event("SH", date(2026, 12, 16), cal)
    assert not blocked.passed and "FOMC" in blocked.reason


def test_inverse_sizing_at_sh_psq_prices():
    cfg = Config()
    # SH ~US$36, PSQ ~US$28 (2026-12-15 ranges); ATR typical for
    # index ETF 30-min bars. Sizing must find >=1 share within the
    # HK$100 cap incl. fees, or fail economics honestly.
    for price, atr30 in [(36.0, 0.25), (28.0, 0.30), (39.0, 0.15)]:
        e = economics(cfg, price, atr30)
        assert e["shares"] >= 1, (price, atr30, e)
        assert e["max_loss_hkd"] <= cfg.risk_per_trade_hkd + 0.01, e
        if e["pass"]:
            assert e["fee_pct_of_gross_target"] <= 20.0, e


if __name__ == "__main__":
    for name, fn in sorted(dict(globals()).items()):
        if name.startswith("test_"):
            fn()
            print(f"PASS {name}")
    print("all inverse tests passed")
