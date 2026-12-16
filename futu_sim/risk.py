"""Risk manager: hard limits, checked before every entry order.

- per-trade max loss (stop distance + round-trip fees) <= HK$100
- daily stop: realised P&L <= -HK$250 blocks new entries that day
- max 1 open position, max 2 trades/day, no overnight (engine force-closes)
- kill switch: if the KILL file exists, new entries are blocked.
  Exits are always allowed — closing a position reduces risk.
"""
import os


class RiskManager:
    def __init__(self, cfg):
        self.cfg = cfg
        self.day = None
        self.trades_today = 0
        self.realised_pnl_hkd = 0.0
        self.open_position = None

    def new_day(self, day: str):
        if day != self.day:
            self.day = day
            self.trades_today = 0
            self.realised_pnl_hkd = 0.0

    def kill_switch_active(self) -> bool:
        return os.path.exists(self.cfg.kill_switch_file)

    def approve_entry(self, candidate) -> tuple:
        """Returns (approved: bool, reason: str)."""
        cfg = self.cfg
        if self.kill_switch_active():
            return False, f"kill switch file present: {cfg.kill_switch_file}"
        if self.open_position is not None:
            return False, f"position already open: {self.open_position['symbol']}"
        if self.trades_today >= cfg.max_trades_per_day:
            return False, f"max {cfg.max_trades_per_day} trades/day reached"
        if self.realised_pnl_hkd <= -cfg.daily_stop_hkd:
            return False, (f"daily stop hit: realised HK${self.realised_pnl_hkd:.2f} "
                           f"<= -HK${cfg.daily_stop_hkd:.0f}")
        max_loss = candidate.economics.get("max_loss_hkd")
        if max_loss is None or max_loss > cfg.risk_per_trade_hkd:
            return False, (f"max loss HK${max_loss} exceeds per-trade cap "
                           f"HK${cfg.risk_per_trade_hkd:.0f}")
        if candidate.shares < 1:
            return False, "share count < 1"
        return True, "approved"

    def on_entry(self, position: dict):
        self.open_position = position
        self.trades_today += 1

    def on_exit(self, pnl_hkd: float):
        self.open_position = None
        self.realised_pnl_hkd = round(self.realised_pnl_hkd + pnl_hkd, 2)
