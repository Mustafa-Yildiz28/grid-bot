"""Pure grid logic: price levels, the initial orders and the counter-order rule.

There is no exchange code in this module, so the exact same logic drives the
backtester, the paper trader and the Binance testnet runner.

Model
-----
`grids` = N splits [lower, upper] into N equal cells. Cell i spans
levels[i] .. levels[i+1] and always has exactly ONE resting order:

    * a BUY  at its bottom level (levels[i])    -> waiting to buy the dip
    * a SELL at its top level    (levels[i+1])  -> holding coin, waiting to sell

When a cell's BUY fills it places a SELL one level up; when that SELL fills
the round trip is complete (profit ~= one grid step) and it places a BUY one
level down again.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

BUY = "buy"
SELL = "sell"


@dataclass
class GridConfig:
    lower: float
    upper: float
    grids: int
    investment: float          # in quote currency (USDT)
    fee_rate: float = 0.001    # 0.1% = Binance spot default taker/maker fee
    symbol: str = "BTC/USDT"

    def __post_init__(self) -> None:
        if not 0 < self.lower < self.upper:
            raise ValueError("Need 0 < lower < upper")
        if self.grids < 2:
            raise ValueError("Need at least 2 grids")
        if self.investment <= 0:
            raise ValueError("Investment must be positive")
        if not 0 <= self.fee_rate < 0.05:
            raise ValueError("fee_rate looks wrong (expected e.g. 0.001 for 0.1%)")

    @property
    def step(self) -> float:
        return (self.upper - self.lower) / self.grids

    @property
    def step_pct(self) -> float:
        """Grid step as a % of the lower bound (the widest % gap in the grid)."""
        return self.step / self.lower * 100


@dataclass
class Order:
    cell: int
    side: str
    price: float
    amount: float
    id: Optional[str] = None   # exchange order id (testnet only)


class GridStrategy:
    def __init__(self, cfg: GridConfig):
        self.cfg = cfg
        self.levels: List[float] = [cfg.lower + i * cfg.step for i in range(cfg.grids + 1)]
        self.levels[-1] = cfg.upper          # avoid float drift on the top level
        self.amount = 0.0                    # base amount per order, set by initial_orders()

    def initial_orders(self, price: float, reserve_units: int = 0) -> List[Order]:
        """Create one order per cell for the current price.

        Cells whose bottom level is at/above the price start as SELLs, which
        means we must buy that coin at market first. Every other cell starts
        as a BUY below the price.

        The per-order amount is sized so that the USDT locked in buy orders
        plus the coin bought at market (plus fees) uses the whole investment.
        `reserve_units` buys that many extra order-sized units of coin as a
        buffer (the live runner uses 1 to absorb fees Binance takes in coin).
        """
        sides = [SELL if self.levels[i] >= price else BUY for i in range(self.cfg.grids)]
        buy_quote = sum(self.levels[i] for i, s in enumerate(sides) if s == BUY)
        coin_units = sides.count(SELL) + reserve_units
        self.amount = self.cfg.investment / ((buy_quote + coin_units * price) * (1 + self.cfg.fee_rate))
        return [self.make_order(i, s) for i, s in enumerate(sides)]

    def make_order(self, cell: int, side: str) -> Order:
        price = self.levels[cell] if side == BUY else self.levels[cell + 1]
        return Order(cell=cell, side=side, price=price, amount=self.amount)

    def counter_order(self, filled: Order) -> Order:
        """Buy filled -> sell one level up. Sell filled -> buy one level down."""
        return self.make_order(filled.cell, SELL if filled.side == BUY else BUY)

    def round_trip_profit(self, cell: int) -> float:
        """Net profit of one buy-low/sell-high cycle in a cell, after both fees."""
        buy, sell = self.levels[cell], self.levels[cell + 1]
        f = self.cfg.fee_rate
        return self.amount * (sell * (1 - f) - buy * (1 + f))
