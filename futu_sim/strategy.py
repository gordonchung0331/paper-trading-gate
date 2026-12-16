"""7/10 gate strategy, adapted from ~/workspace/trading-engine/scan.py.

Same checks and thresholds as the live scan engine (structure + economics
mandatory, >=7/10). Macro-regime, event-background and liquidity results
arrive via a Context object built per symbol by the runner
(futu_sim/context_checks.py: earnings calendar, VIX/SPY regime, Futu
snapshot book — fail-closed when data is missing). The offline synthetic
engine still uses an assumed-pass Context, labelled as such in every
journal record; that assumption is not evidence. Liquidity, when a
result is supplied, is a mandatory extra blocker on top of the 7/10.
"""
import math
from dataclasses import dataclass, field

from .config import INVERSE_ETFS, LEVERAGED_BLOCKLIST
from .fees import hk_round_trip_fee_hkd, round_trip_fee_hkd


@dataclass
class Bar:
    t: str        # "YYYY-MM-DD HH:MM"
    o: float
    h: float
    l: float
    c: float
    v: float


@dataclass
class Context:
    macro_pass_long: bool = True
    macro_pass_short: bool = False
    event_pass: bool = True
    event_evaluated: bool = True  # False = waived: excluded from score
    macro_evaluated_long: bool = True   # False = degraded/waived (fallback)
    macro_evaluated_short: bool = True
    borrow_pass: bool = None      # None/False = borrow not confirmed
    fail_closed_blockers: tuple = ()  # hard blocks (missing data, no waiver)
    note: str = "sim assumption: macro/event assumed pass (offline)"
    # Real-check plumbing (live runner fills these per symbol):
    # liquidity_pass_* None = not evaluated (offline); a bool is a
    # mandatory blocker. details carries sources/values for the journal.
    liquidity_pass_long: bool = None
    liquidity_pass_short: bool = None
    quality_pass: bool = None   # bad-tick/halt guard, direction-free
    details: dict = field(default_factory=dict)


@dataclass
class Candidate:
    symbol: str
    direction: str
    checks: dict
    checks_passed: int
    entry_usd: float
    stop_usd: float
    target_usd: float
    shares: int
    economics: dict
    is_entry: bool
    blockers: list = field(default_factory=list)
    details: dict = field(default_factory=dict)
    checks_total: int = 10        # evaluated checks only (waived excluded)
    unevaluated: list = field(default_factory=list)
    instrument_type: str = "stock"  # "stock" | "inverse_etf"


# --- indicators (hand-written, same formulas as scan.py) ---
def ema(values, period):
    k = 2 / (period + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def rsi(closes, period=14):
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    gains /= period
    losses /= period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains = (gains * (period - 1) + max(d, 0)) / period
        losses = (losses * (period - 1) + max(-d, 0)) / period
    if losses == 0:
        return 100.0
    return 100 - 100 / (1 + gains / losses)


def atr(bars, period=14):
    if len(bars) < period + 1:
        return None
    trs = []
    for i in range(1, len(bars)):
        trs.append(max(bars[i].h - bars[i].l,
                       abs(bars[i].h - bars[i - 1].c),
                       abs(bars[i].l - bars[i - 1].c)))
    a = sum(trs[:period]) / period
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period
    return a


def hurst(closes):
    if len(closes) < 60:
        return None
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(1, len(closes))][-120:]

    def var(xs):
        m = sum(xs) / len(xs)
        return sum((x - m) ** 2 for x in xs) / len(xs)

    v1 = var(rets)
    agg = [rets[i] + rets[i + 1] for i in range(0, len(rets) - 1, 2)]
    v2 = var(agg)
    if v1 <= 0 or v2 <= 0:
        return None
    return max(0.0, min(1.0, 0.5 * math.log(v2 / v1) / math.log(2)))


def sma(values, period):
    return sum(values[-period:]) / period if len(values) >= period else None


def session_bars(bars):
    last_date = bars[-1].t[:10]
    return last_date, [b for b in bars if b.t[:10] == last_date]


def rel_volume(bars):
    dates = {}
    for b in bars:
        dates.setdefault(b.t[:10], []).append(b)
    days = sorted(dates)
    if len(days) < 4:
        return None
    cur = dates[days[-1]]
    cur_vol = sum(b.v for b in cur)
    priors = sorted(sum(b.v for b in dates[d][:len(cur)])
                    for d in days[-11:-1])
    n = len(priors)
    med = priors[n // 2] if n % 2 else (priors[n // 2 - 1] + priors[n // 2]) / 2
    return cur_vol / med if med > 0 else None


def economics(cfg, price, atr30):
    """Position sizing identical in spirit to scan.py, fee-exact."""
    stop_dist = cfg.stop_atr_mult * atr30
    target_dist = cfg.target_r * stop_dist
    risk_per_share_hkd = stop_dist * cfg.fx_usd_hkd
    shares = 0
    if risk_per_share_hkd > 0:
        # largest share count whose stop loss + round-trip fees <= risk cap
        # include estimated round-trip slippage in the loss cap
        slip_per_share_hkd = price * 2 * cfg.slippage_bps / 10000 * cfg.fx_usd_hkd
        approx = int(cfg.risk_per_trade_hkd // risk_per_share_hkd)
        for s in range(approx, 0, -1):
            if s * (risk_per_share_hkd + slip_per_share_hkd) \
                    + round_trip_fee_hkd(s, cfg.fx_usd_hkd) \
                    <= cfg.risk_per_trade_hkd:
                shares = s
                break
        shares = min(shares, int(cfg.capital_hkd // (price * cfg.fx_usd_hkd)))
    fee_hkd = round_trip_fee_hkd(shares, cfg.fx_usd_hkd) if shares else 0.0
    gross_target_hkd = shares * target_dist * cfg.fx_usd_hkd
    passed = (shares >= 1 and gross_target_hkd > 0
              and fee_hkd <= cfg.max_fee_pct_of_gross_target * gross_target_hkd)
    return {"pass": passed, "shares": shares,
            "stop_dist_usd": round(stop_dist, 4),
            "target_dist_usd": round(target_dist, 4),
            "gross_target_hkd": round(gross_target_hkd, 2),
            "fee_hkd": fee_hkd,
            "fee_pct_of_gross_target":
                round(fee_hkd / gross_target_hkd * 100, 1) if gross_target_hkd else None,
            "max_fee_pct_of_gross_target":
                round(cfg.max_fee_pct_of_gross_target * 100, 1),
            "max_loss_hkd": round(shares * (risk_per_share_hkd
                                            + price * 2 * cfg.slippage_bps
                                            / 10000 * cfg.fx_usd_hkd)
                                  + fee_hkd, 2)}


def economics_hk(cfg, symbol, price, atr30):
    """HK sizing: whole board lots only, HKD native (no FX).

    Largest lot count whose stop loss + slippage + round-trip HK fees
    <= HK$100 risk cap AND lot value <= HK$5,000 capital. If even one
    lot breaks either, shares=0 with an explicit lot_block_reason —
    that is a finding about HK lot sizes, not a signal to relax caps.
    Fee gate identical to US: round-trip fees <=20% of gross target.
    """
    stop_dist = cfg.stop_atr_mult * atr30
    target_dist = cfg.target_r * stop_dist
    lot = int(cfg.lot_sizes.get(symbol, 0) or 0)
    exempt = symbol in cfg.stamp_exempt
    slip_per_share = price * 2 * cfg.slippage_bps / 10000
    shares, lots, block_reason = 0, 0, None
    if lot < 1:
        block_reason = (f"lot_size_unknown: no board lot configured for "
                        f"{symbol}; HK sizing blocked (fail-closed)")
    else:
        max_lots_capital = int(cfg.capital_hkd // (lot * price))
        for n in range(max_lots_capital, 0, -1):
            s = n * lot
            if s * (stop_dist + slip_per_share) + \
                    hk_round_trip_fee_hkd(s, price, exempt) \
                    <= cfg.risk_per_trade_hkd:
                shares, lots = s, n
                break
        if shares == 0:
            one_lot_loss = lot * (stop_dist + slip_per_share) + \
                hk_round_trip_fee_hkd(lot, price, exempt)
            if max_lots_capital < 1:
                block_reason = (
                    f"lot_exceeds_capital: 1 lot = {lot} shares x "
                    f"HK${price:.2f} = HK${lot * price:,.0f} > capital "
                    f"HK${cfg.capital_hkd:,.0f}")
            else:
                block_reason = (
                    f"lot_exceeds_risk_cap: 1 lot ({lot} shares) max "
                    f"loss HK${one_lot_loss:.2f} > per-trade cap "
                    f"HK${cfg.risk_per_trade_hkd:.0f}")
    fee_hkd = hk_round_trip_fee_hkd(shares, price, exempt) if shares else 0.0
    gross_target_hkd = shares * target_dist
    passed = (shares >= 1 and gross_target_hkd > 0
              and fee_hkd <= cfg.max_fee_pct_of_gross_target
              * gross_target_hkd)
    return {"pass": passed, "shares": shares, "lots": lots,
            "lot_size": lot, "currency": "HKD",
            "stamp_duty_exempt": exempt,
            "stop_dist_usd": round(stop_dist, 4),
            "target_dist_usd": round(target_dist, 4),
            "stop_dist_hkd": round(stop_dist, 4),
            "target_dist_hkd": round(target_dist, 4),
            "gross_target_hkd": round(gross_target_hkd, 2),
            "fee_hkd": fee_hkd,
            "fee_pct_of_gross_target":
                round(fee_hkd / gross_target_hkd * 100, 1)
                if gross_target_hkd else None,
            "max_fee_pct_of_gross_target":
                round(cfg.max_fee_pct_of_gross_target * 100, 1),
            "lot_block_reason": block_reason,
            "max_loss_hkd": round(shares * (stop_dist + slip_per_share)
                                  + fee_hkd, 2)}


def evaluate(cfg, symbol, bars, daily_closes, spy_session_ret_pct, ctx):
    """Score long/short candidates at the latest bar. Returns [Candidate].

    Inverse ETFs (cfg.inverse_etfs, -1x only): evaluated as LONG only,
    on their own bars. Macro check uses the SHORT-direction macro
    result (a >2.5% bench rally is against an inverse long, a bench
    drop is not); every other check is the ordinary long check.
    Leveraged tickers raise ValueError (hard blocklist)."""
    if symbol in LEVERAGED_BLOCKLIST:
        raise ValueError(
            f"{symbol} is a leveraged/inverse >1x product: blocked in sim")
    inverse = symbol in (getattr(cfg, "inverse_etfs", None) or {})
    closes = [b.c for b in bars]
    price = closes[-1]
    _, sess = session_bars(bars)
    or_high, or_low = sess[0].h, sess[0].l
    pv = sum(((b.h + b.l + b.c) / 3) * b.v for b in sess)
    vol = sum(b.v for b in sess)
    vwap = pv / vol if vol > 0 else price
    sess_closes = [b.c for b in sess]
    mean_c = sum(sess_closes) / len(sess_closes)
    sd = math.sqrt(sum((c - mean_c) ** 2 for c in sess_closes)
                   / len(sess_closes)) if len(sess_closes) > 1 else 0
    atr30 = atr(bars)
    if sd <= 0 and atr30:
        sd = 0.5 * atr30
    vwap_z = (price - vwap) / sd if sd > 0 else 0.0
    ema9, ema21 = ema(closes, 9), ema(closes, 21)
    rsi14 = rsi(closes)
    relvol = rel_volume(bars)
    hurst_h = hurst(closes)
    sma20, sma50 = sma(daily_closes, 20), sma(daily_closes, 50)
    sess_ret = (price / sess[0].o - 1) * 100
    rs = sess_ret - spy_session_ret_pct
    if not atr30:
        econ = {"pass": False, "shares": 0}
    elif getattr(cfg, "market", "US") == "HK":
        econ = economics_hk(cfg, symbol, price, atr30)
    else:
        econ = economics(cfg, price, atr30)

    out = []
    for direction in (("long",) if inverse else ("long", "short")):
        long = direction == "long"
        checks = {
            "structure": price > or_high if long else price < or_low,
            "vwap": (0 < vwap_z <= 2.5) if long else (-2.5 <= vwap_z < 0),
            "momentum": (ema9 > ema21 and rsi14 is not None and 50 <= rsi14 <= 70)
                        if long else
                        (ema9 < ema21 and rsi14 is not None and 30 <= rsi14 <= 50),
            "volume": relvol is not None and relvol >= 1.2,
            "daily_trend": bool(sma20 and sma50 and
                                (sma20 > sma50 and price > sma20 if long
                                 else sma20 < sma50 and price < sma20)),
            "regime": hurst_h is not None and hurst_h >= 0.52,
            "relative_strength": rs > 0 if long else rs < 0,
            # Inverse long profits when bench falls: macro direction
            # is the short one, execution direction stays long.
            "macro_regime": (ctx.macro_pass_short if inverse
                             else ctx.macro_pass_long if long
                             else ctx.macro_pass_short),
            "event_background": ctx.event_pass,
            "economics": econ["pass"],
        }
        unevaluated = []
        if not ctx.event_evaluated:
            # Waived is not evidence: exclude from numerator AND
            # denominator. Only reachable when the operator explicitly
            # waived (--allow-missing-calendar); without a waiver the
            # runner sets a fail-closed hard blocker instead.
            checks["event_background"] = False
            unevaluated.append("event_background")
        macro_evaluated = ctx.macro_evaluated_short if (inverse or not long) \
            else ctx.macro_evaluated_long
        if not macro_evaluated:
            # Degraded macro (SPY realized-vol fallback, no VIX/FRED):
            # a fallback "pass" is not counted as evidence. A fallback
            # FAIL stays evaluated (see evaluate_macro).
            checks["macro_regime"] = False
            unevaluated.append("macro_regime")
        passed = sum(v for k, v in checks.items() if k not in unevaluated)
        checks_total = len(checks) - len(unevaluated)
        blockers = [k for k, v in checks.items()
                    if not v and k not in unevaluated]
        for name in unevaluated:
            blockers.append(f"{name}_unevaluated")
        blockers.extend(ctx.fail_closed_blockers)
        if not econ["pass"] and econ.get("fee_pct_of_gross_target") is not None \
                and econ["fee_pct_of_gross_target"] > econ.get(
                    "max_fee_pct_of_gross_target", 20.0):
            blockers.append(
                f"economics_fee_cap: round-trip fees HK${econ['fee_hkd']:.2f} "
                f"= {econ['fee_pct_of_gross_target']:.1f}% of gross target "
                f"HK${econ['gross_target_hkd']:.2f} > "
                f"{econ['max_fee_pct_of_gross_target']:.1f}% cap")
        if econ.get("lot_block_reason"):
            blockers.append(econ["lot_block_reason"])
        if direction == "short":
            if not cfg.allow_shorts:
                blockers.append("shorts disabled in sim (borrow unknown)")
            elif ctx.borrow_pass is not True:
                blockers.append(
                    "borrow_not_confirmed: short blocked until borrow "
                    "is confirmed for this symbol")
        liq = ctx.liquidity_pass_long if long else ctx.liquidity_pass_short
        if liq is False:
            blockers.append("liquidity")
        if ctx.quality_pass is False:
            blockers.append("data_quality")
        # Gate applies to the adjusted (evaluated-only) score: still
        # >=7 passes required, so waived checks make entry harder,
        # never easier. Fail-closed blockers and unconfirmed borrow
        # block outright regardless of score.
        is_entry = (passed >= cfg.gate_min_checks and checks["structure"]
                    and checks["economics"]
                    and not ctx.fail_closed_blockers
                    and liq is not False
                    and ctx.quality_pass is not False
                    and (long or (cfg.allow_shorts
                                  and ctx.borrow_pass is True)))
        stop = price - econ.get("stop_dist_usd", 0) if long \
            else price + econ.get("stop_dist_usd", 0)
        target = price + econ.get("target_dist_usd", 0) if long \
            else price - econ.get("target_dist_usd", 0)
        details = dict(ctx.details)
        if inverse:
            meta = (cfg.inverse_etfs or {}).get(symbol, {})
            details.update({
                "instrument_type": "inverse_etf",
                "inverse_etf": True,
                "inverse_underlying": meta.get("underlying"),
                "inverse_expense_pct": meta.get("expense_pct"),
                "daily_reset_warning":
                    "daily-reset -1x product: intraday only, "
                    "force-flat same session, never overnight"})
        out.append(Candidate(symbol, direction, checks, passed,
                             round(price, 4), round(stop, 4), round(target, 4),
                             econ.get("shares", 0), econ, is_entry, blockers,
                             details, checks_total, unevaluated,
                             "inverse_etf" if inverse else "stock"))
    return out
