# Handoff Prompt: Auto Trader (Binance spot + MT5)

Use this prompt when you continue this project in VS Code.

## Project Summary

This is a local Python trading dashboard. It runs in paper mode by default. It reads Binance spot prices and MT5 prices. It checks rules and shows charts, signals, paper trades, backtests, forward tests, shadow tests, costs, safety gates, validation and CSV exports. Real money stays off until the user confirms.

## Current State

- Server runs at `http://127.0.0.1:8765`.
- Mode is paper.
- Main paper account has 4 positions and 4 trades.
- Forward test is locked at `2026-12-26 15:13:59 UTC`, 10 markets, 1,000 USD start.
- Forward rules and costs are locked and must match.
- Shadow tests have 4 candidates:
  - RSI > 60 long
  - EMA50 < EMA200 short
  - RSI > 70 short
  - Rizki momentum candle (long + short)
- Rizki uses XAUUSD 5m candles.
- Shadow feed health is tracked and shown in the UI.
- MT5 orders are blocked in code.
- Live mode needs the typed phrase `ENABLE LIVE TRADING`.
- Live promotion gate is blocked: 2 of 9 checks pass.
- Binance price data returned HTTP 451 in the browser environment. This is a network restriction, not a code bug.
- Tests pass: `app/test_rizki_shadow.py` and `app/test_mt5_order_guard.py`.
- Workspace is not a Git repository. Changes are uncommitted working-tree changes.

## Do Not Change

- Do not change the main paper account.
- Do not change the forward test start time.
- Do not change the forward test rules or costs.
- Do not change `mt5.timeframe` (locked at `1h`).
- Do not enable live trading.
- Do not send MT5 orders.
- Do not change short trades. Shorts are paper only.
- Do not remove old shadow candidates.

## Main Rule

- 1h candles.
- BUY when EMA9 crosses above EMA21 and EMA21 > EMA50.
- SELL when EMA9 crosses below EMA21 or RSI14 < 45.
- Exit on opposite signal, stop 2%, target 4%.
- Cooldown 5 bars.
- 5% per trade.
- Max 4 positions.
- 20% exposure.
- Main rule has no proven edge after costs. Keep live gate blocked.

## Costs

- Spread 0.02% (half per fill).
- Slippage 0.01% per fill.
- Short financing 0.01%/day.
- Fees: Binance 0.1%/side, MT5 0.02%/side.

## Rizki Momentum Candle Rule

- XAUUSD 5m, closed candles only.
- Skip bad bars: `high <= low` or tick volume < 10.
- Range `R = high - low >= 6.50 USD`.
- Body `|close-open| >= 80%` of R.
- Each wick `<= 10%` of R.
- `close > open` = long. `close < open` = short.
- Entry at next bar open.
- Skip entry if next open is at or below signal low (long) or at or above signal high (short).
- Stop at signal low/high.
- Target = entry +/- 2R.
- Check exits on closed bars using high/low. Stop first if both hit.
- Time exit at close of 12th bar after entry.
- Cooldown 3 closed bars after exit.
- 5% equity notional, min 10 USD.
- One position at a time.
- Same MT5 costs.

## Rizki State

- `last_bar_ms`
- `pending`
- `last_exit_bar_ms`

## Shadow Candidate

- Name: `rizki_momentum_candle`
- Side: `both`
- Symbol: `XAUUSD`
- Interval: `5m`
- Feed: `xauusd_5m`
- Feed is fetched read-only with `self.mt5.candles("XAUUSD", "5m", 500)` in `trader.cycle`.
- Feed key is `xauusd_5m`.
- Rizki feed rows use MT5 candle format: `[open_ms, o, h, l, c, tick_volume, close_ms]`.
- A bar is closed when `close_ms < now_ms`.

## Files

- `app/config.json` - settings.
- `app/trader.py` - engine, indicators, Binance access, MT5 link, risk rules, shadow feed fetch, snapshot.
- `app/mt5_bridge.py` - helper that reads MT5 prices, candles and account data.
- `app/mt5_marks_ea.mq5` - MT5 expert advisor that draws buy/sell arrows.
- `app/backtest.py` - downloads history and runs backtest.
- `app/server.py` - local web server.
- `app/static/index.html` - dashboard page.
- `app/.env.example` - template for API keys.
- `app/forward.py` - forward test ledger and locked rules.
- `app/shadow.py` - shadow candidates, Rizki rules, feed helpers.
- `app/validation.py` - validation and safety gate logic.
- `app/test_rizki_shadow.py` - Rizki tests.
- `app/test_mt5_order_guard.py` - MT5 order guard test.
- `app/data/` - state, logs and backtest results.

## Run Commands

```bash
python app/server.py
```

Open `http://127.0.0.1:8765`.

```bash
python app/backtest.py
python app/backtest.py mt5
```

```bash
python -m pytest app/test_rizki_shadow.py app/test_mt5_order_guard.py
```

## API State

- `/api/state` returns mode, paper account, forward state, shadow candidates and `shadow_feed`.
- `shadow_feed` includes status, row count and last update.

## Shadow Feed Health

- Tracked in `Engine.shadow_feed_health`.
- Exposed as `shadow_feed` in `/api/state`.
- UI shows `Shadow feed: XAUUSD 5m - OK (500 candles, last update ...)`.

## Tests

- Patch `forward.FORWARD_PATH`, `shadow.SHADOW_PATH`, `trader.state_path` and `trader.GATE_ACK_PATH` before `Engine()`.
- Do not import `server.py` in tests.
- Use temp files in the system temp folder.

## Git Setup Suggestion

1. Create a new GitHub repository.
2. Copy this project into the repository.
3. Add a `.gitignore` for `__pycache__`, `.env`, `app/data/*.json` if you do not want runtime state.
4. Commit the source files.
5. Push to GitHub.
6. Open the repository in VS Code.

## Next Steps

1. Complete the manual broker cost check.
2. Review shadow and forward results after enough closed trades.
3. Add persistent tests for shadow feed health and error display.
4. Keep live mode blocked until all gate checks pass.
```

Then create zip excluding pycache and .freebuff maybe include data. We'll use python.<|end|><|start|>start of thinking<|channel|>xml<|message|><rfl:parameter name="command">
python - <<'PY'
import zipfile, pathlib, os
root = pathlib.Path('.')
out = pathlib.Path('auto_trader_handoff.zip')
skip_dirs = {'.freebuff', '__pycache__'}
with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
    for p in root.rglob('*'):
        if p.is_dir():
            continue
        rel = p.relative_to(root)
        if any(part in skip_dirs for part in rel.parts):
            continue
        z.write(p, rel.as_posix())
print(out.resolve(), out.stat().st_size)
PY