import csv
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import time
import urllib.parse
import urllib.request

# ================= TUNED CONFIG =================
SYMBOL_BINANCE_SPOT = "ETHUSDT"
SYMBOL_DELTA = "ETHUSD"

POLL_INTERVAL_SEC = 15
MAX_HOLD_MINUTES = 480
TICK_LOG_EVERY_N_POLLS = 1

# Risk & Exit Tuning (Baseline-friendly + full excursion capture)
INIT_SL_PCT = 0.0100
TRAIL_GAP_PCT = 0.0125
RISK_PER_TRADE_PCT = 0.020
DEFAULT_LEVERAGE = 2.0

# Orderbook Spoofing & Thin-Book Guard Tuning
MIN_TOP20_DEPTH_USD = 250_000.0
MAX_SPREAD_BPS = 8.0
MIN_WALL_HOLD_SEC = 15.0
SPOOF_PULL_RATIO = 0.25

# Signal Thresholds (3/4 or 4/4 Pillars)
CVD_15M_THRESHOLD = 350_000.0
VOL_BURST_THRESHOLD = 1.60

# Paths & Alerts (Render / Env compatible)
DATA_DIR = os.getenv("DATA_DIR", "bot_data")
SIGNALS_CSV = os.path.join(DATA_DIR, "signals_log.csv")
TRADES_CSV = os.path.join(DATA_DIR, "trades_log.csv")
TICKS_JSONL = os.path.join(DATA_DIR, "ticks.jsonl")
STATE_JSON = os.path.join(DATA_DIR, "bot_state.json")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
PORT = int(os.getenv("PORT", "10000"))
LIVE_TRADING = os.getenv("LIVE_TRADING", "false").lower() == "true"
# ================================================

os.makedirs(DATA_DIR, exist_ok=True)
IST = timezone(timedelta(hours=5, minutes=30))


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        payload = {"status": "ok", "live_trading": LIVE_TRADING, "ts_utc": datetime.now(timezone.utc).isoformat()}
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    def log_message(self, format, *args):
        return


def start_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()


def send_telegram(msg: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = "https://api.telegram.org/bot" + TELEGRAM_TOKEN + "/sendMessage"
        data = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": msg}).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
    except Exception:
        pass


def http_get_json(url: str, timeout: int = 8):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def append_csv(path: str, fieldnames: list, row: dict):
    file_exists = os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def append_jsonl(path: str, obj: dict):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, separators=(",", ":")) + "\n")


def save_state(state: dict):
    with open(STATE_JSON, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def load_state() -> dict:
    if os.path.exists(STATE_JSON):
        try:
            with open(STATE_JSON, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"equity_inr": 10000.0, "trades_count": 0, "wins_count": 0, "cum_r": 0.0, "open_trade": None}


def get_session_tag(now_utc: datetime) -> str:
    h = now_utc.hour
    if 0 <= h < 7:
        return "ASIAN"
    if 7 <= h < 12:
        return "LONDON_EARLY"
    if 12 <= h < 17:
        return "LONDON_US_OVERLAP"
    if 17 <= h < 21:
        return "US_MAIN"
    return "LATE_US"


def fetch_spot_klines_1m(limit: int = 70):
    url = "https://data-api.binance.vision/api/v3/klines?symbol=" + SYMBOL_BINANCE_SPOT + "&interval=1m&limit=" + str(limit)
    raw = http_get_json(url)
    candles = []
    for k in raw:
        o, h, l, c, v = float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])
        rng = max(h - l, 1e-9)
        pos = ((c - l) / rng) * 2.0 - 1.0
        delta_usd = v * c * pos
        candles.append({"open_time": int(k[0]), "open": o, "high": h, "low": l, "close": c, "volume": v, "delta_usd": delta_usd})
    return candles


def fetch_orderbook_and_trades():
    depth = http_get_json("https://data-api.binance.vision/api/v3/depth?symbol=" + SYMBOL_BINANCE_SPOT + "&limit=20")
    trades = http_get_json("https://data-api.binance.vision/api/v3/trades?symbol=" + SYMBOL_BINANCE_SPOT + "&limit=200")

    bids = [(float(p), float(q)) for p, q in depth.get("bids", [])]
    asks = [(float(p), float(q)) for p, q in depth.get("asks", [])]

    recent_usd = 0.0
    buy_usd = 0.0
    sell_usd = 0.0
    for t in trades:
        px = float(t["price"])
        qty = float(t["qty"])
        notional = px * qty
        recent_usd += notional
        if t.get("isBuyerMaker"):
            sell_usd += notional
        else:
            buy_usd += notional

    best_bid = bids[0][0] if bids else float(trades[-1]["price"])
    best_ask = asks[0][0] if asks else float(trades[-1]["price"])
    spot_mid = (best_bid + best_ask) / 2.0

    mark_px = spot_mid
    oi_pct = 0.0
    funding_rate = 0.0
    delta_turnover_24h = 0.0

    try:
        dt_res = http_get_json("https://api.india.delta.exchange/v2/tickers/" + SYMBOL_DELTA)
        res_obj = dt_res.get("result", {})
        if res_obj.get("mark_price"):
            mark_px = float(res_obj["mark_price"])
        if res_obj.get("oi_change_percentage"):
            oi_pct = float(res_obj["oi_change_percentage"])
        if res_obj.get("funding_rate"):
            funding_rate = float(res_obj["funding_rate"])
        if res_obj.get("turnover_usd"):
            delta_turnover_24h = float(res_obj["turnover_usd"])
    except Exception:
        pass

    return {
        "ts": time.time(),
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spot_mid": spot_mid,
        "bids": bids,
        "asks": asks,
        "recent_trades_usd": recent_usd,
        "taker_buy_usd": buy_usd,
        "taker_sell_usd": sell_usd,
        "taker_delta_usd": buy_usd - sell_usd,
        "mark_px": mark_px,
        "oi_pct": oi_pct,
        "funding_rate": funding_rate,
        "delta_turnover_24h": delta_turnover_24h,
    }


def evaluate_book_guard(snapshots: list, latest_book: dict):
    bids = latest_book["bids"]
    asks = latest_book["asks"]
    best_bid = latest_book["best_bid"]
    best_ask = latest_book["best_ask"]
    mid = (best_bid + best_ask) / 2.0 if (best_bid and best_ask) else 0.0

    bid_depth = sum(p * q for p, q in bids[:20]) if bids else 0.0
    ask_depth = sum(p * q for p, q in asks[:20]) if asks else 0.0
    total_depth = bid_depth + ask_depth
    imbalance = (bid_depth - ask_depth) / max(total_depth, 1e-9) if total_depth > 0 else 0.0

    if mid <= 0 or not bids or not asks:
        return False, "INVALID_BOOK", bid_depth, ask_depth, total_depth, imbalance, 0.0

    spread_bps = ((best_ask - best_bid) / mid) * 10_000.0

    if spread_bps > MAX_SPREAD_BPS:
        return False, "WIDE_SPREAD_" + str(round(spread_bps, 1)) + "bps", bid_depth, ask_depth, total_depth, imbalance, spread_bps
    if total_depth < MIN_TOP20_DEPTH_USD:
        return False, "THIN_BOOK_" + str(int(total_depth)), bid_depth, ask_depth, total_depth, imbalance, spread_bps

    if len(snapshots) >= 2:
        prev = snapshots[-2]
        dt_sec = max(0.0, latest_book["ts"] - prev["ts"])
        prev_asks = prev.get("asks", [])[:10]
        if prev_asks:
            top_px, top_qty = max(prev_asks, key=lambda x: x[1])
            wall_usd = top_px * top_qty
            curr_qty = next((q for p, q in asks[:15] if abs(p - top_px) < 1e-6), 0.0)
            if wall_usd > total_depth * 0.20 and curr_qty < top_qty * SPOOF_PULL_RATIO and latest_book["recent_trades_usd"] < wall_usd * SPOOF_PULL_RATIO and dt_sec < MIN_WALL_HOLD_SEC:
                return False, "POSSIBLE_SPOOF_PULL", bid_depth, ask_depth, total_depth, imbalance, spread_bps

    return True, "BOOK_OK", bid_depth, ask_depth, total_depth, imbalance, spread_bps


def compute_signal_and_context(candles: list):
    if len(candles) < 62:
        return 0, 0, 0.0, 0.0, {}

    last = candles[-1]
    px = last["close"]
    cvd_15m = sum(c["delta_usd"] for c in candles[-15:])
    vol_5m = sum(c["volume"] for c in candles[-5:])
    vol_5m_prev15 = sum(c["volume"] for c in candles[-20:-15])
    avg_1m_60 = sum(c["volume"] for c in candles[-60:]) / 60.0
    vol_burst = vol_5m / max(avg_1m_60 * 5.0, 1e-9)

    hi_60 = max(c["high"] for c in candles[-61:-1])
    lo_60 = min(c["low"] for c in candles[-61:-1])

    day_start = (last["open_time"] // 86_400_000) * 86_400_000
    day_c = [c for c in candles if c["open_time"] >= day_start] or candles[-30:]
    pv_sum = sum(c["close"] * c["volume"] for c in day_c)
    v_sum = max(sum(c["volume"] for c in day_c), 1e-9)
    vwap = pv_sum / v_sum

    ctx = {
        "vwap_dist_pct": round(((px - vwap) / max(vwap, 1e-9)) * 100.0, 3),
        "hi60_dist_pct": round(((px - hi_60) / max(hi_60, 1e-9)) * 100.0, 3),
        "lo60_dist_pct": round(((px - lo_60) / max(lo_60, 1e-9)) * 100.0, 3),
    }

    close_15_ago = candles[-16]["close"]

    l_pillars = sum([
        1 if cvd_15m >= CVD_15M_THRESHOLD else 0,
        1 if vol_burst >= VOL_BURST_THRESHOLD else 0,
        1 if (px > close_15_ago and vol_5m > vol_5m_prev15) else 0,
        1 if (px > hi_60 and px > vwap) else 0,
    ])
    s_pillars = sum([
        1 if cvd_15m <= -CVD_15M_THRESHOLD else 0,
        1 if vol_burst >= VOL_BURST_THRESHOLD else 0,
        1 if (px < close_15_ago and vol_5m > vol_5m_prev15) else 0,
        1 if (px < lo_60 and px < vwap) else 0,
    ])

    if l_pillars >= 3 and l_pillars > s_pillars:
        return 1, l_pillars, cvd_15m, vol_burst, ctx
    if s_pillars >= 3 and s_pillars > l_pillars:
        return -1, s_pillars, cvd_15m, vol_burst, ctx
    return 0, max(l_pillars, s_pillars), cvd_15m, vol_burst, ctx


def run_loop():
    start_health_server()
    state = load_state()
    book_snapshots = []
    last_candle_ts = None
    poll_idx = 0

    signal_fields = ["ts_ist", "ts_utc", "session", "side", "pillars", "price", "mark_px", "cvd_15m", "vol_burst", "oi_pct", "funding_rate", "taker_delta_usd", "vwap_dist_pct", "hi60_dist_pct", "lo60_dist_pct", "book_ok", "book_reason", "bid_depth_20_usd", "ask_depth_20_usd", "total_depth_20_usd", "book_imbalance", "spread_bps", "action_taken"]
    trade_fields = ["entry_ist", "exit_ist", "session", "side", "pillars", "entry_px", "exit_px", "hold_min", "max_favor_pct", "max_adverse_pct", "max_favor_r", "max_adverse_r", "r_multiple", "pnl_inr", "equity_inr", "exit_reason", "entry_cvd_15m", "entry_vol_burst", "entry_oi_pct", "entry_imbalance", "entry_spread_bps", "entry_depth_usd"]

    mode_label = "LIVE" if LIVE_TRADING else "DATA/PAPER"
    send_telegram("Full Data Collector started | Mode: " + mode_label + " | Equity: Rs." + str(int(state["equity_inr"])))

    while True:
        try:
            poll_idx += 1
            now_utc = datetime.now(timezone.utc)
            now_ist = now_utc.astimezone(IST)
            now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
            now_utc_str = now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
            session_tag = get_session_tag(now_utc)

            candles = fetch_spot_klines_1m(limit=70)
            book = fetch_orderbook_and_trades()
            book_snapshots.append(book)
            book_snapshots = book_snapshots[-12:]

            book_ok, book_reason, bid_d, ask_d, depth_usd, imbalance, spread_bps = evaluate_book_guard(book_snapshots, book)
            curr_px = candles[-1]["close"]

            pos = state.get("open_trade")
            live_favor_pct = 0.0
            live_adverse_pct = 0.0
            if pos:
                side = pos["side"]
                entry_px = pos["entry_px"]
                sl_px = pos["sl_px"]
                best_px = pos["best_px"]
                worst_px = pos["worst_px"]
                hold_min = (time.time() - pos["entry_epoch"]) / 60.0

                if side == 1:
                    best_px = max(best_px, curr_px)
                    worst_px = min(worst_px, curr_px)
                    live_favor_pct = (best_px - entry_px) / entry_px
                    live_adverse_pct = (entry_px - worst_px) / entry_px
                    trail_sl = best_px * (1.0 - TRAIL_GAP_PCT)
                    sl_px = max(sl_px, trail_sl)
                    hit_exit = curr_px <= sl_px or hold_min >= MAX_HOLD_MINUTES
                    exit_reason = "TRAILING_SL" if curr_px <= sl_px else "MAX_HOLD"
                    exit_px = sl_px if curr_px <= sl_px else curr_px
                    raw_r = (exit_px - entry_px) / (entry_px * INIT_SL_PCT)
                else:
                    best_px = min(best_px, curr_px)
                    worst_px = max(worst_px, curr_px)
                    live_favor_pct = (entry_px - best_px) / entry_px
                    live_adverse_pct = (worst_px - entry_px) / entry_px
                    trail_sl = best_px * (1.0 + TRAIL_GAP_PCT)
                    sl_px = min(sl_px, trail_sl)
                    hit_exit = curr_px >= sl_px or hold_min >= MAX_HOLD_MINUTES
                    exit_reason = "TRAILING_SL" if curr_px >= sl_px else "MAX_HOLD"
                    exit_px = sl_px if curr_px >= sl_px else curr_px
                    raw_r = (entry_px - exit_px) / (entry_px * INIT_SL_PCT)

                pos["best_px"] = best_px
                pos["worst_px"] = worst_px
                pos["sl_px"] = sl_px
                pos["max_favor_pct"] = max(pos.get("max_favor_pct", 0.0), live_favor_pct)
                pos["max_adverse_pct"] = max(pos.get("max_adverse_pct", 0.0), live_adverse_pct)

                if hit_exit:
                    risk_inr = state["equity_inr"] * RISK_PER_TRADE_PCT
                    pnl_inr = risk_inr * raw_r
                    state["equity_inr"] = max(100.0, state["equity_inr"] + pnl_inr)
                    state["trades_count"] += 1
                    if raw_r > 0:
                        state["wins_count"] += 1
                    state["cum_r"] += raw_r

                    max_fav_pct_val = pos["max_favor_pct"] * 100.0
                    max_adv_pct_val = pos["max_adverse_pct"] * 100.0

                    append_csv(TRADES_CSV, trade_fields, {
                        "entry_ist": pos["entry_ist"], "exit_ist": now_ist_str, "session": pos.get("session", session_tag),
                        "side": "LONG" if side == 1 else "SHORT", "pillars": pos["pillars"],
                        "entry_px": round(entry_px, 2), "exit_px": round(exit_px, 2), "hold_min": round(hold_min, 1),
                        "max_favor_pct": round(max_fav_pct_val, 3), "max_adverse_pct": round(max_adv_pct_val, 3),
                        "max_favor_r": round(pos["max_favor_pct"] / INIT_SL_PCT, 2), "max_adverse_r": round(-(pos["max_adverse_pct"] / INIT_SL_PCT), 2),
                        "r_multiple": round(raw_r, 2), "pnl_inr": round(pnl_inr, 1), "equity_inr": round(state["equity_inr"], 1), "exit_reason": exit_reason,
                        "entry_cvd_15m": pos.get("entry_cvd_15m", 0.0), "entry_vol_burst": pos.get("entry_vol_burst", 0.0), "entry_oi_pct": pos.get("entry_oi_pct", 0.0),
                        "entry_imbalance": pos.get("entry_imbalance", 0.0), "entry_spread_bps": pos.get("entry_spread_bps", 0.0), "entry_depth_usd": pos.get("entry_depth_usd", 0.0),
                    })

                    win_pct = (state["wins_count"] / max(state["trades_count"], 1)) * 100.0
                    side_txt = "LONG" if side == 1 else "SHORT"
                    exit_msg = "EXIT (" + exit_reason + ") | " + side_txt + " | Entry $" + str(round(entry_px, 2)) + " -> Exit $" + str(round(exit_px, 2)) + " | Hold " + str(int(hold_min)) + "m | Fav/Adv +" + str(round(max_fav_pct_val, 2)) + "%/-" + str(round(max_adv_pct_val, 2)) + "% | Res " + str(round(raw_r, 2)) + "R (" + str(int(pnl_inr)) + " INR) | Eq " + str(int(state["equity_inr"])) + " INR | Win " + str(round(win_pct, 1)) + "% | CumR " + str(round(state["cum_r"], 2)) + "R"
                    send_telegram(exit_msg)
                    state["open_trade"] = None
                save_state(state)

            latest_candle_ts = candles[-1]["open_time"]
            sig, pillars, cvd_15m, vol_burst, ctx = compute_signal_and_context(candles)

            if latest_candle_ts != last_candle_ts:
                last_candle_ts = latest_candle_ts
                if sig != 0:
                    action_taken = "SKIPPED_NO_POS"
                    if state.get("open_trade") is None:
                        if book_ok:
                            sl_px = curr_px * (1.0 - INIT_SL_PCT) if sig == 1 else curr_px * (1.0 + INIT_SL_PCT)
                            risk_inr = state["equity_inr"] * RISK_PER_TRADE_PCT
                            pos_inr = (risk_inr / INIT_SL_PCT) / DEFAULT_LEVERAGE
                            state["open_trade"] = {
                                "side": sig, "pillars": pillars, "session": session_tag,
                                "entry_px": curr_px, "sl_px": sl_px, "best_px": curr_px, "worst_px": curr_px,
                                "max_favor_pct": 0.0, "max_adverse_pct": 0.0,
                                "entry_epoch": time.time(), "entry_ist": now_ist_str,
                                "entry_cvd_15m": round(cvd_15m, 0), "entry_vol_burst": round(vol_burst, 2), "entry_oi_pct": round(book["oi_pct"], 3),
                                "entry_imbalance": round(imbalance, 3), "entry_spread_bps": round(spread_bps, 2), "entry_depth_usd": round(depth_usd, 0),
                            }
                            save_state(state)
                            action_taken = "ENTERED_PAPER"
                            side_badge = "LONG" if sig == 1 else "SHORT"
                            entry_msg = side_badge + " | " + now_ist_str + " [" + session_tag + "] | Reason " + str(pillars) + "/4 | CVD $" + str(int(cvd_15m)) + " | Burst " + str(round(vol_burst, 1)) + "x | OI " + str(round(book["oi_pct"], 2)) + "% | Book $" + str(int(depth_usd)) + " | Imb " + str(round(imbalance, 2)) + " | Sprd " + str(round(spread_bps, 1)) + "bps | Entry $" + str(round(curr_px, 2)) + " | SL $" + str(round(sl_px, 2)) + " | Risk " + str(int(risk_inr)) + " INR -> Pos " + str(int(pos_inr)) + " INR"
                            send_telegram(entry_msg)
                        else:
                            action_taken = "BLOCKED_" + book_reason

                    append_csv(SIGNALS_CSV, signal_fields, {
                        "ts_ist": now_ist_str, "ts_utc": now_utc_str, "session": session_tag,
                        "side": "LONG" if sig == 1 else "SHORT", "pillars": pillars,
                        "price": round(curr_px, 2), "mark_px": round(book["mark_px"], 2),
                        "cvd_15m": round(cvd_15m, 0), "vol_burst": round(vol_burst, 2), "oi_pct": round(book["oi_pct"], 3),
                        "funding_rate": book["funding_rate"], "taker_delta_usd": round(book["taker_delta_usd"], 0),
                        "vwap_dist_pct": ctx.get("vwap_dist_pct", 0.0), "hi60_dist_pct": ctx.get("hi60_dist_pct", 0.0), "lo60_dist_pct": ctx.get("lo60_dist_pct", 0.0),
                        "book_ok": book_ok, "book_reason": book_reason,
                        "bid_depth_20_usd": round(bid_d, 0), "ask_depth_20_usd": round(ask_d, 0), "total_depth_20_usd": round(depth_usd, 0),
                        "book_imbalance": round(imbalance, 3), "spread_bps": round(spread_bps, 2), "action_taken": action_taken,
                    })

            if poll_idx % TICK_LOG_EVERY_N_POLLS == 0:
                append_jsonl(TICKS_JSONL, {
                    "t": round(book["ts"], 2), "ist": now_ist_str, "sess": session_tag,
                    "px": round(curr_px, 2), "mark": round(book["mark_px"], 2),
                    "cvd15": round(cvd_15m, 0), "burst": round(vol_burst, 2), "oi": round(book["oi_pct"], 3),
                    "tdelta": round(book["taker_delta_usd"], 0), "imb": round(imbalance, 3), "sprd": round(spread_bps, 2),
                    "depth": round(depth_usd, 0), "bok": book_ok, "breas": book_reason,
                    "in_pos": bool(state.get("open_trade")),
                    "fav_pct": round(live_favor_pct * 100.0, 3) if pos else None,
                    "adv_pct": round(live_adverse_pct * 100.0, 3) if pos else None,
                })

        except Exception as e:
            print("Loop error:", e)
            if "418" in str(e) or "429" in str(e):
                time.sleep(300)
                           
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    run_loop()
