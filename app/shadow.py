"""Shadow paper tests for candidate rules.

Paper only. No real orders. Results go to data/shadow.json and stay separate
from the locked forward test (data/forward.json) and the main paper account.
"""
import json
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
SHADOW_PATH = DATA_DIR / "shadow.json"

CANDIDATES = [
    {"id": "rsi_gt_60", "name": "RSI above 60", "side": "long",
     "rule": "Buy long when RSI14 is above 60. Exit when RSI14 is below 50.",
     "entry": "rsi_gt_60", "exit": "rsi_lt_50"},
    {"id": "ema50_below_ema200", "name": "EMA50 below EMA200", "side": "short",
     "rule": "Open a short when EMA50 is below EMA200. Exit when EMA50 is above EMA200.",
     "entry": "ema50_lt_ema200", "exit": "ema50_gt_ema200"},
    {"id": "rsi_gt_70", "name": "RSI above 70", "side": "short",
     "rule": "Open a short when RSI14 is above 70. Exit when RSI14 is below 60.",
     "entry": "rsi_gt_70", "exit": "rsi_lt_60"},
    {"id": "rizki_momentum_candle", "name": "Rizki momentum candle (XAUUSD 5m)",
     "side": "both", "symbol": "XAUUSD", "interval": "5m", "feed": "xauusd_5m",
     "rule": ("XAUUSD 5-minute closed bar with range 6.50 USD or more, body 80% or more of the range, "
              "and each wick 10% or less of the range. Buy at the next bar open after a bullish bar; "
              "sell short at the next bar open after a bearish bar. Stop at the signal bar low or high. "
              "Target is 2 times the stop distance. Exit after 12 bars. Cooldown is 3 bars. "
              "Size is 5% of equity.")},
]

FEED_SYMBOLS = {"xauusd_5m": ("XAUUSD", "5m")}
FEEDS = [spec["feed"] for spec in CANDIDATES if spec.get("feed")]

INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000,
               "4h": 14_400_000, "1d": 86_400_000}

RIZKI_MIN_RANGE = 6.50
RIZKI_MIN_BODY_FRAC = 0.80
RIZKI_MAX_WICK_FRAC = 0.10
RIZKI_MIN_VOLUME = 10.0
RIZKI_TIME_BARS = 12
RIZKI_COOLDOWN_BARS = 3
RIZKI_TARGET_R = 2.0


def utc_now_iso(ms=None):
    if ms is None:
        ms = time.time() * 1000
    return datetime.fromtimestamp(ms / 1000.0, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def load_shadow():
    if not SHADOW_PATH.exists():
        return None
    try:
        return json.loads(SHADOW_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_shadow(data):
    tmp = SHADOW_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(SHADOW_PATH)


def _new_candidate(spec, start_balance):
    account = {
        "id": spec["id"],
        "name": spec["name"],
        "rule": spec["rule"],
        "side": spec["side"],
        "cash": start_balance,
        "positions": {},
        "trades": [],
        "last_exit_ms": {},
        "realized_pnl": 0.0,
        "closed_trades": 0,
        "wins": 0,
        "fees_paid": 0.0,
        "costs_paid": 0.0,
    }
    if spec.get("feed"):
        account.update({"symbol": spec["symbol"], "interval": spec["interval"],
                        "feed": spec["feed"], "last_bar_ms": None, "pending": None,
                        "last_exit_bar_ms": None})
    return account


def start_shadow(cfg, now_ms=None):
    """Create a new shadow test with one paper account per candidate."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    start_balance = float(cfg["starting_balance"])
    data = {
        "started_at": utc_now_iso(now_ms),
        "start_ms": now_ms,
        "starting_balance": start_balance,
        "candidates": {},
    }
    for spec in CANDIDATES:
        data["candidates"][spec["id"]] = _new_candidate(spec, start_balance)
    save_shadow(data)
    return data


def needed_feeds(shadow):
    """Feed names that the shadow test needs. Empty when there is no test."""
    if not shadow:
        return []
    return list(FEEDS)


def _condition(name, row):
    rsi = row.get("rsi")
    e50 = row.get("ema50")
    e200 = row.get("ema200")
    if name == "rsi_gt_60":
        return rsi is not None and rsi > 60
    if name == "rsi_lt_50":
        return rsi is not None and rsi < 50
    if name == "rsi_gt_70":
        return rsi is not None and rsi > 70
    if name == "rsi_lt_60":
        return rsi is not None and rsi < 60
    if name == "ema50_lt_ema200":
        return e50 is not None and e200 is not None and e50 < e200
    if name == "ema50_gt_ema200":
        return e50 is not None and e200 is not None and e50 > e200
    return False


def _cost_values(cfg):
    costs = cfg.get("costs") or {}
    side_cost = (float(costs.get("spread_pct", 0.0)) / 2.0 + float(costs.get("slippage_pct", 0.0))) / 100.0
    finance_rate = float(costs.get("short_finance_pct_per_day", 0.0)) / 100.0
    binance_fee = float(cfg.get("fee_pct", 0.0)) / 100.0
    mt5_fee = float((cfg.get("mt5") or {}).get("fee_pct", cfg.get("fee_pct", 0.0))) / 100.0
    return side_cost, finance_rate, binance_fee, mt5_fee


def _update_rizki(c, cfg, feed_rows, now_ms):
    """Run one paper step for the Rizki momentum-candle candidate on its own feed."""
    side_cost, finance_rate, _, fee_rate = _cost_values(cfg)
    per_trade = float(cfg["per_trade_pct"])
    min_notional = float(cfg["min_notional"])
    bar_ms = INTERVAL_MS.get(c.get("interval") or "5m", 300_000)

    bars = []
    for row in feed_rows or []:
        try:
            open_ms, o, h, l, cl, vol, close_ms = row
            open_ms, close_ms = int(open_ms), int(close_ms)
            o, h, l, cl, vol = float(o), float(h), float(l), float(cl), float(vol)
        except (TypeError, ValueError):
            continue
        if close_ms >= now_ms:
            continue  # Only closed candles.
        if h <= l or vol < RIZKI_MIN_VOLUME:
            continue  # Skip flat placeholder bars.
        bars.append((open_ms, close_ms, o, h, l, cl))
    bars.sort(key=lambda b: b[0])

    positions = c.setdefault("positions", {})
    trades = c.setdefault("trades", [])
    symbol = c.get("symbol") or "XAUUSD"
    if c.get("last_bar_ms") is None:
        # First run: start from the newest closed bar. Do not use old bars.
        c["last_bar_ms"] = bars[-1][0] if bars else now_ms
        return

    def open_position(side, raw_price, stop, target, bar):
        equity = float(c.get("cash", 0.0))
        room = min(equity * per_trade / 100.0, equity - 0.01)
        if room < min_notional:
            return False
        entry_fee = room * fee_rate
        if side == "long":
            fill = raw_price * (1.0 + side_cost)
            qty = (room - entry_fee) / fill
            entry_spread = qty * (fill - raw_price)
            label, side_word = "OPEN LONG", "BUY"
        else:
            fill = raw_price * (1.0 - side_cost)
            qty = room / fill
            entry_spread = qty * (raw_price - fill)
            label, side_word = "OPEN SHORT", "SELL"
        c["cash"] = float(c.get("cash", 0.0)) - room
        positions[symbol] = {
            "side": side, "qty": qty, "entry_price": fill, "cost": room,
            "entry_fee": entry_fee, "entry_spread": entry_spread,
            "entry_ms": bar[0], "entry_bar_ms": bar[0], "bars_held": 0,
            "stop": stop, "target": target, "platform": "mt5",
        }
        c["fees_paid"] = float(c.get("fees_paid") or 0.0) + entry_fee
        c["costs_paid"] = float(c.get("costs_paid") or 0.0) + entry_spread
        trades.append({"time": utc_now_iso(bar[0]), "symbol": symbol, "side": side_word,
                       "label": label, "qty": qty, "price": fill, "quote": room,
                       "fee": entry_fee, "finance": 0.0, "spread_slippage": entry_spread,
                       "pnl": None, "reason": "momentum candle open"})
        del trades[:-300]
        return True

    def close_position(reason, raw_price, bar):
        pos = positions.pop(symbol)
        qty = float(pos["qty"])
        entry = float(pos["entry_price"])
        if pos.get("side") == "short":
            fill = raw_price * (1.0 + side_cost)
            fee = qty * fill * fee_rate
            spread = qty * (fill - raw_price)
            days = max(0.0, (bar[1] - int(pos.get("entry_ms") or bar[1])) / 86_400_000.0)
            finance = qty * entry * finance_rate * days
            pnl = qty * (entry - fill) - float(pos.get("entry_fee") or 0.0) - fee - finance
            c["cash"] = float(c.get("cash", 0.0)) + float(pos["cost"]) + pnl
            side_word, label = "BUY", "COVER SHORT"
        else:
            fill = raw_price * (1.0 - side_cost)
            fee = qty * fill * fee_rate
            finance = 0.0
            spread = qty * (raw_price - fill)
            proceeds = qty * fill - fee
            pnl = proceeds - float(pos["cost"])
            c["cash"] = float(c.get("cash", 0.0)) + proceeds
            side_word, label = "SELL", "CLOSE LONG"
        c["realized_pnl"] = float(c.get("realized_pnl") or 0.0) + pnl
        c["closed_trades"] = int(c.get("closed_trades") or 0) + 1
        if pnl > 0:
            c["wins"] = int(c.get("wins") or 0) + 1
        c["fees_paid"] = float(c.get("fees_paid") or 0.0) + fee
        c["costs_paid"] = float(c.get("costs_paid") or 0.0) + spread + finance
        trades.append({"time": utc_now_iso(bar[1]), "symbol": symbol, "side": side_word,
                       "label": label, "qty": qty, "price": fill, "quote": qty * fill,
                       "fee": fee, "finance": finance, "spread_slippage": spread,
                       "pnl": pnl, "reason": reason})
        del trades[:-300]
        c["last_exit_bar_ms"] = bar[0]

    def momentum_signal(bar):
        _, _, o, h, l, cl = bar
        rng = h - l
        if rng < RIZKI_MIN_RANGE:
            return None
        body = abs(cl - o)
        if body < RIZKI_MIN_BODY_FRAC * rng:
            return None
        upper_wick = h - max(o, cl)
        lower_wick = min(o, cl) - l
        if upper_wick > RIZKI_MAX_WICK_FRAC * rng or lower_wick > RIZKI_MAX_WICK_FRAC * rng:
            return None
        if cl > o:
            return "long"
        if cl < o:
            return "short"
        return None

    last_bar_ms = int(c.get("last_bar_ms") or 0)
    for bar in bars:
        if bar[0] <= last_bar_ms:
            continue
        pending = c.get("pending")
        # 1) Enter at the open of the bar after the signal candle.
        if pending and symbol not in positions:
            last_exit = c.get("last_exit_bar_ms")
            cooling = last_exit is not None and bar[0] - int(last_exit) < (RIZKI_COOLDOWN_BARS + 1) * bar_ms
            if not cooling:
                entry = bar[2]
                if pending["side"] == "long" and entry > pending["low"]:
                    risk = entry - pending["low"]
                    open_position("long", entry, pending["low"], entry + RIZKI_TARGET_R * risk, bar)
                elif pending["side"] == "short" and entry < pending["high"]:
                    risk = pending["high"] - entry
                    open_position("short", entry, pending["high"], entry - RIZKI_TARGET_R * risk, bar)
        c["pending"] = None
        # 2) Manage an open position on this closed bar. Stop is checked first.
        pos = positions.get(symbol)
        if pos:
            pos["bars_held"] = int(pos.get("bars_held") or 0) + 1
            _, _, _, h, l, cl = bar
            if pos["side"] == "long":
                if l <= pos["stop"]:
                    close_position("stop loss", pos["stop"], bar)
                elif h >= pos["target"]:
                    close_position("take profit", pos["target"], bar)
                elif pos["bars_held"] >= RIZKI_TIME_BARS:
                    close_position("time exit", cl, bar)
            else:
                if h >= pos["stop"]:
                    close_position("stop loss", pos["stop"], bar)
                elif l <= pos["target"]:
                    close_position("take profit", pos["target"], bar)
                elif pos["bars_held"] >= RIZKI_TIME_BARS:
                    close_position("time exit", cl, bar)
        # 3) A momentum candle at the close becomes a signal for the next bar.
        if symbol not in positions:
            side = momentum_signal(bar)
            if side:
                c["pending"] = {"side": side, "low": bar[4], "high": bar[3], "bar_ms": bar[0]}
        last_bar_ms = bar[0]
    c["last_bar_ms"] = last_bar_ms


def update_shadow(data, analysis, cfg, now_ms=None, feeds=None):
    """Run one paper-only shadow step. Saves shadow.json."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    feeds = feeds or {}
    start_balance = float(data.get("starting_balance") or cfg["starting_balance"])
    rows = {}
    for row in analysis or []:
        if row.get("price") is None or row.get("error"):
            continue
        if int(row.get("candles") or 0) < 201:
            continue
        rows[row["symbol"]] = row

    side_cost, finance_rate, binance_fee, mt5_fee = _cost_values(cfg)
    per_trade = float(cfg["per_trade_pct"])
    max_expo = float(cfg["max_exposure_pct"])
    max_pos = int(cfg["max_positions"])
    stop_pct = float(cfg["stop_loss_pct"]) / 100.0
    take_pct = float(cfg["take_profit_pct"]) / 100.0
    min_notional = float(cfg["min_notional"])
    interval = (cfg.get("mt5") or {}).get("timeframe", cfg.get("interval", "1h")) or "1h"
    cooldown_ms = int(cfg["cooldown_bars"]) * INTERVAL_MS.get(interval, 3_600_000)

    for spec in CANDIDATES:
        if spec.get("feed"):
            c = data.setdefault("candidates", {}).setdefault(spec["id"], _new_candidate(spec, start_balance))
            if feeds.get(spec["feed"]) is not None:
                _update_rizki(c, cfg, feeds[spec["feed"]], now_ms)
            continue
        if not rows:
            continue
        c = data.setdefault("candidates", {}).setdefault(spec["id"], _new_candidate(spec, start_balance))
        positions = c.setdefault("positions", {})
        trades = c.setdefault("trades", [])
        last_exit = c.setdefault("last_exit_ms", {})
        ordered = list(rows)
        prices = {s: float(rows[s]["price"]) for s in rows}

        def fee_rate(row):
            return mt5_fee if row.get("platform") == "mt5" else binance_fee

        def pos_value(pos, price):
            if pos.get("side") == "short":
                return pos["cost"] + pos["qty"] * (pos["entry_price"] - price) - pos.get("entry_fee", 0.0)
            return pos["qty"] * price

        # 1) Exits first: stop loss, take profit, or exit rule.
        for symbol in list(positions):
            pos = positions[symbol]
            row = rows.get(symbol)
            if not row:
                continue
            price = float(row["price"])
            entry = float(pos["entry_price"])
            if pos.get("side") == "short":
                stop = entry * (1.0 + stop_pct)
                take = entry * (1.0 - take_pct)
                if price >= stop:
                    reason = "stop loss"
                elif price <= take:
                    reason = "take profit"
                elif _condition(spec["exit"], row):
                    reason = "exit rule"
                else:
                    reason = None
            else:
                stop = entry * (1.0 - stop_pct)
                take = entry * (1.0 + take_pct)
                if price <= stop:
                    reason = "stop loss"
                elif price >= take:
                    reason = "take profit"
                elif _condition(spec["exit"], row):
                    reason = "exit rule"
                else:
                    reason = None
            if not reason:
                continue
            qty = float(pos["qty"])
            if pos.get("side") == "short":
                fill = price * (1.0 + side_cost)
                fee = qty * fill * fee_rate(row)
                days = max(0.0, (now_ms - int(pos.get("entry_ms") or now_ms)) / 86_400_000.0)
                finance = qty * entry * finance_rate * days
                spread = qty * (fill - price)
                pnl = qty * (entry - fill) - float(pos.get("entry_fee") or 0.0) - fee - finance
                c["cash"] = float(c["cash"]) + float(pos["cost"]) + pnl
                side_word, label = "BUY", "COVER SHORT"
            else:
                fill = price * (1.0 - side_cost)
                fee = qty * fill * fee_rate(row)
                finance = 0.0
                spread = qty * (price - fill)
                proceeds = qty * fill - fee
                pnl = proceeds - float(pos["cost"])
                c["cash"] = float(c["cash"]) + proceeds
                side_word, label = "SELL", "CLOSE LONG"
            c["realized_pnl"] = float(c.get("realized_pnl") or 0.0) + pnl
            c["closed_trades"] = int(c.get("closed_trades") or 0) + 1
            if pnl > 0:
                c["wins"] = int(c.get("wins") or 0) + 1
            c["fees_paid"] = float(c.get("fees_paid") or 0.0) + fee
            c["costs_paid"] = float(c.get("costs_paid") or 0.0) + spread + finance
            trades.append({"time": utc_now_iso(now_ms), "symbol": symbol, "side": side_word,
                           "label": label, "qty": qty, "price": fill, "quote": qty * fill,
                           "fee": fee, "finance": finance, "spread_slippage": spread,
                           "pnl": pnl, "reason": reason})
            del trades[:-300]
            del positions[symbol]
            last_exit[symbol] = now_ms

        # 2) New entries.
        for symbol in ordered:
            if symbol in positions:
                continue
            row = rows[symbol]
            if not _condition(spec["entry"], row):
                continue
            if now_ms - int(last_exit.get(symbol, 0)) < cooldown_ms:
                continue
            if len(positions) >= max_pos:
                continue
            price = float(row["price"])
            equity = float(c["cash"]) + sum(pos_value(p, prices.get(s, p["entry_price"]))
                                            for s, p in positions.items())
            exposure = sum(float(p["qty"]) * prices.get(s, p["entry_price"])
                           for s, p in positions.items())
            room = min(equity * per_trade / 100.0, equity * max_expo / 100.0 - exposure,
                       float(c["cash"]) - 0.01)
            if room < min_notional:
                continue
            entry_fee = room * fee_rate(row)
            if spec["side"] == "short":
                fill = price * (1.0 - side_cost)
                qty = room / fill
                entry_spread = qty * (price - fill)
                side_word, label = "SELL", "OPEN SHORT"
            else:
                fill = price * (1.0 + side_cost)
                qty = (room - entry_fee) / fill
                entry_spread = qty * (fill - price)
                side_word, label = "BUY", "OPEN LONG"
            c["cash"] = float(c["cash"]) - room
            positions[symbol] = {"side": spec["side"], "qty": qty, "entry_price": fill,
                                 "cost": room, "entry_fee": entry_fee,
                                 "entry_spread": entry_spread, "entry_ms": now_ms,
                                 "platform": row.get("platform")}
            c["fees_paid"] = float(c.get("fees_paid") or 0.0) + entry_fee
            c["costs_paid"] = float(c.get("costs_paid") or 0.0) + entry_spread
            trades.append({"time": utc_now_iso(now_ms), "symbol": symbol, "side": side_word,
                           "label": label, "qty": qty, "price": fill, "quote": room,
                           "fee": entry_fee, "finance": 0.0, "spread_slippage": entry_spread,
                           "pnl": None, "reason": "entry rule: " + spec["name"]})
            del trades[:-300]

    data["updated_at"] = utc_now_iso(now_ms)
    save_shadow(data)
    return data


def shadow_snapshot(shadow, analysis):
    """Small summary for the page. Returns None when no shadow test exists."""
    if not shadow:
        return None
    prices = {r["symbol"]: float(r["price"]) for r in (analysis or []) if r.get("price")}
    start_bal = float(shadow.get("starting_balance") or 0.0)
    out = []
    for spec in CANDIDATES:
        c = (shadow.get("candidates") or {}).get(spec["id"]) or {}
        positions = c.get("positions") or {}
        open_pnl = 0.0
        for symbol, pos in positions.items():
            price = prices.get(symbol, float(pos["entry_price"]))
            if pos.get("side") == "short":
                value = pos["cost"] + pos["qty"] * (pos["entry_price"] - price) - float(pos.get("entry_fee") or 0.0)
                open_pnl += value - pos["cost"]
            else:
                open_pnl += pos["qty"] * price - pos["cost"]
        realized = float(c.get("realized_pnl") or 0.0)
        total = realized + open_pnl
        closed = int(c.get("closed_trades") or 0)
        wins = int(c.get("wins") or 0)
        out.append({
            "id": spec["id"], "name": spec["name"], "rule": spec["rule"], "side": spec["side"],
            "return_pct": total / start_bal * 100.0 if start_bal else 0.0,
            "closed_trades": closed, "wins": wins,
            "win_rate": wins / closed * 100.0 if closed else 0.0,
            "open_positions": len(positions),
            "fees_paid": float(c.get("fees_paid") or 0.0),
            "costs_paid": float(c.get("costs_paid") or 0.0),
        })
    return {"started_at": shadow.get("started_at"), "starting_balance": start_bal,
            "candidates": out}
