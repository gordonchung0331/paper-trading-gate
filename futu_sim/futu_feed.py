"""Futu OpenD quote feed — real quotes, read-only.

Implements the feed interface used by the live-sim runner:
  symbols() -> list[str]
  warmup(symbol) -> (intraday 30-min bars, daily closes)
  snapshot() -> {symbol: {last, open, high, low, volume, update_time}}
  refresh_bars(symbol) -> latest intraday 30-min bars
  market_state() -> OpenD market_us string (e.g. MORNING/AFTERNOON/CLOSED)

Safety / limits:
- Quote context only. This class cannot place orders.
- Subscribes QUOTE + K_30M for 15 symbols = 30 subscriptions, well under
  the user's verified quota of 100. It refuses to subscribe beyond quota.
- Warm-up uses get_cur_kline (max 1000 bars ≈ 76 trading days), so it does
  not consume the 7-day historical-K-line quota.
- Calls are paced (default 0.5s apart). Snapshot is one call for all symbols.
- No credentials: OpenD on the user's own Mac holds the logged-in session.

Requires: pip install futu-api  (on the user's machine, next to OpenD)
"""
import time

from .strategy import Bar

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 11111
SUBSCRIPTION_QUOTA = 100          # verified on the user's OpenD 2026-12-15
MAX_CUR_KLINE_BARS = 1000         # futu-api get_cur_kline limit


def _rows(data):
    """DataFrame-like or list-of-dicts -> list of dicts."""
    if data is None:
        return []
    if hasattr(data, "to_dict"):
        return data.to_dict("records")
    return list(data)


def parse_snapshot_rows(rows):
    """Pure parser (testable): snapshot rows -> {symbol: quote dict}."""
    out = {}
    for r in rows:
        code = str(r.get("code", ""))
        symbol = code.split(".")[-1]
        if not symbol:
            continue
        out[symbol] = {
            "last": float(r.get("last_price") or 0),
            "open": float(r.get("open_price") or 0),
            "high": float(r.get("high_price") or 0),
            "low": float(r.get("low_price") or 0),
            "volume": float(r.get("volume") or 0),
            "update_time": str(r.get("update_time") or ""),
            # order book (snapshot fields; 0/absent when no book
            # permission — liquidity check then fails closed)
            "bid": float(r.get("bid_price") or 0),
            "ask": float(r.get("ask_price") or 0),
            "bid_size": float(r.get("bid_vol") or 0),
            "ask_size": float(r.get("ask_vol") or 0),
            "prev_close": float(r.get("prev_close_price") or 0),
        }
        # Borrow/margin fields: names verified on a paper account
        # 2026-12-16 (check_borrow_fields.py); values were all NaN
        # then. Pass through verbatim, including NaN, so
        # evaluate_borrow can fail closed and journal raw values.
        for _f in ("enable_short_sell", "short_sell_rate",
                   "short_available_volume", "enable_margin",
                   "mortgage_ratio", "long_margin_initial_ratio",
                   "short_margin_initial_ratio"):
            if _f in r:
                out[symbol][_f] = r.get(_f)
    return out


def parse_kline_rows(rows):
    """Pure parser (testable): K-line rows -> [Bar] sorted by time.

    futu time_key looks like '2026-12-15 10:00:00'; Bar.t is
    'YYYY-MM-DD HH:MM' to match the strategy/session logic.
    """
    bars = []
    for r in rows:
        t = str(r.get("time_key") or "")[:16]
        if len(t) < 16:
            continue
        bars.append(Bar(t=t,
                        o=float(r.get("open") or 0),
                        h=float(r.get("high") or 0),
                        l=float(r.get("low") or 0),
                        c=float(r.get("close") or 0),
                        v=float(r.get("volume") or 0)))
    bars.sort(key=lambda b: b.t)
    return bars


def daily_closes_from_bars(bars, exclude_date=None):
    """Last close per trading day, oldest first."""
    by_day = {}
    for b in bars:
        by_day[b.t[:10]] = b.c
    return [by_day[d] for d in sorted(by_day) if d != exclude_date]


class FutuQuoteFeed:
    def __init__(self, symbols, host=DEFAULT_HOST, port=DEFAULT_PORT,
                 quote_ctx=None, pace_seconds=0.5,
                 subscription_quota=SUBSCRIPTION_QUOTA, market="US"):
        self._symbols = list(symbols)
        self.market = market
        self.host, self.port = host, port
        self.pace_seconds = pace_seconds
        self.subscription_quota = subscription_quota
        self._ctx = quote_ctx          # injectable for tests
        self._subscribed = False
        self._last_call = 0.0

    # -- plumbing -------------------------------------------------------
    def symbols(self):
        return list(self._symbols)

    def code(self, symbol):
        return symbol if "." in symbol else f"{self.market}.{symbol}"

    def _context(self):
        if self._ctx is None:
            try:
                from futu import OpenQuoteContext
            except ImportError as e:
                raise RuntimeError(
                    "futu-api not installed. Run: pip install futu-api") from e
            self._ctx = OpenQuoteContext(host=self.host, port=self.port)
        return self._ctx

    def _ret_ok(self):
        try:
            from futu import RET_OK
            return RET_OK
        except ImportError:
            return 0

    def _pace(self):
        wait = self.pace_seconds - (time.time() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.time()

    def _check(self, ret, data, what):
        if ret != self._ret_ok():
            raise RuntimeError(
                f"{what} failed (is OpenD running and logged in?): {data}")
        return data

    # -- subscription -----------------------------------------------------
    def subscribe(self):
        """Subscribe QUOTE + K_30M for every symbol, within quota."""
        if self._subscribed:
            return
        needed = len(self._symbols) * 2
        if needed > self.subscription_quota:
            raise RuntimeError(
                f"subscription quota: need {needed} "
                f"({len(self._symbols)} symbols x QUOTE+K_30M) > "
                f"quota {self.subscription_quota}; refusing")
        from futu import SubType
        ctx = self._context()
        codes = [self.code(s) for s in self._symbols]
        for subtype in (SubType.QUOTE, SubType.K_30M):
            self._pace()
            ret, data = ctx.subscribe(codes, [subtype],
                                      subscribe_push=False)
            self._check(ret, data, f"subscribe {subtype}")
        self._subscribed = True

    # -- data -------------------------------------------------------------
    def market_state(self):
        ctx = self._context()
        self._pace()
        ret, state = ctx.get_global_state()
        self._check(ret, state, "get_global_state")
        if isinstance(state, dict):
            return str(state.get(f"market_{self.market.lower()}") or "")
        return str(state)

    def snapshot(self):
        return self.snapshot_codes(self._symbols)

    def snapshot_codes(self, symbols):
        """Snapshot for arbitrary symbols (e.g. VIX) without subscribing.
        Raises on failure; caller decides whether that is fatal (for VIX
        it is not — macro falls back to SPY realized vol)."""
        ctx = self._context()
        codes = [self.code(s) for s in symbols]
        self._pace()
        ret, data = ctx.get_market_snapshot(codes)
        self._check(ret, data, "get_market_snapshot")
        return parse_snapshot_rows(_rows(data))

    def refresh_bars(self, symbol, num=MAX_CUR_KLINE_BARS):
        """Latest intraday 30-min bars for one symbol (needs subscribe)."""
        self.subscribe()
        from futu import KLType
        ctx = self._context()
        self._pace()
        ret, data = ctx.get_cur_kline(self.code(symbol),
                                      min(num, MAX_CUR_KLINE_BARS),
                                      KLType.K_30M)
        self._check(ret, data, f"get_cur_kline {symbol}")
        return parse_kline_rows(_rows(data))

    def warmup(self, symbol):
        """(30-min bars, daily closes excluding the latest day)."""
        bars = self.refresh_bars(symbol)
        if not bars:
            raise RuntimeError(
                f"no K-line bars for {symbol}; check quote permission / "
                f"market hours in OpenD")
        last_day = bars[-1].t[:10]
        return bars, daily_closes_from_bars(bars, exclude_date=last_day)

    def close(self):
        if self._ctx is not None:
            try:
                self._ctx.close()
            finally:
                self._ctx = None
                self._subscribed = False
