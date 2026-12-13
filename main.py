"""Command-line entry point.

    python main.py backtest  --days 30 --lower 90000 --upper 110000 --grids 10
    python main.py scenarios                      # offline stress test, no internet
    python main.py paper     --range-pct 3 --grids 10
    python main.py testnet   --range-pct 3 --grids 10
"""
from __future__ import annotations

import argparse
import os

from gridbot.backtest import (SCENARIOS, format_report, load_csv, load_or_fetch, plot_result,
                              run_backtest, synthetic_ohlcv)
from gridbot.strategy import GridConfig


def add_grid_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--symbol", default="BTC/USDT")
    p.add_argument("--lower", type=float, help="lower price bound")
    p.add_argument("--upper", type=float, help="upper price bound")
    p.add_argument("--range-pct", type=float, default=10.0,
                   help="if --lower/--upper are not given: ±this %% around the start price (default 10)")
    p.add_argument("--grids", type=int, default=10, help="number of grid cells (default 10)")
    p.add_argument("--investment", type=float, default=1000.0, help="USDT to deploy (default 1000)")
    p.add_argument("--fee", type=float, default=0.001, help="fee rate per fill (default 0.001 = 0.1%%)")


def build_cfg(args, ref_price: float) -> GridConfig:
    if (args.lower is None) != (args.upper is None):
        raise SystemExit("Give both --lower and --upper, or neither (then --range-pct is used)")
    lower = args.lower if args.lower is not None else ref_price * (1 - args.range_pct / 100)
    upper = args.upper if args.upper is not None else ref_price * (1 + args.range_pct / 100)
    return GridConfig(lower=round(lower, 2), upper=round(upper, 2), grids=args.grids,
                      investment=args.investment, fee_rate=args.fee, symbol=args.symbol)


def cmd_backtest(args) -> None:
    if args.synthetic:
        rows = synthetic_ohlcv(args.synthetic, days=args.days, timeframe=args.timeframe, seed=args.seed)
        title = f"Synthetic '{args.synthetic}' market"
    elif args.csv:
        rows = load_csv(args.csv)
        title = f"Backtest on {os.path.basename(args.csv)}"
    else:
        rows = load_or_fetch(args.symbol, args.timeframe, args.days, refresh=args.refresh)
        title = f"{args.symbol} {args.timeframe}, last {args.days} days (Binance)"
    cfg = build_cfg(args, rows[0][1])
    res = run_backtest(cfg, rows)
    report = format_report(res, title)
    print("\n" + report)
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "summary.md"), "w", encoding="utf-8") as f:
        f.write(report)
    if not args.no_plot:
        path = plot_result(res, os.path.join(args.out, "backtest.png"), title)
        if path:
            print(f"Chart saved to {path}")
    print(f"Report saved to {os.path.join(args.out, 'summary.md')}")


def cmd_scenarios(args) -> None:
    """Same grid on three synthetic market regimes: shows where grids win and lose."""
    out = os.path.join(args.out, "scenarios")
    os.makedirs(out, exist_ok=True)
    table = ["| Scenario | Price change | Round trips | Grid profit | Total return | Buy & hold | Max DD | Time outside grid |",
             "|---|---|---|---|---|---|---|---|"]
    reports = []
    for sc in SCENARIOS:
        rows = synthetic_ohlcv(sc, days=args.days, timeframe=args.timeframe, seed=args.seed)
        res = run_backtest(build_cfg(args, rows[0][1]), rows)
        m = res.metrics
        table.append(f"| {sc} | {m['price_change_pct']:+.1f}% | {m['round_trips']} | "
                     f"{m['realized_profit']:+.2f} | {m['total_return_pct']:+.2f}% | "
                     f"{m['hold_return_pct']:+.2f}% | {m['max_drawdown_pct']:.1f}% | "
                     f"{m['pct_above'] + m['pct_below']:.0f}% |")
        reports.append(format_report(res, f"Synthetic '{sc}' market"))
        if not args.no_plot:
            plot_result(res, os.path.join(out, f"{sc}.png"), f"Synthetic '{sc}' market")
    text = "\n".join(table)
    print("\n" + text + "\n")
    with open(os.path.join(out, "summary.md"), "w", encoding="utf-8") as f:
        f.write(text + "\n\n" + "\n".join(reports))
    print(f"Reports and charts saved to {out}/")


def cmd_paper(args) -> None:
    from gridbot.live import make_exchange, run_paper
    ex = make_exchange()
    cfg = build_cfg(args, ex.fetch_ticker(args.symbol)["last"])
    run_paper(cfg, args.interval, ex)


def cmd_testnet(args) -> None:
    from gridbot.live import TestnetRunner, make_exchange
    ex = make_exchange(testnet=True)
    cfg = build_cfg(args, ex.fetch_ticker(args.symbol)["last"])
    TestnetRunner(cfg, ex).run(args.interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Simple spot grid trading bot (backtest / paper / testnet)")
    sub = parser.add_subparsers(dest="command", required=True)

    b = sub.add_parser("backtest", help="run the grid over historical candles")
    add_grid_args(b)
    b.add_argument("--days", type=int, default=30)
    b.add_argument("--timeframe", default="1h", choices=["1m", "5m", "15m", "30m", "1h", "4h", "1d"])
    src = b.add_mutually_exclusive_group()
    src.add_argument("--csv", help="use candles from a CSV file instead of downloading")
    src.add_argument("--synthetic", choices=SCENARIOS, help="use generated data (works offline)")
    b.add_argument("--seed", type=int, default=7)
    b.add_argument("--refresh", action="store_true", help="re-download even if cached")
    b.add_argument("--out", default="results")
    b.add_argument("--no-plot", action="store_true")
    b.set_defaults(func=cmd_backtest)

    s = sub.add_parser("scenarios", help="compare range / crash / pump markets on synthetic data")
    add_grid_args(s)
    s.add_argument("--days", type=int, default=30)
    s.add_argument("--timeframe", default="1h")
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--out", default="results")
    s.add_argument("--no-plot", action="store_true")
    s.set_defaults(func=cmd_scenarios)

    for name, func, helptext in (("paper", cmd_paper, "live prices, simulated fills (no API key)"),
                                 ("testnet", cmd_testnet, "real orders on Binance Spot Testnet")):
        p = sub.add_parser(name, help=helptext)
        add_grid_args(p)
        p.add_argument("--interval", type=float, default=10.0, help="seconds between checks")
        p.set_defaults(func=func)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
