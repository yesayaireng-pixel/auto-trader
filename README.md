# Auto Trader (Binance spot + MetaTrader 5)

A small app that reads crypto prices, checks a trend rule, and can buy or sell.
It runs in two modes:

- **paper** (default): fake money, real prices. Safe to try.
- **live**: real money on Binance spot. Needs your API keys.

> **Warning:** No app can guarantee income. Trading can lose money.
> The 20% limit caps how much money is in open trades at one time.
> It does **not** cap losses. Only use money you can afford to lose.

## How to run

```bash
python app/server.py
```

Then open <http://127.0.0.1:8765> in your browser.

Run a backtest from the command line:

```bash
python app/backtest.py
python app/backtest.py mt5
```

## Rules

- **Markets:** BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT, DOGEUSDT (Binance spot).
- **Chart:** 1-hour candles. The app checks every 60 seconds.
- **Buy:** EMA9 crosses above EMA21, and EMA21 is above EMA50.
  - EMA = exponential moving average (a smoothed price line).
- **Sell:** EMA9 crosses below EMA21, RSI14 is below 45, stop loss (-2%), or take profit (+4%).
  - RSI = relative strength index (0 to 100; a momentum meter).
- **Cooldown:** after a sell, wait 5 hours before buying the same coin again.
- **Order:** exits run before entries, one at a time.

## Risk settings (in `app/config.json`)

| Setting | Default | Meaning |
|---|---|---|
| `starting_balance` | 1000 USDT | Paper starting cash |
| `per_trade_pct` | 5 | Share of equity per new trade |
| `max_positions` | 4 | Most open trades at once |
| `max_exposure_pct` | 20 | Most equity in open trades at once (your limit) |
| `stop_loss_pct` | 2 | Loss that closes a trade |
| `take_profit_pct` | 4 | Gain that closes a trade |
| `cooldown_bars` | 5 | 1-hour candles to wait after a sell |
| `fee_pct` | 0.1 | Fee per side |
| `costs.spread_pct` | 0.02 | Full bid-ask spread in percent. Each fill pays half. |
| `costs.slippage_pct` | 0.01 | Price loss per fill in percent. |
| `costs.short_finance_pct_per_day` | 0.01 | Daily cost on short position value in percent. |
| `mode` | `paper` | `paper` or `live` |

The backtest uses 1-hour candles over 30 days and a 0.1% fee per side.
It fills a stop loss at the stop price. In a fast drop, the real fill can be worse.
Past results do not predict future results.

## Trading cost assumptions

Paper trades, the forward test and both backtests use these estimates.
They are set in `app/config.json` under `costs`:

- `spread_pct`: the full bid-ask spread. Each fill pays half of it.
- `slippage_pct`: a worse price on each fill.
- `short_finance_pct_per_day`: a daily charge on the value of a short trade.

To change them, edit the values, restart the app, and run the backtest again.
The forward test locks its costs when the test starts. If you change costs after the lock,
the page shows a warning until you start a new forward test.

How each cost changes the result:

- Each buy pays half the spread plus slippage above the candle price.
- Each sell gets half the spread plus slippage below the candle price.
- Short trades also pay daily financing while they stay open.
- Higher costs lower the return and can turn more trades into losses.

Example: on the 8-year MT5 backtest with the default costs, the rule returned -13.17%.
Without the spread, slippage and short financing estimates, the same rule returned -5.91%.
These are estimates. Check your broker's real fees, spread and financing rates.

## How to go live (real money)

Live trading is not tested with real money.

1. Make a Binance API key with **spot trading only, no withdrawals**.
2. Copy `app/.env.example` to `app/.env` and put your keys in it.
3. Set `"mode": "live"` in `app/config.json`.
4. Start the server. Live state is saved to `app/data/state_live.json`.

The app always starts in paper mode. To turn on live mode, the live promotion gate must pass:
the forward test checklist, a small minimum sample, locked rules, data health, and the manual broker cost check.
You must also type the phrase `ENABLE LIVE TRADING`. The page shows every check and what still blocks live mode.

Keep your keys secret. Never share them.

## MetaTrader 5 (MT5) support

The app also reads prices and candles from MT5 (forex, gold, and other symbols).
MT5 is **data only** for now. The app does not send orders to MT5. All MT5 trades are paper trades.
The MT5 rows show "MT5 not connected" until MT5 is open and logged in.

- **Symbols:** set `mt5.symbols` in `app/config.json` (default: EURUSD, GBPUSD, USDJPY, XAUUSD). MetaQuotes-Demo has no BTCUSD symbol.
  Names must match your broker. To see the names your broker offers, run:
  `py -3.14 app/mt5_bridge.py` and send `{"cmd": "symbols", "query": "EURUSD"}`.
- **Helper:** the app talks to MT5 through `app/mt5_bridge.py`. It runs on Python 3.14 with the MetaTrader5 package.
  Set `mt5.python` in `app/config.json` if your Python path is different.
- **Marks on the MT5 chart:** the app writes paper trades to a CSV file in the MT5 common folder.
  To see buy/sell arrows on your MT5 chart, copy `app/mt5_marks_ea.mq5` to `<MT5 data folder>\\MQL5\\Experts\\`,
  compile it in MetaEditor, and attach it to a chart. The file name is `auto_trader_marks.csv`.
- **Backtest:** click "Run MT5 backtest" on the page, or run `python app/backtest.py mt5`.
  It reads 30 days of 1-hour candles for EURUSD, GBPUSD, USDJPY and XAUUSD from your MT5 terminal.
  It uses the same rules and a 0.02% fee per side. The result is saved to `app/data/backtest_mt5.json`.
- **Live trading:** stays off until you confirm the MT5 demo login works.

## Files

- `app/config.json` - settings.
- `app/trader.py` - engine, indicators, Binance access, MT5 link, risk rules.
- `app/mt5_bridge.py` - helper that reads MT5 prices, candles and account data (runs on Python 3.14).
- `app/mt5_marks_ea.mq5` - MT5 expert advisor that draws buy/sell arrows from the app on your MT5 chart.
- `app/backtest.py` - downloads history (Binance or MT5) and runs the backtest.
- `app/server.py` - local web server (127.0.0.1:8765).
- `app/static/index.html` - dashboard page.
- `app/.env.example` - template for API keys.
- `app/data/` - state, logs and backtest results (made when the app runs).
