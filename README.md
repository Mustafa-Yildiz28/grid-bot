# Grid Trading Bot (BTC/USDT)

A small, readable **spot grid trading bot** in Python. You choose a lower and upper price and a number of grids. The bot then buys on the way down and sells on the way up inside that range.

It runs in three modes, and none of them uses real money:

| Mode | Prices | Orders | API key |
|---|---|---|---|
| `backtest` | historical candles from Binance (or CSV / synthetic) | simulated | no |
| `paper` | live Binance prices | simulated | no |
| `testnet` | live Binance **Spot Testnet** prices | real orders, fake balance | testnet key |

## How it works

The range `[lower, upper]` is split into N equal **cells**. Each cell always has exactly one resting order:

```
 upper ──────────────  110,000
         cell 9: SELL @ 110,000   (holds BTC, waits to sell)
       ──────────────  108,000
         ...
       ──────────────  102,000
         cell 5: BUY  @ 100,000   ← current price 101,000
       ──────────────  100,000
         cell 4: BUY  @  98,000   (holds USDT, waits to buy)
         ...
 lower ──────────────   90,000
```

* When a **buy fills**, the cell places a **sell one level up**.
* When that **sell fills**, the round trip is done, with about one grid step of profit minus two fees. The cell then places a **buy one level down** again.
* At start, cells above the current price need BTC to sell, so the bot market-buys that amount first. The order size is chosen so that the whole investment is used, fees included.

The strategy logic (`gridbot/strategy.py`) contains no exchange code. The backtester, the paper trader and the testnet runner all use the same logic.

## Project structure

```
gridbot/
  strategy.py   grid levels, initial orders, counter-order rule (pure logic)
  simulator.py  PaperBroker: fills orders against a price path, tracks balances & P&L
  backtest.py   data download/cache, synthetic data, backtest loop, metrics, report, chart
  live.py       paper trading on live prices + Binance Spot Testnet runner (ccxt)
main.py         command-line interface
tests/          pytest unit tests (strategy, simulator, testnet runner with a fake exchange)
```

## Setup

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
pytest -q
```

## Usage

```bash
# Backtest on the last 30 days of real BTC/USDT 1h candles (downloaded once, cached in data/)
python main.py backtest --days 30 --lower 90000 --upper 110000 --grids 10 --investment 1000

# Range defaults to ±10% around the first candle's price if --lower/--upper are omitted
python main.py backtest --days 60 --range-pct 8 --grids 12

# Offline stress test: the same grid in a ranging, crashing and pumping market
python main.py scenarios

# Paper trading on live prices (no key needed). Use a narrow range so you actually see fills
python main.py paper --range-pct 1 --grids 10 --interval 10

# Binance Spot Testnet: copy .env.example to .env and add keys from https://testnet.binance.vision
python main.py testnet --range-pct 1 --grids 10 --investment 500
```

Each backtest writes `results/summary.md` (a Markdown table you can paste here) and `results/backtest.png`.

## Results

### Real data

`python main.py backtest --days 30 --range-pct 8 --grids 10` on Binance BTC/USDT 1h candles, **2026-11-13 → 2026-12-13** (719 candles). The grid was ±8% around the first price (63,579.51 – 74,636.81 USDT, step 1.74%), with 1,000 USDT and a 0.10% fee.

| Metric | Value |
|---|---|
| Price change | 69,108.16 → 48,241.74 (**-30.19%**) |
| Grid fills (buys / sells) | 13 (9 / 4) |
| Completed round trips | 4 (≈ 1.45 USDT each) |
| Realized grid profit | +5.77 USDT |
| Unrealized inventory P&L | -285.49 USDT |
| Fees paid | 1.78 USDT |
| **Total P&L** | **-279.72 USDT (-27.97%)** |
| Buy & hold return | -30.26% |
| Max drawdown (bot / hold) | 38.44% / 40.59% |
| Time above / below grid | 0.0% / 81.6% of candles |
| Final holdings | 0.014811 BTC + 5.77 USDT |

![Real BTC/USDT backtest](docs/real-backtest.png)

This month was a real-world version of the synthetic "crash" scenario below. BTC fell about 30% and spent 81.6% of the period **below** the grid. The bot filled all of its buy orders on the way down, ended up holding almost only BTC, and stopped trading. It made only 4 round trips, and its +5.77 USDT of grid profit is tiny next to the -285 USDT inventory loss. It lost slightly less than buy & hold (-28.0% vs -30.3%) only because about half of the capital was still in USDT when the drop started.

### Stress test on synthetic markets

`python main.py scenarios` runs the same configuration on three generated 30-day markets (1h candles, starting at 100,000). The grid is ±10% with 10 grids and 1,000 USDT. These are **synthetic** price series built to isolate each market regime, so they are not real BTC history.

| Scenario | Price change | Round trips | Grid profit | Total return | Buy & hold | Max DD | Time outside grid |
|---|---|---|---|---|---|---|---|
| range | +0.8% | 29 | +55.86 | **+5.68%** | +0.73% | 6.9% | 0% |
| crash | -32.2% | 10 | +20.58 | **-28.37%** | -32.31% | 30.7% | 42% |
| pump | +33.0% | 17 | +52.06 | **+5.21%** | +32.87% | 3.1% | 38% |

| Range | Crash | Pump |
|---|---|---|
| ![range](docs/range.png) | ![crash](docs/crash.png) | ![pump](docs/pump.png) |

## The weak spot: when price leaves the range

The table above shows the main trade-off of a grid bot:

* **Sideways market:** the bot does well here. It buys and sells the same swings again and again, and it beat buy & hold with about half the drawdown.
* **Price falls below `lower`:** every buy order fills on the way down, so the bot ends up holding only BTC, bought at prices that keep falling. It then has no buy orders left and stops trading. The grid profit (+20 USDT) is tiny next to the inventory loss, so the result is almost as bad as buy & hold. *A grid does not protect you from a crash.*
* **Price rises above `upper`:** every sell order fills, so the bot holds only USDT and misses the rest of the rally (+5% versus +33% for buy & hold). It loses no money here, but it gives up a lot of upside.

In short, a grid bot is a bet that **price stays inside the range**. Choosing the range is the real decision, and the bot does not make it for you.

## Other limitations (known and accepted for this project)

* **Optimistic fill model.** In the backtest, a limit order fills completely as soon as price *touches* its level. Inside a candle, price is assumed to move open→low→high→close (green candle) or open→high→low→close (red candle). Real fills can be partial or missing, and with 1h candles the order of events inside a candle is a guess. Smaller timeframes (`--timeframe 5m`) reduce this error.
* **No stop-loss or range re-centering.** The bot never exits a losing position and never moves its grid.
* **Testnet runner keeps state in memory.** On start and on Ctrl+C it cancels every open order for the symbol. It does not resume after a crash, and partially filled orders are treated as still open.
* **Fees are taken in the coin on Binance.** The testnet runner buys one extra order-sized unit of BTC as a buffer so that sells don't run short.
* **No slippage, no funding costs, one symbol only.**

## Possible next steps

Stop-loss / take-profit, geometric (percentage) grids, automatic range selection from volatility (e.g. ATR or Bollinger bands), state saved in SQLite so the bot can resume, and a grid search over `grids` and range width with a train/test split to avoid overfitting.

---

*Educational project. Not financial advice. Do not point it at a real account.*
