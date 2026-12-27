"""Backtest on past candles using the same rules and limits as live trading.

Run directly:  python app/backtest.py          (Binance spot)
               python app/backtest.py mt5      (MetaTrader 5)
"""
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from trader import (  # noqa: E402
    BACKTEST_PATH, INTERVAL_MS, BinancePublic, Mt5Bridge, compute_indicators, cost_settings,
    ema, load_config, signal_at,
)

BACKTEST_MT5_PATH = BACKTEST_PATH.with_name("backtest_mt5.json")


def fetch_history(public, symbol, interval, days):
    step = INTERVAL_MS[interval]
    start = int(time.time() * 1000) - days * 86_400_000
    out = []
    for _ in range(60):
        batch = public.klines(symbol, interval, limit=1000, start_time=start)
        if not batch:
            break
        out.extend(batch)
        start = int(batch[-1][0]) + step
        if len(batch) < 1000:
            break
    return out


def fetch_mt5_history(bridge, symbol, interval, days):
    step = INTERVAL_MS[interval]
    now = int(time.time() * 1000)
    start = now - days * 86_400_000
    # Walk back from the newest bar in offsets of up to 5000 bars, so no bars
    # are missed between chunks. The demo server has at most 50000 bars.
    want = int(days * 86_400_000 // step * 7 / 5) + 24
    total = min(50000, max(1, want))
    out = []
    offset = 0
    while len(out) < total:
        count = min(5000, total - len(out))
        chunk = bridge.candles(symbol, interval, count, offset=offset)
        if not chunk:
            break
        out.extend(chunk)
        offset += len(chunk)
        if len(chunk) < count or int(chunk[0][0]) <= start:
            break
    rows = {int(r[0]): r for r in out}
    return [rows[k] for k in sorted(rows) if k >= start]


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def prepare(history):
    """Turn raw candle rows into indicator arrays. Keeps only closed candles."""
    now_ms = int(time.time() * 1000)
    data = {}
    for symbol, candles in history.items():
        closed = [c for c in candles if int(c[6]) <= now_ms]
        if len(closed) < 100:
            continue
        closes = [float(c[4]) for c in closed]
        e9, e21, e50, r = compute_indicators(closes)
        data[symbol] = {
            "times": [int(c[6]) for c in closed],
            "highs": [float(c[2]) for c in closed],
            "lows": [float(c[3]) for c in closed],
            "closes": closes,
            "e9": e9, "e21": e21, "e50": e50, "r": r, "e200": ema(closes, 200),
        }
    return data


def candidate_condition(name, d, i):
    if name == "rsi_gt_60":
        return d["r"][i] > 60
    if name == "rsi_lt_50":
        return d["r"][i] < 50
    if name == "rsi_gt_70":
        return d["r"][i] > 70
    if name == "rsi_lt_60":
        return d["r"][i] < 60
    if name == "ema50_lt_ema200":
        return d["e50"][i] < d["e200"][i]
    if name == "ema50_gt_ema200":
        return d["e50"][i] > d["e200"][i]
    return False


def simulate(data, cfg, fee, interval, start_ms=None, end_ms=None, candidate=None):
    """Trade both sides like the paper account: BUY opens a long, SELL opens a
    short, and the opposite signal, stop or target closes the position.

    candidate=None runs the main rule. A candidate dict runs a shadow rule.
    start_ms and end_ms limit trading to a time window for out-of-sample tests."""
    cooldown = int(cfg["cooldown_bars"])
    balance = float(cfg["starting_balance"])
    per_trade = float(cfg["per_trade_pct"])
    max_expo = float(cfg["max_exposure_pct"])
    max_pos = int(cfg["max_positions"])
    stop_pct = float(cfg["stop_loss_pct"])
    take_pct = float(cfg["take_profit_pct"])
    min_notional = float(cfg["min_notional"])
    costs = cost_settings(cfg)
    side_cost = (costs["spread_pct"] / 2.0 + costs["slippage_pct"]) / 100.0
    finance_rate = costs["short_finance_pct_per_day"] / 100.0

    def buy_fill(price):
        return price * (1.0 + side_cost)

    def sell_fill(price):
        return price * (1.0 - side_cost)

    # Start every symbol at the same time (the latest first bar) so the
    # combined result compares the same window for all markets.
    natural_start = max(d["times"][0] for d in data.values())
    window_start = max(natural_start, int(start_ms)) if start_ms is not None else natural_start
    by_time = {}
    for symbol, d in data.items():
        for i, t in enumerate(d["times"]):
            if t >= window_start and (end_ms is None or t <= end_ms):
                by_time.setdefault(t, []).append((symbol, i))
    timeline = sorted(by_time)
    if not timeline:
        raise RuntimeError("No candles in this test window")

    cash = balance
    positions = {}
    cooldown_until = {}
    pnls = []
    fees_paid = 0.0
    spread_slippage_paid = 0.0
    finance_paid = 0.0
    long_pnl = 0.0
    short_pnl = 0.0
    long_trades = 0
    short_trades = 0
    symbol_stats = {}
    year_stats = {}
    trade_log = []
    last_price, first_close = {}, {}

    def add_stat(bucket, side, pnl, fees, spread, finance):
        bucket["trades"] += 1
        bucket["wins"] += 1 if pnl > 0 else 0
        bucket["pnl"] += pnl
        bucket["fees_usd"] += fees
        bucket["spread_slippage_usd"] += spread
        bucket["short_finance_usd"] += finance
        if side == "short":
            bucket["short_trades"] += 1
            bucket["short_pnl"] += pnl
        else:
            bucket["long_trades"] += 1
            bucket["long_pnl"] += pnl

    def record_trade(exit_ms, symbol, side, pnl, fees, spread, finance):
        year = str(datetime.fromtimestamp(exit_ms / 1000, timezone.utc).year)
        for bucket in (symbol_stats.setdefault(symbol, new_stat()),
                       year_stats.setdefault(year, new_stat())):
            add_stat(bucket, side, pnl, fees, spread, finance)

    def new_stat():
        return {"trades": 0, "wins": 0, "pnl": 0.0, "fees_usd": 0.0,
                "spread_slippage_usd": 0.0, "short_finance_usd": 0.0,
                "long_trades": 0, "short_trades": 0, "long_pnl": 0.0, "short_pnl": 0.0}
    for symbol, d in data.items():
        idx = next((k for k, t in enumerate(d["times"]) if t >= window_start), 0)
        last_price[symbol] = first_close[symbol] = d["closes"][idx]
    equity_curve = []

    def pos_value(pos, price):
        if pos["side"] == "short":
            return pos["cost"] + pos["qty"] * (pos["entry_price"] - price) - pos["entry_fee"]
        return pos["qty"] * price

    for t in timeline:
        events = by_time[t]
        # 1) manage open positions (same order as the paper engine: exits first)
        for symbol, i in events:
            d = data[symbol]
            close = d["closes"][i]
            last_price[symbol] = close
            pos = positions.get(symbol)
            if not pos:
                continue
            if candidate:
                exit_rule = candidate_condition(candidate["exit"], d, i)
            else:
                signal, _ = signal_at(d["closes"], d["e9"], d["e21"], d["e50"], d["r"], i)
                exit_rule = signal == "SELL"
            exit_price = None
            exit_reason = None
            if pos["side"] == "long":
                stop_price = pos["entry_price"] * (1 - stop_pct / 100.0)
                take_price = pos["entry_price"] * (1 + take_pct / 100.0)
                if d["lows"][i] <= stop_price:
                    exit_price, exit_reason = stop_price, "stop loss"
                elif d["highs"][i] >= take_price:
                    exit_price, exit_reason = take_price, "take profit"
                elif exit_rule:
                    exit_price = close
                    exit_reason = "exit rule" if candidate else "sell signal"
                if exit_price is not None:
                    fill_price = sell_fill(exit_price)
                    exit_fee = pos["qty"] * fill_price * fee
                    proceeds = pos["qty"] * fill_price - exit_fee
                    pnl = proceeds - pos["cost"]
                    exit_spread = pos["qty"] * (exit_price - fill_price)
                    fees_paid += exit_fee
                    spread_slippage_paid += exit_spread
                    pnls.append(pnl)
                    long_pnl += pnl
                    long_trades += 1
                    cash += proceeds
                    record_trade(t, symbol, "long", pnl,
                                 pos.get("entry_fee", 0.0) + exit_fee,
                                 pos.get("entry_spread", 0.0) + exit_spread, 0.0)
                    trade_log.append({
                        "entry_time": iso(pos.get("entry_ms") or t), "exit_time": iso(t),
                        "symbol": symbol, "side": "long", "label": "CLOSE LONG",
                        "qty": pos["qty"], "entry_price": pos["entry_price"],
                        "exit_price": fill_price, "quote": pos["cost"],
                        "fees_usd": pos.get("entry_fee", 0.0) + exit_fee,
                        "spread_slippage_usd": pos.get("entry_spread", 0.0) + exit_spread,
                        "short_finance_usd": 0.0, "pnl": pnl, "exit_reason": exit_reason,
                    })
                    del positions[symbol]
                    cooldown_until[symbol] = i + cooldown
            else:
                if candidate:
                    exit_rule = candidate_condition(candidate["exit"], d, i)
                else:
                    signal, _ = signal_at(d["closes"], d["e9"], d["e21"], d["e50"], d["r"], i)
                    exit_rule = signal == "BUY"
                stop_price = pos["entry_price"] * (1 + stop_pct / 100.0)
                take_price = pos["entry_price"] * (1 - take_pct / 100.0)
                if d["highs"][i] >= stop_price:
                    exit_price, exit_reason = stop_price, "stop loss"
                elif d["lows"][i] <= take_price:
                    exit_price, exit_reason = take_price, "take profit"
                elif exit_rule:
                    exit_price = close
                    exit_reason = "exit rule" if candidate else "buy signal"
                if exit_price is not None:
                    fill_price = buy_fill(exit_price)
                    exit_fee = pos["qty"] * fill_price * fee
                    days = max(0.0, (t - pos["entry_ms"]) / 86_400_000.0)
                    finance = pos["qty"] * pos["entry_price"] * finance_rate * days
                    pnl = (pos["qty"] * (pos["entry_price"] - fill_price)
                           - pos["entry_fee"] - exit_fee - finance)
                    exit_spread = pos["qty"] * (fill_price - exit_price)
                    fees_paid += exit_fee
                    finance_paid += finance
                    spread_slippage_paid += exit_spread
                    pnls.append(pnl)
                    short_pnl += pnl
                    short_trades += 1
                    cash += pos["cost"] + pnl
                    record_trade(t, symbol, "short", pnl,
                                 pos.get("entry_fee", 0.0) + exit_fee,
                                 pos.get("entry_spread", 0.0) + exit_spread, finance)
                    trade_log.append({
                        "entry_time": iso(pos.get("entry_ms") or t), "exit_time": iso(t),
                        "symbol": symbol, "side": "short", "label": "COVER SHORT",
                        "qty": pos["qty"], "entry_price": pos["entry_price"],
                        "exit_price": fill_price, "quote": pos["cost"],
                        "fees_usd": pos.get("entry_fee", 0.0) + exit_fee,
                        "spread_slippage_usd": pos.get("entry_spread", 0.0) + exit_spread,
                        "short_finance_usd": finance, "pnl": pnl, "exit_reason": exit_reason,
                    })
                    del positions[symbol]
                    cooldown_until[symbol] = i + cooldown
        # 2) open new trades on a signal
        for symbol, i in events:
            d = data[symbol]
            if candidate:
                if i < 200:
                    continue
                signal = (("BUY" if candidate["side"] == "long" else "SELL")
                          if candidate_condition(candidate["entry"], d, i) else "HOLD")
            else:
                signal, _ = signal_at(d["closes"], d["e9"], d["e21"], d["e50"], d["r"], i)
            if symbol in positions or signal not in ("BUY", "SELL"):
                continue
            if i < cooldown_until.get(symbol, 0) or len(positions) >= max_pos:
                continue
            close = d["closes"][i]
            equity = cash + sum(pos_value(p, last_price[s]) for s, p in positions.items())
            exposure = sum(p["qty"] * last_price[s] for s, p in positions.items())
            room = min(equity * per_trade / 100.0, equity * max_expo / 100.0 - exposure, cash - 0.01)
            if room < min_notional:
                continue
            entry_fee = room * fee
            fees_paid += entry_fee
            if signal == "BUY":
                fill_price = buy_fill(close)
                qty = (room - entry_fee) / fill_price
                entry_spread = qty * (fill_price - close)
                spread_slippage_paid += entry_spread
                cash -= room
                positions[symbol] = {"side": "long", "qty": qty, "entry_price": fill_price,
                                     "cost": room, "entry_fee": entry_fee,
                                     "entry_spread": entry_spread, "entry_ms": d["times"][i]}
            else:
                fill_price = sell_fill(close)
                qty = room / fill_price
                entry_spread = qty * (close - fill_price)
                spread_slippage_paid += entry_spread
                cash -= room
                positions[symbol] = {"side": "short", "qty": qty, "entry_price": fill_price,
                                     "cost": room, "entry_fee": entry_fee,
                                     "entry_spread": entry_spread, "entry_ms": d["times"][i]}
        equity_curve.append(cash + sum(pos_value(p, last_price[s]) for s, p in positions.items()))

    final_equity = equity_curve[-1]
    peak = equity_curve[0]
    max_dd = 0.0
    for value_now in equity_curve:
        peak = max(peak, value_now)
        max_dd = max(max_dd, (peak - value_now) / peak * 100.0 if peak else 0.0)

    bh = sum((last_price[s] - first_close[s]) / first_close[s] for s in data) / len(data) * 100.0
    wins = sum(1 for p in pnls if p > 0)
    start_iso = datetime.fromtimestamp(timeline[0] / 1000, timezone.utc).strftime("%Y-%m-%d")
    end_iso = datetime.fromtimestamp(timeline[-1] / 1000, timezone.utc).strftime("%Y-%m-%d")

    def stat_rows(stats, key_name):
        out = []
        for key, row in stats:
            item = dict(row)
            item[key_name] = key
            item["win_rate"] = (item["wins"] / item["trades"] * 100.0) if item["trades"] else 0.0
            out.append(item)
        return out

    return {
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "symbols": list(data.keys()),
        "interval": interval,
        "period": "%s to %s" % (start_iso, end_iso),
        "starting_balance": balance,
        "final_balance": final_equity,
        "return_pct": (final_equity - balance) / balance * 100.0,
        "buy_hold_pct": bh,
        "trades": len(pnls),
        "wins": wins,
        "win_rate": wins / len(pnls) * 100.0 if pnls else 0.0,
        "max_drawdown_pct": max_dd,
        "long_trades": long_trades,
        "short_trades": short_trades,
        "long_pnl": long_pnl,
        "short_pnl": short_pnl,
        "fees_usd": fees_paid,
        "spread_slippage_usd": spread_slippage_paid,
        "short_finance_usd": finance_paid,
        "costs": costs,
        "symbol_stats": stat_rows(sorted(symbol_stats.items(), key=lambda kv: kv[1]["pnl"]), "symbol"),
        "year_stats": stat_rows(sorted(year_stats.items(), key=lambda kv: kv[0]), "year"),
        "trade_details": trade_log,
    }


def run_backtest(cfg=None, platform="binance", days=None):
    cfg = cfg or load_config()
    default_days = cfg["backtest"]["days"]
    if platform == "mt5":
        default_days = (cfg.get("mt5") or {}).get("backtest_days", default_days)
    days = int(days or default_days)
    if platform == "mt5":
        mt5cfg = cfg.get("mt5") or {}
        if not mt5cfg.get("enabled"):
            raise RuntimeError("MT5 is disabled in config")
        interval = mt5cfg.get("timeframe", "1h")
        symbols = list(mt5cfg.get("symbols") or [])
        fee = mt5cfg.get("fee_pct", 0.02) / 100.0
        out_path = BACKTEST_MT5_PATH
        bridge = Mt5Bridge(mt5cfg.get("python"))
        try:
            errors = []
            history = {}
            for symbol in symbols:
                try:
                    history[symbol] = fetch_mt5_history(bridge, symbol, interval, days)
                except Exception as exc:
                    errors.append("%s: %s" % (symbol, str(exc)[:80]))
        finally:
            bridge.close()
        if not history:
            raise RuntimeError("No MT5 history returned. %s" % ("; ".join(errors) if errors else ""))
    else:
        interval = cfg["backtest"]["interval"]
        symbols = cfg["symbols"]
        fee = cfg["fee_pct"] / 100.0
        out_path = BACKTEST_PATH
        public = BinancePublic()
        with ThreadPoolExecutor(max_workers=min(6, len(symbols))) as pool:
            history = dict(zip(symbols, pool.map(lambda s: fetch_history(public, s, interval, days), symbols)))

    data = prepare(history)
    if not data:
        raise RuntimeError("Not enough historical candles (need at least 100 per market)")

    result = simulate(data, cfg, fee, interval)
    result["platform"] = platform
    out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def run_mt5_backtest(cfg=None):
    return run_backtest(cfg, platform="mt5")


def load_backtest(platform="binance"):
    path = BACKTEST_MT5_PATH if platform == "mt5" else BACKTEST_PATH
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


if __name__ == "__main__":
    args = [a.lower() for a in sys.argv[1:]]
    which = "mt5" if "mt5" in args else "binance"
    days = next((int(a) for a in args if a.isdigit()), None)
    res = run_backtest(platform=which, days=days)
    for key, value in res.items():
        print("%-20s %s" % (key, value))
