"""Broker interface.

MockBroker: simulated fills with Futu fee model + adverse slippage.
FutuBroker: stub only. It deliberately cannot trade. the user connects his
own Futu OpenD simulated account himself, on his own machine; no
credentials ever live in this code, and the operator never places real orders.
"""
from dataclasses import dataclass

from .fees import hk_order_fee_hkd, order_fee_usd


@dataclass
class Fill:
    symbol: str
    side: str            # "buy" | "sell"
    shares: int
    price_usd: float     # actual fill price incl. slippage
    fee_usd: float
    timestamp: str


class Broker:
    def market_order(self, symbol, side, shares, ref_price_usd, timestamp) -> Fill:
        raise NotImplementedError


class MockBroker(Broker):
    """Simulated fills: price moves against you by slippage_bps."""

    def __init__(self, slippage_bps: float = 5.0, market: str = "US",
                 stamp_exempt=frozenset()):
        self.slippage_bps = slippage_bps
        self.market = market
        self.stamp_exempt = stamp_exempt
        self.fills = []

    def market_order(self, symbol, side, shares, ref_price_usd, timestamp):
        if shares <= 0:
            raise ValueError("shares must be positive")
        slip = ref_price_usd * self.slippage_bps / 10000.0
        price = ref_price_usd + slip if side == "buy" else ref_price_usd - slip
        # fee_usd field carries the fee in the market currency
        # (USD for US, HKD for HK); journal labels it per market.
        fee = (hk_order_fee_hkd(shares, price,
                                symbol in self.stamp_exempt)
               if self.market == "HK" else order_fee_usd(shares))
        fill = Fill(symbol=symbol, side=side, shares=shares,
                    price_usd=round(price, 4), fee_usd=fee,
                    timestamp=timestamp)
        self.fills.append(fill)
        return fill


class FutuBroker(Broker):
    """Stub. Raises NotImplementedError with setup instructions.

    To connect later (the user does this themselves, simulated account first):
    1. Install Futu OpenD on your own computer and log in with your own
       Futu account. OpenD is a local gateway; credentials stay in OpenD.
    2. In OpenD / Futu app, switch to the simulated (paper) trading account.
    3. pip install futu-api in your own environment.
    4. Implement this class with OpenSecTradeContext(host='127.0.0.1',
       port=11111) and TrdEnv.SIMULATE. Never hard-code credentials;
       OpenD holds the session.
    5. Run weeks of simulated trading and prove expectancy after fees
       before even considering real money.
    """

    def __init__(self, *args, **kwargs):
        raise NotImplementedError(
            "FutuBroker is a stub by design. Connect Futu OpenD yourself "
            "(simulated account first); see the class docstring and README. "
            "No credentials belong in this code.")
