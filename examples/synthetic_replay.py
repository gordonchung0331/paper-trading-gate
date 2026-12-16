#!/usr/bin/env python3
"""Offline synthetic replay demo.

Uses generated data only: no credentials, no network, no orders.
The output proves the plumbing (gate, sizing, fees, journal, exits),
NOT strategy performance. Synthetic numbers must never be quoted as
evidence of an edge.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from futu_sim.broker import MockBroker
from futu_sim.config import BENCH, Config
from futu_sim.data import SyntheticFeed
from futu_sim.engine import Engine
from futu_sim.journal import Journal


def main():
    cfg = Config()
    feed = SyntheticFeed(cfg.watchlist + [BENCH], replay_days=20, seed=42)
    with tempfile.TemporaryDirectory() as tmp:
        journal = Journal(os.path.join(tmp, "journal.jsonl"))
        engine = Engine(cfg, feed, MockBroker(cfg.slippage_bps), journal)
        summary = engine.run_replay()
        journal.close()
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print("NOTE: synthetic data — this proves plumbing, not edge.")


if __name__ == "__main__":
    main()
