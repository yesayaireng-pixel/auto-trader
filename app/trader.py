"""Automatic trader on Binance spot and MetaTrader 5. Paper mode by default.

Rules:
- Buy when EMA9 crosses above EMA21 and EMA21 is above EMA50.
- Sell when EMA9 crosses below EMA21, RSI(14) is below 45, stop loss, or take profit.
- After a sell, wait (cooldown) before buying the same coin again.
- Limits: 5% of equity per trade, 4 positions max, 20% total exposure max.
"""
import atexit
import hashlib
import hmac
import json
import os
import queue
import subprocess
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests

from forward import load_forward, rules_match, save_forward
from shadow import FEED_SYMBOLS, load_shadow, needed_feeds, shadow_snapshot, start_shadow, update_shadow

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
CONFIG_PATH = ROOT / "config.json"
ENV_PATH = ROOT / ".env"
BACKTEST_PATH = DATA_DIR / "backtest.json"
GATE_ACK_PATH = DATA_DIR / "gate_ack.json"
BINANCE_BASE = "https://api.binance.com"
BINANCE_DATA_BASE = "https://data-api.binance.vision"
BRIDGE_PATH = ROOT / "mt5_bridge.py"

INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}

DEFAULTS = {
    "mode": "paper",
    "symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"],
    "interval": "1h",
    "cycle_seconds": 60,
    "starting_balance": 1000,
    "per_trade_pct": 5,
    "max_exposure_pct": 20,
    "max_positions": 4,
    "stop_loss_pct": 2,
    "take_profit_pct": 4,
    "cooldown_bars": 5,
    "fee_pct": 0.1,
    "min_notional": 10,
    "costs": {"spread_pct": 0.02, "slippage_pct": 0.01, "short_finance_pct_per_day": 0.01},
    "health": {"price_stale_seconds": 300, "candle_stale_factor": 2.5},
    "backtest": {"interval": "1h", "days": 30},
    "mt5": {
        "enabled": True,
        "symbols": ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"],
        "timeframe": "1h",
        "backtest_days": 3200,
        "fee_pct": 0.02,
        "python": "py -3.14",
        "marks": True,
        "marks_file": "",
    },
}


def utc_now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def load_env():
    env = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    if CONFIG_PATH.exists():
        user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        for key, value in user.items():
            if key in ("backtest", "mt5", "costs", "health") and isinstance(value, dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
    return cfg


def cost_settings(cfg):
    costs = cfg.get("costs") or {}
    return {
        "spread_pct": float(costs.get("spread_pct", 0.0)),
        "slippage_pct": float(costs.get("slippage_pct", 0.0)),
        "short_finance_pct_per_day": float(costs.get("short_finance_pct_per_day", 0.0)),
    }


def state_path(mode):
    return DATA_DIR / ("state_%s.json" % mode)


def load_gate_ack():
    if not GATE_ACK_PATH.exists():
        return None
    try:
        return json.loads(GATE_ACK_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_gate_ack(data):
    tmp = GATE_ACK_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(GATE_ACK_PATH)


# ---------------------------------------------------------------- indicators

def ema(values, period):
    k = 2.0 / (period + 1)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(float(v) * k + out[-1] * (1.0 - k))
    return out


def rsi(values, period=14):
    n = len(values)
    out = [50.0] * n
    if n < period + 1:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = values[i] - values[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_gain = gains / period
    avg_loss = losses / period
    out[period] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    for i in range(period + 1, n):
        d = values[i] - values[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(d, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0.0)) / period
        out[i] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return out


def compute_indicators(closes):
    return ema(closes, 9), ema(closes, 21), ema(closes, 50), rsi(closes, 14)


def signal_at(closes, e9, e21, e50, r, i):
    """Return (signal, reason). signal is BUY, SELL or HOLD. Shared by live and backtest."""
    if i < 60:
        return "HOLD", "warming up"
    cross_up = e9[i - 1] <= e21[i - 1] and e9[i] > e21[i]
    cross_dn = e9[i - 1] >= e21[i - 1] and e9[i] < e21[i]
    if cross_up and e21[i] > e50[i]:
        return "BUY", "EMA9 crossed above EMA21 and EMA21 is above EMA50"
    if cross_dn:
        return "SELL", "EMA9 crossed below EMA21"
    if r[i] < 45:
        return "SELL", "RSI %.0f is below 45" % r[i]
    trend = "up" if e9[i] > e21[i] else "down"
    return "HOLD", "no signal, short trend is %s" % trend


def analyze_closes(closes):
    e9, e21, e50, r = compute_indicators(closes)
    e200 = ema(closes, 200)
    i = len(closes) - 1
    signal, reason = signal_at(closes, e9, e21, e50, r, i)
    return {
        "signal": signal, "reason": reason, "rsi": round(r[i], 1),
        "ema9": e9[i], "ema21": e21[i], "ema50": e50[i], "ema200": e200[i],
        "candles": len(closes),
    }


# ---------------------------------------------------------------- public data

class BinancePublic:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "auto-trader/1.0"})
        self.base = BINANCE_DATA_BASE

    def _get(self, path, params=None):
        """GET with two short retries for temporary network or Binance errors."""
        last = None
        for attempt in range(3):
            try:
                r = self.session.get(self.base + path, params=params, timeout=15)
                if r.status_code in (418, 429) or r.status_code >= 500:
                    last = RuntimeError("Binance HTTP %d: %s" % (r.status_code, r.text[:160]))
                elif r.status_code >= 400:
                    raise RuntimeError("Binance HTTP %d: %s" % (r.status_code, r.text[:160]))
                else:
                    return r.json()
            except (requests.RequestException, ValueError) as exc:
                last = exc
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
        raise last if isinstance(last, Exception) else RuntimeError("Binance request failed")

    def klines(self, symbol, interval, limit=200, start_time=None):
        params = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_time is not None:
            params["startTime"] = int(start_time)
        return self._get("/api/v3/klines", params)

    def prices(self, symbols):
        rows = self._get("/api/v3/ticker/price")
        wanted = set(symbols)
        return {row["symbol"]: float(row["price"]) for row in rows if row["symbol"] in wanted}


def closed_closes(klines, now_ms=None):
    now_ms = now_ms or int(time.time() * 1000)
    return [float(k[4]) for k in klines if int(k[6]) < now_ms]


# ---------------------------------------------------------------- live broker

class LiveBroker:
    """Binance spot market orders. Needs API keys with spot trading enabled."""

    def __init__(self, key, secret, fee_pct):
        self.key = key
        self.secret = secret
        self.fee_pct = fee_pct
        self.session = requests.Session()
        self.session.headers.update({"X-MBX-APIKEY": key})
        self.lot_steps = {}

    def _signed(self, method, path, params):
        params = dict(params)
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 5000
        query = urlencode(params)
        signature = hmac.new(self.secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        r = self.session.request(method, BINANCE_BASE + path, params=query + "&signature=" + signature, timeout=15)
        if r.status_code >= 400:
            raise RuntimeError("Binance order failed: %s %s" % (r.status_code, r.text[:300]))
        return r.json()

    def _step(self, symbol):
        if symbol not in self.lot_steps:
            r = self.session.get(BINANCE_BASE + "/api/v3/exchangeInfo", params={"symbol": symbol}, timeout=15)
            r.raise_for_status()
            step = 0.00000001
            for flt in r.json()["symbols"][0]["filters"]:
                if flt["filterType"] == "LOT_SIZE":
                    step = float(flt["stepSize"])
            self.lot_steps[symbol] = step
        return self.lot_steps[symbol]

    def _check_symbol(self, symbol):
        # MT5 ORDERS BLOCKED IN CODE: only Binance USDT spot pairs can reach an order.
        if not str(symbol).endswith("USDT"):
            raise RuntimeError("MT5 ORDERS BLOCKED: live broker only trades Binance USDT spot pairs")

    def buy(self, symbol, quote_amount):
        self._check_symbol(symbol)
        data = self._signed("POST", "/api/v3/order", {
            "symbol": symbol, "side": "BUY", "type": "MARKET",
            "quoteOrderQty": "%.2f" % quote_amount,
        })
        qty = float(data["executedQty"])
        quote = float(data["cummulativeQuoteQty"])
        if qty <= 0 or quote <= 0:
            raise RuntimeError("Binance buy filled nothing")
        return qty, quote / qty, quote * self.fee_pct / 100.0

    def sell(self, symbol, qty):
        self._check_symbol(symbol)
        step = self._step(symbol)
        qty = round(float(qty) // step * step, 8)
        if qty <= 0:
            raise RuntimeError("Quantity too small to sell")
        data = self._signed("POST", "/api/v3/order", {
            "symbol": symbol, "side": "SELL", "type": "MARKET",
            "quantity": ("%.8f" % qty).rstrip("0").rstrip("."),
        })
        filled = float(data["executedQty"])
        quote = float(data["cummulativeQuoteQty"])
        if filled <= 0:
            raise RuntimeError("Binance sell filled nothing")
        return filled, quote / filled, quote * self.fee_pct / 100.0


# ---------------------------------------------------------------- MT5 data

class Mt5Bridge:
    """MetaTrader 5 data through a helper process on the Python that has the
    MetaTrader5 package (for example `py -3.14`).

    MT5 ORDERS BLOCKED IN CODE. Only the read-only commands in
    READ_ONLY_COMMANDS can be sent. No MT5 order method exists."""

    READ_ONLY_COMMANDS = {"status", "prices", "candles", "symbols", "write_marks"}

    def __init__(self, python_cmd="py -3.14"):
        self.cmd = (python_cmd or "py -3.14").split() + [str(BRIDGE_PATH)]
        self._lock = threading.Lock()
        self._proc = None
        self._queue = None
        atexit.register(self.close)

    def close(self):
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass

    def _start(self):
        self.close()
        try:
            proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=None, text=True, encoding="utf-8", bufsize=1)
        except Exception as exc:
            raise RuntimeError("cannot start MT5 helper (%s): %s" % (" ".join(self.cmd), exc))
        lines = queue.Queue()

        def read_loop():
            try:
                for line in proc.stdout:
                    line = line.strip()
                    if line:
                        lines.put(line)
            except Exception:
                pass
            lines.put(None)

        threading.Thread(target=read_loop, daemon=True).start()
        self._proc = proc
        self._queue = lines

    def call(self, payload, timeout=30):
        cmd = str((payload or {}).get("cmd") or "").lower()
        if cmd not in self.READ_ONLY_COMMANDS:
            raise RuntimeError("MT5 ORDERS BLOCKED: bridge is read-only (command: %s)" % (cmd or "?"))
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
            except Exception as exc:
                self.close()
                raise RuntimeError("MT5 helper write failed: %s" % exc)
            try:
                line = self._queue.get(timeout=timeout)
            except queue.Empty:
                self.close()
                raise RuntimeError("MT5 helper did not answer in %d s" % timeout)
            if line is None:
                self.close()
                raise RuntimeError("MT5 helper stopped")
            resp = json.loads(line)
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error") or "MT5 error")
            return resp.get("data")

    def status(self):
        return self.call({"cmd": "status"})

    def prices(self, symbols):
        return self.call({"cmd": "prices", "symbols": list(symbols)})

    def candles(self, symbol, interval, count=260, start=None, offset=None):
        payload = {"cmd": "candles", "symbol": symbol, "interval": interval, "count": int(count)}
        if start is not None:
            payload["start"] = int(start)
        if offset is not None:
            payload["offset"] = int(offset)
        return self.call(payload)

    def write_marks(self, rows, path=""):
        return self.call({"cmd": "write_marks", "rows": rows, "path": path})


# ---------------------------------------------------------------- engine

class Engine:
    def __init__(self):
        self.cfg = load_config()
        self.lock = threading.RLock()
        self.logs = deque(maxlen=300)
        self.public = BinancePublic()
        mt5cfg = self.cfg.get("mt5") or {}
        self.mt5 = Mt5Bridge(mt5cfg.get("python")) if mt5cfg.get("enabled") else None
        self.markets = self._build_markets()
        self.symbols = list(self.markets)
        self.mt5_status = {
            "enabled": self.mt5 is not None, "connected": False, "error": None, "account": None,
        }
        self.marks_info = None
        self.live = None
        self.live_ready = False
        self.live_confirmed = False
        self._setup_live()
        live_forced_paper = self.cfg.get("mode") == "live"
        if live_forced_paper:
            self.cfg["mode"] = "paper"
        self.state = self._load_state()
        self.forward = load_forward()
        self._ensure_forward_ledger()
        self.shadow = load_shadow()
        self.shadow_feed_error = None
        self.shadow_feed_health = {
            "feed": "xauusd_5m", "symbol": "XAUUSD", "interval": "5m",
            "status": "not checked", "last_ok_ms": None,
            "last_error": None, "last_error_ms": None, "rows": 0,
        }
        self.gate_ack = load_gate_ack()
        self.health = {
            "binance": {"last_ok_ms": None, "last_error": None, "last_error_ms": None, "current_error": None},
            "mt5": {"last_ok_ms": None, "last_error": None, "last_error_ms": None, "current_error": None},
        }
        self.analysis = {}
        self.last_cycle = None
        self.last_error = None
        self.stop_event = threading.Event()
        if live_forced_paper:
            self.log("Live mode needs typed confirmation. Started in paper mode.")

    def _build_markets(self):
        markets = {}
        for symbol in self.cfg["symbols"]:
            markets[symbol] = {"platform": "binance", "interval": self.cfg["interval"]}
        mt5cfg = self.cfg.get("mt5") or {}
        if mt5cfg.get("enabled") and self.mt5:
            for symbol in mt5cfg.get("symbols", []):
                if symbol in markets:
                    self.log("WARNING: symbol %s is on both platforms, MT5 copy skipped" % symbol)
                    continue
                markets[symbol] = {"platform": "mt5", "interval": mt5cfg.get("timeframe", "1h")}
        return markets

    def _setup_live(self):
        env = load_env()
        key = os.environ.get("BINANCE_API_KEY") or env.get("BINANCE_API_KEY", "")
        secret = os.environ.get("BINANCE_API_SECRET") or env.get("BINANCE_API_SECRET", "")
        if key and secret:
            self.live = LiveBroker(key, secret, self.cfg["fee_pct"])
            self.live_ready = True

    def log(self, message):
        line = "%s  %s" % (utc_now_iso(), message)
        self.logs.append(line)
        print(line, flush=True)

    def _new_state(self):
        balance = float(self.cfg["starting_balance"])
        return {
            "cash": balance,
            "starting_balance": balance,
            "positions": {},
            "trades": [],
            "last_exit_ms": {},
            "paused": False,
            "created_at": utc_now_iso(),
        }

    def _load_state(self):
        path = state_path(self.cfg["mode"])
        if path.exists():
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
                for key, value in self._new_state().items():
                    state.setdefault(key, value)
                return state
            except Exception:
                pass
        return self._new_state()

    def save_state(self):
        path = state_path(self.cfg["mode"])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _ensure_forward_ledger(self):
        """Give the forward test its own cash, positions and full trade list.

        Old files stored forward trades inside the shared paper state. Move any
        such items out once, and never touch the locked forward settings.
        """
        f = self.forward
        if not f:
            return
        if all(k in f for k in ("cash", "positions", "trades", "last_exit_ms")):
            return
        start_bal = float(f.get("starting_balance") or self.cfg.get("starting_balance") or 0.0)
        fpos = {s: p for s, p in (self.state.get("positions") or {}).items() if p.get("forward")}
        ftrades = [t for t in (self.state.get("trades") or []) if t.get("forward")]
        open_cost = sum(float(p.get("cost") or 0.0) for p in fpos.values())
        closed_pnl = sum(float(t.get("pnl") or 0.0) for t in ftrades if t.get("pnl") is not None)
        f["cash"] = start_bal + closed_pnl - open_cost
        f["positions"] = fpos
        f["trades"] = ftrades
        f["last_exit_ms"] = {}
        if fpos:
            self.state["positions"] = {s: p for s, p in self.state["positions"].items()
                                       if not p.get("forward")}
            self.state["cash"] = float(self.state.get("cash") or 0.0) + open_cost
        if ftrades:
            self.state["trades"] = [t for t in self.state["trades"] if not t.get("forward")]
        if fpos or ftrades:
            self.save_state()
        save_forward(f)

    def reset_paper(self):
        if self.cfg["mode"] != "paper":
            raise RuntimeError("Reset is only allowed in paper mode")
        with self.lock:
            was_paused = bool(self.state.get("paused"))
            self.state = self._new_state()
            self.state["paused"] = was_paused
            self.save_state()
            self.log("Paper account reset to %.2f USD" % self.state["starting_balance"])

    def restart_shadow(self):
        """Start fresh shadow paper accounts only. Does not change main or forward data."""
        with self.lock:
            self.shadow = start_shadow(self.cfg)
            self.log("Shadow paper test restarted with fresh %.2f USD accounts" %
                     float(self.cfg["starting_balance"]))
        return self.shadow

    # ------------------------------------------------------------ safety

    LIVE_CONFIRM_PHRASE = "ENABLE LIVE TRADING"
    GATE_MIN_DAYS = 180
    GATE_MIN_CLOSED_TRADES = 30
    GATE_MIN_SAMPLE_DAYS = 7
    GATE_MIN_SAMPLE_TRADES = 5

    def _is_mt5(self, symbol):
        return (self.markets.get(symbol) or {}).get("platform") == "mt5"

    def _live_active(self):
        return (self.cfg.get("mode") == "live" and self.live_ready
                and bool(self.live_confirmed))

    def _guard_live_order(self, symbol):
        """Single gate for every real order. MT5 ORDERS BLOCKED IN CODE.

        MT5 is data only. No MT5 trade path exists in this engine or in
        mt5_bridge.py. Real orders can only go to Binance USDT spot pairs.
        """
        if self._is_mt5(symbol):
            raise RuntimeError("MT5 ORDERS BLOCKED: MT5 is data only and cannot place orders")
        if not str(symbol).endswith("USDT"):
            raise RuntimeError("MT5 ORDERS BLOCKED: real orders allow Binance USDT spot pairs only")

    def _switch_mode(self, mode):
        """Save the current account, then load the state file for the new mode."""
        self.save_state()
        self.cfg["mode"] = mode
        self.state = self._load_state()

    def _gate_cost_signature(self):
        cfg = self.cfg
        return {
            "costs": cost_settings(cfg),
            "fee_pct": float(cfg["fee_pct"]),
            "mt5_fee_pct": float((cfg.get("mt5") or {}).get("fee_pct", cfg["fee_pct"])),
        }

    def _gate_ack_valid(self):
        ack = self.gate_ack
        if not ack:
            return None
        sig = self._gate_cost_signature()
        try:
            same = (ack.get("costs") == sig["costs"]
                    and float(ack.get("fee_pct")) == sig["fee_pct"]
                    and float(ack.get("mt5_fee_pct")) == sig["mt5_fee_pct"])
        except (TypeError, ValueError):
            same = False
        return ack if same else None

    def ack_broker_costs(self):
        """Mark the manual broker cost check done for the current cost settings."""
        with self.lock:
            self.gate_ack = {"checked_at": utc_now_iso(), **self._gate_cost_signature()}
            save_gate_ack(self.gate_ack)
            self.log("Broker cost check marked done for the live promotion gate")
        return True

    def _live_gate_from(self, forward, health):
        """Every forward checklist item plus rules, sample, health and broker check must pass."""
        checks = []
        has = bool(forward)
        f = forward or {}
        checklist = f.get("checklist") or []
        auto = [c for c in checklist if c.get("pass") is not None]
        if auto:
            keys = ["days", "closed_trades", "return", "beats_buy_hold", "max_drawdown"]
            for idx, item in enumerate(auto):
                checks.append({
                    "key": keys[idx] if idx < len(keys) else "check_%d" % idx,
                    "text": item.get("text", "Forward checklist item"),
                    "pass": bool(item.get("pass")),
                    "note": item.get("note") or "",
                })
        else:
            fallback = [
                ("days", "At least 6 months (180 days) of forward results"),
                ("closed_trades", "At least 30 closed forward trades"),
                ("return", "Rule return is positive after fees and costs"),
                ("beats_buy_hold", "Rule return beats buy and hold over the same time"),
                ("max_drawdown", "Max drop stays 10% or less"),
            ]
            for key, text in fallback:
                checks.append({"key": key, "text": text, "pass": False, "note": "No forward test yet"})

        days = float(f.get("days") or 0.0) if has else 0.0
        closed = int(f.get("closed_trades") or 0) if has else 0
        sample_ok = (has and days >= self.GATE_MIN_SAMPLE_DAYS
                     and closed >= self.GATE_MIN_SAMPLE_TRADES)
        sample_note = (("%d closed trades, %.0f day%s" % (
            closed, days, "" if int(days) == 1 else "s")) if has else "No forward test yet")
        checks.append({
            "key": "min_sample",
            "text": "Small minimum sample: at least %d closed trades and %d days" % (
                self.GATE_MIN_SAMPLE_TRADES, self.GATE_MIN_SAMPLE_DAYS),
            "pass": sample_ok,
            "note": sample_note,
        })

        rules_ok = has and bool(f.get("rules_match"))
        checks.append({
            "key": "rules",
            "text": "Forward test still matches the locked rules",
            "pass": rules_ok,
            "note": "Locked rules match" if rules_ok else ("Rules changed after the lock" if has else "No forward test yet"),
        })

        sources = (health or {}).get("sources") or {}
        enabled = [src for src, item in sources.items() if item.get("enabled")]
        # A stale-candle warning is not a hard failure. It often means the
        # market is closed. Real errors, stale prices and missing data still
        # block the live gate.
        bad = ["%s: %s" % (item.get("name") or src, item.get("status"))
               for src, item in sources.items()
               if item.get("enabled") and item.get("status") not in ("ok", "warning")]
        health_ok = bool(enabled) and not bad
        if health_ok:
            health_note = "All enabled data sources are OK"
        elif not enabled:
            health_note = "Data health is not checked yet"
        else:
            health_note = "Not OK: " + ", ".join(bad)
        checks.append({
            "key": "data_health",
            "text": "Data health is OK for all enabled sources",
            "pass": health_ok,
            "note": health_note,
        })

        manual = next((c for c in checklist if c.get("pass") is None), None)
        ack = self._gate_ack_valid()
        if ack:
            broker_pass = True
            broker_note = "Marked done on %s" % (ack.get("checked_at") or "")
        else:
            broker_pass = False
            broker_note = ("Costs changed since the last check. Check again." if self.gate_ack
                           else "Compare these costs with your broker, then click Mark broker cost check done.")
        checks.append({
            "key": "broker_costs",
            "text": (manual.get("text") if manual else
                     "Profit stays positive with your broker's real spread and swap rates"),
            "pass": broker_pass,
            "note": broker_note,
        })
        passed = sum(1 for c in checks if c["pass"])
        return {"ok": passed == len(checks), "passed": passed, "total": len(checks), "checks": checks}

    def _live_gate(self):
        prices = {}
        for symbol, pos in self.state["positions"].items():
            row = self.analysis.get(symbol)
            prices[symbol] = row["price"] if row and row.get("price") else pos["entry_price"]
        analysis = [self.analysis[s] for s in self.symbols if s in self.analysis]
        all_prices = {row["symbol"]: row["price"] for row in analysis if row.get("price")}
        for symbol, pos in self.state["positions"].items():
            all_prices.setdefault(symbol, prices.get(symbol, pos["entry_price"]))
        for symbol, pos in ((self.forward or {}).get("positions") or {}).items():
            all_prices.setdefault(symbol, prices.get(symbol, pos["entry_price"]))
        return self._live_gate_from(self._forward_snapshot(all_prices), self._health_snapshot(analysis))

    def enable_live(self, confirm):
        if str(confirm) != self.LIVE_CONFIRM_PHRASE:
            raise RuntimeError("Typed confirmation does not match. Live mode stays off.")
        if not self.live_ready or self.live is None:
            raise RuntimeError("Binance API keys are missing. Add BINANCE_API_KEY and BINANCE_API_SECRET to app/.env, then restart the app. Live mode stays off.")
        with self.lock:
            gate = self._live_gate()
            if not gate["ok"]:
                failed = "; ".join("%s (%s)" % (c["text"], c["note"])
                                   for c in gate["checks"] if not c["pass"])
                raise RuntimeError("Live mode is blocked by the promotion gate. " + failed)
            self._switch_mode("live")
            self.live_confirmed = True
            self.log("LIVE MODE ON: Binance spot orders will use real money.")
        return True

    def disable_live(self):
        with self.lock:
            was_live = self.cfg.get("mode") == "live"
            if was_live:
                self._switch_mode("paper")
                self.log("Live mode off. Back to paper mode.")
            self.live_confirmed = False
        return True

    def kill_paper(self):
        if self._live_active():
            raise RuntimeError("Kill switch closes paper positions only. Turn off live mode first.")
        with self.lock:
            for symbol in list(self.state["positions"]):
                pos = self.state["positions"][symbol]
                row = self.analysis.get(symbol)
                price = row["price"] if row and row.get("price") else pos["entry_price"]
                if pos.get("side") == "short":
                    self._cover(symbol, price, "kill switch")
                else:
                    self._sell(symbol, price, "kill switch")
            self.state["paused"] = True
            self.save_state()
            self.log("KILL SWITCH: trading stopped and all paper positions closed")
        return True

    def resume_paper(self):
        with self.lock:
            self.state["paused"] = False
            self.save_state()
            self.log("Trading resumed in paper mode")
        return True

    # ------------------------------------------------------------ analysis

    def _klines(self, symbol, limit, start_time=None):
        market = self.markets[symbol]
        if market["platform"] == "mt5":
            return self.mt5.candles(symbol, market["interval"], limit, start_time)
        return self.public.klines(symbol, market["interval"], limit=limit, start_time=start_time)

    def _empty_row(self, symbol, price, error):
        market = self.markets[symbol]
        return {"symbol": symbol, "price": price, "platform": market["platform"],
                "signal": "HOLD", "reason": "data error" if error else "not enough candles yet",
                "rsi": None if error else 50.0, "ema9": None, "ema21": None, "ema50": None,
                "ema200": None, "candles": 0,
                "error": error, "last_candle_ms": None}

    def analyze_symbol(self, symbol, price):
        market = self.markets[symbol]
        try:
            klines = self._klines(symbol, 300)
            now_ms = int(time.time() * 1000)
            closed = [k for k in klines if int(k[6]) < now_ms]
            closes = [float(k[4]) for k in closed]
            last_candle_ms = int(closed[-1][6]) if closed else None
            if len(closes) < 61:
                row = self._empty_row(symbol, price, None)
                row["last_candle_ms"] = last_candle_ms
                return row
            res = analyze_closes(closes)
            res.update({"symbol": symbol, "price": price, "platform": market["platform"],
                        "error": None, "last_candle_ms": last_candle_ms})
            return res
        except Exception as exc:
            return self._empty_row(symbol, price, str(exc)[:160])

    # ------------------------------------------------------------ trading

    def _fee_rate(self, symbol):
        market = self.markets.get(symbol) or {}
        if market.get("platform") == "mt5":
            fee = (self.cfg.get("mt5") or {}).get("fee_pct", self.cfg["fee_pct"])
            return float(fee) / 100.0
        return float(self.cfg["fee_pct"]) / 100.0

    def _side_cost(self):
        costs = cost_settings(self.cfg)
        return (costs["spread_pct"] / 2.0 + costs["slippage_pct"]) / 100.0

    def _short_finance_rate(self):
        return cost_settings(self.cfg)["short_finance_pct_per_day"] / 100.0

    def _exposure(self, prices):
        return sum(pos["qty"] * prices.get(s, pos["entry_price"])
                   for s, pos in self.state["positions"].items())

    def _position_value(self, pos, price):
        if pos.get("side") == "short":
            return pos["cost"] + pos["qty"] * (pos["entry_price"] - price) - pos.get("entry_fee", 0.0)
        return pos["qty"] * price

    def _bracket(self, pos):
        """Return (stop price, take profit price) for a long or short position."""
        entry = pos["entry_price"]
        stop_pct = self.cfg["stop_loss_pct"] / 100.0
        take_pct = self.cfg["take_profit_pct"] / 100.0
        if pos.get("side") == "short":
            return entry * (1.0 + stop_pct), entry * (1.0 - take_pct)
        return entry * (1.0 - stop_pct), entry * (1.0 + take_pct)

    def _equity(self, prices):
        return self.state["cash"] + sum(
            self._position_value(pos, prices.get(s, pos["entry_price"]))
            for s, pos in self.state["positions"].items())

    def _buy(self, symbol, quote_amount, price, reason):
        if self._live_active():
            self._guard_live_order(symbol)
            qty, fill_price, fee = self.live.buy(symbol, quote_amount)
            spread_slip = 0.0
        else:
            fee = quote_amount * self._fee_rate(symbol)
            fill_price = price * (1.0 + self._side_cost())
            qty = (quote_amount - fee) / fill_price
            spread_slip = qty * (fill_price - price)
        self.state["cash"] -= quote_amount
        self.state["positions"][symbol] = {
            "qty": qty, "entry_price": fill_price, "cost": quote_amount, "side": "long",
            "entry_time": utc_now_iso(), "entry_ms": int(time.time() * 1000),
            "platform": self.markets[symbol]["platform"],
        }
        self._add_trade(symbol, "BUY", qty, fill_price, quote_amount, fee, None, reason,
                        spread_slippage=spread_slip)
        self.log("BUY  %s  %.6f @ %.4f  (%.2f USD)  %s" % (symbol, qty, fill_price, quote_amount, reason))

    def _sell(self, symbol, price, reason):
        pos = self.state["positions"].get(symbol)
        if not pos:
            return
        qty = pos["qty"]
        if self._live_active():
            self._guard_live_order(symbol)
            qty, fill_price, fee = self.live.sell(symbol, qty)
            spread_slip = 0.0
        else:
            fill_price = price * (1.0 - self._side_cost())
            fee = qty * fill_price * self._fee_rate(symbol)
            spread_slip = qty * (price - fill_price)
        proceeds = qty * fill_price - fee
        pnl = proceeds - pos["cost"]
        self.state["cash"] += proceeds
        del self.state["positions"][symbol]
        self.state["last_exit_ms"][symbol] = int(time.time() * 1000)
        self._add_trade(symbol, "SELL", qty, fill_price, proceeds, fee, pnl, reason,
                        spread_slippage=spread_slip)
        self.log("SELL %s  %.6f @ %.4f  P&L %+.2f USD  %s" % (symbol, qty, fill_price, pnl, reason))

    def _open_short(self, symbol, quote_amount, price, reason):
        if self._live_active():
            self._guard_live_order(symbol)
            raise RuntimeError("short trades are paper only")
        fee = quote_amount * self._fee_rate(symbol)
        fill_price = price * (1.0 - self._side_cost())
        qty = quote_amount / fill_price
        spread_slip = qty * (price - fill_price)
        self.state["cash"] -= quote_amount
        self.state["positions"][symbol] = {
            "qty": qty, "entry_price": fill_price, "cost": quote_amount, "entry_fee": fee,
            "side": "short", "entry_time": utc_now_iso(), "entry_ms": int(time.time() * 1000),
            "platform": self.markets[symbol]["platform"],
        }
        self._add_trade(symbol, "SELL", qty, fill_price, quote_amount, fee, None, reason,
                        spread_slippage=spread_slip)
        self.log("SELL %s  %.6f @ %.4f  (short %.2f USD)  %s" % (symbol, qty, fill_price, quote_amount, reason))

    def _cover(self, symbol, price, reason):
        pos = self.state["positions"].get(symbol)
        if not pos or pos.get("side") != "short":
            return
        if self._live_active():
            self._guard_live_order(symbol)
            raise RuntimeError("short trades are paper only")
        qty = pos["qty"]
        now_ms = int(time.time() * 1000)
        fill_price = price * (1.0 + self._side_cost())
        fee = qty * fill_price * self._fee_rate(symbol)
        spread_slip = qty * (fill_price - price)
        days = max(0.0, (now_ms - int(pos.get("entry_ms") or now_ms)) / 86_400_000.0)
        finance = qty * pos["entry_price"] * self._short_finance_rate() * days
        pnl = qty * (pos["entry_price"] - fill_price) - pos.get("entry_fee", 0.0) - fee - finance
        self.state["cash"] += pos["cost"] + pnl
        del self.state["positions"][symbol]
        self.state["last_exit_ms"][symbol] = now_ms
        self._add_trade(symbol, "BUY", qty, fill_price, qty * fill_price, fee, pnl, reason,
                        finance=finance, spread_slippage=spread_slip)
        self.log("BUY (cover) %s  %.6f @ %.4f  P&L %+.2f USD  %s" % (symbol, qty, fill_price, pnl, reason))

    def _forward_active(self):
        """True when the locked forward paper test may trade."""
        return (self.cfg.get("mode") == "paper" and bool(self.forward)
                and int(time.time() * 1000) >= int(self.forward.get("start_ms") or 0))

    def _forward_symbols(self):
        locked = (self.forward or {}).get("rules", {}).get("symbols") or []
        return [s for s in locked if s in self.markets] or list(self.symbols)

    def _forward_rule(self, key, default):
        rules = (self.forward or {}).get("rules") or {}
        value = rules.get(key)
        return default if value is None else value

    def _forward_fee_rate(self, symbol):
        if self._is_mt5(symbol):
            default = (self.cfg.get("mt5") or {}).get("fee_pct", self.cfg["fee_pct"])
            return float(self._forward_rule("fee_pct_mt5", default)) / 100.0
        return float(self._forward_rule("fee_pct_binance", self.cfg["fee_pct"])) / 100.0

    def _forward_side_cost(self):
        spread = float(self._forward_rule("spread_pct", 0.0))
        slippage = float(self._forward_rule("slippage_pct", 0.0))
        return (spread / 2.0 + slippage) / 100.0

    def _forward_short_finance_rate(self):
        return float(self._forward_rule("short_finance_pct_per_day", 0.0)) / 100.0

    def _forward_bracket(self, pos):
        """Return (stop price, take profit price) from the locked forward rules."""
        entry = pos["entry_price"]
        stop_pct = float(self._forward_rule("stop_loss_pct", self.cfg["stop_loss_pct"])) / 100.0
        take_pct = float(self._forward_rule("take_profit_pct", self.cfg["take_profit_pct"])) / 100.0
        if pos.get("side") == "short":
            return entry * (1.0 + stop_pct), entry * (1.0 - take_pct)
        return entry * (1.0 - stop_pct), entry * (1.0 + take_pct)

    def _forward_equity(self, prices):
        f = self.forward
        return float(f.get("cash", 0.0)) + sum(
            self._position_value(pos, prices.get(s, pos["entry_price"]))
            for s, pos in (f.get("positions") or {}).items())

    def _forward_exposure(self, prices):
        return sum(pos["qty"] * prices.get(s, pos["entry_price"])
                   for s, pos in ((self.forward or {}).get("positions") or {}).items())

    def _forward_add_trade(self, symbol, side, qty, price, quote, fee, pnl, reason,
                           finance=0.0, spread_slippage=0.0):
        f = self.forward
        if pnl is None:
            label = "OPEN SHORT" if side == "SELL" else "OPEN LONG"
        else:
            label = "COVER SHORT" if side == "BUY" else "CLOSE LONG"
        # Full forward trade list. Do not truncate it.
        f["trades"].append({
            "time": utc_now_iso(), "symbol": symbol, "side": side, "label": label,
            "qty": qty, "price": price, "quote": quote, "fee": fee, "pnl": pnl,
            "finance": finance, "spread_slippage": spread_slippage,
            "reason": reason, "forward": True,
        })
        f["fees_paid"] = float(f.get("fees_paid", 0.0)) + float(fee or 0.0)
        if pnl is not None:
            f["realized_pnl"] = float(f.get("realized_pnl", 0.0)) + float(pnl)
            f["closed_trades"] = int(f.get("closed_trades", 0)) + 1
            if pnl > 0:
                f["wins"] = int(f.get("wins", 0)) + 1
        save_forward(f)

    def _forward_buy(self, symbol, quote_amount, price, reason):
        f = self.forward
        fee = quote_amount * self._forward_fee_rate(symbol)
        fill_price = price * (1.0 + self._forward_side_cost())
        qty = (quote_amount - fee) / fill_price
        spread_slip = qty * (fill_price - price)
        f["cash"] = float(f.get("cash", 0.0)) - quote_amount
        f["positions"][symbol] = {
            "qty": qty, "entry_price": fill_price, "cost": quote_amount, "entry_fee": fee,
            "side": "long", "entry_time": utc_now_iso(), "entry_ms": int(time.time() * 1000),
            "platform": self.markets[symbol]["platform"], "forward": True,
        }
        self._forward_add_trade(symbol, "BUY", qty, fill_price, quote_amount, fee, None, reason,
                                spread_slippage=spread_slip)
        self.log("FORWARD BUY  %s  %.6f @ %.4f  (%.2f USD)  %s" % (
            symbol, qty, fill_price, quote_amount, reason))

    def _forward_sell(self, symbol, price, reason):
        f = self.forward
        pos = (f.get("positions") or {}).get(symbol)
        if not pos:
            return
        qty = pos["qty"]
        fill_price = price * (1.0 - self._forward_side_cost())
        fee = qty * fill_price * self._forward_fee_rate(symbol)
        spread_slip = qty * (price - fill_price)
        proceeds = qty * fill_price - fee
        pnl = proceeds - pos["cost"]
        f["cash"] = float(f.get("cash", 0.0)) + proceeds
        del f["positions"][symbol]
        f["last_exit_ms"][symbol] = int(time.time() * 1000)
        self._forward_add_trade(symbol, "SELL", qty, fill_price, proceeds, fee, pnl, reason,
                                spread_slippage=spread_slip)
        self.log("FORWARD SELL %s  %.6f @ %.4f  P&L %+.2f USD  %s" % (
            symbol, qty, fill_price, pnl, reason))

    def _forward_short(self, symbol, quote_amount, price, reason):
        f = self.forward
        fee = quote_amount * self._forward_fee_rate(symbol)
        fill_price = price * (1.0 - self._forward_side_cost())
        qty = quote_amount / fill_price
        spread_slip = qty * (price - fill_price)
        f["cash"] = float(f.get("cash", 0.0)) - quote_amount
        f["positions"][symbol] = {
            "qty": qty, "entry_price": fill_price, "cost": quote_amount, "entry_fee": fee,
            "side": "short", "entry_time": utc_now_iso(), "entry_ms": int(time.time() * 1000),
            "platform": self.markets[symbol]["platform"], "forward": True,
        }
        self._forward_add_trade(symbol, "SELL", qty, fill_price, quote_amount, fee, None, reason,
                                spread_slippage=spread_slip)
        self.log("FORWARD SELL %s  %.6f @ %.4f  (short %.2f USD)  %s" % (
            symbol, qty, fill_price, quote_amount, reason))

    def _forward_cover(self, symbol, price, reason):
        f = self.forward
        pos = (f.get("positions") or {}).get(symbol)
        if not pos or pos.get("side") != "short":
            return
        qty = pos["qty"]
        now_ms = int(time.time() * 1000)
        fill_price = price * (1.0 + self._forward_side_cost())
        fee = qty * fill_price * self._forward_fee_rate(symbol)
        spread_slip = qty * (fill_price - price)
        days = max(0.0, (now_ms - int(pos.get("entry_ms") or now_ms)) / 86_400_000.0)
        finance = qty * pos["entry_price"] * self._forward_short_finance_rate() * days
        pnl = qty * (pos["entry_price"] - fill_price) - pos.get("entry_fee", 0.0) - fee - finance
        f["cash"] = float(f.get("cash", 0.0)) + pos["cost"] + pnl
        del f["positions"][symbol]
        f["last_exit_ms"][symbol] = now_ms
        self._forward_add_trade(symbol, "BUY", qty, fill_price, qty * fill_price, fee, pnl, reason,
                                finance=finance, spread_slippage=spread_slip)
        self.log("FORWARD BUY (cover) %s  %.6f @ %.4f  P&L %+.2f USD  %s" % (
            symbol, qty, fill_price, pnl, reason))

    def _add_trade(self, symbol, side, qty, price, quote, fee, pnl, reason,
                   finance=0.0, spread_slippage=0.0):
        if pnl is None:
            label = "OPEN SHORT" if side == "SELL" else "OPEN LONG"
        else:
            label = "COVER SHORT" if side == "BUY" else "CLOSE LONG"
        self.state["trades"].append({
            "time": utc_now_iso(), "symbol": symbol, "side": side, "label": label,
            "qty": qty, "price": price, "quote": quote, "fee": fee, "pnl": pnl,
            "finance": finance, "spread_slippage": spread_slippage,
            "reason": reason, "forward": False,
        })
        self.state["trades"] = self.state["trades"][-300:]

    def _manage_exits(self, prices):
        for symbol in list(self.state["positions"]):
            pos = self.state["positions"][symbol]
            price = prices.get(symbol)
            if price is None:
                continue
            side = pos.get("side", "long")
            signal = self.analysis.get(symbol, {}).get("signal")
            stop_price, take_price = self._bracket(pos)
            if side == "short":
                if price >= stop_price:
                    self._cover(symbol, price, "stop loss (cover short)")
                elif price <= take_price:
                    self._cover(symbol, price, "take profit (cover short)")
                elif signal == "BUY":
                    self._cover(symbol, price, "buy signal (cover short)")
            else:
                if price <= stop_price:
                    self._sell(symbol, price, "stop loss")
                elif price >= take_price:
                    self._sell(symbol, price, "take profit")
                elif signal == "SELL":
                    self._sell(symbol, price, "sell signal")

    def _forward_manage_exits(self, prices):
        f = self.forward
        for symbol in list(f.get("positions") or {}):
            pos = f["positions"][symbol]
            price = prices.get(symbol)
            if price is None:
                continue
            side = pos.get("side", "long")
            signal = self.analysis.get(symbol, {}).get("signal")
            stop_price, take_price = self._forward_bracket(pos)
            if side == "short":
                if price >= stop_price:
                    self._forward_cover(symbol, price, "stop loss (cover short)")
                elif price <= take_price:
                    self._forward_cover(symbol, price, "take profit (cover short)")
                elif signal == "BUY":
                    self._forward_cover(symbol, price, "buy signal (cover short)")
            else:
                if price <= stop_price:
                    self._forward_sell(symbol, price, "stop loss")
                elif price >= take_price:
                    self._forward_sell(symbol, price, "take profit")
                elif signal == "SELL":
                    self._forward_sell(symbol, price, "sell signal")

    def _forward_entries(self, prices):
        f = self.forward
        cfg = self.cfg
        now_ms = int(time.time() * 1000)
        cooldown_bars = int(self._forward_rule("cooldown_bars", cfg["cooldown_bars"]))
        max_positions = int(self._forward_rule("max_positions", cfg["max_positions"]))
        per_trade_pct = float(self._forward_rule("per_trade_pct", cfg["per_trade_pct"]))
        max_exposure_pct = float(self._forward_rule("max_exposure_pct", cfg["max_exposure_pct"]))
        for symbol in self._forward_symbols():
            info = self.analysis.get(symbol)
            signal = info.get("signal") if info else None
            if signal not in ("BUY", "SELL"):
                continue
            if symbol in f["positions"]:
                continue
            interval = self.markets[symbol]["interval"]
            cooldown_ms = cooldown_bars * INTERVAL_MS[interval]
            if now_ms - int(f["last_exit_ms"].get(symbol, 0)) < cooldown_ms:
                continue
            if len(f["positions"]) >= max_positions:
                self.log("FORWARD SKIP %s: max positions reached" % symbol)
                continue
            price = prices.get(symbol)
            if not price:
                continue
            equity = self._forward_equity(prices)
            exposure = self._forward_exposure(prices)
            room_exposure = equity * max_exposure_pct / 100.0 - exposure
            room_trade = equity * per_trade_pct / 100.0
            amount = min(room_trade, room_exposure, float(f.get("cash", 0.0)) - 0.01)
            if amount < cfg["min_notional"]:
                self.log("FORWARD SKIP %s: no room under risk limits" % symbol)
                continue
            try:
                if signal == "BUY":
                    self._forward_buy(symbol, amount, price, info.get("reason", "buy signal"))
                else:
                    self._forward_short(symbol, amount, price, info.get("reason", "sell signal"))
            except Exception as exc:
                self.log("FORWARD %s ERROR %s: %s" % (signal, symbol, exc))

    def _open_entries(self, prices, ordered_symbols):
        cfg = self.cfg
        now_ms = int(time.time() * 1000)
        for symbol in ordered_symbols:
            info = self.analysis.get(symbol)
            signal = info.get("signal") if info else None
            if signal not in ("BUY", "SELL"):
                continue
            if symbol in self.state["positions"]:
                continue
            if self._live_active() and self._is_mt5(symbol):
                self.log("SKIP %s: MT5 ORDERS BLOCKED; MT5 is data only" % symbol)
                continue
            interval = self.markets[symbol]["interval"]
            cooldown_ms = cfg["cooldown_bars"] * INTERVAL_MS[interval]
            if now_ms - self.state["last_exit_ms"].get(symbol, 0) < cooldown_ms:
                continue
            if len(self.state["positions"]) >= cfg["max_positions"]:
                self.log("SKIP %s: max positions reached" % symbol)
                continue
            price = prices.get(symbol)
            if not price:
                continue
            equity = self._equity(prices)
            exposure = self._exposure(prices)
            room_exposure = equity * cfg["max_exposure_pct"] / 100.0 - exposure
            room_trade = equity * cfg["per_trade_pct"] / 100.0
            amount = min(room_trade, room_exposure, self.state["cash"] - 0.01)
            if amount < cfg["min_notional"]:
                self.log("SKIP %s: no room under risk limits" % symbol)
                continue
            try:
                if signal == "BUY":
                    self._buy(symbol, amount, price, info.get("reason", "buy signal"))
                else:
                    self._open_short(symbol, amount, price, info.get("reason", "sell signal"))
            except Exception as exc:
                self.log("%s ERROR %s: %s" % (signal, symbol, exc))

    def cycle(self):
        prices = {}
        errors = {}
        now_ms = int(time.time() * 1000)
        binance_ok = False
        binance_err = None
        mt5_ok = False
        mt5_err = None
        binance_syms = [s for s in self.symbols if self.markets[s]["platform"] == "binance"]
        mt5_syms = [s for s in self.symbols if self.markets[s]["platform"] == "mt5"]
        if binance_syms:
            try:
                prices.update(self.public.prices(binance_syms))
                binance_ok = True
            except Exception as exc:
                binance_err = "price data error: %s" % str(exc)[:160]
                errors["binance"] = binance_err
        mt5_missing = []
        if mt5_syms and self.mt5:
            was = bool(self.mt5_status.get("connected"))
            try:
                data = self.mt5.prices(mt5_syms)
                prices.update(data.get("prices") or {})
                mt5_missing = data.get("missing") or []
                acct = data.get("account") or {}
                self.mt5_status.update({"connected": True, "error": None, "account": acct})
                mt5_ok = True
                if not was:
                    self.log("MT5 connected: %s %s, balance %.2f %s" % (
                        acct.get("server"), acct.get("login"),
                        acct.get("balance", 0.0), acct.get("currency", "")))
            except Exception as exc:
                msg = str(exc)[:200]
                self.mt5_status.update({"connected": False, "error": msg})
                if was:
                    self.log("MT5 disconnected: %s" % msg)
                mt5_err = "MT5 error: %s" % msg
                errors["mt5"] = mt5_err

        def analyze_one(symbol):
            price = prices.get(symbol)
            if price is None:
                if symbol in mt5_missing:
                    return self._empty_row(symbol, None, "symbol not found in MT5")
                if self.markets[symbol]["platform"] == "mt5":
                    return self._empty_row(symbol, None, "MT5 not connected")
                return self._empty_row(symbol, None, errors.get("binance", "no price"))
            return self.analyze_symbol(symbol, price)

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(self.symbols)))) as pool:
            results = list(pool.map(analyze_one, self.symbols))
        new_error = "; ".join(errors.values()) or None
        shadow_feeds = {}
        feed_checked = False
        feed_ok = False
        for feed in needed_feeds(self.shadow):
            symbol, interval = FEED_SYMBOLS.get(feed, (None, None))
            if not symbol or self.mt5 is None:
                continue
            feed_checked = True
            try:
                rows = self.mt5.candles(symbol, interval, 500)
                shadow_feeds[feed] = rows
                feed_ok = True
                self.shadow_feed_health.update({
                    "feed": feed, "symbol": symbol, "interval": interval,
                    "status": "ok", "last_ok_ms": now_ms,
                    "last_error": None, "rows": len(rows) if isinstance(rows, (list, tuple)) else 0,
                })
                self.shadow_feed_error = None
            except Exception as exc:
                msg = "shadow %s feed error: %s" % (feed, str(exc)[:140])
                if msg != self.shadow_feed_error:
                    self.log(msg)
                self.shadow_feed_error = msg
                self.shadow_feed_health.update({
                    "feed": feed, "symbol": symbol, "interval": interval,
                    "status": "error", "last_error": msg,
                    "last_error_ms": now_ms, "rows": 0,
                })
        if not feed_checked:
            if self.mt5 is None:
                self.shadow_feed_health["status"] = "disabled"
            elif self.shadow is None:
                self.shadow_feed_health["status"] = "inactive"
            else:
                self.shadow_feed_health["status"] = "inactive"
        with self.lock:
            self.analysis = {row["symbol"]: row for row in results}
            for source, ok, err in (("binance", binance_ok, binance_err), ("mt5", mt5_ok, mt5_err)):
                h = self.health[source]
                if ok:
                    h["last_ok_ms"] = now_ms
                    h["current_error"] = None
                elif err:
                    h["current_error"] = err
                    h["last_error"] = err
                    h["last_error_ms"] = now_ms
            for source in ("binance", "mt5"):
                bad = [row for row in results if row.get("platform") == source and row.get("error")]
                if bad and not self.health[source].get("current_error"):
                    msg = "candles: %s" % str(bad[0]["error"])[:140]
                    self.health[source]["current_error"] = msg
                    self.health[source]["last_error"] = msg
                    self.health[source]["last_error_ms"] = now_ms
            if not self.state.get("paused"):
                self._manage_exits(prices)
                self._open_entries(prices, self.symbols)
            self.save_state()
            if self._forward_active():
                # Locked forward test uses its own ledger. A paper reset or old
                # paper positions do not block or delete it.
                self._forward_manage_exits(prices)
                self._forward_entries(prices)
            if self.shadow is not None:
                # Shadow paper only. No real orders. Separate from forward.json.
                try:
                    self.shadow = update_shadow(self.shadow, results, self.cfg, now_ms,
                                                feeds=shadow_feeds)
                except Exception as exc:
                    self.log("shadow update error: %s" % str(exc)[:160])
            self._update_forward_risk(prices)
            self.last_cycle = utc_now_iso()
            if new_error and new_error != self.last_error:
                self.log(new_error)
            self.last_error = new_error
        self._write_marks()

    def _write_marks(self):
        """Write MT5 trade marks to a CSV file that the MT5 chart EA reads."""
        mt5cfg = self.cfg.get("mt5") or {}
        if not (self.mt5 and mt5cfg.get("enabled") and mt5cfg.get("marks", True)):
            return
        rows = []
        for t in self.state["trades"][-200:]:
            if self.markets.get(t["symbol"], {}).get("platform") != "mt5":
                continue
            if t["side"] not in ("BUY", "SELL"):
                continue
            try:
                epoch = int(datetime.strptime(t["time"], "%Y-%m-%d %H:%M:%S UTC")
                            .replace(tzinfo=timezone.utc).timestamp())
            except Exception:
                continue
            rows.append([t["symbol"], t["side"], epoch, "%.5f" % float(t["price"])])
        try:
            res = self.mt5.write_marks(rows, mt5cfg.get("marks_file") or "")
            self.marks_info = {"ok": True, "path": res.get("path"), "count": res.get("count")}
        except Exception as exc:
            msg = str(exc)[:160]
            if self.marks_info is None or self.marks_info.get("ok"):
                self.log("MT5 marks error: %s" % msg)
            self.marks_info = {"ok": False, "error": msg}

    def run_forever(self):
        mt5_count = sum(1 for s in self.symbols if self.markets[s]["platform"] == "mt5")
        self.log("Engine started in %s mode (%d markets, %d on MT5)" % (
            self.cfg["mode"], len(self.symbols), mt5_count))
        if self.cfg["mode"] == "live" and not self.live_ready:
            self.log("WARNING: mode is live but no API keys found. Trading as PAPER.")
        while not self.stop_event.is_set():
            try:
                self.cycle()
            except Exception as exc:
                self.last_error = "cycle error: %s" % str(exc)[:200]
                self.log(self.last_error)
                traceback.print_exc()
            self.stop_event.wait(max(5, int(self.cfg["cycle_seconds"])))

    def chart(self, symbol, limit=120):
        if symbol not in self.markets:
            raise ValueError("unknown symbol")
        market = self.markets[symbol]
        klines = self._klines(symbol, limit + 60)
        closes = [float(k[4]) for k in klines]
        e9, e21, e50, r = compute_indicators(closes)
        candles = []
        for i in range(max(0, len(klines) - limit), len(klines)):
            k = klines[i]
            candles.append({
                "t": int(k[0]), "o": float(k[1]), "h": float(k[2]),
                "l": float(k[3]), "c": float(k[4]),
                "e9": e9[i], "e21": e21[i], "e50": e50[i], "r": r[i],
            })
        with self.lock:
            trades = [t for t in self.state["trades"] if t["symbol"] == symbol][-40:]
            pos = self.state["positions"].get(symbol)
            position = None
            if pos:
                stop, take = self._bracket(pos)
                position = {"entry": pos["entry_price"], "stop": stop, "take": take,
                            "side": pos.get("side", "long")}
        return {"symbol": symbol, "platform": market["platform"], "interval": market["interval"],
                "candles": candles, "trades": trades, "position": position}

    def _health_snapshot(self, analysis):
        cfg_health = self.cfg.get("health") or {}
        price_stale_s = float(cfg_health.get("price_stale_seconds", 300))
        candle_factor = float(cfg_health.get("candle_stale_factor", 2.5))
        now_ms = int(time.time() * 1000)
        mt5_enabled = bool((self.cfg.get("mt5") or {}).get("enabled"))

        def iso(ms):
            if not ms:
                return None
            return datetime.fromtimestamp(ms / 1000.0, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        sources = {}
        warnings = []
        for source in ("binance", "mt5"):
            h = self.health.get(source) or {}
            enabled = source == "binance" or mt5_enabled
            interval = (self.cfg.get("interval", "1h") if source == "binance"
                        else (self.cfg.get("mt5") or {}).get("timeframe", "1h"))
            candle_limit_s = INTERVAL_MS.get(interval, 3_600_000) / 1000.0 * candle_factor
            ok_ms = h.get("last_ok_ms")
            age_s = (now_ms - ok_ms) / 1000.0 if ok_ms else None
            rows = [row for row in analysis if row.get("platform") == source]
            candle_info = []
            stale_candles = []
            for row in rows:
                cms = row.get("last_candle_ms")
                if cms:
                    cms = int(cms)
                    c_age = (now_ms - cms) / 1000.0
                    candle_info.append((row["symbol"], cms, c_age))
                    if c_age > candle_limit_s:
                        stale_candles.append({"symbol": row["symbol"], "time": iso(cms),
                                              "age_seconds": round(c_age, 1)})
            latest_candle_ms = max((item[1] for item in candle_info), default=None)
            current_error = h.get("current_error")
            price_old = age_s is not None and age_s > price_stale_s
            if not enabled:
                status = "disabled"
            elif current_error:
                status = "error"
            elif ok_ms is None:
                status = "waiting"
            elif price_old:
                status = "stale"
            elif stale_candles:
                status = "warning"
            else:
                status = "ok"
            name = "Binance" if source == "binance" else "MT5"
            if enabled:
                if current_error:
                    warnings.append("%s error: %s" % (name, current_error))
                elif price_old:
                    warnings.append("%s prices are old. Last update: %s." % (name, iso(ok_ms)))
                if stale_candles:
                    first = stale_candles[0]
                    warnings.append("%s candles are old: %d of %d symbols. %s last candle: %s. The market may be closed." % (
                        name, len(stale_candles), len(candle_info), first["symbol"], first["time"]))
            sources[source] = {
                "name": name,
                "enabled": enabled,
                "status": status,
                "last_update": iso(ok_ms),
                "last_update_ms": ok_ms,
                "price_age_seconds": round(age_s, 1) if age_s is not None else None,
                "price_stale": bool(price_old and not current_error),
                "last_error": h.get("last_error"),
                "last_error_time": iso(h.get("last_error_ms")),
                "current_error": current_error,
                "latest_candle": iso(latest_candle_ms),
                "latest_candle_ms": latest_candle_ms,
                "candle_stale": bool(stale_candles),
                "stale_candle_count": len(stale_candles),
                "stale_candles": stale_candles[:5],
                "symbol_count": len(rows),
            }
        return {"sources": sources, "warnings": warnings,
                "price_stale_seconds": price_stale_s, "candle_stale_factor": candle_factor}

    def _forward_open_pnl(self, prices):
        total = 0.0
        count = 0
        for symbol, pos in ((self.forward or {}).get("positions") or {}).items():
            total += self._position_value(pos, prices.get(symbol, pos["entry_price"])) - pos["cost"]
            count += 1
        return total, count

    def _update_forward_risk(self, prices):
        f = self.forward
        if not f or self.cfg.get("mode") != "paper":
            return
        start_bal = float(f.get("starting_balance") or self.cfg["starting_balance"])
        open_pnl, _ = self._forward_open_pnl(prices)
        total = float(f.get("realized_pnl", 0.0)) + open_pnl
        equity = start_bal + total
        peak = max(float(f.get("peak_equity", start_bal)), equity)
        drawdown = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
        changed = False
        if peak > float(f.get("peak_equity", start_bal)):
            f["peak_equity"] = peak
            changed = True
        if drawdown > float(f.get("max_dd_pct", 0.0)):
            f["max_dd_pct"] = drawdown
            changed = True
        if changed:
            save_forward(f)

    def _forward_snapshot(self, prices):
        f = self.forward
        if not f:
            return None
        cfg = self.cfg
        start_bal = float(f.get("starting_balance") or cfg["starting_balance"])
        realized = float(f.get("realized_pnl", 0.0))
        open_pnl, open_count = self._forward_open_pnl(prices)
        total = realized + open_pnl
        ret = total / start_bal * 100.0 if start_bal else 0.0
        bh_vals = []
        for symbol, p0 in (f.get("start_prices") or {}).items():
            p1 = prices.get(symbol) or p0
            if p0:
                bh_vals.append((p1 - p0) / p0 * 100.0)
        bh = sum(bh_vals) / len(bh_vals) if bh_vals else 0.0
        equity = start_bal + total
        peak = max(float(f.get("peak_equity", start_bal)), equity)
        dd_now = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
        max_dd = max(float(f.get("max_dd_pct", 0.0)), dd_now)
        closed = int(f.get("closed_trades", 0))
        wins = int(f.get("wins", 0))
        now_ms = int(time.time() * 1000)
        start_ms = int(f.get("start_ms") or now_ms)
        days = max(0.0, (now_ms - start_ms) / 86_400_000.0)
        checklist = [
            {"text": "At least 6 months (180 days) of forward results", "pass": days >= 180,
             "note": "Day %d of 180" % int(days)},
            {"text": "At least 30 closed forward trades", "pass": closed >= 30,
             "note": "%d of 30 trades" % closed},
            {"text": "Rule return is positive after fees and costs", "pass": ret > 0,
             "note": "%+.2f%%" % ret},
            {"text": "Rule return beats buy and hold over the same time", "pass": ret > bh,
             "note": "Rule %+.2f%% vs buy and hold %+.2f%%" % (ret, bh)},
            {"text": "Max drop stays 10% or less", "pass": max_dd <= 10.0,
             "note": "%.1f%%" % max_dd},
            {"text": "Profit stays positive with your broker's real spread and swap rates",
             "pass": None, "note": "Paper uses estimated costs. Check your broker's real rates."},
        ]
        auto_checklist = [c for c in checklist if c.get("pass") is not None]
        checklist_passed = sum(1 for c in auto_checklist if c.get("pass") is True)
        checklist_total = len(auto_checklist)
        return {
            "started_at": f.get("started_at"),
            "start_ms": start_ms,
            "days": days,
            "starting_balance": start_bal,
            "return_pct": ret,
            "buy_hold_pct": bh,
            "diff_pct": ret - bh,
            "total_pnl": total,
            "realized_pnl": realized,
            "open_pnl": open_pnl,
            "closed_trades": closed,
            "wins": wins,
            "win_rate": wins / closed * 100.0 if closed else 0.0,
            "open_positions": open_count,
            "cash": float(f.get("cash", start_bal)),
            "trade_count": len(f.get("trades") or []),
            "fees_paid": float(f.get("fees_paid", 0.0)),
            "max_drawdown_pct": max_dd,
            "rules_match": rules_match(cfg, f.get("rules") or {}),
            "rules": f.get("rules") or {},
            "symbols_count": len(f.get("start_prices") or {}),
            "checklist": checklist,
            "checklist_passed": checklist_passed,
            "checklist_total": checklist_total,
            "checklist_manual": len(checklist) - checklist_total,
        }

    def _weekly_snapshot(self):
        """Simple summary for the last 7 days of the current account."""
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=7)
        closed = wins = losses = 0
        fees = costs = 0.0
        for t in list(self.state.get("trades", [])):
            try:
                when = datetime.strptime(str(t.get("time")), "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if when < cutoff:
                continue
            fees += float(t.get("fee") or 0.0)
            if t.get("spread_slippage") is not None:
                costs += float(t["spread_slippage"])
            else:
                # Older trades did not store spread and slippage. Estimate it.
                costs += self._side_cost() * float(t.get("quote") or 0.0)
            costs += float(t.get("finance") or 0.0)
            pnl = t.get("pnl")
            if pnl is not None:
                closed += 1
                if float(pnl) > 0:
                    wins += 1
                elif float(pnl) < 0:
                    losses += 1
        return {
            "since": cutoff.strftime("%Y-%m-%d %H:%M UTC"),
            "closed_trades": closed,
            "wins": wins,
            "losses": losses,
            "fees_usd": fees,
            "costs_usd": costs,
            "open_positions": len(self.state.get("positions") or {}),
        }

    def _build_signals(self, analysis, equity, exposure):
        """Turn the rule output into one plain action per symbol: BUY, SELL or HOLD."""
        cfg = self.cfg
        now_ms = int(time.time() * 1000)
        out = []
        for row in analysis:
            symbol = row["symbol"]
            if symbol not in self.markets:
                continue
            pos = self.state["positions"].get(symbol)
            sig = row.get("signal", "HOLD")
            price = row.get("price")
            if self.state.get("paused"):
                out.append({"symbol": symbol, "platform": row.get("platform"), "action": "HOLD",
                            "detail": "PAUSED: trading is stopped", "price": price,
                            "stop": None, "take": None, "size_usd": 0.0, "rule_signal": sig,
                            "reason": row.get("reason"), "error": row.get("error")})
                continue
            stop_pct = cfg["stop_loss_pct"]
            take_pct = cfg["take_profit_pct"]
            stop = take = None
            size = 0.0
            if pos:
                side = pos.get("side", "long")
                stop, take = self._bracket(pos)
                size = pos["qty"] * (price if price else pos["entry_price"])
                held = "short" if side == "short" else "position"
                close_side = "BUY" if side == "short" else "SELL"
                hit_stop = price is not None and (price >= stop if side == "short" else price <= stop)
                hit_take = price is not None and (price <= take if side == "short" else price >= take)
                if hit_stop:
                    action, detail = close_side, "%s now to close your %s (stop loss hit)" % (close_side, held)
                elif hit_take:
                    action, detail = close_side, "%s now to close your %s (take profit hit)" % (close_side, held)
                elif sig == close_side:
                    if side == "short":
                        action, detail = "BUY", "BUY now to cover (close) your short"
                    else:
                        action, detail = "SELL", "SELL now to close your position"
                elif sig in ("BUY", "SELL"):
                    action, detail = "HOLD", "HOLD your %s (already in)" % held
                else:
                    action, detail = "HOLD", "HOLD your %s" % held
            elif row.get("error") or not price:
                action, detail = "HOLD", "wait: no price data"
            elif sig in ("BUY", "SELL"):
                interval = self.markets[symbol]["interval"]
                cooldown_ms = cfg["cooldown_bars"] * INTERVAL_MS.get(interval, 3600000)
                if now_ms - self.state["last_exit_ms"].get(symbol, 0) < cooldown_ms:
                    action, detail = "HOLD", "wait: cooldown after last trade"
                elif len(self.state["positions"]) >= cfg["max_positions"]:
                    action, detail = "HOLD", "wait: max positions open"
                else:
                    room = min(equity * cfg["per_trade_pct"] / 100.0,
                               equity * cfg["max_exposure_pct"] / 100.0 - exposure,
                               self.state["cash"])
                    if room < cfg["min_notional"]:
                        action, detail = "HOLD", "wait: no room under risk limits"
                    elif sig == "BUY":
                        stop = price * (1 - stop_pct / 100.0)
                        take = price * (1 + take_pct / 100.0)
                        action, detail = "BUY", "BUY now (open long)"
                        size = room
                    else:
                        stop = price * (1 + stop_pct / 100.0)
                        take = price * (1 - take_pct / 100.0)
                        action, detail = "SELL", "SELL now (open short)"
                        size = room
            else:
                action, detail = "HOLD", "HOLD: stay out"
            out.append({
                "symbol": symbol, "platform": row.get("platform"), "action": action,
                "detail": detail, "price": price, "stop": stop,
                "take": take, "size_usd": size, "rule_signal": sig,
                "reason": row.get("reason"), "error": row.get("error"),
            })
        return out

    def snapshot(self):
        with self.lock:
            cfg = self.cfg
            prices = {}
            for symbol, pos in self.state["positions"].items():
                row = self.analysis.get(symbol)
                prices[symbol] = row["price"] if row and row.get("price") else pos["entry_price"]
            exposure = self._exposure(prices)
            positions = []
            point_total = 0.0
            for symbol, pos in self.state["positions"].items():
                price = prices.get(symbol, pos["entry_price"])
                value = self._position_value(pos, price)
                point_total += value
                pnl = value - pos["cost"]
                positions.append({
                    "symbol": symbol, "side": pos.get("side", "long"),
                    "qty": pos["qty"], "entry_price": pos["entry_price"],
                    "price": price, "value": value,
                    "pnl": pnl,
                    "pnl_pct": pnl / pos["cost"] * 100.0 if pos["cost"] else 0.0,
                })
            equity = self.state["cash"] + point_total
            analysis = [self.analysis[s] for s in self.symbols if s in self.analysis]
            signals = self._build_signals(analysis, equity, exposure)
            all_prices = {row["symbol"]: row["price"] for row in analysis if row.get("price")}
            for symbol, pos in self.state["positions"].items():
                all_prices.setdefault(symbol, prices.get(symbol, pos["entry_price"]))
            for symbol, pos in ((self.forward or {}).get("positions") or {}).items():
                all_prices.setdefault(symbol, prices.get(symbol, pos["entry_price"]))
            forward = self._forward_snapshot(all_prices)
            health = self._health_snapshot(analysis)
            live_gate = self._live_gate_from(forward, health)
            start = self.state["starting_balance"]
            mt5cfg = self.cfg.get("mt5") or {}
            return {
                "mode": cfg["mode"],
                "live_ready": self.live_ready,
                "live_confirmed": bool(self.live_confirmed),
                "effective_live": self._live_active(),
                "paused": bool(self.state.get("paused")),
                "mt5": {
                    "enabled": self.mt5 is not None,
                    "connected": bool(self.mt5_status.get("connected")),
                    "error": self.mt5_status.get("error"),
                    "account": self.mt5_status.get("account"),
                    "symbols": list(mt5cfg.get("symbols", [])),
                    "marks": self.marks_info,
                },
                "cash": self.state["cash"],
                "equity": equity,
                "starting_balance": start,
                "total_pnl": equity - start,
                "total_pnl_pct": (equity - start) / start * 100.0 if start else 0.0,
                "exposure": exposure,
                "exposure_pct": exposure / equity * 100.0 if equity else 0.0,
                "last_cycle": self.last_cycle,
                "last_error": self.last_error,
                "cycle_seconds": cfg["cycle_seconds"],
                "config": {
                    "symbols": self.symbols, "interval": cfg["interval"],
                    "mt5_symbols": list(mt5cfg.get("symbols", [])),
                    "per_trade_pct": cfg["per_trade_pct"],
                    "max_exposure_pct": cfg["max_exposure_pct"],
                    "max_positions": cfg["max_positions"],
                    "stop_loss_pct": cfg["stop_loss_pct"],
                    "take_profit_pct": cfg["take_profit_pct"],
                    "cooldown_bars": cfg["cooldown_bars"],
                    "fee_pct": cfg["fee_pct"],
                },
                "analysis": analysis,
                "signals": signals,
                "forward": forward,
                "live_gate": live_gate,
                "shadow": shadow_snapshot(self.shadow, analysis),
                "shadow_feed": dict(self.shadow_feed_health),
                "weekly": self._weekly_snapshot(),
                "health": health,
                "positions": positions,
                "trades": list(reversed(self.state["trades"][-60:])),
                "logs": list(self.logs)[-40:],
            }
