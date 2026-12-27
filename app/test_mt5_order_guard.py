"""Dedicated MT5 order guard test.

Run:  python app/test_mt5_order_guard.py

The MT5 bridge is read-only by allowlist. The engine has one guard for every
real order and blocks MT5 symbols. This test proves that no MT5 order path
works, even if a future handler is added to the bridge HANDLERS table.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

tmp = Path(tempfile.mkdtemp(prefix="mt5_guard_test_"))
import forward  # noqa: E402
forward.FORWARD_PATH = tmp / "forward.json"
import shadow  # noqa: E402
shadow.SHADOW_PATH = tmp / "shadow.json"
import trader  # noqa: E402
trader.state_path = lambda mode: tmp / ("state_%s.json" % mode)
trader.GATE_ACK_PATH = tmp / "gate_ack.json"
from trader import Engine, LiveBroker, Mt5Bridge  # noqa: E402


# ---------------------------------------------------------------- source comments
bridge_src = (ROOT / "mt5_bridge.py").read_text(encoding="utf-8")
assert "MT5 ORDERS ARE BLOCKED IN CODE" in bridge_src
assert "READ_ONLY_COMMANDS" in bridge_src
assert not re.search(
    r"mt5\.(order_send|order_check|order_calc|order_calc_margin|order_calc_profit|positions_close|close_all)\s*\(",
    bridge_src,
), "mt5_bridge.py must not call an MT5 order function"
trader_src = (ROOT / "trader.py").read_text(encoding="utf-8")
assert "MT5 ORDERS BLOCKED IN CODE" in trader_src
assert not re.search(r"\.order_send\s*\(|mt5\.positions_close\s*\(", trader_src)


# ---------------------------------------------------------------- bridge handler
# Add a fake future order handler to HANDLERS. The allowlist must still block it.
bridge_code = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import mt5_bridge as b
b.HANDLERS["future_order"] = lambda args: b.ok({"ordered": True})
commands = ["order", "orders", "order_send", "order_check", "order_calc", "trade",
            "buy", "sell", "close", "close_all", "positions_close", "position_close",
            "modify_position", "delete_position", "future_order", "random_new_command"]
results = {c: b.handle({"cmd": c}) for c in commands}
sys.stderr.write(json.dumps({
    "results": results,
    "allowed": sorted(b.READ_ONLY_COMMANDS),
}))
"""
r = subprocess.run([sys.executable, "-c", bridge_code, str(ROOT)],
                   capture_output=True, text=True, timeout=30)
assert r.returncode == 0, r.stderr[-500:]
line = [ln for ln in r.stderr.splitlines() if ln.strip().startswith("{")][-1]
bridge_out = json.loads(line)
assert bridge_out["allowed"] == ["candles", "prices", "status", "symbols", "write_marks"]
for cmd, res in bridge_out["results"].items():
    assert res.get("ok") is False, (cmd, res)
    assert "MT5 ORDERS BLOCKED" in res.get("error", ""), (cmd, res)
    assert "read-only" in res.get("error", "").lower(), (cmd, res)


# ---------------------------------------------------------------- engine guard
e = Engine()
e.forward = None
e.analysis = {}

for symbol in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"):
    try:
        e._guard_live_order(symbol)
        raise AssertionError("MT5 symbol passed live guard: %s" % symbol)
    except RuntimeError as exc:
        assert "MT5 ORDERS BLOCKED" in str(exc), exc
for symbol in ("BTCUSDT", "ETHUSDT"):
    e._guard_live_order(symbol)
try:
    e._guard_live_order("AAPL")
    raise AssertionError("non-USDT symbol passed live guard")
except RuntimeError as exc:
    assert "MT5 ORDERS BLOCKED" in str(exc), exc


class FakeLive:
    def __init__(self):
        self.calls = []

    def buy(self, symbol, quote):
        self.calls.append(("buy", symbol))
        return 1.0, 100.0, 0.1

    def sell(self, symbol, qty):
        self.calls.append(("sell", symbol))
        return qty, 100.0, 0.1


e.live = FakeLive()
e.live_ready = True
e.cfg["mode"] = "live"
e.live_confirmed = True
e.state = e._new_state()
e.state["cash"] = 1000.0

# Live buy on MT5 symbol is blocked.
try:
    e._buy("EURUSD", 50.0, 1.10, "test")
    raise AssertionError("MT5 live buy was allowed")
except RuntimeError as exc:
    assert "MT5 ORDERS BLOCKED" in str(exc), exc
assert e.live.calls == []

# Live sell of an MT5 position is blocked.
e.state["positions"]["EURUSD"] = {"qty": 1.0, "entry_price": 1.10, "cost": 1.10, "side": "long"}
try:
    e._sell("EURUSD", 1.10, "test")
    raise AssertionError("MT5 live sell was allowed")
except RuntimeError as exc:
    assert "MT5 ORDERS BLOCKED" in str(exc), exc
assert "EURUSD" in e.state["positions"] and e.live.calls == []

# Live cover of an MT5 short is blocked.
e.state["positions"]["EURUSD"].update({"side": "short", "entry_fee": 0.0, "entry_ms": int(time.time() * 1000)})
try:
    e._cover("EURUSD", 1.10, "test")
    raise AssertionError("MT5 live cover was allowed")
except RuntimeError as exc:
    assert "MT5 ORDERS BLOCKED" in str(exc), exc
assert "EURUSD" in e.state["positions"] and e.live.calls == []

# Live short on an MT5 symbol is blocked.
try:
    e._open_short("EURUSD", 50.0, 1.10, "test")
    raise AssertionError("MT5 live short was allowed")
except RuntimeError as exc:
    assert "MT5 ORDERS BLOCKED" in str(exc), exc
assert e.live.calls == []

# Live entries skip MT5 symbols entirely.
e.state = e._new_state()
e.state["cash"] = 1000.0
e.live.calls.clear()
e.analysis = {"EURUSD": {"symbol": "EURUSD", "platform": "mt5", "signal": "BUY",
                         "price": 1.10, "reason": "test", "error": None}}
e._open_entries({"EURUSD": 1.10}, ["EURUSD"])
assert e.state["positions"] == {} and e.live.calls == []

# Binance live buy still works after confirmation and guard.
e._buy("BTCUSDT", 50.0, 100.0, "test")
assert e.live.calls == [("buy", "BTCUSDT")], e.live.calls

# LiveBroker and Mt5Bridge client also block MT5 symbols / order commands.
broker = LiveBroker("k", "s", 0.1)
for symbol in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"):
    try:
        broker._check_symbol(symbol)
        raise AssertionError("LiveBroker accepted MT5 symbol: %s" % symbol)
    except RuntimeError as exc:
        assert "MT5 ORDERS BLOCKED" in str(exc), exc
try:
    broker.buy("EURUSD", 50.0)
    raise AssertionError("LiveBroker.buy accepted MT5 symbol")
except RuntimeError as exc:
    assert "MT5 ORDERS BLOCKED" in str(exc), exc
try:
    broker.sell("XAUUSD", 1.0)
    raise AssertionError("LiveBroker.sell accepted MT5 symbol")
except RuntimeError as exc:
    assert "MT5 ORDERS BLOCKED" in str(exc), exc

client = Mt5Bridge()
for cmd in ("order", "buy", "sell", "close", "positions_close", "order_send", "future_order"):
    try:
        client.call({"cmd": cmd})
        raise AssertionError("Mt5Bridge.call allowed command: %s" % cmd)
    except RuntimeError as exc:
        assert "MT5 ORDERS BLOCKED" in str(exc), exc
assert client._proc is None, "blocked command must not start the bridge process"

shutil.rmtree(tmp, ignore_errors=True)
print("MT5 ORDER GUARD TESTS PASSED")
