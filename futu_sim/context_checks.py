"""Real macro / event / liquidity checks (no more assumed-pass in live).

Three checks that used to be assumed pass in live-sim are now computed
from data, fail-closed when the data is missing:

1. Event (earnings blacklist): static earnings_calendar.json by default,
   optional Finnhub fetch when FINNHUB_API_KEY is set in the environment
   on the user's machine (key is read from env only, never hard-coded,
   never logged). Entry blocked when earnings are within 2 trading days
   (or 1 trading day ago — post-earnings volatility) or a major event
   flag is today/next trading day. Calendar missing/invalid/stale
   (>7 days) => event check FAILS closed, unless the operator passes
   --allow-missing-calendar for dry-run experimentation: the check is
   then UNEVALUATED (excluded from numerator and denominator; gate still requires >=7 evaluated passes).

2. Macro: VIX regime from the Futu quote (US.VIX snapshot when the
   account has index permission; a paper account showed US Indices
   "No Permission" on 2026-12-15, so the usual path is the fallback:
   SPY realized volatility from 30-min bars, annualised, VIX-like
   scale), plus optional FRED (FRED_API_KEY env, series VIXCLS/DGS10,
   cached daily). Block entries when VIX > 35 or SPY intraday move
   > 2.5% against the trade direction.

3. Liquidity (order book): Futu snapshot bid/ask. Block when spread
   > 0.15% of mid price or bid/ask size imbalance is strongly against
   the direction (supporting side < 25% of total quoted size).
   Snapshot without book data => check FAILS (unknown is not a pass).
   This is a mandatory extra blocker on top of the 7/10 gate.

Every result carries its source so the journal shows where each
decision came from.
"""
import json
import math
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, timedelta

EARNINGS_BLOCK_TRADING_DAYS = 2     # block if earnings within this many
EARNINGS_RECENT_TRADING_DAYS = 1    # ...or this many trading days ago
CALENDAR_MAX_AGE_DAYS = 7
VIX_BLOCK_LEVEL = 35.0
SPY_MOVE_BLOCK_PCT = 2.5
SPREAD_BLOCK_PCT = 0.15
IMBALANCE_MIN_SUPPORT_SHARE = 0.25  # supporting side of quoted size


@dataclass
class CheckResult:
    passed: bool
    source: str
    reason: str = ""
    detail: dict = field(default_factory=dict)
    evaluated: bool = True  # False = waived/missing data, not a pass

    def as_dict(self):
        return {"pass": self.passed, "evaluated": self.evaluated,
                "source": self.source,
                "reason": self.reason, **self.detail}


# ---------------------------------------------------------------- dates
def _parse_date(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except (ValueError, TypeError):
        return None


def trading_days_between(start, end):
    """Signed business days from start to end (Mon-Fri; US holidays are
    not modelled — a holiday makes this conservative by one day)."""
    if start == end:
        return 0
    step = 1 if end > start else -1
    d, n = start, 0
    while d != end:
        d += timedelta(days=step)
        if d.weekday() < 5:
            n += step
    return n


# ------------------------------------------------------- earnings calendar
class EarningsCalendar:
    """Static JSON calendar + optional Finnhub overlay.

    File format (earnings_calendar.json):
    {
      "updated_at": "2026-12-16",
      "earnings": {"NVDA": ["2027-02-25"], "PFE": []},
      "major_events": [{"date": "2026-12-17", "label": "FOMC",
                        "symbols": []}]
    }
    major_events.symbols empty/absent = applies to every symbol.
    Every watchlist symbol must be present as a key (empty list =
    "checked, no earnings scheduled"); a missing key is missing data.
    """

    def __init__(self, path=None, data=None, source="static_file"):
        self.path = path
        self.source = source
        self.data = data
        self.load_error = None
        if data is None and path is not None:
            try:
                with open(path, encoding="utf-8") as fh:
                    self.data = json.load(fh)
            except FileNotFoundError:
                self.load_error = f"calendar file not found: {path}"
            except (OSError, ValueError) as e:
                self.load_error = f"calendar file unreadable: {e}"

    @property
    def updated_at(self):
        if isinstance(self.data, dict):
            return _parse_date(self.data.get("updated_at"))
        return None

    def staleness(self, today):
        """None if fresh, else a human reason it cannot be trusted."""
        if self.load_error:
            return self.load_error
        if not isinstance(self.data, dict):
            return "calendar data missing"
        upd = self.updated_at
        if upd is None:
            return "calendar updated_at missing/unparseable"
        age = (today - upd).days
        if age < 0:
            return f"calendar updated_at {upd} is in the future"
        if age > CALENDAR_MAX_AGE_DAYS:
            return (f"calendar stale: updated_at {upd} is {age} days old "
                    f"(> {CALENDAR_MAX_AGE_DAYS})")
        return None

    def earnings_dates(self, symbol):
        """List of dates, or None when the symbol key is absent."""
        earnings = (self.data or {}).get("earnings") or {}
        if symbol not in earnings:
            return None
        return [d for d in (_parse_date(x) for x in earnings[symbol] or [])
                if d is not None]

    def major_events(self):
        out = []
        for ev in (self.data or {}).get("major_events") or []:
            d = _parse_date(ev.get("date"))
            if d is not None:
                out.append({"date": d, "label": str(ev.get("label", "")),
                            "symbols": list(ev.get("symbols") or [])})
        return out


def fetch_finnhub_calendar(api_key, symbols, today, cache_path=None,
                           opener=None, window_days=21):
    """Finnhub earnings calendar for the watchlist. Returns
    EarningsCalendar or raises. Key comes from the caller's env lookup;
    it is sent only to finnhub.io and never logged or stored."""
    cache_key = today.isoformat()
    if cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as fh:
                cached = json.load(fh)
            if cached.get("fetched_on") == cache_key:
                return EarningsCalendar(data=cached["data"],
                                        source="finnhub_cache")
        except (OSError, ValueError, KeyError):
            pass  # corrupt cache: refetch
    params = urllib.parse.urlencode({
        "from": (today - timedelta(days=7)).isoformat(),
        "to": (today + timedelta(days=window_days)).isoformat(),
        "token": api_key})
    url = f"https://finnhub.io/api/v1/calendar/earnings?{params}"
    open_fn = opener or (lambda u: urllib.request.urlopen(u, timeout=15))
    with open_fn(url) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    earnings = {s: [] for s in symbols}
    for row in payload.get("earningsCalendar") or []:
        sym = str(row.get("symbol", "")).upper()
        d = _parse_date(row.get("date"))
        if sym in earnings and d is not None:
            earnings[sym].append(d.isoformat())
    data = {"updated_at": cache_key, "earnings": earnings,
            "major_events": []}
    if cache_path:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(cache_path)),
                        exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as fh:
                json.dump({"fetched_on": cache_key, "data": data}, fh)
        except OSError:
            pass
    return EarningsCalendar(data=data, source="finnhub")


def load_calendar(static_path, symbols, today, cache_dir=None,
                  env=None, opener=None, use_finnhub=True):
    """Finnhub when FINNHUB_API_KEY is in env, else the static file.
    Returns (calendar, note). Finnhub failure falls back to static and
    says so — it never silently becomes assumed-pass."""
    env = os.environ if env is None else env
    key = env.get("FINNHUB_API_KEY") if use_finnhub else None
    if key:
        cache = (os.path.join(cache_dir, "finnhub_cache.json")
                 if cache_dir else None)
        try:
            cal = fetch_finnhub_calendar(key, symbols, today,
                                         cache_path=cache, opener=opener)
            return cal, f"earnings calendar source: {cal.source}"
        except Exception as e:  # network/parse: fall back, loudly
            cal = EarningsCalendar(path=static_path)
            return cal, (f"Finnhub fetch failed ({type(e).__name__}); "
                         f"fell back to static file {static_path}")
    cal = EarningsCalendar(path=static_path)
    return cal, (f"earnings calendar source: static file {static_path} "
                 f"(set FINNHUB_API_KEY to auto-fetch)")


def evaluate_event(symbol, today, calendar, allow_missing=False):
    """Event-background check for one symbol. Fail-closed on bad data."""
    stale = calendar.staleness(today)
    if stale:
        if allow_missing:
            return CheckResult(
                False, f"{calendar.source}+allow_missing_calendar",
                f"calendar unusable ({stale}) but "
                f"--allow-missing-calendar set: event check waived "
                f"(unevaluated, excluded from score)",
                {"calendar_stale": True, "earnings_distance_days": None},
                evaluated=False)
        return CheckResult(
            False, calendar.source,
            f"event check fail-closed: {stale}",
            {"calendar_stale": True, "earnings_distance_days": None})
    dates = calendar.earnings_dates(symbol)
    if dates is None:
        if allow_missing:
            return CheckResult(
                False, f"{calendar.source}+allow_missing_calendar",
                f"{symbol} absent from calendar but "
                f"--allow-missing-calendar set: event check waived "
                f"(unevaluated, excluded from score)",
                {"calendar_stale": False, "earnings_distance_days": None},
                evaluated=False)
        return CheckResult(
            False, calendar.source,
            f"event check fail-closed: {symbol} absent from calendar",
            {"calendar_stale": False, "earnings_distance_days": None})
    nearest = None
    for d in dates:
        dist = trading_days_between(today, d)
        if nearest is None or abs(dist) < abs(nearest[0]):
            nearest = (dist, d)
    detail = {"calendar_stale": False,
              "earnings_distance_days": nearest[0] if nearest else None,
              "next_earnings": nearest[1].isoformat() if nearest else None}
    if nearest and -EARNINGS_RECENT_TRADING_DAYS <= nearest[0] \
            <= EARNINGS_BLOCK_TRADING_DAYS:
        return CheckResult(
            False, calendar.source,
            f"earnings {nearest[1]} is {nearest[0]} trading day(s) away "
            f"(block window -{EARNINGS_RECENT_TRADING_DAYS}.."
            f"+{EARNINGS_BLOCK_TRADING_DAYS})", detail)
    for ev in calendar.major_events():
        if ev["symbols"] and symbol not in ev["symbols"]:
            continue
        dist = trading_days_between(today, ev["date"])
        if 0 <= dist <= 1:
            detail["major_event"] = f"{ev['label']} {ev['date']}"
            return CheckResult(
                False, calendar.source,
                f"major event {ev['label']} on {ev['date']} "
                f"({dist} trading day(s) away)", detail)
    return CheckResult(True, calendar.source,
                       "no earnings/major event in block window", detail)


# ------------------------------------------------------------------ macro
def spy_realized_vol_pct(spy_bars, lookback=78, bars_per_day=13):
    """Annualised realized vol (%) from 30-min SPY bars, VIX-like scale.
    13 bars/day x 252 days. None when there is not enough data."""
    closes = [b.c for b in spy_bars if b.c > 0][-lookback - 1:]
    if len(closes) < 20:
        return None
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(1, len(closes))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var) * math.sqrt(bars_per_day * 252) * 100


def fetch_fred(api_key, today, cache_path=None, opener=None):
    """Latest DGS10 + VIXCLS from FRED, cached daily. Returns dict like
    {"VIXCLS": {"value": 18.2, "date": "..."}, "DGS10": {...}}.
    Raises on failure; caller decides the fallback. Key from env only."""
    if cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as fh:
                cached = json.load(fh)
            if cached.get("fetched_on") == today.isoformat():
                return cached["values"]
        except (OSError, ValueError, KeyError):
            pass
    open_fn = opener or (lambda u: urllib.request.urlopen(u, timeout=15))
    values = {}
    for series in ("VIXCLS", "DGS10"):
        params = urllib.parse.urlencode({
            "series_id": series, "api_key": api_key, "file_type": "json",
            "sort_order": "desc", "limit": 5})
        url = ("https://api.stlouisfed.org/fred/series/observations?"
               + params)
        with open_fn(url) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        for obs in payload.get("observations") or []:
            try:
                values[series] = {"value": float(obs["value"]),
                                  "date": obs["date"]}
                break
            except (ValueError, KeyError, TypeError):
                continue  # FRED uses "." for missing observations
    if cache_path and values:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(cache_path)),
                        exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as fh:
                json.dump({"fetched_on": today.isoformat(),
                           "values": values}, fh)
        except OSError:
            pass
    return values


def load_fred(today, cache_dir=None, env=None, opener=None):
    """(values, note). No key / fetch failure => ({}, note); macro then
    relies on Futu VIX / SPY realized vol only, and says so."""
    env = os.environ if env is None else env
    key = env.get("FRED_API_KEY")
    if not key:
        return {}, "FRED not configured (set FRED_API_KEY to enable)"
    cache = (os.path.join(cache_dir, "fred_cache.json")
             if cache_dir else None)
    try:
        values = fetch_fred(key, today, cache_path=cache, opener=opener)
        return values, f"FRED loaded: {sorted(values)}"
    except Exception as e:
        return {}, f"FRED fetch failed ({type(e).__name__}); continuing " \
                   f"with Futu VIX / SPY realized vol only"


def evaluate_macro(direction, spy_ret_pct, vix=None, vix_source=None,
                   spy_bars=None, fred=None, bench_label="SPY", bars_per_day=13):
    """Macro-regime check for one direction.

    VIX resolution order: live Futu US.VIX quote -> FRED VIXCLS (daily)
    -> SPY realized vol from bars. Block: VIX > 35, or SPY intraday
    move > 2.5% against the direction. No vol data at all => fail
    closed (unknown regime is not a pass)."""
    fred = fred or {}
    vol, source = None, None
    if vix is not None and vix > 0:
        vol, source = float(vix), vix_source or "futu_vix_quote"
    elif fred.get("VIXCLS"):
        vol, source = fred["VIXCLS"]["value"], "fred_vixcls_daily"
    elif spy_bars:
        rv = spy_realized_vol_pct(spy_bars, bars_per_day=bars_per_day)
        if rv is not None:
            vol, source = rv, f"{bench_label.lower()}_realized_vol_fallback"
    detail = {"vix": round(vol, 2) if vol is not None else None,
              "vix_source": source,
              "spy_intraday_ret_pct": round(spy_ret_pct, 3),
              "bench_label": bench_label,
              "bench_intraday_ret_pct": round(spy_ret_pct, 3),
              "fred_dgs10": (fred.get("DGS10") or {}).get("value")}
    if vol is None:
        return CheckResult(
            False, "macro_no_data",
            "macro check fail-closed: no VIX quote, no FRED VIXCLS, "
            f"not enough {bench_label} bars for realized vol", detail,
            evaluated=False)
    if vol > VIX_BLOCK_LEVEL:
        return CheckResult(
            False, source,
            f"volatility regime too hot: {vol:.1f} > {VIX_BLOCK_LEVEL} "
            f"({source})", detail)
    against = (direction == "long" and spy_ret_pct < -SPY_MOVE_BLOCK_PCT) \
        or (direction == "short" and spy_ret_pct > SPY_MOVE_BLOCK_PCT)
    if against:
        return CheckResult(
            False, source,
            f"{bench_label} intraday {spy_ret_pct:+.2f}% is >{SPY_MOVE_BLOCK_PCT}% "
            f"against {direction}", detail)
    if source.endswith("_realized_vol_fallback"):
        # Degraded evidence: SPY realized vol is not VIX. A fallback
        # pass is waived from the gate score (not counted as a pass);
        # fallback fails above stay evaluated and still block.
        return CheckResult(
            False, source,
            f"macro degraded/waived: vol {vol:.1f} from SPY realized-vol "
            f"fallback (no VIX/FRED), {bench_label} {spy_ret_pct:+.2f}% intraday; "
            f"excluded from gate score, not a pass", detail,
            evaluated=False)
    return CheckResult(
        True, source,
        f"vol {vol:.1f} ({source}), {bench_label} {spy_ret_pct:+.2f}% intraday",
        detail)


# -------------------------------------------------------------- liquidity
def evaluate_liquidity(quote, direction):
    """Order-book check from a Futu snapshot quote dict.

    Needs bid/ask/bid_size/ask_size. Missing or crossed book => fail.
    Block: spread > 0.15% of mid, or supporting side (bid for long,
    ask for short) < 25% of total quoted size."""
    quote = quote or {}
    bid = quote.get("bid") or 0
    ask = quote.get("ask") or 0
    bid_size = quote.get("bid_size") or 0
    ask_size = quote.get("ask_size") or 0
    detail = {"bid": bid or None, "ask": ask or None,
              "bid_size": bid_size or None, "ask_size": ask_size or None,
              "spread_pct": None}
    if bid <= 0 or ask <= 0 or ask < bid:
        return CheckResult(
            False, "futu_snapshot_book",
            "liquidity check fail-closed: snapshot has no usable "
            "bid/ask book data", detail)
    mid = (bid + ask) / 2
    spread_pct = (ask - bid) / mid * 100
    detail["spread_pct"] = round(spread_pct, 4)
    if spread_pct > SPREAD_BLOCK_PCT:
        return CheckResult(
            False, "futu_snapshot_book",
            f"spread {spread_pct:.3f}% > {SPREAD_BLOCK_PCT}% block", detail)
    total = bid_size + ask_size
    if total <= 0:
        return CheckResult(
            False, "futu_snapshot_book",
            "liquidity check fail-closed: bid/ask sizes missing", detail)
    support = bid_size if direction == "long" else ask_size
    share = support / total
    detail["support_share"] = round(share, 3)
    if share < IMBALANCE_MIN_SUPPORT_SHARE:
        return CheckResult(
            False, "futu_snapshot_book",
            f"book imbalance against {direction}: supporting side is "
            f"{share:.0%} of quoted size (< {IMBALANCE_MIN_SUPPORT_SHARE:.0%})",
            detail)
    return CheckResult(
        True, "futu_snapshot_book",
        f"spread {spread_pct:.3f}%, support share {share:.0%}", detail)


# ----------------------------------------------------------- data quality
BAD_TICK_JUMP_PCT = 8.0        # vs previous poll, without volume change
BAD_TICK_MID_DEV_PCT = 2.0     # last vs bid/ask mid
CORP_ACTION_JUMP_PCT = 25.0    # day-over-day close jump in warm-up bars


def evaluate_quote_quality(quote, prev_quote=None):
    """Bad-tick / halt guard for one snapshot quote.

    Fails closed on: non-positive last, last far from book mid, or a
    huge jump vs the previous poll with no volume change (classic bad
    tick / stale print). Halt detection needs poll history and lives in
    the runner; this covers the single-quote checks."""
    quote = quote or {}
    last = quote.get("last") or 0
    detail = {"last": last or None}
    if last <= 0:
        return CheckResult(False, "quote_quality",
                           "no usable last price", detail)
    bid, ask = quote.get("bid") or 0, quote.get("ask") or 0
    if bid > 0 and ask >= bid:
        mid = (bid + ask) / 2
        dev = abs(last / mid - 1) * 100
        detail["last_vs_mid_dev_pct"] = round(dev, 3)
        if dev > BAD_TICK_MID_DEV_PCT:
            return CheckResult(
                False, "quote_quality",
                f"bad tick suspected: last {last} is {dev:.2f}% from "
                f"book mid {mid:.2f}", detail)
    if prev_quote and (prev_quote.get("last") or 0) > 0:
        jump = abs(last / prev_quote["last"] - 1) * 100
        detail["jump_vs_prev_poll_pct"] = round(jump, 3)
        vol_changed = (quote.get("volume") or 0) != \
            (prev_quote.get("volume") or 0)
        if jump > BAD_TICK_JUMP_PCT and not vol_changed:
            return CheckResult(
                False, "quote_quality",
                f"bad tick suspected: {jump:.1f}% jump vs previous poll "
                f"with no volume change", detail)
    return CheckResult(True, "quote_quality", "quote sane", detail)


def corp_action_jumps(bars):
    """Day-over-day close jumps in warm-up bars that look like splits /
    special dividends rather than trading. Returns [{date, pct}].
    Indicators computed across such a jump (SMA/EMA/RSI/Hurst) are
    distorted until enough post-jump bars accumulate; the runner
    journals these and blocks the symbol when a jump is recent."""
    by_day = {}
    for b in bars:
        by_day[b.t[:10]] = b.c
    days = sorted(by_day)
    out = []
    for i in range(1, len(days)):
        prev, cur = by_day[days[i - 1]], by_day[days[i]]
        if prev > 0:
            pct = (cur / prev - 1) * 100
            if abs(pct) > CORP_ACTION_JUMP_PCT:
                out.append({"date": days[i], "pct": round(pct, 1)})
    return out


# ----------------------------------------------------------------- borrow
# Field names verified on a paper account 2026-12-16 via
# check_borrow_fields.py: snapshot columns include enable_short_sell,
# short_sell_rate, short_available_volume (+ margin fields). BUT all
# values were NaN for US.NVDA/SOFI/PFE and HK.00700/03033 (US market
# closed; possibly no margin/short permission on the account).
# Verification is INCOMPLETE until non-NaN values are seen during
# market hours and cross-checked in the Futu app. Fail-closed:
# NaN/None/missing never confirms borrow. Shorts also require
# Config.allow_shorts (default False) at the strategy layer.
BORROW_QUOTE_FIELDS = ("enable_short_sell", "short_sell_rate",
                       "short_available_volume")


def _is_nan(v):
    return isinstance(v, float) and math.isnan(v)


def _real_number(v):
    """float(v) if v is a real finite number, else None (NaN-safe)."""
    if isinstance(v, bool) or v is None or _is_nan(v):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _truthy_flag(v):
    if isinstance(v, bool):
        return v
    n = _real_number(v)
    if n is not None:
        return n != 0
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes", "y")
    return False


def _raw(v):
    """Journal-safe rendering of a raw snapshot value (NaN -> 'nan')."""
    if v is None:
        return None
    if _is_nan(v):
        return "nan"
    n = _real_number(v)
    return n if n is not None else str(v)


def evaluate_borrow(symbol, quote, allowlist=(), required_shares=1):
    """Borrow-confirmation check for a short. Unknown != available.

    Confirmed ONLY if enable_short_sell is truthy (True/1) AND
    short_available_volume is a real number >= required_shares.
    short_sell_rate is journalled when available but not capped:
    its unit (annual % vs fraction) is unverified while values are
    NaN, so inventing a cap threshold would be guessing.
    Operator allowlist remains an out-of-band confirmation path.
    """
    quote = quote or {}
    required = max(1, int(required_shares or 1))
    # Alpaca paper asset fields (docs 2026-12-16): shortable bool +
    # borrow_status ("easy_to_borrow"; easy_to_borrow bool deprecated).
    # Paper has no real locate/borrow fee simulation: confirmation
    # here means "paper simulator will accept the short", NOT real
    # borrow availability. Fail-closed on anything else.
    if "shortable" in quote or "borrow_status" in quote:
        detail = {"borrow_field": "alpaca:shortable+borrow_status",
                  "shortable": _raw(quote.get("shortable")),
                  "borrow_status": _raw(quote.get("borrow_status")),
                  "easy_to_borrow": _raw(quote.get("easy_to_borrow")),
                  "required_shares": required,
                  "paper_borrow_simulated": True}
        etb = (str(quote.get("borrow_status") or "").lower()
               == "easy_to_borrow"
               or quote.get("easy_to_borrow") is True)
        if quote.get("shortable") is True and etb:
            return CheckResult(
                True, "alpaca_asset:shortable+borrow_status",
                f"borrow confirmed (PAPER simulation only) for {symbol}: "
                f"shortable=True, borrow_status="
                f"{quote.get('borrow_status')!r}; no real locate/borrow "
                f"fee is simulated in Alpaca paper", detail)
        return CheckResult(
            False, "borrow_not_confirmed",
            f"borrow_not_confirmed for {symbol}: Alpaca shortable="
            f"{_raw(quote.get('shortable'))}, borrow_status="
            f"{_raw(quote.get('borrow_status'))}; short blocked "
            f"(fail-closed)", detail)
    enable_raw = quote.get("enable_short_sell")
    volume_raw = quote.get("short_available_volume")
    rate = _real_number(quote.get("short_sell_rate"))
    detail = {"borrow_field": "enable_short_sell+short_available_volume",
              "enable_short_sell": _raw(enable_raw),
              "short_available_volume": _raw(volume_raw),
              "short_sell_rate": rate,
              "required_shares": required}
    if any(f in quote for f in BORROW_QUOTE_FIELDS):
        volume = _real_number(volume_raw)
        if _truthy_flag(enable_raw) and volume is not None \
                and volume >= required:
            return CheckResult(
                True, "quote_field:enable_short_sell",
                f"borrow confirmed for {symbol}: enable_short_sell="
                f"{_raw(enable_raw)}, short_available_volume="
                f"{_raw(volume_raw)} >= {required} shares"
                + (f", short_sell_rate={rate}" if rate is not None
                   else ", short_sell_rate unavailable"),
                detail)
        return CheckResult(
            False, "borrow_not_confirmed",
            f"borrow_not_confirmed for {symbol}: enable_short_sell="
            f"{_raw(enable_raw)}, short_available_volume="
            f"{_raw(volume_raw)} (required >= {required} shares), "
            f"short_sell_rate={_raw(quote.get('short_sell_rate'))}; "
            f"NaN/missing/insufficient borrow data fails closed, "
            f"short blocked",
            detail)
    if symbol in (allowlist or ()):
        return CheckResult(
            True, "config_borrow_allowlist",
            f"borrow confirmed for {symbol} via operator allowlist "
            f"(out-of-band confirmation; re-verify before relying on it)",
            {**detail, "borrow_field": None})
    return CheckResult(
        False, "borrow_not_confirmed",
        f"borrow_not_confirmed for {symbol}: no snapshot borrow fields "
        f"(enable_short_sell/short_available_volume) and not in "
        f"borrow_allowlist; short blocked",
        {**detail, "borrow_field": None})


# ------------------------------------------------------- corp-action status
CORP_ACTION_MIN_POST_JUMP_BARS = 60   # hurst/indicators need >=60 closes


def corp_action_status(bars, min_post_jump_bars=CORP_ACTION_MIN_POST_JUMP_BARS):
    """Jump detection + how many bars sit after the latest jump.

    Warm-up bars from Futu get_cur_kline are unadjusted for splits /
    special dividends as far as we can verify (no adjustment flag is
    requested or returned in futu_feed), so indicators must be computed
    on the post-jump segment only. Blocked until that segment has at
    least min_post_jump_bars bars."""
    jumps = corp_action_jumps(bars)
    if not jumps:
        return {"jumps": [], "post_jump_bars": len(bars),
                "blocked": False, "truncate_from": None}
    latest = jumps[-1]["date"]
    post = [b for b in bars if b.t[:10] >= latest]
    return {"jumps": jumps, "post_jump_bars": len(post),
            "blocked": len(post) < min_post_jump_bars,
            "truncate_from": latest,
            "min_post_jump_bars": min_post_jump_bars}
