"""Tests for shadow feed health in the /api/state snapshot.

Run:  python app/test_shadow_feed_health.py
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


def make_engine(mt5):
    cfg = trader.load_config()
    shadow.SHADOW_PATH = tmp / "shadow.json"
    shadow.start_shadow(cfg, 1000)
    e = Engine()
    e.symbols = []
    e.markets = {}
    e.mt5 = mt5
    return e


def test_ok_status():
    e = make_engine(FakeMt5(rows=list(range(500))))
    e.cycle()
    sf = e.snapshot()["shadow_feed"]
    assert sf["status"] == "ok", sf
    assert sf["rows"] == 500, sf
    assert sf["last_error"] is None, sf
    assert sf["last_ok_ms"] is not None, sf


def test_error_status():
    e = make_engine(FakeMt5(error="feed down"))
    e.cycle()
    sf = e.snapshot()["shadow_feed"]
    assert sf["status"] == "error", sf
    assert sf["rows"] == 0, sf
    assert sf["last_error"] is not None and "feed down" in sf["last_error"], sf
    assert sf["last_error_ms"] is not None, sf


def main():
    test_ok_status()
    test_error_status()
    print("SHADOW FEED HEALTH TESTS PASSED")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
