import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gridbot import BUY, SELL, GridConfig, GridStrategy, PaperBroker  # noqa: E402
from gridbot.backtest import run_backtest, synthetic_ohlcv  # noqa: E402
from gridbot.live import TestnetRunner  # noqa: E402


def cfg(**kw):
    base = dict(lower=90.0, upper=110.0, grids=10, investment=1000.0, fee_rate=0.001)
    base.update(kw)
    return GridConfig(**base)


def started(price=100.0, **kw):
    b = PaperBroker(GridStrategy(cfg(**kw)))
    b.start(price)
    return b


# ---------------------------------------------------------------- strategy
def test_levels_are_evenly_spaced():
    s = GridStrategy(cfg())
    assert len(s.levels) == 11
    assert s.levels[0] == 90 and s.levels[-1] == 110
    assert all(abs((b - a) - 2.0) < 1e-9 for a, b in zip(s.levels, s.levels[1:]))


def test_initial_orders_buys_below_sells_above():
    orders = GridStrategy(cfg()).initial_orders(101.0)
    assert len(orders) == 10
    for o in orders:
        assert (o.price < 101.0) if o.side == BUY else (o.price > 101.0)


def test_invalid_config():
    with pytest.raises(ValueError):
        cfg(lower=110, upper=90)
    with pytest.raises(ValueError):
        cfg(grids=1)


def test_capital_is_fully_and_not_over_used():
    b = started(101.0)
    locked_in_buys = sum(o.price * o.amount for o in b.open.values() if o.side == BUY)
    leftover = b.quote - locked_in_buys * (1 + b.cfg.fee_rate)
    assert leftover == pytest.approx(0, abs=1e-6)


# --------------------------------------------------------------- simulator
def test_one_round_trip_earns_one_step_minus_fees():
    b = started(101.0)              # cell 5 (100..102) starts as BUY @ 100
    b.move_to(99.5)                 # buy @ 100 fills -> sell @ 102
    assert b.open[5].side == SELL and b.open[5].price == 102
    b.move_to(102.5)                # sells @ 102 fill
    assert b.round_trips >= 1
    assert b.realized_profit > 0
    trip = [t for t in b.trades if t.cell == 5 and t.side == SELL][0]
    assert trip.profit == pytest.approx(b.strategy.round_trip_profit(5))


def test_crash_below_grid_leaves_only_coin():
    b = started(100.0)
    b.move_to(50.0)
    assert all(o.side == SELL for o in b.open.values())
    assert b.quote == pytest.approx(0, abs=1e-6)
    assert b.equity(50.0) < 1000 * 0.6   # big unrealized loss


def test_pump_above_grid_leaves_only_cash():
    b = started(100.0)
    b.move_to(200.0)
    assert all(o.side == BUY for o in b.open.values())
    assert b.base == pytest.approx(0, abs=1e-12)
    assert b.equity(200.0) < 1000 * 1.2  # missed most of the +100% move


def test_balances_never_negative_on_random_walk():
    rng = random.Random(1)
    b = started(100.0)
    p = 100.0
    for _ in range(5000):
        p = max(60.0, min(140.0, p + rng.gauss(0, 1.5)))
        b.move_to(p)
        assert b.quote > -1e-6 and b.base > -1e-12


def test_candle_path_order():
    # Green candle: open -> low -> high -> close, so the buy fills before the sell.
    b = started(101.0)
    trades = b.process_candle(0, 101.0, 102.5, 99.5, 102.0)
    assert [t.side for t in trades][:1] == [BUY]
    assert any(t.side == SELL and t.cell == 5 for t in trades)


def test_backtest_runs_on_synthetic_data():
    rows = synthetic_ohlcv("range", days=10)
    p0 = rows[0][1]
    res = run_backtest(GridConfig(p0 * 0.9, p0 * 1.1, 10, 1000), rows)
    m = res.metrics
    assert m["fills"] > 0
    assert m["total_pnl"] == pytest.approx(m["realized_profit"] + m["inventory_pnl"])


# ------------------------------------------------------------ testnet runner
class FakeExchange:
    """Minimal stand-in for a ccxt exchange, enough to drive TestnetRunner."""

    def __init__(self, price=100.0):
        self.price, self.orders, self.next_id = price, {}, 1
        self.market_buys = []

    def load_markets(self): pass
    def market(self, s): return {"limits": {"cost": {"min": 1}, "amount": {"min": 0.001}}}
    def fetch_ticker(self, s): return {"last": self.price}
    def fetch_balance(self): return {"free": {"USDT": 10_000}}
    def amount_to_precision(self, s, a): return f"{int(a * 1e5) / 1e5:.5f}"
    def price_to_precision(self, s, p): return f"{p:.2f}"
    def cancel_all_orders(self, s): self.orders = {k: v for k, v in self.orders.items() if v["status"] != "open"}

    def create_order(self, s, type_, side, amount, price=None):
        if type_ == "market":
            self.market_buys.append(amount)
            return {"id": "m"}
        oid = str(self.next_id); self.next_id += 1
        self.orders[oid] = {"id": oid, "side": side, "price": price, "amount": amount, "status": "open"}
        return {"id": oid}

    def fetch_open_orders(self, s): return [o for o in self.orders.values() if o["status"] == "open"]
    def fetch_order(self, oid, s): return self.orders[oid]

    def set_price(self, p):
        for o in self.orders.values():
            if o["status"] == "open" and ((o["side"] == BUY and p <= o["price"]) or (o["side"] == SELL and p >= o["price"])):
                o["status"] = "closed"
        self.price = p


def test_testnet_runner_places_counter_orders():
    ex = FakeExchange(101.0)
    r = TestnetRunner(cfg(), ex)
    r.start()
    assert len(ex.fetch_open_orders("x")) == 10
    assert len(ex.market_buys) == 1
    ex.set_price(99.5)              # buy @ 100 fills
    assert r.poll() == 1
    assert r.open[5].side == SELL and r.open[5].price == 102
    ex.set_price(102.5)             # sells @ 102 fill (cell 5 and the initial one)
    r.poll()
    assert r.round_trips >= 1
    assert len(ex.fetch_open_orders("x")) == 10
