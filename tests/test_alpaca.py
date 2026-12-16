"""Alpaca paper adapter tests: mocked HTTP, no real keys/network."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from futu_sim.alpaca import (AlpacaPaperBroker, AlpacaPaperClient,
                             AlpacaPaperError, build_order_payload,
                             keys_from_env, parse_bars_payload,
                             parse_snapshots_payload,
                             validate_paper_base_url)
from futu_sim.config import Config
from futu_sim.context_checks import evaluate_borrow
from futu_sim.fees import order_fee_usd


def fake_transport_factory(calls):
    def transport(method, url, headers, params, json_body):
        calls.append((method, url, params, json_body))
        assert headers["APCA-API-KEY-ID"] == "placeholder"
        if url.endswith("/v2/account"):
            return 200, {"status": "ACTIVE", "equity": "100000"}
        if "/v2/assets/" in url:
            return 200, {"symbol": "NVDA", "shortable": True,
                         "borrow_status": "easy_to_borrow",
                         "tradable": True, "fractionable": True}
        if url.endswith("/v2/orders") and method == "POST":
            return 200, {"id": "ord1", "status": "filled",
                         "filled_qty": json_body["qty"],
                         "filled_avg_price": "100.50"}
        raise AssertionError(url)
    return transport


class TestAlpacaPaper(unittest.TestCase):
    def client(self, calls=None):
        return AlpacaPaperClient(
            key="placeholder", secret="placeholder",
            transport=fake_transport_factory(calls if calls is not None
                                             else []))

    def test_paper_url_guard(self):
        self.assertEqual(validate_paper_base_url(
            "https://paper-api.alpaca.markets/"),
            "https://paper-api.alpaca.markets")
        for bad in ("https://api.alpaca.markets",
                    "https://paper-api.alpaca.markets.evil.com", "", None):
            with self.assertRaises(AlpacaPaperError):
                validate_paper_base_url(bad)
        with self.assertRaises(AlpacaPaperError):
            AlpacaPaperClient(key="k", secret="s",
                              base_url="https://api.alpaca.markets",
                              transport=lambda *a: (200, {}))
        with self.assertRaises(AlpacaPaperError):
            AlpacaPaperClient(env={"ALPACA_BASE_URL":
                                   "https://api.alpaca.markets",
                                   "ALPACA_API_KEY": "k",
                                   "ALPACA_API_SECRET": "s"},
                              transport=lambda *a: (200, {}))

    def test_keys_from_env_only(self):
        with self.assertRaises(AlpacaPaperError):
            keys_from_env({})
        self.assertEqual(keys_from_env({"ALPACA_API_KEY": "k",
                                        "ALPACA_API_SECRET": "s"}),
                         ("k", "s"))

    def test_shorts_scoped_to_alpaca_mode(self):
        self.assertTrue(Config.alpaca_paper().allow_shorts)
        self.assertEqual(Config.alpaca_paper().platform, "alpaca_paper")
        self.assertFalse(Config().allow_shorts)       # Futu US unchanged
        self.assertFalse(Config.hk().allow_shorts)    # Futu HK unchanged

    def test_borrow_fail_closed(self):
        ok = evaluate_borrow("NVDA", {"shortable": True,
                                      "borrow_status": "easy_to_borrow"})
        self.assertTrue(ok.passed)
        self.assertIn("PAPER", ok.reason)
        for q in ({"shortable": True, "borrow_status": "hard_to_borrow"},
                  {"shortable": False, "borrow_status": "easy_to_borrow"},
                  {"shortable": True}, {"borrow_status": None},
                  {"shortable": None, "borrow_status": None}):
            self.assertFalse(evaluate_borrow("NVDA", q).passed, q)

    def test_order_payload_and_broker_fill(self):
        self.assertEqual(build_order_payload("NVDA", "sell", 3),
                         {"symbol": "NVDA", "qty": "3", "side": "sell",
                          "type": "market", "time_in_force": "day"})
        with self.assertRaises(ValueError):
            build_order_payload("NVDA", "sell", 0)
        calls = []
        broker = AlpacaPaperBroker(client=self.client(calls),
                                   sleep_fn=lambda s: None)
        fill = broker.market_order("NVDA", "sell", 3, 100.0, "t")
        self.assertEqual(fill.price_usd, 100.50)
        # P&L fee = Futu model, not Alpaca paper ~US$0 (honesty)
        self.assertEqual(fill.fee_usd, order_fee_usd(3))
        self.assertTrue(calls[0][1].startswith(
            "https://paper-api.alpaca.markets/v2/orders"))

    def test_parse_bars_and_snapshots(self):
        bars = parse_bars_payload({"bars": {"NVDA": [
            {"t": "2026-12-15T15:00:00Z", "o": 1, "h": 2, "l": 0.5,
             "c": 1.5, "v": 100}]}})
        self.assertEqual(bars["NVDA"][0].t, "2026-12-15 10:00")  # ET
        quotes = parse_snapshots_payload(
            {"NVDA": {"latestQuote": {"bp": 99.9, "ap": 100.1,
                                      "bs": 10, "as": 12,
                                      "t": "2026-12-15T15:00:00Z"},
                      "latestTrade": {"p": 100.0,
                                      "t": "2026-12-15T15:00:00Z"},
                      "dailyBar": {"o": 98, "h": 101, "l": 97,
                                   "c": 100, "v": 12345}}},
            assets={"NVDA": {"shortable": True,
                             "borrow_status": "easy_to_borrow"}})
        q = quotes["NVDA"]
        self.assertEqual((q["bid"], q["ask"], q["data_feed"]),
                         (99.9, 100.1, "iex"))
        self.assertTrue(evaluate_borrow("NVDA", q).passed)

    def test_journal_separation_config(self):
        # distinct kill switch + platform tag; journal filename is
        # asserted in main.py wiring (alpaca-paper-journal.jsonl)
        cfg = Config.alpaca_paper()
        self.assertEqual(cfg.kill_switch_file, "KILL-ALPACA")
        with open(os.path.join(os.path.dirname(__file__), "..",
                               "main.py"), encoding="utf-8") as fh:
            main_src = fh.read()
        self.assertIn("alpaca-paper-journal.jsonl", main_src)
        self.assertIn('"alpaca-paper"', main_src)


if __name__ == "__main__":
    unittest.main()
