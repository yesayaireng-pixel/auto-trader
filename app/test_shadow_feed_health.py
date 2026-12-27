"""Tests for shadow feed health and error display.

Run:  python app/test_shadow_feed_health.py

These tests use a fake MT5 bridge. They do not touch the real data files.
They check Engine.snapshot()["shadow_feed"], which is the same data served
as "shadow_feed" in /api/state.
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

tmp = Path(tempfile.mkdtemp(prefix="shadow_feed_health_test_"))
import forward  # noqa: E402
forward.FORWARD_PATH = tmp / "forward.json"
import shadow  # noqa: E402
shadow.SHADOW_PATH = tmp / "shadow.json"
import trader  # noqa: E402
trader.state_path = lambda mode: tmp / ("state_%s.json" % mode)
trader.GATE_ACK_PATH = tmp / "gate_ack.json"
from trader import Engine  # noqa: E402


class FakeMt5:
    def __init__(self, rows=None, error=None):
        self.rows = rows
        self.error = error

    def candles(self, symbol, interval, limit):
        if self.error:
            raise RuntimeError(self.error)
        return self.rows

    def write_marks(self, *args, **kwargs):
        return {"path": "test.csv", "count": 0}


def make_engine(shadow_file=None, mt5=None):
    if shadow_file is not None:
        shadow.SHADOW_PATH = shadow_file
    e = Engine()
    e.symbols = []
    e.markets = {}
    e.mt5 = mt5
    return e


def test_ok_status():
    cfg = trader.load_config()
    shadow.SHADOW_PATH = tmp / "shadow_ok.json"
    shadow.start_shadow(cfg, 1000)
    mt5 = FakeMt5(rows=list(range(500)))
    e = make_engine(shadow.SHADOW_PATH, mt5)
    e.cycle()
    sf = e.snapshot()["shadow_feed"]
    assert sf["status"] == "ok", sf
    assert sf["rows"] == 500, sf
    assert sf["last_error"] is None, sf
    assert sf["last_ok_ms"] is not None, sf


def test_error_status():
    cfg = trader.load_config()
    shadow.SHADOW_PATH = tmp / "shadow_err.json"
    shadow.start_shadow(cfg, 1000)
    mt5 = FakeMt5(error="feed down")
    e = make_engine(shadow.SHADOW_PATH, mt5)
    e.cycle()
    sf = e.snapshot()["shadow_feed"]
    assert sf["status"] == "error", sf
    assert sf["rows"] == 0, sf
    assert sf["last_error"] is not None and "feed down" in sf["last_error"], sf
    assert sf["last_error_ms"] is not None, sf


def test_disabled_status():
    cfg = trader.load_config()
    shadow.SHADOW_PATH = tmp / "shadow_disabled.json"
    shadow.start_shadow(cfg, 1000)
    e = make_engine(shadow.SHADOW_PATH, None)
    e.cycle()
    sf = e.snapshot()["shadow_feed"]
    assert sf["status"] == "disabled", sf


def test_inactive_status():
    missing = tmp / "shadow_missing.json"
    if missing.exists():
        missing.unlink()
    shadow.SHADOW_PATH = missing
    mt5 = FakeMt5(rows=list(range(10)))
    e = make_engine(missing, mt5)
    e.cycle()
    sf = e.snapshot()["shadow_feed"]
    assert sf["status"] == "inactive", sf


def main():
    test_ok_status()
    test_error_status()
    test_disabled_status()
    test_inactive_status()
    print("SHADOW FEED HEALTH TESTS PASSED")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
