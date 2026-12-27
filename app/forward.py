"""Forward paper test: locked rule, start date, start prices and totals."""
import json
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
FORWARD_PATH = DATA_DIR / "forward.json"


def utc_now_iso(ms=None):
    if ms is None:
        ms = time.time() * 1000
    return datetime.fromtimestamp(ms / 1000.0, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def load_forward():
    if not FORWARD_PATH.exists():
        return None
    try:
        return json.loads(FORWARD_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_forward(data):
    tmp = FORWARD_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(FORWARD_PATH)


def rules_from_config(cfg):
    mt5 = cfg.get("mt5") or {}
    costs = cfg.get("costs") or {}
    return {
        "candles": cfg.get("interval", "1h"),
        "mt5_candles": mt5.get("timeframe", "1h"),
        "buy": "EMA9 crosses above EMA21 and EMA21 is above EMA50",
        "sell": "EMA9 crosses below EMA21, or RSI14 is below 45",
        "exit": "Opposite signal, stop loss or take profit",
        "stop_loss_pct": cfg["stop_loss_pct"],
        "take_profit_pct": cfg["take_profit_pct"],
        "cooldown_bars": cfg["cooldown_bars"],
        "per_trade_pct": cfg["per_trade_pct"],
        "max_exposure_pct": cfg["max_exposure_pct"],
        "max_positions": cfg["max_positions"],
        "fee_pct_binance": cfg["fee_pct"],
        "fee_pct_mt5": mt5.get("fee_pct", cfg["fee_pct"]),
        "spread_pct": costs.get("spread_pct", 0.0),
        "slippage_pct": costs.get("slippage_pct", 0.0),
        "short_finance_pct_per_day": costs.get("short_finance_pct_per_day", 0.0),
        "symbols": list(cfg.get("symbols") or []) + list(mt5.get("symbols") or []),
    }


def rules_match(cfg, locked):
    if not locked:
        return False
    current = rules_from_config(cfg)
    return all(current.get(k) == locked.get(k) for k in current)


def start_forward(cfg, start_prices, now_ms=None):
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    start_balance = float(cfg["starting_balance"])
    data = {
        "started_at": utc_now_iso(now_ms),
        "start_ms": now_ms,
        "starting_balance": start_balance,
        "rules": rules_from_config(cfg),
        "start_prices": {s: float(p) for s, p in (start_prices or {}).items() if p},
        "cash": start_balance,
        "positions": {},
        "trades": [],
        "last_exit_ms": {},
        "realized_pnl": 0.0,
        "closed_trades": 0,
        "wins": 0,
        "fees_paid": 0.0,
        "peak_equity": start_balance,
        "max_dd_pct": 0.0,
    }
    save_forward(data)
    return data
