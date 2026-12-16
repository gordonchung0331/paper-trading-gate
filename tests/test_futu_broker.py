"""FutuSimBroker safety tests using a fake futu module + fake context.
Run: python3 tests/test_futu_broker.py
Proves: orders always go out as SIMULATE, and no order is placed at all
when no SIMULATE stock account exists.
"""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# --- fake futu SDK -------------------------------------------------------
fake = types.ModuleType("futu")
fake.RET_OK = 0
fake.TrdEnv = types.SimpleNamespace(SIMULATE="SIMULATE", REAL="REAL")
fake.TrdSide = types.SimpleNamespace(BUY="BUY", SELL="SELL")
fake.OrderType = types.SimpleNamespace(MARKET="MARKET", NORMAL="NORMAL")
fake.TrdMarket = types.SimpleNamespace(US="US")
fake.OpenSecTradeContext = object
sys.modules["futu"] = fake

from futu_sim.futu_broker import FutuSimBroker  # noqa: E402


class FakeFrame:
    def __init__(self, rows):
        self.rows = rows

    def to_dict(self, orient):
        return self.rows

    def __getitem__(self, col):
        return [r[col] for r in self.rows]


class FakeCtx:
    def __init__(self, accounts):
        self.accounts = accounts
        self.placed = []

    def get_acc_list(self):
        return 0, FakeFrame(self.accounts)

    def place_order(self, **kw):
        self.placed.append(kw)
        return 0, FakeFrame([{"order_id": "123"}])

    def order_list_query(self, order_id, trd_env):
        assert trd_env == "SIMULATE"
        return 0, FakeFrame([{"dealt_qty": 4, "dealt_avg_price": 128.40,
                              "order_status": "FILLED_ALL"}])

    def close(self):
        pass


def test_order_is_simulate_only():
    ctx = FakeCtx([{"trd_env": "SIMULATE", "sim_acc_type": "STOCK"}])
    broker = FutuSimBroker(trade_ctx=ctx, poll_seconds=0)
    fill = broker.market_order("NVDA", "buy", 4, 128.31, "2026-12-15T22:50")
    assert ctx.placed[0]["trd_env"] == "SIMULATE", ctx.placed
    assert ctx.placed[0]["code"] == "US.NVDA"
    assert ctx.placed[0]["order_type"] == "MARKET"
    assert fill.shares == 4 and fill.price_usd == 128.40
    print("PASS order hard-coded SIMULATE, fill parsed")


def test_no_sim_account_no_order():
    ctx = FakeCtx([{"trd_env": "REAL", "sim_acc_type": "N/A"}])
    broker = FutuSimBroker(trade_ctx=ctx, poll_seconds=0)
    try:
        broker.market_order("NVDA", "buy", 4, 128.31, "t")
        raise AssertionError("should have refused")
    except RuntimeError as e:
        assert "SIMULATE" in str(e)
    assert ctx.placed == [], "order placed without sim account!"
    print("PASS refuses to place anything without SIMULATE account")


if __name__ == "__main__":
    test_order_is_simulate_only()
    test_no_sim_account_no_order()
    print("2/2 PASS")
