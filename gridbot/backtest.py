"""Historical data loading, backtest loop, metrics, report and chart."""
from __future__ import annotations

import csv
import math
import os
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional

from .simulator import PaperBroker
from .strategy import BUY, GridConfig, GridStrategy

Candle = List[float]  # [timestamp_ms, open, high, low, close, volume]

TF_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}


# ---------------------------------------------------------------- data --
def fetch_ohlcv(symbol: str, timeframe: str = "1h", days: int = 30,
                exchange_id: str = "binance") -> List[Candle]:
    """Download candles from the exchange's public API (no API key needed)."""
    import ccxt  # imported lazily so tests run without network

    ex = getattr(ccxt, exchange_id)({"enableRateLimit": True})
    since = ex.milliseconds() - days * 24 * 60 * 60 * 1000
    rows: List[Candle] = []
    while True:
        batch = ex.fetch_ohlcv(symbol, timeframe, since=since, limit=1000)
        if not batch:
            break
        rows.extend(batch)
        since = batch[-1][0] + 1
        if len(batch) < 1000:
            break
    # de-duplicate and drop the still-open last candle
    seen, out = set(), []
    for r in rows:
        if r[0] not in seen:
            seen.add(r[0])
            out.append([float(x) for x in r[:6]])
    tf_ms = TF_MINUTES[timeframe] * 60_000
    if out and out[-1][0] + tf_ms > ex.milliseconds():
        out.pop()
    return out


def save_csv(rows: List[Candle], path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        w.writerows(rows)


def load_csv(path: str) -> List[Candle]:
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader)
        return [[float(x) for x in r[:6]] for r in reader if r]


def load_or_fetch(symbol: str, timeframe: str, days: int, cache_dir: str = "data",
                  refresh: bool = False) -> List[Candle]:
    path = os.path.join(cache_dir, f"{symbol.replace('/', '-')}_{timeframe}_{days}d.csv")
    if os.path.exists(path) and not refresh:
        print(f"Using cached data: {path}  (pass --refresh to re-download)")
        return load_csv(path)
    print(f"Downloading {days} days of {symbol} {timeframe} candles from Binance...")
    rows = fetch_ohlcv(symbol, timeframe, days)
    save_csv(rows, path)
    print(f"Saved {len(rows)} candles to {path}")
    return rows


SCENARIOS = ("range", "crash", "pump")


def synthetic_ohlcv(scenario: str = "range", days: int = 30, timeframe: str = "1h",
                    start_price: float = 100_000.0, seed: int = 7) -> List[Candle]:
    """Generate a fake but realistic-looking price series, for offline demos and
    for stress-testing the strategy on known market regimes.

    range: price oscillates around the start price.
    crash: ranges for the first 40% of the period, then trends ~35% down.
    pump:  ranges for the first 40% of the period, then trends ~35% up.
    """
    if scenario not in SCENARIOS:
        raise ValueError(f"scenario must be one of {SCENARIOS}")
    rng = random.Random(seed)
    tf = TF_MINUTES[timeframe]
    n_candles = days * 1440 // tf
    total_minutes = n_candles * tf
    sigma = 0.60 / math.sqrt(525_600)   # ~60% annualised volatility, per minute
    theta = 0.0005                      # pull towards the moving anchor
    trend = {"range": 0.0, "crash": math.log(0.65), "pump": math.log(1.35)}[scenario]
    start_log = math.log(start_price)
    x = start_log
    ts = 1_767_225_600_000  # 2026-01-01 00:00 UTC
    rows: List[Candle] = []
    minute = 0
    for _ in range(n_candles):
        o = h = l = math.exp(x)
        for _ in range(tf):
            progress = max(0.0, (minute / total_minutes - 0.4) / 0.6)
            anchor = start_log + trend * progress
            x += theta * (anchor - x) + sigma * rng.gauss(0, 1)
            p = math.exp(x)
            h, l = max(h, p), min(l, p)
            minute += 1
        rows.append([float(ts), o, h, l, math.exp(x), 0.0])
        ts += tf * 60_000
    return rows


# ------------------------------------------------------------ backtest --
@dataclass
class BacktestResult:
    cfg: GridConfig
    broker: PaperBroker
    rows: List[Candle]
    series: List[tuple] = field(default_factory=list)  # (ts, close, equity, hold_equity)
    metrics: Dict[str, float] = field(default_factory=dict)


def run_backtest(cfg: GridConfig, rows: List[Candle]) -> BacktestResult:
    if len(rows) < 2:
        raise ValueError("Need at least 2 candles")
    broker = PaperBroker(GridStrategy(cfg))
    p0 = rows[0][1]
    broker.start(p0, int(rows[0][0]))
    hold_base = cfg.investment / (p0 * (1 + cfg.fee_rate))  # buy & hold benchmark

    res = BacktestResult(cfg, broker, rows)
    peak = hold_peak = -math.inf
    mdd = hold_mdd = 0.0
    above = below = 0
    for ts, o, h, l, c, _ in rows:
        broker.process_candle(int(ts), o, h, l, c)
        eq, hold = broker.equity(c), hold_base * c
        peak, hold_peak = max(peak, eq), max(hold_peak, hold)
        mdd = max(mdd, (peak - eq) / peak)
        hold_mdd = max(hold_mdd, (hold_peak - hold) / hold_peak)
        above += c > cfg.upper
        below += c < cfg.lower
        res.series.append((int(ts), c, eq, hold))

    end = rows[-1][4]
    final = broker.equity(end)
    grid_trades = [t for t in broker.trades if t.cell >= 0]
    n = len(rows)
    res.metrics = {
        "start": rows[0][0], "end": rows[-1][0], "candles": n,
        "start_price": p0, "end_price": end,
        "price_change_pct": (end / p0 - 1) * 100,
        "fills": len(grid_trades),
        "buys": sum(t.side == BUY for t in grid_trades),
        "sells": sum(t.side != BUY for t in grid_trades),
        "round_trips": broker.round_trips,
        "realized_profit": broker.realized_profit,
        "fees": broker.fees,
        "final_equity": final,
        "total_pnl": final - cfg.investment,
        "inventory_pnl": final - cfg.investment - broker.realized_profit,
        "total_return_pct": (final / cfg.investment - 1) * 100,
        "hold_return_pct": (hold_base * end / cfg.investment - 1) * 100,
        "max_drawdown_pct": mdd * 100,
        "hold_max_drawdown_pct": hold_mdd * 100,
        "pct_above": above / n * 100,
        "pct_below": below / n * 100,
        "base_held": broker.base,
        "quote_held": broker.quote,
        "profit_per_round_trip": broker.strategy.round_trip_profit(0),
    }
    return res


# -------------------------------------------------------------- report --
def _date(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def format_report(res: BacktestResult, title: str = "Backtest") -> str:
    m, c = res.metrics, res.cfg
    base, quote = c.symbol.split("/")
    lines = [
        f"## {title}",
        "",
        f"**{c.symbol}**, {_date(m['start'])} → {_date(m['end'])} ({m['candles']} candles). "
        f"Grid: {c.lower:,.2f} – {c.upper:,.2f} {quote}, {c.grids} grids "
        f"(step {c.step:,.2f} = {c.step_pct:.2f}%), investment {c.investment:,.0f} {quote}, "
        f"fee {c.fee_rate * 100:.2f}%.",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Price change | {m['start_price']:,.2f} → {m['end_price']:,.2f} ({m['price_change_pct']:+.2f}%) |",
        f"| Grid fills (buys / sells) | {m['fills']} ({m['buys']} / {m['sells']}) |",
        f"| Completed round trips | {m['round_trips']} (≈ {m['profit_per_round_trip']:.2f} {quote} each) |",
        f"| Realized grid profit | {m['realized_profit']:+,.2f} {quote} |",
        f"| Unrealized inventory P&L | {m['inventory_pnl']:+,.2f} {quote} |",
        f"| Fees paid | {m['fees']:,.2f} {quote} |",
        f"| **Total P&L** | **{m['total_pnl']:+,.2f} {quote} ({m['total_return_pct']:+.2f}%)** |",
        f"| Buy & hold return | {m['hold_return_pct']:+.2f}% |",
        f"| Max drawdown (bot / hold) | {m['max_drawdown_pct']:.2f}% / {m['hold_max_drawdown_pct']:.2f}% |",
        f"| Time above / below grid | {m['pct_above']:.1f}% / {m['pct_below']:.1f}% of candles |",
        f"| Final holdings | {m['base_held']:.6f} {base} + {m['quote_held']:,.2f} {quote} |",
        "",
    ]
    notes = []
    if m["pct_below"] > 0:
        notes.append(f"Price closed **below** the grid in {m['pct_below']:.1f}% of candles. Down there every "
                     f"buy order has filled, the bot holds only {base}, and it stops trading: it simply "
                     f"carries the loss until price comes back into range.")
    if m["pct_above"] > 0:
        notes.append(f"Price closed **above** the grid in {m['pct_above']:.1f}% of candles. Up there every "
                     f"sell has filled, the bot holds only {quote}, and it misses the rest of the rally "
                     f"(compare with buy & hold).")
    if not notes:
        notes.append("Price stayed inside the grid for the whole period, which is the regime where a "
                     "grid bot works best.")
    lines += [f"- {n}" for n in notes] + [""]
    return "\n".join(lines)


def plot_result(res: BacktestResult, path: str, title: str = "") -> Optional[str]:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except ImportError:
        print("matplotlib not installed, skipping chart")
        return None

    to_dt = lambda ms: datetime.fromtimestamp(ms / 1000, tz=timezone.utc)  # noqa: E731
    t = [to_dt(s[0]) for s in res.series]
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 7), sharex=True,
                                   gridspec_kw={"height_ratios": [3, 2]})
    for lvl in res.broker.strategy.levels:
        ax1.axhline(lvl, color="#9aa4b1", lw=0.6, alpha=0.6, zorder=1)
    ax1.plot(t, [s[1] for s in res.series], color="#2b3a55", lw=1.1, label="Close", zorder=2)
    buys = [tr for tr in res.broker.trades if tr.side == BUY]
    sells = [tr for tr in res.broker.trades if tr.side != BUY]
    ax1.scatter([to_dt(tr.ts) for tr in buys], [tr.price for tr in buys], marker="^", s=22,
                color="#1f9d55", label=f"Buy ({len(buys)})", zorder=3)
    ax1.scatter([to_dt(tr.ts) for tr in sells], [tr.price for tr in sells], marker="v", s=22,
                color="#d64545", label=f"Sell ({len(sells)})", zorder=3)
    ax1.set_ylabel(res.cfg.symbol.split("/")[1])
    ax1.legend(loc="upper left", fontsize=8, frameon=False)
    ax1.set_title(title or f"{res.cfg.symbol} grid backtest", fontsize=11, loc="left")

    ax2.plot(t, [s[2] for s in res.series], color="#2f6fdf", lw=1.4, label="Grid bot equity")
    ax2.plot(t, [s[3] for s in res.series], color="#e08a1e", lw=1.1, ls="--", label="Buy & hold")
    ax2.axhline(res.cfg.investment, color="#9aa4b1", lw=0.8)
    ax2.set_ylabel("Equity")
    ax2.legend(loc="upper left", fontsize=8, frameon=False)
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
    for ax in (ax1, ax2):
        ax.spines[["top", "right"]].set_visible(False)
        ax.grid(axis="y", alpha=0.15)
    fig.tight_layout()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fig.savefig(path, dpi=120)
    plt.close(fig)
    return path
