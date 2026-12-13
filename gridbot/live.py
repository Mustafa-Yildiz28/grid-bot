"""Live modes: paper trading on real prices, and real orders on Binance Spot Testnet."""
from __future__ import annotations

import os
import time
from datetime import datetime
from typing import Dict, List

from .simulator import PaperBroker, Trade
from .strategy import BUY, SELL, GridConfig, GridStrategy, Order


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def make_exchange(testnet: bool = False):
    import ccxt

    params = {"enableRateLimit": True}
    if testnet:
        try:
            from dotenv import load_dotenv
            load_dotenv()
        except ImportError:
            pass
        key, secret = os.getenv("BINANCE_TESTNET_API_KEY"), os.getenv("BINANCE_TESTNET_API_SECRET")
        if not key or not secret:
            raise SystemExit("Set BINANCE_TESTNET_API_KEY and BINANCE_TESTNET_API_SECRET "
                             "(see .env.example). Keys come from https://testnet.binance.vision")
        params.update(apiKey=key, secret=secret)
    ex = ccxt.binance(params)
    if testnet:
        ex.set_sandbox_mode(True)  # all requests go to testnet.binance.vision
    return ex


def print_grid(strategy: GridStrategy, orders: List[Order]) -> None:
    by_cell = {o.cell: o for o in orders}
    log(f"Grid: {len(orders)} orders, {strategy.amount:.6f} {strategy.cfg.symbol.split('/')[0]} each")
    for i in reversed(range(strategy.cfg.grids)):
        o = by_cell[i]
        log(f"  cell {i:>2}  {o.side.upper():<4} @ {o.price:,.2f}")


# --------------------------------------------------------- paper (live) --
def run_paper(cfg: GridConfig, interval: float = 10.0, exchange=None) -> PaperBroker:
    """Real-time prices from Binance (public API), simulated fills. No API key needed."""
    ex = exchange or make_exchange()
    broker = PaperBroker(GridStrategy(cfg))
    price = ex.fetch_ticker(cfg.symbol)["last"]
    broker.start(price, ex.milliseconds())
    log(f"PAPER mode. Start price {price:,.2f}. Ctrl+C to stop.")
    print_grid(broker.strategy, list(broker.open.values()))
    try:
        while True:
            time.sleep(interval)
            price = ex.fetch_ticker(cfg.symbol)["last"]
            for t in broker.move_to(price, ex.milliseconds()):
                _log_trade(t)
            log(f"price {price:,.2f} | equity {broker.equity(price):,.2f} | "
                f"round trips {broker.round_trips} | grid profit {broker.realized_profit:+.2f}")
    except KeyboardInterrupt:
        log("Stopped.")
        log(f"Final equity {broker.equity(price):,.2f} (started with {cfg.investment:,.2f}), "
            f"{broker.round_trips} round trips, grid profit {broker.realized_profit:+.2f}")
    return broker


def _log_trade(t: Trade) -> None:
    extra = f" | round-trip profit {t.profit:+.4f}" if t.profit is not None else ""
    log(f"FILLED {t.side.upper()} cell {t.cell} @ {t.price:,.2f}{extra}")


# --------------------------------------------------------------- testnet --
class TestnetRunner:
    __test__ = False  # not a pytest test class
    """Places real limit orders on Binance Spot Testnet and replaces each filled
    order with its counter order. State lives in memory: on start and on Ctrl+C
    all open orders for the symbol are cancelled."""

    def __init__(self, cfg: GridConfig, exchange):
        self.cfg = cfg
        self.ex = exchange
        self.strategy = GridStrategy(cfg)
        self.open: Dict[int, Order] = {}
        self.round_trips = 0
        self.est_profit = 0.0

    def start(self) -> None:
        ex, sym = self.ex, self.cfg.symbol
        ex.load_markets()
        market = ex.market(sym)
        base_ccy, quote_ccy = sym.split("/")
        ex.cancel_all_orders(sym)

        price = ex.fetch_ticker(sym)["last"]
        # reserve_units=1: buy one extra order's worth of coin, because Binance
        # takes the buy fee in the coin and sells would otherwise run short.
        orders = self.strategy.initial_orders(price, reserve_units=1)
        amount = float(ex.amount_to_precision(sym, self.strategy.amount))
        self.strategy.amount = amount
        for o in orders:
            o.amount = amount

        min_cost = (market.get("limits", {}).get("cost", {}) or {}).get("min") or 0
        min_amount = (market.get("limits", {}).get("amount", {}) or {}).get("min") or 0
        if amount <= 0 or amount < min_amount or amount * self.cfg.lower < min_cost:
            raise SystemExit(f"Each order would be {amount} {base_ccy} (~{amount * self.cfg.lower:.2f} "
                             f"{quote_ccy}), below the exchange minimum ({min_amount} {base_ccy} / "
                             f"{min_cost} {quote_ccy}). Increase --investment or use fewer --grids.")

        free_quote = ex.fetch_balance().get("free", {}).get(quote_ccy, 0) or 0
        if free_quote < self.cfg.investment:
            raise SystemExit(f"Not enough {quote_ccy} on testnet: have {free_quote}, need {self.cfg.investment}")

        log(f"TESTNET mode. Start price {price:,.2f}.")
        n_sell = sum(o.side == SELL for o in orders)
        qty = float(ex.amount_to_precision(sym, amount * (n_sell + 1)))
        if n_sell:
            log(f"Market-buying {qty} {base_ccy} for {n_sell} sell orders (+1 as fee buffer)")
            ex.create_order(sym, "market", BUY, qty)
        for o in orders:
            self._place(o)
        print_grid(self.strategy, orders)

    def _place(self, o: Order) -> None:
        price = float(self.ex.price_to_precision(self.cfg.symbol, o.price))
        res = self.ex.create_order(self.cfg.symbol, "limit", o.side, o.amount, price)
        o.id = str(res["id"])
        self.open[o.cell] = o

    def poll(self) -> int:
        """Check for filled orders and place counter orders. Returns #fills."""
        open_ids = {str(x["id"]) for x in self.ex.fetch_open_orders(self.cfg.symbol)}
        fills = 0
        for cell, o in list(self.open.items()):
            if o.id in open_ids:
                continue
            status = self.ex.fetch_order(o.id, self.cfg.symbol).get("status")
            if status == "closed":
                fills += 1
                msg = f"FILLED {o.side.upper()} cell {cell} @ {o.price:,.2f}"
                if o.side == SELL:
                    self.round_trips += 1
                    self.est_profit += self.strategy.round_trip_profit(cell)
                    msg += f" | round trips {self.round_trips}, est. profit {self.est_profit:+.4f}"
                log(msg)
                self._place(self.strategy.counter_order(o))
            elif status in ("canceled", "expired", "rejected"):
                log(f"Order in cell {cell} was {status}; placing it again")
                self._place(self.strategy.make_order(cell, o.side))
        return fills

    def stop(self) -> None:
        log("Cancelling all open orders...")
        self.ex.cancel_all_orders(self.cfg.symbol)
        log(f"Done. {self.round_trips} round trips, est. grid profit {self.est_profit:+.4f}")

    def run(self, interval: float = 10.0) -> None:
        self.start()
        log("Running. Ctrl+C to stop (open orders will be cancelled).")
        try:
            while True:
                time.sleep(interval)
                try:
                    self.poll()
                except Exception as e:  # network hiccups shouldn't kill the bot
                    log(f"poll error: {e!r}")
        except KeyboardInterrupt:
            self.stop()
