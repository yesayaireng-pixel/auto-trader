"""Local web server for the automatic crypto trader.

Run:  python app/server.py     then open http://127.0.0.1:8765
"""
import copy
import csv
import io
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtest import load_backtest, run_backtest  # noqa: E402
from context_news import search_news  # noqa: E402
from shadow import load_shadow, shadow_snapshot  # noqa: E402
from trader import Engine, state_path  # noqa: E402
from validation import load_validation  # noqa: E402

STATIC = ROOT / "static"
HOST = "127.0.0.1"
PORT = 8765

TRADE_HEADERS = ["time", "symbol", "side", "label", "status", "qty", "price", "quote",
                 "fee", "finance", "pnl", "reason", "forward"]
BACKTEST_HEADERS = ["platform", "created_at", "period", "interval", "symbols",
                    "starting_balance", "final_balance", "return_pct", "buy_hold_pct",
                    "trades", "wins", "win_rate", "max_drawdown_pct", "long_trades",
                    "short_trades", "long_pnl", "short_pnl", "fees_usd",
                    "spread_slippage_usd", "short_finance_usd", "spread_pct",
                    "slippage_pct", "short_finance_pct_per_day"]
BACKTEST_TRADE_HEADERS = ["entry_time", "exit_time", "symbol", "side", "label",
                          "qty", "entry_price", "exit_price", "quote", "fees_usd",
                          "spread_slippage_usd", "short_finance_usd", "pnl", "exit_reason"]
SHADOW_HEADERS = ["candidate_id", "candidate_name", "candidate_side", "rule", "started_at",
                  "starting_balance", "return_pct", "closed_trades", "wins", "win_rate_pct",
                  "open_positions", "fees_usd", "other_costs_usd"]
SHADOW_TRADE_HEADERS = ["time", "symbol", "side", "label", "status", "qty", "price",
                        "quote", "fee", "finance", "spread_slippage", "pnl", "reason"]


def trade_label(t):
    if t.get("label"):
        return t["label"]
    if t.get("pnl") is None:
        return "OPEN SHORT" if t.get("side") == "SELL" else "OPEN LONG"
    return "COVER SHORT" if t.get("side") == "BUY" else "CLOSE LONG"


def trade_rows(trades):
    rows = []
    for t in trades:
        pnl = t.get("pnl")
        rows.append([
            t.get("time", ""), t.get("symbol", ""), t.get("side", ""), trade_label(t),
            "open" if pnl is None else "closed", t.get("qty", ""), t.get("price", ""),
            t.get("quote", ""), t.get("fee", ""),
            "" if t.get("finance") is None else t.get("finance"),
            "" if pnl is None else pnl, t.get("reason", ""),
            "yes" if t.get("forward") else "no",
        ])
    return rows


def backtest_row(result, platform):
    costs = result.get("costs") or {}
    values = dict(result)
    values["platform"] = result.get("platform") or platform
    values["symbols"] = ", ".join(result.get("symbols") or [])
    for key in ("spread_pct", "slippage_pct", "short_finance_pct_per_day"):
        values[key] = costs.get(key)
    return ["" if values.get(k) is None else values.get(k) for k in BACKTEST_HEADERS]


def backtest_csv_rows(result, platform):
    summary = backtest_row(result, platform)
    empty_trades = [""] * len(BACKTEST_TRADE_HEADERS)
    rows = [summary + empty_trades]
    for trade in result.get("trade_details") or []:
        rows.append(summary + ["" if trade.get(k) is None else trade.get(k)
                               for k in BACKTEST_TRADE_HEADERS])
    return rows


def shadow_csv_rows(shadow, analysis):
    snap = shadow_snapshot(shadow, analysis) or {"candidates": []}
    rows = []
    for item in snap.get("candidates") or []:
        raw = (shadow.get("candidates") or {}).get(item["id"]) or {}
        summary = [
            item.get("id"), item.get("name"), item.get("side"), item.get("rule"),
            snap.get("started_at") or "", snap.get("starting_balance"),
            item.get("return_pct"), item.get("closed_trades"), item.get("wins"),
            item.get("win_rate"), item.get("open_positions"),
            item.get("fees_paid"), item.get("costs_paid"),
        ]
        summary = ["" if v is None else v for v in summary]
        trades = raw.get("trades") or []
        if not trades:
            rows.append(summary + [""] * len(SHADOW_TRADE_HEADERS))
            continue
        for t in trades:
            pnl = t.get("pnl")
            values = [
                t.get("time", ""), t.get("symbol", ""), t.get("side", ""),
                trade_label(t), "open" if pnl is None else "closed", t.get("qty", ""),
                t.get("price", ""), t.get("quote", ""), t.get("fee", ""),
                t.get("finance"), t.get("spread_slippage"), pnl, t.get("reason", ""),
            ]
            rows.append(summary + ["" if v is None else v for v in values])
    return rows


def shadow_for_export():
    with engine.lock:
        data = copy.deepcopy(engine.shadow) if engine.shadow is not None else load_shadow()
        analysis = [dict(row) for row in engine.analysis.values()]
    return data, analysis


def trades_for_export(forward_only=False):
    with engine.lock:
        if forward_only:
            # Forward test has its own full trade list inside forward.json.
            return list((engine.forward or {}).get("trades", []))
        return list(engine.state.get("trades", []))

engine = Engine()
backtest_lock = threading.Lock()
backtest_state = {
    "binance": {"running": False, "error": None},
    "mt5": {"running": False, "error": None},
}


def start_backtest(platform="binance"):
    if platform not in backtest_state:
        platform = "binance"
    state = backtest_state[platform]
    with backtest_lock:
        if state["running"]:
            return False
        state["running"] = True
        state["error"] = None

    def worker():
        try:
            run_backtest(engine.cfg, platform=platform)
        except Exception as exc:
            state["error"] = str(exc)[:300]
        finally:
            with backtest_lock:
                state["running"] = False

    threading.Thread(target=worker, daemon=True).start()
    return True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, payload, code=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, content_type):
        try:
            body = path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _csv(self, filename, headers, rows):
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(headers)
        writer.writerows(rows)
        body = buf.getvalue().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        if route == "/api/export":
            qs = parse_qs(parsed.query, keep_blank_values=True)
            type_vals = qs.get("type") or []
            kind = type_vals[0].lower() if len(type_vals) == 1 else ""
            if kind == "trades":
                self._csv("trade_history.csv", TRADE_HEADERS, trade_rows(trades_for_export()))
            elif kind == "forward":
                self._csv("forward_test_trades.csv", TRADE_HEADERS,
                          trade_rows(trades_for_export(True)))
            elif kind == "backtest":
                plat_vals = qs.get("platform") or []
                platform = "binance" if not plat_vals else (plat_vals[0].lower() if len(plat_vals) == 1 else "")
                if platform not in ("binance", "mt5"):
                    self._json({"error": "unknown platform"}, code=400)
                    return
                result = load_backtest(platform)
                if not result:
                    self._json({"error": "no %s backtest result yet" % platform}, code=404)
                    return
                self._csv("backtest_%s.csv" % platform,
                          BACKTEST_HEADERS + BACKTEST_TRADE_HEADERS,
                          backtest_csv_rows(result, platform))
            elif kind == "shadow":
                shadow_data, analysis = shadow_for_export()
                if not shadow_data or not shadow_data.get("candidates"):
                    self._json({"error": "no shadow test yet"}, code=404)
                    return
                self._csv("shadow_test_trades.csv",
                          SHADOW_HEADERS + SHADOW_TRADE_HEADERS,
                          shadow_csv_rows(shadow_data, analysis))
            else:
                self._json({"error": "unknown export type"}, code=400)
        elif route == "/api/chart":
            symbol = (parse_qs(parsed.query).get("symbol") or [""])[0]
            if symbol not in engine.markets:
                self._json({"error": "unknown symbol"}, code=400)
                return
            try:
                self._json(engine.chart(symbol))
            except Exception as exc:
                msg = str(exc)[:200]
                print("chart error %s: %s" % (symbol, msg), flush=True)
                # A data source error is not a bad request. The page shows
                # this message on the chart and retries on the next refresh.
                self._json({"error": msg})
        elif route in ("/", "/index.html"):
            self._file(STATIC / "index.html", "text/html; charset=utf-8")
        elif route == "/api/news":
            qs = parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0]
            try:
                limit = int((qs.get("limit") or ["5"])[0])
            except ValueError:
                limit = 5
            ok, result = search_news(q, limit)
            if not ok:
                self._json({"ok": False, "error": result}, code=400)
            else:
                self._json({"ok": True, "query": q, "articles": result})
        elif route == "/api/state":
            data = engine.snapshot()
            with backtest_lock:
                data["backtest"] = {
                    "running": backtest_state["binance"]["running"],
                    "error": backtest_state["binance"]["error"],
                    "result": load_backtest("binance"),
                }
                data["backtest_mt5"] = {
                    "running": backtest_state["mt5"]["running"],
                    "error": backtest_state["mt5"]["error"],
                    "result": load_backtest("mt5"),
                }
            data["validation"] = load_validation()
            self._json(data)
        else:
            self.send_error(404)

    def do_POST(self):
        route = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        body = {}
        if length:
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
        if route == "/api/reset":
            try:
                engine.reset_paper()
                self._json({"ok": True})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, code=400)
        elif route == "/api/backtest":
            started = start_backtest(body.get("platform", "binance"))
            self._json({"ok": True, "started": started})
        elif route == "/api/gate_ack":
            try:
                engine.ack_broker_costs()
                self._json({"ok": True})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)[:200]}, code=400)
        elif route == "/api/shadow_restart":
            try:
                engine.restart_shadow()
                self._json({"ok": True})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)[:200]}, code=400)
        elif route == "/api/live":
            try:
                if body.get("enable"):
                    engine.enable_live(body.get("confirm", ""))
                else:
                    engine.disable_live()
                self._json({"ok": True})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)[:200]}, code=400)
        elif route == "/api/kill":
            try:
                action = body.get("action") or "stop"
                if action == "resume":
                    engine.resume_paper()
                elif action == "stop":
                    engine.kill_paper()
                else:
                    raise RuntimeError("unknown kill switch action")
                self._json({"ok": True})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)[:200]}, code=400)
        else:
            self.send_error(404)


def main():
    threading.Thread(target=engine.run_forever, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("Open http://%s:%d in your browser" % (HOST, PORT), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
