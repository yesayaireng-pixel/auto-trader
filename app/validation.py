"""Out-of-sample and cost stress validation for the MT5 rules.

Run:  python app/validation.py

Splits the MT5 history into an in-sample period (first 70%) and an
out-of-sample period (last 30%). It runs the main rule and the three shadow
candidate rules at default costs, then reruns the out-of-sample period at
0.5x, 1x, 2x and 3x spread, slippage and short financing. Fees stay fixed.
Results are saved to data/validation.json.
"""
import copy
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtest import fetch_mt5_history, prepare, simulate  # noqa: E402
from shadow import CANDIDATES  # noqa: E402
from trader import Mt5Bridge, load_config  # noqa: E402

VALIDATION_PATH = ROOT / "data" / "validation.json"
COST_MULTIPLIERS = [0.5, 1.0, 2.0, 3.0]
SUMMARY_KEYS = ("period", "return_pct", "buy_hold_pct", "trades", "wins", "win_rate",
                "max_drawdown_pct", "final_balance", "fees_usd", "spread_slippage_usd",
                "short_finance_usd")


def load_validation():
    if not VALIDATION_PATH.exists():
        return None
    try:
        return json.loads(VALIDATION_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_validation(data):
    VALIDATION_PATH.parent.mkdir(exist_ok=True)
    tmp = VALIDATION_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(VALIDATION_PATH)


def day_text(ms):
    return datetime.fromtimestamp(ms / 1000.0, timezone.utc).strftime("%Y-%m-%d")


def summarize(result):
    return {k: result.get(k) for k in SUMMARY_KEYS}


def main():
    cfg = load_config()
    mt5cfg = cfg.get("mt5") or {}
    interval = mt5cfg.get("timeframe", "1h")
    symbols = list(mt5cfg.get("symbols") or [])
    days = int(mt5cfg.get("backtest_days", cfg["backtest"]["days"]))
    fee = float(mt5cfg.get("fee_pct", 0.02)) / 100.0
    base_costs = {
        "spread_pct": float(cfg["costs"].get("spread_pct", 0.0)),
        "slippage_pct": float(cfg["costs"].get("slippage_pct", 0.0)),
        "short_finance_pct_per_day": float(cfg["costs"].get("short_finance_pct_per_day", 0.0)),
    }

    started = time.time()
    bridge = Mt5Bridge(mt5cfg.get("python"))
    history = {}
    try:
        for symbol in symbols:
            history[symbol] = fetch_mt5_history(bridge, symbol, interval, days)
    finally:
        bridge.close()
    data = prepare(history)
    if len(data) < 2:
        raise RuntimeError("Not enough MT5 history for validation")

    # Common timeline across all symbols.
    natural_start = max(d["times"][0] for d in data.values())
    timeline = sorted({t for d in data.values() for t in d["times"] if t >= natural_start})
    split_idx = int(len(timeline) * 0.7)
    split_ms = timeline[split_idx]
    in_start, in_end = natural_start, split_ms - 1
    out_start = split_ms
    in_period = "%s to %s" % (day_text(timeline[0]), day_text(timeline[split_idx - 1]))
    out_period = "%s to %s" % (day_text(timeline[split_idx]), day_text(timeline[-1]))

    scenarios = []
    for mult in COST_MULTIPLIERS:
        costs = {k: round(v * mult, 6) for k, v in base_costs.items()}
        scenarios.append({"multiplier": mult, "label": "%gx" % mult, "costs": costs})

    def run(candidate, start_ms, end_ms, multiplier):
        cfg2 = copy.deepcopy(cfg)
        for key, value in base_costs.items():
            cfg2["costs"][key] = value * multiplier
        return simulate(data, cfg2, fee, interval, start_ms=start_ms,
                        end_ms=end_ms, candidate=candidate)

    rules = [{"id": "main", "name": "Main rule",
              "rule": "EMA9 crosses EMA21 with EMA21 above EMA50; SELL on cross down or RSI14 below 45. Long and short.",
              "kind": "main", "candidate": None}]
    for spec in CANDIDATES:
        rules.append({
            "id": spec["id"], "name": spec["name"], "rule": spec["rule"],
            "kind": "shadow_candidate",
            "candidate": {"id": spec["id"], "name": spec["name"], "rule": spec["rule"],
                          "side": spec["side"], "entry": spec["entry"], "exit": spec["exit"]},
        })

    results = []
    for rule in rules:
        cand = rule["candidate"]
        in_sample = summarize(run(cand, in_start, in_end, 1.0))
        out_sample = summarize(run(cand, out_start, None, 1.0))
        cost_stress = []
        for sc in scenarios:
            mult = sc["multiplier"]
            if mult == 1.0:
                res = out_sample
            else:
                res = summarize(run(cand, out_start, None, mult))
            cost_stress.append({
                "multiplier": mult, "label": sc["label"],
                "return_pct": res["return_pct"], "trades": res["trades"],
                "win_rate": res["win_rate"], "max_drawdown_pct": res["max_drawdown_pct"],
            })
        oos_ret = float(out_sample["return_pct"] or 0.0)
        oos_bh = float(out_sample["buy_hold_pct"] or 0.0)
        if oos_ret > 0 and oos_ret > oos_bh:
            verdict = "Edge"
            edge = True
        elif oos_ret > 0:
            verdict = "No edge (positive but below buy and hold)"
            edge = False
        else:
            verdict = "No edge (loses after costs)"
            edge = False
        results.append({
            "id": rule["id"], "name": rule["name"], "rule": rule["rule"],
            "kind": rule["kind"], "in_sample": in_sample, "out_of_sample": out_sample,
            "cost_stress": cost_stress, "edge": edge, "verdict": verdict,
        })
        print("%-22s OOS %+7.2f%%  buy&hold %+7.2f%%  %s" % (
            rule["name"], oos_ret, oos_bh, verdict), flush=True)

    out = {
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "platform": "mt5",
        "symbols": list(data.keys()),
        "interval": interval,
        "period": "%s to %s" % (day_text(timeline[0]), day_text(timeline[-1])),
        "split_at": day_text(split_ms),
        "in_sample_period": in_period,
        "out_of_sample_period": out_period,
        "cost_scenarios": scenarios,
        "rules": results,
        "edge_definition": "Out-of-sample return after default fees and costs is positive and beats buy and hold.",
        "any_edge": any(r["edge"] for r in results),
        "elapsed_seconds": round(time.time() - started, 1),
    }
    save_validation(out)
    print("Saved %s in %.1f s. Any edge: %s" % (VALIDATION_PATH.name, out["elapsed_seconds"],
                                                out["any_edge"]), flush=True)
    return out


if __name__ == "__main__":
    main()
