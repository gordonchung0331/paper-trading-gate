"""Futu fee models (US + HK). US:  (assumptions from the user's broker settings).

Per order: commission US$0.0049/share (min US$0.99)
         + platform fee US$0.005/share (min US$1.00)
Minimum one-way = US$1.99, minimum round trip = US$3.98 (~HK$31.18).
Spread/FX costs are NOT included here; slippage is modelled in the broker.
"""


def order_fee_usd(shares: int) -> float:
    if shares <= 0:
        return 0.0
    commission = max(0.0049 * shares, 0.99)
    platform = max(0.005 * shares, 1.00)
    return round(commission + platform, 4)


def round_trip_fee_usd(shares: int) -> float:
    return round(2 * order_fee_usd(shares), 4)


def round_trip_fee_hkd(shares: int, fx: float) -> float:
    return round(round_trip_fee_usd(shares) * fx, 2)


# --- HK fee model (verified 2026-12-16, assumptions labelled) ---------
# Per order, Futu HK (fixed plan): platform fee HK$15/order.
# Commission 0.03% of amount, min HK$3 — currently advertised as waived
# under a commission-free offer (T&Cs apply, the user's plan unverified),
# so the model charges it anyway: conservative, never understates cost.
# Statutory/exchange per side: stamp duty 0.1% (stocks only, rounded UP
# to nearest HK$; ETFs exempt; rate since 2023-11-17), HKEX trading fee
# 0.00565%, SFC levy 0.0027%, AFRC levy 0.00015%, CCASS settlement
# 0.0042% (since 2025-06-30, no min/max). Levies rounded to cent.
import math as _math

HK_PLATFORM_FEE_HKD = 15.0
HK_COMMISSION_RATE = 0.0003
HK_COMMISSION_MIN_HKD = 3.0
HK_STAMP_DUTY_RATE = 0.001
HK_LEVY_RATE = 0.0000565 + 0.000027 + 0.0000015 + 0.000042  # 0.0127%


def hk_order_fee_hkd(shares: int, price_hkd: float,
                     stamp_exempt: bool = False) -> float:
    """One-way HK order fee in HKD at the given price."""
    if shares <= 0 or price_hkd <= 0:
        return 0.0
    amount = shares * price_hkd
    commission = max(HK_COMMISSION_RATE * amount, HK_COMMISSION_MIN_HKD)
    stamp = 0.0 if stamp_exempt else _math.ceil(
        HK_STAMP_DUTY_RATE * amount)
    levies = round(HK_LEVY_RATE * amount, 2)
    return round(HK_PLATFORM_FEE_HKD + commission + stamp + levies, 2)


def hk_round_trip_fee_hkd(shares: int, price_hkd: float,
                          stamp_exempt: bool = False) -> float:
    """Round trip estimated at entry price both ways (exit price
    unknown at sizing time; labelled estimate in journal economics)."""
    return round(2 * hk_order_fee_hkd(shares, price_hkd, stamp_exempt), 2)
