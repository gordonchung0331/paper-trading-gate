"""Central configuration. All money limits in HKD unless stated."""
from dataclasses import dataclass, field

WATCHLIST = ["WMT", "PYPL", "INTC", "NVDA", "UBER", "PFE",
             "BAC", "ORCL", "SOFI", "NKE", "SMCI", "HOOD",
             "SH", "PSQ"]
BENCH = "SPY"

# --- Inverse ETFs (2026-12-16, paper test) ------------
# No real-money account is used (SIMULATE only), so stock shorts
# stay disabled unless borrow is explicitly confirmed. -1x inverse ETFs give
# down-market exposure via an ordinary LONG buy: no borrow, no margin.
# SH  = ProShares Short S&P500 (-1x daily S&P 500, expense 0.88%/yr,
#       AUM ~US$1.16B, 30d avg vol ~9.4M sh, 52w range ~US$31.6-39.2;
#       etf.net/ProShares data as of 2026-12-15).
# PSQ = ProShares Short QQQ (-1x daily Nasdaq-100, expense 0.95%/yr
#       net of waiver to 2027-09-30, AUM ~US$645M, 30d avg vol ~16M sh,
#       52w range ~US$24.1-33.5; etf.net as of 2026-12-15).
# Both reset daily: multi-day returns drift from -1x the index
# (compounding on a changing base, worse in choppy markets). This bot
# force-flats intraday, so decay is bounded to one session; NEVER hold
# overnight. Futu SIMULATE quote/book availability is UNVERIFIED on
# a paper account: first run must confirm via check_inverse_etf.py /
# journal; missing quote/book fails closed like any symbol.
# Design: inverse ETFs are evaluated as LONG candidates on their OWN
# price structure (VWAP/structure/momentum/daily trend), same 7/10
# gate, fee cap and risk caps. Individual-stock short signals are NOT
# mapped to inverse buys (different instrument, basis risk).
INVERSE_ETFS = {
    "SH": {"label": "ProShares Short S&P500 (-1x daily)",
           "expense_pct": 0.88, "underlying": "S&P 500"},
    "PSQ": {"label": "ProShares Short QQQ (-1x daily)",
            "expense_pct": 0.95, "underlying": "Nasdaq-100"},
}
# Leveraged (>1x or <-1x) products are hard-blocked: daily-reset decay
# and gap risk are incompatible with HK$100/trade risk. Editing the
# watchlist to add one raises at config validation / evaluation.
LEVERAGED_BLOCKLIST = frozenset({
    # US leveraged/inverse >1x (examples, not exhaustive by design:
    # only INVERSE_ETFS above may ever be inverse candidates)
    "SQQQ", "SPXU", "SDS", "QID", "TQQQ", "UPRO", "SPXL", "QLD",
    "SSO", "DXD", "SRTY", "TZA", "UVXY", "SVXY",
    # HK L&I products: 7300 is -1x HSI but excluded from HK mode for
    # now (avg daily traded value only ~HK$4.3M vs 7500 -2x ~HK$276M,
    # Finnhub 2026-12-15; lot size unverified; SFC complex product).
    # 7500/7552/7588 are -2x, 7200 is +2x: all leveraged, blocked.
    "7200", "7300", "7500", "7552", "7588",
})


def validate_watchlist(symbols):
    """Raise ValueError if a leveraged/blocked ticker is present."""
    bad = [s for s in symbols if s in LEVERAGED_BLOCKLIST]
    if bad:
        raise ValueError(
            f"leveraged/inverse >1x tickers blocked in sim: {bad}; "
            f"only -1x {sorted(INVERSE_ETFS)} may be inverse candidates")
    return list(symbols)

# --- HK parallel paper test (2026-12-16) -------------------------------
# Universe is small-lot ETFs only: at HK$5,000 capital / HK$100 risk,
# most HK blue chips cannot fit one board lot (0700 lot 100 ~HK$38,700
# at 2026-11-13 close; 9988 lot 100 ~HK$9,025; 0005 lot 400 ~HK$56,040;
# 2800 Tracker lot 500 x ~HK$22.32 ~HK$11,160). Lot sizes below from
# HKEX/webb-database snapshots Nov-Dec 2026; prices 2026-12-15 close
# where available. VERIFY lot sizes in Futu app before relying on them
# (HKEX board-lot reform is changing lots through 2026-27).
# symbol: (lot_size, approx_price_hkd_2026-12-15_or_nov, label)
HK_UNIVERSE = {
    "3033": (200, 3.52, "CSOP Hang Seng TECH ETF"),
    "3067": (100, 7.53, "iShares Hang Seng TECH ETF"),
    "2822": (200, 13.56, "CSOP FTSE China A50 ETF"),
    "2823": (100, 14.82, "iShares FTSE China A50 ETF (Nov price)"),
    "3443": (100, 8.79, "CSOP FTSE HK Equity ETF (Nov price)"),
    "3110": (50, 29.72, "Global X HS High Dividend Yield ETF (Nov)"),
    "2846": (100, 32.54, "iShares Core CSI 300 ETF (Nov price)"),
    "3030": (100, 6.18, "CSOP Gold ETF (Nov price)"),
    "2840": (1, 2657.0, "SPDR Gold Trust (lot 1)"),
}
HK_WATCHLIST = list(HK_UNIVERSE)
HK_LOT_SIZES = {s: v[0] for s, v in HK_UNIVERSE.items()}
# All HK watchlist names are ETFs: stamp duty exempt (verified:
# ETFs/warrants/CBBCs exempt; stocks pay 0.1%/side since 2023-11-17).
HK_STAMP_EXEMPT = frozenset(HK_WATCHLIST)
HK_BENCH = "2800"   # Tracker Fund: tradable HSI proxy for bars/return
                    # (index 800000 quote permission unverified)


@dataclass
class Config:
    capital_hkd: float = 5000.0
    risk_per_trade_hkd: float = 100.0      # 2% of capital, hard cap incl. fees
    daily_stop_hkd: float = 250.0          # 5% portfolio stop
    max_positions: int = 1
    max_trades_per_day: int = 2
    fx_usd_hkd: float = 7.8333             # assumption, labelled in logs
    target_r: float = 1.8
    stop_atr_mult: float = 1.5
    gate_min_checks: int = 7               # of 10, structure+economics mandatory
    max_fee_pct_of_gross_target: float = 0.20  # round-trip fees <=20% of gross target
    slippage_bps: float = 5.0              # adverse slippage assumption per fill
    kill_switch_file: str = "KILL"         # create this file to block new entries
    allow_shorts: bool = False             # sim default: long only (borrow unknown)
    borrow_allowlist: tuple = ()           # symbols with borrow confirmed
                                           # out-of-band; empty = no shorts
                                           # via allowlist (see evaluate_borrow)
    watchlist: list = field(default_factory=lambda: list(WATCHLIST))
    inverse_etfs: dict = field(default_factory=lambda: dict(INVERSE_ETFS))
    market: str = "US"                     # "US" | "HK"
    platform: str = "futu"                 # "futu" | "alpaca_paper"
    bench: str = BENCH
    lot_sizes: dict = field(default_factory=dict)   # HK board lots
    stamp_exempt: frozenset = frozenset()  # HK ETFs: no stamp duty

    def __post_init__(self):
        validate_watchlist(self.watchlist)

    @classmethod
    def hk(cls):
        """HK parallel paper config: same capital/risk/gate as US."""
        return cls(market="HK", bench=HK_BENCH, inverse_etfs={},
                   watchlist=list(HK_WATCHLIST),
                   lot_sizes=dict(HK_LOT_SIZES),
                   stamp_exempt=HK_STAMP_EXEMPT,
                   kill_switch_file="KILL-HK")


    @classmethod
    def alpaca_paper(cls):
        """Alpaca paper parallel test: same caps/gate/watchlist as US.
        Shorts enabled ONLY here (paper borrow simulation; see
        futu_sim/alpaca.py limitations). HK$ caps converted at
        fx_usd_hkd; Alpaca US$100k paper balance ignored for sizing."""
        return cls(platform="alpaca_paper", allow_shorts=True,
                   kill_switch_file="KILL-ALPACA")
