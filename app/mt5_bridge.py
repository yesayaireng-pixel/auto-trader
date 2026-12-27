"""Helper process for MetaTrader 5 data access.

MT5 ORDERS ARE BLOCKED IN CODE.
This bridge is read-only. It accepts only the data commands listed in
READ_ONLY_COMMANDS below. Never add mt5.order_send, mt5.order_check,
mt5.positions_close or any order/close call to this file.

The main app runs on the default Python, which has no MetaTrader5 package.
This helper runs on the Python that has it (for example `py -3.14`) and reads
commands as JSON lines on stdin. It writes JSON lines on stdout.

Commands:
  {"cmd": "status"}
  {"cmd": "prices", "symbols": ["EURUSD", ...]}
  {"cmd": "candles", "symbol": "EURUSD", "interval": "1h", "count": 260}
  {"cmd": "candles", "symbol": "EURUSD", "interval": "1h", "count": 1000, "start": 1700000000}
  {"cmd": "candles", "symbol": "EURUSD", "interval": "1h", "count": 5000, "offset": 5000}
  {"cmd": "symbols", "query": "EURUSD"}
      {"cmd": "write_marks", "rows": [["EURUSD", "BUY", 1700000000, "1.08542"], ...], "path": ""}
"""
import json
import os
import sys
from datetime import datetime, timezone

# Keep stdout clean for JSON. Any print from libraries goes to stderr.
REAL_OUT = os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n")
os.dup2(2, 1)
sys.stdout = sys.stderr

MT5_ERROR = None
try:
    import MetaTrader5 as mt5
except Exception as exc:  # package not installed on this Python
    mt5 = None
    MT5_ERROR = str(exc)

TF = {}
TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400}
if mt5 is not None:
    TF = {
        "1m": mt5.TIMEFRAME_M1,
        "5m": mt5.TIMEFRAME_M5,
        "15m": mt5.TIMEFRAME_M15,
        "1h": mt5.TIMEFRAME_H1,
        "4h": mt5.TIMEFRAME_H4,
    }

INITED = False


def send(payload):
    REAL_OUT.write(json.dumps(payload) + "\n")
    REAL_OUT.flush()


def ok(data):
    return {"ok": True, "data": data}


def fail(message):
    return {"ok": False, "error": str(message)[:300]}


def ensure():
    """Make sure MT5 is initialized and the terminal is connected."""
    global INITED
    if mt5 is None:
        return "MetaTrader5 package is not available on this Python: %s" % MT5_ERROR
    if INITED:
        info = mt5.terminal_info()
        if info is not None and info.connected:
            return None
        try:
            mt5.shutdown()
        except Exception:
            pass
        INITED = False
    if not mt5.initialize():
        return "MT5 initialize failed: %s. Open MT5 and log in first." % (mt5.last_error(),)
    info = mt5.terminal_info()
    if info is None or not info.connected:
        try:
            mt5.shutdown()
        except Exception:
            pass
        INITED = False
        return "MT5 terminal is not connected. Log in inside MT5 first."
    INITED = True
    return None


def account_dict():
    acct = mt5.account_info()
    if acct is None:
        return None
    return {
        "login": int(acct.login),
        "server": acct.server,
        "balance": float(acct.balance),
        "equity": float(acct.equity),
        "currency": acct.currency,
        "leverage": int(acct.leverage),
        "company": acct.company,
        "demo": int(acct.trade_mode) == 0,
    }


def cmd_status(args):
    err = ensure()
    if err:
        return fail(err)
    info = mt5.terminal_info()
    return ok({"connected": bool(info and info.connected),
               "build": int(info.build) if info else None,
               "account": account_dict()})


def cmd_prices(args):
    err = ensure()
    if err:
        return fail(err)
    out = {}
    missing = []
    for symbol in args.get("symbols") or []:
        if not mt5.symbol_select(symbol, True):
            missing.append(symbol)
            continue
        tick = mt5.symbol_info_tick(symbol)
        price = 0.0
        if tick is not None:
            if tick.bid > 0 and tick.ask > 0:
                price = (tick.bid + tick.ask) / 2.0
            elif tick.last > 0:
                price = tick.last
            elif tick.bid > 0:
                price = tick.bid
        if price > 0:
            out[symbol] = float(price)
        else:
            missing.append(symbol)
    if not out:
        return fail("no prices from MT5. The terminal may still be loading symbols.")
    return ok({"prices": out, "missing": missing, "account": account_dict()})


def cmd_candles(args):
    err = ensure()
    if err:
        return fail(err)
    symbol = str(args["symbol"])
    interval = args.get("interval", "1h")
    if interval not in TF:
        return fail("bad interval: %s" % interval)
    count = max(1, min(5000, int(args.get("count", 260))))
    if not mt5.symbol_select(symbol, True):
        return fail("symbol %s not found in MT5" % symbol)
    if args.get("offset") is not None:
        # offset 0 is the newest bar; 5000 is 5000 bars back from it.
        rates = mt5.copy_rates_from_pos(symbol, TF[interval], max(0, int(args["offset"])), count)
    elif args.get("start"):
        # start is an epoch time in milliseconds, same as Binance open time.
        start = datetime.fromtimestamp(int(args["start"]) / 1000.0, timezone.utc).replace(tzinfo=None)
        rates = mt5.copy_rates_from(symbol, TF[interval], start, count)
    else:
        rates = mt5.copy_rates_from_pos(symbol, TF[interval], 0, count)
    if rates is None or len(rates) == 0:
        return fail("no candles for %s from MT5: %s" % (symbol, mt5.last_error()))
    step = TF_SECONDS[interval] * 1000
    out = []
    for r in rates:
        t = int(r["time"]) * 1000
        # Binance-like row: open time, o, h, l, c, volume, close time
        out.append([t, float(r["open"]), float(r["high"]), float(r["low"]),
                    float(r["close"]), float(r["tick_volume"]), t + step - 1])
    return ok(out)


def cmd_symbols(args):
    err = ensure()
    if err:
        return fail(err)
    query = str(args.get("query", ""))
    found = mt5.symbols_get("*%s*" % query) if query else mt5.symbols_get()
    names = [s.name for s in found][:500] if found else []
    return ok({"symbols": names})


def default_marks_path():
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(appdata, "MetaQuotes", "Terminal", "Common", "Files", "auto_trader_marks.csv")


def cmd_write_marks(args):
    path = args.get("path") or default_marks_path()
    rows = args.get("rows") or []
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(",".join(str(x) for x in row) + "\n")
    return ok({"path": path, "count": len(rows)})


HANDLERS = {
    "status": cmd_status,
    "prices": cmd_prices,
    "candles": cmd_candles,
    "symbols": cmd_symbols,
    "write_marks": cmd_write_marks,
}

# MT5 ORDERS ARE BLOCKED IN CODE.
# This is an allowlist, not a blocklist. A command runs only if it is listed
# here. Every other command, including any order command or a handler added
# later, is refused with the same clear blocked message.
READ_ONLY_COMMANDS = {"status", "prices", "candles", "symbols", "write_marks"}


def handle(req):
    cmd = req.get("cmd")
    key = str(cmd or "").lower()
    if key not in READ_ONLY_COMMANDS:
        return fail("MT5 ORDERS BLOCKED: this bridge is read-only and cannot place or close trades. Command not allowed: %s" % (cmd or "?"))
    handler = HANDLERS.get(key)
    if handler is None:
        return fail("unknown command: %s" % cmd)
    return handler(req)


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            send(handle(json.loads(line)))
        except Exception as exc:
            send(fail("%s: %s" % (type(exc).__name__, exc)))
    if INITED and mt5 is not None:
        try:
            mt5.shutdown()
        except Exception:
            pass


if __name__ == "__main__":
    main()
