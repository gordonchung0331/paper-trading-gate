"""Trade journal: JSONL decision log + summary statistics."""
import json
import os


class Journal:
    def __init__(self, path):
        self.path = path
        self.records = []
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._fh = open(path, "a", encoding="utf-8")

    def log(self, record: dict):
        self.records.append(record)
        self._fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._fh.flush()

    def close(self):
        self._fh.close()


def summarise(trades):
    """trades: list of dicts with pnl_hkd (after fees)."""
    n = len(trades)
    if n == 0:
        return {"trades": 0, "win_rate_pct": None, "expectancy_hkd": None,
                "total_pnl_hkd": 0.0, "max_drawdown_hkd": 0.0,
                "note": "no trades: gate never fired or risk blocked all"}
    pnls = [t["pnl_hkd"] for t in trades]
    wins = sum(1 for p in pnls if p > 0)
    equity = peak = max_dd = 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {"trades": n,
            "win_rate_pct": round(wins / n * 100, 1),
            "expectancy_hkd": round(sum(pnls) / n, 2),
            "total_pnl_hkd": round(sum(pnls), 2),
            "max_drawdown_hkd": round(max_dd, 2),
            "best_hkd": round(max(pnls), 2),
            "worst_hkd": round(min(pnls), 2)}
