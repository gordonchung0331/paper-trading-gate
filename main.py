#!/usr/bin/env python3
"""Run the simulated bot.

  python3 main.py replay [--days 20] [--seed 42]
  python3 main.py live-sim [--poll 60] [--steps N]     # synthetic quotes
  python3 main.py futu-sim [--poll 60] [--steps N]     # real Futu quotes,
                                                        # DRY-RUN by default
  python3 main.py futu-sim --place-paper-orders        # SIMULATE orders only
  python3 main.py futu-sim-hk [--poll 60]              # HK parallel paper
                                                        # test, DRY-RUN default
  python3 main.py alpaca-paper [--poll 60]             # Alpaca PAPER only,
                                                        # long+short, dry-run
  python3 main.py alpaca-paper --place-paper-orders    # Alpaca paper orders

futu-sim needs Futu OpenD running and logged in on this computer
(127.0.0.1:11111) and `pip install futu-api`. Dry-run is the default:
would-be orders are logged, nothing is sent to Futu. Even with
--place-paper-orders, orders are hard-coded to the SIMULATE (paper)
account; there is no real-money path in this code.

Kill switch: create a file named KILL in this directory to block entries.
Stop: Ctrl+C (force-flats any open paper/dry-run position first).

Macro/event/liquidity checks are real and fail-closed: earnings calendar
from earnings_calendar.json (maintain it weekly) or Finnhub when
FINNHUB_API_KEY is set in the environment; VIX regime from Futu quote /
FRED (FRED_API_KEY) / SPY realized vol; order-book spread from the Futu
snapshot. Missing/stale calendar blocks entries;
--allow-missing-calendar only marks the event check unevaluated for
dry-run scanning (excluded from the gate score, entry still blocked).
API keys are read from the environment only, never hard-coded or logged.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from futu_sim.broker import MockBroker
from futu_sim.config import BENCH, Config
from futu_sim.data import SyntheticFeed
from futu_sim.engine import Engine
from futu_sim.journal import Journal


def _run_futu_sim(cfg, here, args, market="US"):
    from futu_sim.futu_broker import FutuSimBroker
    from futu_sim.futu_feed import FutuQuoteFeed
    from futu_sim.live import LiveSimRunner

    dry_run = not args.place_paper_orders
    print("=" * 64)
    print("FUTU LIVE-SIM — " + ("DRY-RUN (nothing will be sent to Futu)"
                                if dry_run else
                                "PAPER ORDERS (SIMULATE account only)"))
    if market == "HK":
        print("HK session 09:30-12:00, 13:00-16:00 HKT. Entries "
              "10:00-12:00 + 13:00-15:30 HKT, lunch hold only, "
              "force-flat 15:55 HKT, no overnight. Whole board lots.")
        print("Kill switch: create KILL-HK file in this directory. "
              "Stop: Ctrl+C.")
    else:
        print("US regular session only. Entries 10:00-15:30 ET, "
              "force-flat 15:55 ET, no overnight.")
        print("Kill switch: create KILL file in this directory. "
              "Stop: Ctrl+C.")
    print("=" * 64)

    from datetime import date as _date

    from futu_sim.context_checks import load_calendar, load_fred

    today = _date.today()
    cache_dir = os.path.join(here, "logs")
    cal_file = ("earnings_calendar_hk.json" if market == "HK"
                else "earnings_calendar.json")
    calendar, calendar_note = load_calendar(
        os.path.join(here, cal_file), cfg.watchlist,
        today, cache_dir=cache_dir, use_finnhub=(market != "HK"))
    fred, fred_note = load_fred(today, cache_dir=cache_dir)
    print(calendar_note)
    print(fred_note)
    stale = calendar.staleness(today)
    if stale:
        print(f"WARNING: {stale}. Event check will FAIL CLOSED "
              f"(no entries) unless you update earnings_calendar.json, "
              f"(HK: fill earnings_calendar_hk.json; US: set "
              "FINNHUB_API_KEY), or pass --allow-missing-calendar "
              f"for dry-run experimentation.")
    feed = FutuQuoteFeed(cfg.watchlist + [cfg.bench], market=market)
    broker = FutuSimBroker(market=market,
                           stamp_exempt=cfg.stamp_exempt)
    journal = Journal(os.path.join(
        here, "logs",
        "futu-sim-hk-journal.jsonl" if market == "HK"
        else "futu-sim-journal.jsonl"))
    try:
        # Read-only safety gate in BOTH modes: prove a SIMULATE stock
        # account exists before anything else. Places no orders.
        broker.verify_simulate_account()
        print("OK  SIMULATE paper account verified (safety gate passes)")
        state = feed.market_state()
        print(f"OK  OpenD connected, market_{market.lower()}={state}")
        runner = LiveSimRunner(
            cfg, feed, broker, journal, dry_run=dry_run,
            poll_seconds=args.poll, calendar=calendar,
            allow_missing_calendar=args.allow_missing_calendar,
            fred=fred, calendar_note=calendar_note, fred_note=fred_note)
        summary = runner.run(max_steps=args.steps)
    finally:
        journal.close()
        feed.close()
        broker.close()
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print("NOTE: paper/dry-run results only. Edge is proven by weeks of "
          "paper record, 30-100 trades, expectancy after fees > 0 — "
          "not by one session.")
    return 0


def _run_alpaca_paper(cfg, here, args):
    from datetime import date as _date

    from futu_sim.alpaca import (AlpacaPaperBroker, AlpacaPaperClient,
                                 AlpacaPaperFeed)
    from futu_sim.context_checks import load_calendar, load_fred
    from futu_sim.live import LiveSimRunner

    dry_run = not args.place_paper_orders
    print("=" * 64)
    print("ALPACA PAPER — " + ("DRY-RUN (nothing sent to Alpaca)"
                               if dry_run else
                               "PAPER ORDERS (paper-api only, no live path)"))
    print("Long + short (paper borrow simulation only: no real locate,")
    print("no borrow fees). IEX data only. Entries 10:00-15:30 ET,")
    print("force-flat 15:55 ET. Kill switch: KILL-ALPACA file.")
    print("=" * 64)
    today = _date.today()
    cache_dir = os.path.join(here, "logs")
    calendar, calendar_note = load_calendar(
        os.path.join(here, "earnings_calendar.json"), cfg.watchlist,
        today, cache_dir=cache_dir)
    fred, fred_note = load_fred(today, cache_dir=cache_dir)
    print(calendar_note); print(fred_note)
    client = AlpacaPaperClient()   # env keys; paper host hard-locked
    feed = AlpacaPaperFeed(cfg.watchlist + [cfg.bench], client=client)
    broker = AlpacaPaperBroker(client=client)
    journal = Journal(os.path.join(here, "logs",
                                   "alpaca-paper-journal.jsonl"))
    try:
        broker.verify_paper_account()
        print("OK  Alpaca paper account verified (paper-api host)")
        runner = LiveSimRunner(
            cfg, feed, broker, journal, dry_run=dry_run,
            poll_seconds=args.poll, calendar=calendar,
            allow_missing_calendar=args.allow_missing_calendar,
            fred=fred, calendar_note=calendar_note, fred_note=fred_note)
        summary = runner.run(max_steps=args.steps)
    finally:
        journal.close(); feed.close()
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print("NOTE: Alpaca paper record only (IEX data, simulated fills,")
    print("no borrow realism). Never mix with Futu record.")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["replay", "live-sim", "futu-sim",
                                     "futu-sim-hk", "alpaca-paper"])
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--poll", type=float, default=60)
    ap.add_argument("--steps", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true",
                    help="futu-sim only: log would-be orders, send nothing "
                         "(this is already the default)")
    ap.add_argument("--allow-missing-calendar", action="store_true",
                    help="futu-sim only: mark the earnings/event check "
                         "unevaluated when the calendar is missing/stale "
                         "(scan-only; excluded from gate score and entry "
                         "still blocked). Default off.")
    ap.add_argument("--place-paper-orders", action="store_true",
                    help="futu-sim only: actually place SIMULATE (paper) "
                         "orders via OpenD. Still never real money.")
    args = ap.parse_args()
    if args.dry_run and args.place_paper_orders:
        ap.error("--dry-run and --place-paper-orders are mutually exclusive")
    if args.place_paper_orders and args.mode not in ("futu-sim", "futu-sim-hk", "alpaca-paper"):
        ap.error("--place-paper-orders only applies to futu-sim mode")
    if args.allow_missing_calendar and args.mode not in ("futu-sim", "futu-sim-hk", "alpaca-paper"):
        ap.error("--allow-missing-calendar only applies to futu-sim mode")

    here = os.path.dirname(os.path.abspath(__file__))
    if args.mode == "alpaca-paper":
        cfg = Config.alpaca_paper()
        cfg.kill_switch_file = os.path.join(here, "KILL-ALPACA")
        try:
            return _run_alpaca_paper(cfg, here, args)
        except RuntimeError as e:
            print(f"FAIL: {e}")
            return 1
    if args.mode == "futu-sim-hk":
        cfg = Config.hk()
        cfg.kill_switch_file = os.path.join(here, "KILL-HK")
        try:
            return _run_futu_sim(cfg, here, args, market="HK")
        except RuntimeError as e:
            print(f"FAIL: {e}")
            print("Check: OpenD running + logged in, HK quote "
                  "permission, port 11111, `pip install futu-api`.")
            return 1
    cfg = Config()
    cfg.kill_switch_file = os.path.join(here, "KILL")

    if args.mode == "futu-sim":
        try:
            return _run_futu_sim(cfg, here, args)
        except RuntimeError as e:
            print(f"FAIL: {e}")
            print("Check: OpenD running + logged in on this computer, "
                  "port 11111, `pip install futu-api`, and "
                  "your OpenD connection check passes.")
            return 1

    feed = SyntheticFeed(cfg.watchlist + [BENCH], replay_days=args.days,
                         seed=args.seed)
    journal = Journal(os.path.join(here, "logs", "journal.jsonl"))
    engine = Engine(cfg, feed, MockBroker(cfg.slippage_bps), journal)
    if args.mode == "replay":
        summary = engine.run_replay()
    else:
        summary = engine.run_live_sim(poll_seconds=args.poll,
                                      max_steps=args.steps)
    journal.log({"type": "summary", "mode": args.mode, **summary})
    journal.close()
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print("NOTE: synthetic data — this proves plumbing, not edge.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
