"""Alpaca PAPER adapter — hard-locked to paper, no live path.

Research basis (2026-12-16, Alpaca docs):
- Paper-only account: free, anyone globally can sign up with email,
  no funding/live account needed (docs.alpaca.markets/us/docs/trading-api
  and .../paper-trading). Initial paper balance US$100k default.
- Trading base URL https://paper-api.alpaca.markets (live is
  api.alpaca.markets — this module REFUSES any non-paper host).
- Paper supports margin + short selling; borrow fees NOT simulated,
  locate endpoint not available in paper, fills simulated vs NBBO,
  no market impact/slippage/queue/regulatory fees/dividends, order
  qty not checked vs NBBO size, ~10% random partial fills.
  => Paper short record proves signal plumbing, NOT borrow realism.
- Paper-only accounts: IEX market data only (free Basic plan:
  real-time IEX, 200 historical calls/min; SIP is paid and paper-only
  accounts stay IEX). IEX volume is a subset of consolidated tape, so
  volume/VWAP checks differ from Futu — journal caveat on every run.
- Asset fields: shortable (bool), borrow_status (e.g.
  "easy_to_borrow"; easy_to_borrow bool deprecated/removed 2026-09-22),
  fractionable (fractional shorts NOT supported; we use whole shares).
- Keys: ALPACA_API_KEY / ALPACA_API_SECRET env only (APCA_* accepted),
  headers APCA-API-KEY-ID / APCA-API-SECRET-KEY. Never logged.

Fee honesty: Alpaca paper charges ~US$0. Economics gate and P&L use
the Futu US fee model (fees.order_fee_usd) so the record transfers to
the user's intended real broker; journal records both modelled fee and
paper_fee_usd=0.0. Sizing keeps HK$5,000/HK$100/HK$250 caps converted
at cfg.fx_usd_hkd (assumption, labelled) — the US$100k paper balance
is deliberately NOT used for sizing.
"""
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .broker import Broker, Fill
from .fees import order_fee_usd
from .strategy import Bar

PAPER_BASE_URL = "https://paper-api.alpaca.markets"
DATA_BASE_URL = "https://data.alpaca.markets"
ET = ZoneInfo("America/New_York")


class AlpacaPaperError(RuntimeError):
    pass


def validate_paper_base_url(url):
    u = (url or "").rstrip("/")
    if u != PAPER_BASE_URL:
        raise AlpacaPaperError(
            f"refusing non-paper Alpaca base URL {url!r}: this adapter "
            f"is hard-locked to {PAPER_BASE_URL} (live "
            f"api.alpaca.markets is never allowed)")
    return u


def keys_from_env(env=None):
    env = os.environ if env is None else env
    key = env.get("ALPACA_API_KEY") or env.get("APCA_API_KEY_ID")
    secret = env.get("ALPACA_API_SECRET") or env.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        raise AlpacaPaperError(
            "Alpaca paper keys missing. the user: sign up at "
            "alpaca.markets (paper-only account, email only), generate "
            "PAPER API keys in the dashboard, then on your Mac set "
            "ALPACA_API_KEY and ALPACA_API_SECRET environment variables "
            "(never paste keys in chat or code).")
    return key, secret


class AlpacaPaperClient:
    """Minimal REST client via stdlib urllib; transport injectable for tests.
    transport(method, url, headers, params, json) -> (status, dict)."""

    def __init__(self, key=None, secret=None, base_url=None, env=None,
                 transport=None, timeout=15):
        env = os.environ if env is None else env
        if key is None or secret is None:
            key, secret = keys_from_env(env)
        self._key, self._secret = key, secret
        self.base_url = validate_paper_base_url(
            base_url or env.get("ALPACA_BASE_URL")
            or env.get("APCA_API_BASE_URL") or PAPER_BASE_URL)
        self.data_url = DATA_BASE_URL
        self.transport = transport
        self.timeout = timeout

    def _headers(self):
        return {"APCA-API-KEY-ID": self._key,
                "APCA-API-SECRET-KEY": self._secret,
                "Content-Type": "application/json"}

    def request(self, method, url, params=None, json_body=None):
        if self.transport is not None:
            status, payload = self.transport(
                method, url, self._headers(), params, json_body)
        else:
            # stdlib only (no pip dependency): urllib REST call
            import json as _json
            import urllib.error
            import urllib.parse
            import urllib.request
            full = url + ("?" + urllib.parse.urlencode(params)
                          if params else "")
            data = (_json.dumps(json_body).encode()
                    if json_body is not None else None)
            req = urllib.request.Request(full, data=data, method=method,
                                         headers=self._headers())
            try:
                with urllib.request.urlopen(req,
                                            timeout=self.timeout) as resp:
                    status = resp.status
                    payload = _json.loads(resp.read().decode() or "{}")
            except urllib.error.HTTPError as e:
                status = e.code
                try:
                    payload = _json.loads(e.read().decode() or "{}")
                except ValueError:
                    payload = {"message": "HTTP error"}
        if status == 429:
            raise AlpacaPaperError(
                "Alpaca rate limit (HTTP 429; Basic plan ~200 req/min): "
                "back off and retry next poll")
        if status >= 400:
            msg = (payload or {}).get("message", payload)
            raise AlpacaPaperError(f"Alpaca HTTP {status}: {msg}")
        return payload

    # trading (paper host only, enforced in __init__)
    def account(self):
        return self.request("GET", f"{self.base_url}/v2/account")

    def asset(self, symbol):
        return self.request("GET", f"{self.base_url}/v2/assets/{symbol}")

    def submit_market_order(self, symbol, side, qty):
        payload = build_order_payload(symbol, side, qty)
        return self.request("POST", f"{self.base_url}/v2/orders",
                            json_body=payload)

    def order(self, order_id):
        return self.request("GET", f"{self.base_url}/v2/orders/{order_id}")

    # market data (IEX feed pinned: paper-only entitlement)
    def snapshots(self, symbols):
        return self.request(
            "GET", f"{self.data_url}/v2/stocks/snapshots",
            params={"symbols": ",".join(symbols), "feed": "iex"})

    def bars(self, symbols, timeframe="30Min", limit=1000, start=None):
        params = {"symbols": ",".join(symbols), "timeframe": timeframe,
                  "limit": limit, "feed": "iex", "adjustment": "raw",
                  "sort": "asc"}
        if start:
            params["start"] = start
        return self.request("GET", f"{self.data_url}/v2/stocks/bars",
                            params=params)


def build_order_payload(symbol, side, qty):
    if side not in ("buy", "sell"):
        raise ValueError(f"bad side {side!r}")
    qty = int(qty)
    if qty < 1:
        raise ValueError("qty must be whole shares >= 1 "
                         "(fractional shorts unsupported)")
    return {"symbol": symbol, "qty": str(qty), "side": side,
            "type": "market", "time_in_force": "day"}


def _et_str(ts):
    """Alpaca RFC3339 timestamp -> 'YYYY-MM-DD HH:MM' ET (Bar.t format)."""
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return dt.astimezone(ET).strftime("%Y-%m-%d %H:%M")


def parse_bars_payload(payload):
    """{symbol: [Bar]} from /v2/stocks/bars response."""
    out = {}
    for sym, rows in ((payload or {}).get("bars") or {}).items():
        bars = []
        for r in rows or []:
            t = _et_str(r.get("t"))
            if len(t) < 16:
                continue
            bars.append(Bar(t=t, o=float(r.get("o") or 0),
                            h=float(r.get("h") or 0),
                            l=float(r.get("l") or 0),
                            c=float(r.get("c") or 0),
                            v=float(r.get("v") or 0)))
        bars.sort(key=lambda b: b.t)
        out[sym] = bars
    return out


def parse_snapshots_payload(payload, assets=None):
    """{symbol: quote dict} matching Futu feed shape + borrow fields."""
    assets = assets or {}
    out = {}
    for sym, snap in (payload or {}).items():
        if not isinstance(snap, dict):
            continue
        q = snap.get("latestQuote") or {}
        trade = snap.get("latestTrade") or {}
        day = snap.get("dailyBar") or {}
        ts = trade.get("t") or q.get("t") or ""
        upd = ""
        if ts:
            try:
                upd = datetime.fromisoformat(
                    str(ts).replace("Z", "+00:00")).astimezone(
                    ET).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                upd = ""
        quote = {
            "last": float(trade.get("p") or day.get("c") or 0),
            "open": float(day.get("o") or 0),
            "high": float(day.get("h") or 0),
            "low": float(day.get("l") or 0),
            "volume": float(day.get("v") or 0),   # IEX volume only
            "update_time": upd,
            "bid": float(q.get("bp") or 0),
            "ask": float(q.get("ap") or 0),
            "bid_size": float(q.get("bs") or 0),
            "ask_size": float(q.get("as") or 0),
            "prev_close": float((snap.get("prevDailyBar") or {})
                                .get("c") or 0),
            "data_feed": "iex",
        }
        asset = assets.get(sym)
        if isinstance(asset, dict):
            for f in ("shortable", "borrow_status", "easy_to_borrow",
                      "tradable", "marginable", "fractionable"):
                if f in asset:
                    quote[f] = asset[f]
        out[sym] = quote
    return out


class AlpacaPaperFeed:
    """Feed interface for LiveSimRunner. IEX data; borrow fields from
    /v2/assets cached per run (refreshed hourly)."""

    def __init__(self, symbols, client=None, env=None):
        self._symbols = list(symbols)
        self.client = client or AlpacaPaperClient(env=env)
        self._assets = {}
        self._assets_at = 0.0
        self._bars_cache = {}

    def symbols(self):
        return list(self._symbols)

    def close(self):
        pass

    def market_state(self):
        acct = self.client.account()
        return f"alpaca_paper status={acct.get('status')}"

    def _refresh_assets(self):
        if self._assets and time.time() - self._assets_at < 3600:
            return
        for s in self._symbols:
            try:
                self._assets[s] = self.client.asset(s)
            except AlpacaPaperError:
                self._assets[s] = {}   # borrow then fails closed
        self._assets_at = time.time()

    def snapshot(self):
        self._refresh_assets()
        return parse_snapshots_payload(
            self.client.snapshots(self._symbols), self._assets)

    def snapshot_codes(self, symbols):
        # No VIX index on Alpaca equity feed: return {} so macro uses
        # FRED VIXCLS / SPY realized vol (runner skips Futu VIX path
        # for platform=alpaca_paper).
        return {}

    def _fetch_bars(self):
        start = (datetime.now(timezone.utc)
                 - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = self.client.bars(self._symbols, start=start)
        self._bars_cache = parse_bars_payload(payload)
        return self._bars_cache

    def warmup(self, symbol):
        if symbol not in self._bars_cache:
            self._fetch_bars()
        bars = self._bars_cache.get(symbol, [])[-1000:]
        by_day = {}
        for b in bars:
            by_day[b.t[:10]] = b.c
        days = sorted(by_day)
        daily = [by_day[d] for d in days[:-1]] if len(days) > 1 else []
        return bars, daily

    def refresh_bars(self, symbol, num=1000):
        self._fetch_bars()
        return self._bars_cache.get(symbol, [])[-num:]


class AlpacaPaperBroker(Broker):
    """Paper orders only (client guard). Fill price from Alpaca paper
    simulator; fee charged to P&L is the Futu US model, not Alpaca's
    ~US$0, so expectancy stays honest/transferable."""

    def __init__(self, client=None, env=None, poll_seconds=1.0,
                 max_polls=30, sleep_fn=time.sleep):
        self.client = client or AlpacaPaperClient(env=env)
        self.poll_seconds = poll_seconds
        self.max_polls = max_polls
        self.sleep_fn = sleep_fn
        self.fills = []

    def verify_paper_account(self):
        acct = self.client.account()
        if acct.get("status") not in ("ACTIVE", None):
            raise AlpacaPaperError(
                f"Alpaca paper account status={acct.get('status')!r}")
        return acct

    def market_order(self, symbol, side, shares, ref_price_usd, timestamp):
        order = self.client.submit_market_order(symbol, side, shares)
        oid = order.get("id")
        filled_qty = float(order.get("filled_qty") or 0)
        avg = order.get("filled_avg_price")
        for _ in range(self.max_polls):
            if filled_qty >= shares and avg:
                break
            if order.get("status") in ("canceled", "rejected", "expired"):
                raise AlpacaPaperError(
                    f"Alpaca paper order {oid} {order.get('status')}")
            self.sleep_fn(self.poll_seconds)
            order = self.client.order(oid)
            filled_qty = float(order.get("filled_qty") or 0)
            avg = order.get("filled_avg_price")
        if not avg or filled_qty < shares:
            raise AlpacaPaperError(
                f"Alpaca paper order {oid} not fully filled "
                f"({filled_qty}/{shares}, status={order.get('status')}); "
                f"check paper account manually")
        fill = Fill(symbol=symbol, side=side, shares=int(shares),
                    price_usd=round(float(avg), 4),
                    fee_usd=order_fee_usd(int(shares)),  # Futu model
                    timestamp=timestamp)
        self.fills.append(fill)
        return fill
