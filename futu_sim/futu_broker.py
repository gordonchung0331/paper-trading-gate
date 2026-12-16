"""Futu OpenD broker — SIMULATE (paper) account ONLY.

Hard safety design:
- Every order call passes trd_env=TrdEnv.SIMULATE. There is no parameter,
  flag or environment variable that can switch this to real trading.
- Before the first order, the account list is checked: a SIMULATE stock
  account must exist, otherwise this raises and places nothing.
- No credentials in code. OpenD (running on the user's own computer, logged
  in by the user himself) holds the session. this code never holds credentials.
- US stocks only, whole shares, market orders, regular hours enforced by
  the engine/risk layer above this class.

Requires: pip install futu-api  (on the user's machine, next to OpenD)
Docs: https://openapi.futunn.com/futu-api-doc/en/qa/trade.html
"""
import time

from .broker import Broker, Fill
from .fees import hk_order_fee_hkd, order_fee_usd


class FutuSimBroker(Broker):
    def __init__(self, host="127.0.0.1", port=11111, trade_ctx=None,
                 poll_seconds=1.0, fill_timeout_seconds=30.0,
                 market="US", stamp_exempt=frozenset()):
        self.host, self.port = host, port
        self.market = market
        self.stamp_exempt = stamp_exempt
        self.poll_seconds = poll_seconds
        self.fill_timeout_seconds = fill_timeout_seconds
        self._ctx = trade_ctx  # injectable for tests
        self._verified_sim_account = False

    # -- connection -----------------------------------------------------
    def _context(self):
        if self._ctx is None:
            try:
                from futu import OpenSecTradeContext, TrdMarket
            except ImportError as e:
                raise RuntimeError(
                    "futu-api not installed. Run: pip install futu-api") from e
            self._ctx = OpenSecTradeContext(
                filter_trdmarket=getattr(TrdMarket, self.market),
                host=self.host, port=self.port)
        return self._ctx

    def _ret_ok(self):
        try:
            from futu import RET_OK
            return RET_OK
        except ImportError:
            return 0

    def verify_simulate_account(self):
        """Refuse to trade unless a SIMULATE stock account is visible."""
        ctx = self._context()
        ret, data = ctx.get_acc_list()
        if ret != self._ret_ok():
            raise RuntimeError(f"get_acc_list failed (is OpenD running and "
                               f"logged in?): {data}")
        rows = data.to_dict("records") if hasattr(data, "to_dict") else list(data)
        # sim_acc_type is e.g. "STOCK" or "STOCK_AND_OPTION" (verified on
        # a paper account 2026-12-15); accept any type containing STOCK,
        # reject pure FUTURE/OPTION-only paper accounts.
        sim = [r for r in rows
               if str(r.get("trd_env", "")).upper().endswith("SIMULATE")
               and "STOCK" in str(r.get("sim_acc_type", "STOCK")).upper()]
        if not sim:
            raise RuntimeError(
                "No SIMULATE stock account found. Nothing placed. "
                "Enable paper trading in Futu/OpenD first.")
        self._verified_sim_account = True
        return sim

    # -- orders ---------------------------------------------------------
    def market_order(self, symbol, side, shares, ref_price_usd, timestamp):
        if shares <= 0:
            raise ValueError("shares must be positive")
        if side not in ("buy", "sell"):
            raise ValueError(f"bad side: {side}")
        if not self._verified_sim_account:
            self.verify_simulate_account()

        from futu import OrderType, TrdEnv, TrdSide
        ctx = self._context()
        code = symbol if "." in symbol else f"{self.market}.{symbol}"
        ret, data = ctx.place_order(
            price=0, qty=shares, code=code,
            trd_side=TrdSide.BUY if side == "buy" else TrdSide.SELL,
            order_type=OrderType.MARKET,
            trd_env=TrdEnv.SIMULATE)  # <-- hard-coded, never REAL
        if ret != self._ret_ok():
            raise RuntimeError(f"place_order (SIMULATE) failed: {data}")
        order_id = self._first(data, "order_id")

        dealt_qty, dealt_avg = self._wait_for_fill(ctx, order_id, shares)
        fee = (hk_order_fee_hkd(int(dealt_qty), float(dealt_avg),
                                symbol in self.stamp_exempt)
               if self.market == "HK"
               else order_fee_usd(int(dealt_qty)))
        return Fill(symbol=symbol, side=side, shares=int(dealt_qty),
                    price_usd=round(float(dealt_avg), 4),
                    fee_usd=fee, timestamp=timestamp)

    def _wait_for_fill(self, ctx, order_id, shares):
        from futu import TrdEnv
        deadline = time.time() + self.fill_timeout_seconds
        while True:
            ret, data = ctx.order_list_query(
                order_id=str(order_id), trd_env=TrdEnv.SIMULATE)
            if ret == self._ret_ok():
                dealt = float(self._first(data, "dealt_qty") or 0)
                avg = float(self._first(data, "dealt_avg_price") or 0)
                status = str(self._first(data, "order_status") or "")
                if dealt >= shares and avg > 0:
                    return dealt, avg
                if status.upper().endswith(("FAILED", "CANCELLED_ALL")):
                    raise RuntimeError(
                        f"SIMULATE order {order_id} ended as {status}, "
                        f"dealt {dealt}/{shares}. Check OpenD order list.")
            if time.time() >= deadline:
                raise TimeoutError(
                    f"SIMULATE order {order_id} not fully filled within "
                    f"{self.fill_timeout_seconds:.0f}s. It may still fill; "
                    f"check OpenD before doing anything else. Do NOT resend.")
            time.sleep(self.poll_seconds)

    @staticmethod
    def _first(data, column):
        try:
            return data[column][0]
        except Exception:
            rows = data.to_dict("records") if hasattr(data, "to_dict") else list(data)
            return rows[0].get(column) if rows else None

    def close(self):
        if self._ctx is not None:
            self._ctx.close()
            self._ctx = None
