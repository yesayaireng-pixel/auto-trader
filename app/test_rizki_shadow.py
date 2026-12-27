"""Tests for the Rizki momentum-candle shadow candidate.

Run:  python app/test_rizki_shadow.py

These tests call shadow._update_rizki directly with synthetic 5-minute bars.
They do not touch the real paper, forward, or shadow data files.
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

tmp = Path(tempfile.mkdtemp(prefix="rizki_shadow_test_"))
import shadow  # noqa: E402

shadow.SHADOW_PATH = tmp / "shadow.json"

BAR = 300_000

CFG = {
    "starting_balance": 1000,
    "per_trade_pct": 5,
    "min_notional": 10,
    "costs": {"spread_pct": 0.02, "slippage_pct": 0.01,
              "short_finance_pct_per_day": 0.01},
    "fee_pct": 0.1,
    "mt5": {"fee_pct": 0.02},
}


def candle(open_ms, o, h, l, c, vol=100):
    return (open_ms, float(o), float(h), float(l), float(c), float(vol),
            open_ms + BAR - 1)


def spec():
    return next(s for s in shadow.CANDIDATES
                if s["id"] == "rizki_momentum_candle")


def new_candidate():
    c = shadow._new_candidate(spec(), 1000.0)
    c["last_bar_ms"] = 0
    return c


def approx(a, b, tol=1e-6):
    return abs(a - b) <= tol


def test_first_run_starts_at_newest_closed_bar():
    c = shadow._new_candidate(spec(), 1000.0)
    assert c["last_bar_ms"] is None
    feed = [candle(1000, 100, 110.5, 99.5, 110),
            candle(1000 + BAR, 101, 101.5, 100.5, 101.2)]
    now = 1000 + 2 * BAR
    shadow._update_rizki(c, CFG, feed, now)
    assert c["last_bar_ms"] == 1000 + BAR
    assert c["positions"] == {}
    assert c["trades"] == []


def test_bullish_entry():
    c = new_candidate()
    t0 = 1000
    t1 = t0 + BAR
    feed = [candle(t0, 100, 110.5, 99.5, 110),
            candle(t1, 101, 101.5, 100.5, 101.2)]
    shadow._update_rizki(c, CFG, feed, t1 + BAR)
    assert "XAUUSD" in c["positions"]
    pos = c["positions"]["XAUUSD"]
    assert pos["side"] == "long"
    assert approx(pos["stop"], 99.5)
    assert approx(pos["target"], 104.0)
    assert len(c["trades"]) == 1
    assert c["trades"][0]["label"] == "OPEN LONG"
    assert approx(c["cash"], 950.0)


def test_bearish_entry():
    c = new_candidate()
    t0 = 1000
    t1 = t0 + BAR
    feed = [candle(t0, 110, 110.5, 99.5, 100),
            candle(t1, 109, 109.5, 108.5, 109.2)]
    shadow._update_rizki(c, CFG, feed, t1 + BAR)
    assert "XAUUSD" in c["positions"]
    pos = c["positions"]["XAUUSD"]
    assert pos["side"] == "short"
    assert approx(pos["stop"], 110.5)
    assert approx(pos["target"], 106.0)
    assert len(c["trades"]) == 1
    assert c["trades"][0]["label"] == "OPEN SHORT"
    assert approx(c["cash"], 950.0)


def test_stop_loss_checked_first():
    c = new_candidate()
    c["cash"] = 950.0
    c["positions"]["XAUUSD"] = {
        "side": "long", "qty": 0.49495, "entry_price": 101.0202,
        "cost": 50.0, "entry_fee": 0.01, "entry_spread": 0.0202,
        "entry_ms": 1000, "entry_bar_ms": 1000, "bars_held": 0,
        "stop": 99.5, "target": 104.0, "platform": "mt5",
    }
    feed = [candle(2000, 100, 105, 98, 100)]
    shadow._update_rizki(c, CFG, feed, 2000 + BAR)
    assert "XAUUSD" not in c["positions"]
    assert c["trades"][-1]["reason"] == "stop loss"
    assert c["trades"][-1]["label"] == "CLOSE LONG"


def test_time_exit_at_twelfth_bar():
    c = new_candidate()
    c["cash"] = 950.0
    c["positions"]["XAUUSD"] = {
        "side": "long", "qty": 0.5, "entry_price": 100.0,
        "cost": 50.0, "entry_fee": 0.0, "entry_spread": 0.0,
        "entry_ms": 0, "entry_bar_ms": 0, "bars_held": 0,
        "stop": 90.0, "target": 120.0, "platform": "mt5",
    }
    feed = [candle(1000 + i * BAR, 100, 101, 99, 100.5)
            for i in range(12)]
    shadow._update_rizki(c, CFG, feed, 1000 + 12 * BAR)
    assert "XAUUSD" not in c["positions"]
    assert c["trades"][-1]["reason"] == "time exit"


def test_cooldown_blocks_entry():
    c = new_candidate()
    t0 = 1000
    t1 = t0 + BAR
    t2 = t1 + BAR
    t3 = t2 + BAR
    t4 = t3 + BAR
    feed = [
        candle(t0, 100, 110.5, 99.5, 110),
        candle(t1, 101, 101.5, 100.5, 101.2),
        candle(t2, 100, 100.5, 98, 100),
        candle(t3, 100, 110.5, 99.5, 110),
        candle(t4, 101, 101.5, 100.5, 101.2),
    ]
    shadow._update_rizki(c, CFG, feed, t4 + BAR)
    assert "XAUUSD" not in c["positions"]
    assert len(c["trades"]) == 2


def test_flat_bar_is_skipped():
    c = new_candidate()
    feed = [candle(1000, 100, 100, 100, 100)]
    shadow._update_rizki(c, CFG, feed, 1000 + BAR)
    assert c["positions"] == {}
    assert c.get("pending") is None


def test_low_volume_bar_is_skipped():
    c = new_candidate()
    feed = [candle(1000, 100, 110.5, 99.5, 110, vol=5)]
    shadow._update_rizki(c, CFG, feed, 1000 + BAR)
    assert c["positions"] == {}
    assert c.get("pending") is None


def test_skip_entry_when_open_not_better_than_stop():
    c = new_candidate()
    t0 = 1000
    t1 = t0 + BAR
    feed = [candle(t0, 100, 110.5, 99.5, 110),
            candle(t1, 99.0, 99.5, 98.5, 99.2)]  # open <= signal low
    shadow._update_rizki(c, CFG, feed, t1 + BAR)
    assert "XAUUSD" not in c["positions"]


def main():
    tests = [
        test_first_run_starts_at_newest_closed_bar,
        test_bullish_entry,
        test_bearish_entry,
        test_stop_loss_checked_first,
        test_time_exit_at_twelfth_bar,
        test_cooldown_blocks_entry,
        test_flat_bar_is_skipped,
        test_low_volume_bar_is_skipped,
        test_skip_entry_when_open_not_better_than_stop,
    ]
    for test in tests:
        test()
    print("RIZKI SHADOW TESTS PASSED")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
