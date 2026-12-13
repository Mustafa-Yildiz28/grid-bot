"""Paper broker: fills grid orders against a price path without touching an exchange.

Used both by the backtester (historical candles) and by live paper trading
(real-time ticker prices).

Fill model (deliberately simple, and optimistic -- see README "Limitations"):
  * a limit order fills completely as soon as price TOUCHES its level
  * inside a candle, price is assumed to move open -> low -> high -> close for
    green candles and open -> high -> low -> close for red candles
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from .strategy import BUY, SELL, GridStrategy, Order


@dataclass
class Trade:
    ts: int
    side: str
    price: float
    amount: float
    fee: float
    cell: int                     # -1 = initial market buy
    profit: Optional[float] = None  # set on sells that close a round trip


class PaperBroker:
    def __init__(self, strategy: GridStrategy):
        self.strategy = strategy
        self.cfg = strategy.cfg
        self.quote = self.cfg.investment   # USDT
        self.base = 0.0                    # coin (BTC)
        self.fees = 0.0
        self.realized_profit = 0.0
        self.round_trips = 0
        self.open: Dict[int, Order] = {}
        self.cost_basis: Dict[int, float] = {}  # cell -> USDT spent on the coin it holds
        self.trades: List[Trade] = []
        self.last_price: Optional[float] = None

    # -- setup -----------------------------------------------------------
    def start(self, price: float, ts: int = 0) -> None:
        orders = self.strategy.initial_orders(price)
        sells = [o for o in orders if o.side == SELL]
        if sells:
            # Buy the coin the SELL cells need, at market.
            qty = self.strategy.amount * len(sells)
            cost = qty * price
            fee = cost * self.cfg.fee_rate
            self.quote -= cost + fee
            self.base += qty
            self.fees += fee
            for o in sells:
                self.cost_basis[o.cell] = self.strategy.amount * price * (1 + self.cfg.fee_rate)
            self.trades.append(Trade(ts, BUY, price, qty, fee, cell=-1))
        self.open = {o.cell: o for o in orders}
        self.last_price = price

    # -- price movement --------------------------------------------------
    def move_to(self, price: float, ts: int = 0) -> List[Trade]:
        """Move price in a straight line from last_price to `price`, filling
        every order crossed on the way, in the order they are crossed."""
        if self.last_price is None:
            raise RuntimeError("call start() first")
        last, new_trades = self.last_price, []
        if price < last:
            hits = [o for o in self.open.values() if o.side == BUY and price <= o.price <= last]
            hits.sort(key=lambda o: -o.price)       # highest buy is hit first
        elif price > last:
            hits = [o for o in self.open.values() if o.side == SELL and last <= o.price <= price]
            hits.sort(key=lambda o: o.price)        # lowest sell is hit first
        else:
            hits = []
        # Counter orders are always on the other side of price, so they can't
        # be hit again in this same straight-line move.
        for o in hits:
            new_trades.append(self._fill(o, ts))
        self.last_price = price
        return new_trades

    def process_candle(self, ts: int, o: float, h: float, l: float, c: float) -> List[Trade]:
        path = (o, l, h, c) if c >= o else (o, h, l, c)
        trades: List[Trade] = []
        for p in path:  # the first step also covers a gap from the previous close
            trades += self.move_to(p, ts)
        return trades

    def _fill(self, order: Order, ts: int) -> Trade:
        value = order.price * order.amount
        fee = value * self.cfg.fee_rate
        self.fees += fee
        profit = None
        if order.side == BUY:
            self.quote -= value + fee
            self.base += order.amount
            self.cost_basis[order.cell] = value + fee
        else:
            self.quote += value - fee
            self.base -= order.amount
            profit = (value - fee) - self.cost_basis.pop(order.cell)
            self.realized_profit += profit
            self.round_trips += 1
        trade = Trade(ts, order.side, order.price, order.amount, fee, order.cell, profit)
        self.trades.append(trade)
        self.open[order.cell] = self.strategy.counter_order(order)
        return trade

    # -- reporting -------------------------------------------------------
    def equity(self, price: float) -> float:
        return self.quote + self.base * price
