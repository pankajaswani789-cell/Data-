import csv
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import time
import urllib.parse
import urllib.request

# ================= CONFIG =================
SYMBOL_BINANCE = "ETHUSDT"
SYMBOL_OKX = "ETH-USDT-SWAP"
SYMBOL_DELTA = "ETHUSD"

POLL_INTERVAL_SEC = 15
HEARTBEAT_HOURS = 6

# Orderbook & Shock Thresholds
MIN_TOP20_DEPTH_USD = 250_000.0
MAX_SPREAD_BPS = 8.0
MIN_WALL_HOLD_SEC = 15.0
SPOOF_PULL_RATIO = 0.25
DELTA_SURGE_5M_USD = 1_500_000.0
VOL_SPIKE_MULT = 2.5

# Paths & Env
DATA_DIR = os.getenv("DATA_DIR", "bot_data")
CANDLES_5M_CSV = os.path.join(DATA_DIR, "candles_5m_log.csv")
EVENTS_CSV = os.path.join(DATA_DIR, "events_log.csv")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
PORT = int(os.getenv("PORT", "10000"))
# ==========================================

os.makedirs(DATA_DIR, exist_ok=True)
IST = timezone(timedelta(hours=5, minutes=30))

API_STATE = {"fapi_skip_until": 0.0}
EVENT_COOLDOWNS = {}

LATEST_STATS = {
    "status": "starting",
    "candles_5m_logged": 0,
    "events_logged": 0,
    "last_ist": "",
    "last_close": 0.0,
    "last_net_delta_usd": 0.0,
    "last_oi_eth": 0.0,
    "last_oi_regime": "NEUTRAL",
    "last_spread_bps": 0.0,
    "last_error": "none",
}


def count_lines(path: str) -> int:
    if not os.path.exists(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            total = sum(1 for _ in f)
        return max(0, total - 1)
    except Exception:
        return 0


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/status":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            LATEST_STATS["candles_5m_logged"] = count_lines(CANDLES_5M_CSV)
            LATEST_STATS["events_logged"] = count_lines(EVENTS_CSV)
            self.wfile.write(json.dumps(LATEST_STATS, indent=2).encode("utf-8"))
            return

        if path == "/files":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            c_cnt = count_lines(CANDLES_5M_CSV)
            e_cnt = count_lines(EVENTS_CSV)
            c_kb = round(os.path.getsize(CANDLES_5M_CSV) / 1024.0, 1) if os.path.exists(CANDLES_5M_CSV) else 0.0
            e_kb = round(os.path.getsize(EVENTS_CSV) / 1024.0, 1) if os.path.exists(EVENTS_CSV) else 0.0
            html = "<html><body style='font-family:sans-serif;padding:20px;'><h2>ETH 5m Smart-Money Collector</h2><p>Last 5m Candle: " + str(LATEST_STATS["last_ist"]) + " | Close: $" + str(LATEST_STATS["last_close"]) + " | Regime: " + str(LATEST_STATS["last_oi_regime"]) + "</p><p><b>5m Candles Logged:</b> " + str(c_cnt) + " (" + str(c_kb) + " KB) - <a href='/download/candles_5m_log.csv'>Download 5m CSV</a></p><p><b>Market Shock Events:</b> " + str(e_cnt) + " (" + str(e_kb) + " KB) - <a href='/download/events_log.csv'>Download Events CSV</a></p><p>Status: " + str(LATEST_STATS["status"]) + " | Last Error: " + str(LATEST_STATS["last_error"]) + "</p></body></html>"
            self.wfile.write(html.encode("utf-8"))
            return

        if path.startswith("/download/"):
            fname = os.path.basename(path)
            allowed = {"candles_5m_log.csv": CANDLES_5M_CSV, "events_log.csv": EVENTS_CSV}
            if fname in allowed and os.path.exists(allowed[fname]):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", "attachment; filename=" + fname)
                self.end_headers()
                with open(allowed[fname], "rb") as f:
                    self.wfile.write(f.read())
                return
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"File not ready yet")
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        payload = {
            "status": LATEST_STATS["status"],
            "candles_5m_logged": count_lines(CANDLES_5M_CSV),
            "events_logged": count_lines(EVENTS_CSV),
            "last_error": LATEST_STATS["last_error"],
            "ts_utc": datetime.now(timezone.utc).isoformat(),
        }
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


def send_telegram_file(filepath: str, caption: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID or not os.path.exists(filepath):
        return
    try:
        boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
        filename = os.path.basename(filepath)
        with open(filepath, "rb") as f:
            file_bytes = f.read()
        parts = []
        parts.append(("--" + boundary + "\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n" + TELEGRAM_CHAT_ID + "\r\n").encode("utf-8"))
        parts.append(("--" + boundary + "\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n" + caption + "\r\n").encode("utf-8"))
        parts.append(("--" + boundary + "\r\nContent-Disposition: form-data; name=\"document\"; filename=\"" + filename + "\"\r\nContent-Type: text/csv\r\n\r\n").encode("utf-8"))
        parts.append(file_bytes)
        parts.append(("\r\n--" + boundary + "--\r\n").encode("utf-8"))
        body = b"".join(parts)
        url = "https://api.telegram.org/bot" + TELEGRAM_TOKEN + "/sendDocument"
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
        with urllib.request.urlopen(req, timeout=15) as resp:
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


def fetch_spot_klines_5m(limit: int = 65):
    url = "https://data-api.binance.vision/api/v3/klines?symbol=" + SYMBOL_BINANCE + "&interval=5m&limit=" + str(limit)
    raw = http_get_json(url)
    candles = []
    for k in raw:
        o = float(k[1])
        h = float(k[2])
        l = float(k[3])
        c = float(k[4])
        v = float(k[5])
        q_vol = float(k[7])
        trades_cnt = int(k[8])
        taker_buy_quote = float(k[10])
        taker_sell_quote = max(0.0, q_vol - taker_buy_quote)
        net_delta_usd = taker_buy_quote - taker_sell_quote
        candles.append({
            "open_time": int(k[0]),
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": v,
            "quote_vol_usd": q_vol,
            "trades_count": trades_cnt,
            "taker_buy_usd": taker_buy_quote,
            "taker_sell_usd": taker_sell_quote,
            "net_delta_usd": net_delta_usd,
        })
    return candles


def fetch_spot_orderbook():
    depth = http_get_json("https://data-api.binance.vision/api/v3/depth?symbol=" + SYMBOL_BINANCE + "&limit=20")
    bids = [(float(p), float(q)) for p, q in depth.get("bids", [])]
    asks = [(float(p), float(q)) for p, q in depth.get("asks", [])]
    best_bid = bids[0][0] if bids else 0.0
    best_ask = asks[0][0] if asks else 0.0
    mid = (best_bid + best_ask) / 2.0 if (best_bid and best_ask) else 0.0
    return {
        "ts": time.time(),
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid": mid,
        "bids": bids,
        "asks": asks,
    }


def fetch_derivatives_metrics(spot_px: float):
    res = {
        "oi_eth": 0.0,
        "oi_usd": 0.0,
        "oi_source": "NONE",
        "perp_mark_px": spot_px,
        "funding_rate": 0.0,
        "perp_spot_basis_bps": 0.0,
        "delta_mark_px": spot_px,
        "delta_oi_pct": 0.0,
        "delta_funding_rate": 0.0,
        "delta_turnover_24h": 0.0,
    }

    now_ep = time.time()
    if now_ep >= API_STATE["fapi_skip_until"]:
        try:
            oi_data = http_get_json("https://fapi.binance.com/fapi/v1/openInterest?symbol=" + SYMBOL_BINANCE, timeout=5)
            oi_eth = float(oi_data.get("openInterest", 0.0))
            if oi_eth > 0:
                res["oi_eth"] = oi_eth
                res["oi_usd"] = oi_eth * spot_px
                res["oi_source"] = "BINANCE"

            prem = http_get_json("https://fapi.binance.com/fapi/v1/premiumIndex?symbol=" + SYMBOL_BINANCE, timeout=5)
            m_px = float(prem.get("markPrice", spot_px))
            res["perp_mark_px"] = m_px
            res["funding_rate"] = float(prem.get("lastFundingRate", 0.0))
            if spot_px > 0:
                res["perp_spot_basis_bps"] = ((m_px - spot_px) / spot_px) * 10_000.0
        except Exception as e:
            err_s = str(e)
            if "418" in err_s or "429" in err_s or "451" in err_s or "403" in err_s:
                API_STATE["fapi_skip_until"] = now_ep + 1800.0

    if res["oi_eth"] <= 0:
        try:
            okx_oi = http_get_json("https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId=" + SYMBOL_OKX, timeout=5)
            arr = okx_oi.get("data", [])
            if arr:
                oi_eth = float(arr[0].get("oiCcy", 0.0))
                if oi_eth > 0:
                    res["oi_eth"] = oi_eth
                    res["oi_usd"] = oi_eth * spot_px
                    res["oi_source"] = "OKX"

            okx_fr = http_get_json("https://www.okx.com/api/v5/public/funding-rate?instId=" + SYMBOL_OKX, timeout=5)
            f_arr = okx_fr.get("data", [])
            if f_arr:
                res["funding_rate"] = float(f_arr[0].get("fundingRate", 0.0))
        except Exception:
            pass

    try:
        dt = http_get_json("https://api.india.delta.exchange/v2/tickers/" + SYMBOL_DELTA, timeout=6)
        obj = dt.get("result", {})
        if obj.get("mark_price"):
            res["delta_mark_px"] = float(obj["mark_price"])
        if obj.get("oi_change_percentage"):
            res["delta_oi_pct"] = float(obj["oi_change_percentage"])
        if obj.get("funding_rate"):
            res["delta_funding_rate"] = float(obj["funding_rate"])
        if obj.get("turnover_usd"):
            res["delta_turnover_24h"] = float(obj["turnover_usd"])
    except Exception:
        pass

    return res


def analyze_orderbook(snapshots: list, book: dict, forming_quote_vol: float):
    bids = book["bids"]
    asks = book["asks"]
    best_bid = book["best_bid"]
    best_ask = book["best_ask"]
    mid = book["mid"]

    bid_d5 = sum(p * q for p, q in bids[:5])
    ask_d5 = sum(p * q for p, q in asks[:5])
    tot_d5 = bid_d5 + ask_d5
    imb_5 = (bid_d5 - ask_d5) / max(tot_d5, 1e-9) if tot_d5 > 0 else 0.0

    bid_d20 = sum(p * q for p, q in bids[:20])
    ask_d20 = sum(p * q for p, q in asks[:20])
    tot_d20 = bid_d20 + ask_d20
    imb_20 = (bid_d20 - ask_d20) / max(tot_d20, 1e-9) if tot_d20 > 0 else 0.0

    max_bid_usd = 0.0
    max_bid_bps = 0.0
    if bids and mid > 0:
        bp, bq = max(bids[:20], key=lambda x: x[0] * x[1])
        max_bid_usd = bp * bq
        max_bid_bps = ((mid - bp) / mid) * 10_000.0

    max_ask_usd = 0.0
    max_ask_bps = 0.0
    if asks and mid > 0:
        ap, aq = max(asks[:20], key=lambda x: x[0] * x[1])
        max_ask_usd = ap * aq
        max_ask_bps = ((ap - mid) / mid) * 10_000.0

    if mid <= 0 or not bids or not asks:
        return {
            "book_ok": False, "book_reason": "INVALID_BOOK", "spread_bps": 0.0,
            "bid_d5": 0.0, "ask_d5": 0.0, "imb_5": 0.0,
            "bid_d20": 0.0, "ask_d20": 0.0, "tot_d20": 0.0, "imb_20": 0.0,
            "max_bid_usd": 0.0, "max_bid_bps": 0.0, "max_ask_usd": 0.0, "max_ask_bps": 0.0,
            "spoof_detected": False,
        }

    spread_bps = ((best_ask - best_bid) / mid) * 10_000.0
    spoof_detected = False

    if len(snapshots) >= 2:
        prev = snapshots[-2]
        dt_sec = max(0.0, book["ts"] - prev["ts"])
        prev_asks = prev.get("asks", [])[:10]
        if prev_asks and dt_sec < MIN_WALL_HOLD_SEC:
            top_px, top_qty = max(prev_asks, key=lambda x: x[1])
            wall_usd = top_px * top_qty
            curr_qty = next((q for p, q in asks[:15] if abs(p - top_px) < 1e-6), 0.0)
            if wall_usd > tot_d20 * 0.20 and curr_qty < top_qty * SPOOF_PULL_RATIO and (forming_quote_vol * 0.15) < wall_usd * SPOOF_PULL_RATIO:
                spoof_detected = True

        prev_bids = prev.get("bids", [])[:10]
        if not spoof_detected and prev_bids and dt_sec < MIN_WALL_HOLD_SEC:
            top_px, top_qty = max(prev_bids, key=lambda x: x[1])
            wall_usd = top_px * top_qty
            curr_qty = next((q for p, q in bids[:15] if abs(p - top_px) < 1e-6), 0.0)
            if wall_usd > tot_d20 * 0.20 and curr_qty < top_qty * SPOOF_PULL_RATIO and (forming_quote_vol * 0.15) < wall_usd * SPOOF_PULL_RATIO:
                spoof_detected = True

    book_ok = True
    book_reason = "BOOK_OK"
    if spread_bps > MAX_SPREAD_BPS:
        book_ok = False
        book_reason = "WIDE_SPREAD"
    elif tot_d20 < MIN_TOP20_DEPTH_USD:
        book_ok = False
        book_reason = "THIN_BOOK"
    elif spoof_detected:
        book_ok = False
        book_reason = "POSSIBLE_SPOOF_PULL"

    return {
        "book_ok": book_ok, "book_reason": book_reason, "spread_bps": spread_bps,
        "bid_d5": bid_d5, "ask_d5": ask_d5, "imb_5": imb_5,
        "bid_d20": bid_d20, "ask_d20": ask_d20, "tot_d20": tot_d20, "imb_20": imb_20,
        "max_bid_usd": max_bid_usd, "max_bid_bps": max_bid_bps,
        "max_ask_usd": max_ask_usd, "max_ask_bps": max_ask_bps,
        "spoof_detected": spoof_detected,
    }


def log_shock_event(event_type: str, now_ist_str: str, session_tag: str, px: float, val1: float, val2: float, detail: str, event_fields: list):
    now_ep = time.time()
    if (now_ep - EVENT_COOLDOWNS.get(event_type, 0.0)) < 300.0:
        return
    EVENT_COOLDOWNS[event_type] = now_ep
    append_csv(EVENTS_CSV, event_fields, {
        "ts_ist": now_ist_str,
        "session": session_tag,
        "event_type": event_type,
        "price": round(px, 2),
        "metric_1": round(val1, 2),
        "metric_2": round(val2, 2),
        "detail": detail,
    })


def run_loop():
    start_health_server()
    book_snapshots = []
    last_logged_5m_ms = None
    prev_oi_eth = None
    last_heartbeat_epoch = time.time()

    acc_spoof_pulls = 0
    acc_imb5 = []
    acc_imb20 = []
    acc_spreads = []
    acc_peak_bid_wall = 0.0
    acc_peak_ask_wall = 0.0

    candle_fields = [
        "ts_ist", "ts_utc", "candle_open_ms", "session",
        "open", "high", "low", "close", "volume_eth", "quote_vol_usd", "trades_count",
        "body_pct", "upper_wick_pct", "lower_wick_pct", "clv", "absorption_signal",
        "taker_buy_usd", "taker_sell_usd", "candle_net_delta_usd",
        "cvd_15m_usd", "cvd_1h_usd", "cvd_4h_usd", "vol_ratio_1h",
        "vwap_dist_pct", "hi1h_dist_pct", "lo1h_dist_pct", "hi4h_dist_pct", "lo4h_dist_pct",
        "oi_eth", "oi_usd", "oi_source", "oi_chg_5m_eth", "oi_chg_5m_pct", "oi_regime",
        "perp_mark_px", "funding_rate", "perp_spot_basis_bps",
        "delta_mark_px", "delta_oi_pct", "delta_funding_rate", "delta_turnover_24h",
        "spread_bps", "max_spread_bps_5m",
        "imb_top5", "avg_imb_top5_5m", "imb_top20", "avg_imb_top20_5m", "total_depth_20_usd",
        "max_bid_wall_usd", "peak_bid_wall_5m", "max_bid_wall_dist_bps",
        "max_ask_wall_usd", "peak_ask_wall_5m", "max_ask_wall_dist_bps",
        "spoof_pulls_5m", "book_ok", "book_reason",
    ]

    event_fields = ["ts_ist", "session", "event_type", "price", "metric_1", "metric_2", "detail"]

    print("Starting 5m Smart-Money Collector loop...", flush=True)
    send_telegram("5m Smart-Money Collector v2 started | Instant logging + 6h CSV backup active")

    while True:
        try:
            now_utc = datetime.now(timezone.utc)
            now_ist = now_utc.astimezone(IST)
            now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
            session_tag = get_session_tag(now_utc)

            candles = fetch_spot_klines_5m(limit=65)
            book = fetch_spot_orderbook()
            book_snapshots.append(book)
            book_snapshots = book_snapshots[-12:]

            forming = candles[-1]
            ob = analyze_orderbook(book_snapshots, book, forming["quote_vol_usd"])

            if ob["spoof_detected"]:
                acc_spoof_pulls += 1
                log_shock_event("WHALE_SPOOF", now_ist_str, session_tag, forming["close"], ob["max_bid_usd"], ob["max_ask_usd"], "Orderbook wall pulled before fill", event_fields)

            acc_imb5.append(ob["imb_5"])
            acc_imb20.append(ob["imb_20"])
            acc_spreads.append(ob["spread_bps"])
            acc_peak_bid_wall = max(acc_peak_bid_wall, ob["max_bid_usd"])
            acc_peak_ask_wall = max(acc_peak_ask_wall, ob["max_ask_usd"])

            if abs(forming["net_delta_usd"]) >= DELTA_SURGE_5M_USD:
                log_shock_event("DELTA_SURGE_5M", now_ist_str, session_tag, forming["close"], forming["net_delta_usd"], forming["quote_vol_usd"], "Heavy aggressive taker flow in 5m", event_fields)

            if not ob["book_ok"] and ob["book_reason"] in ("WIDE_SPREAD", "THIN_BOOK"):
                log_shock_event(ob["book_reason"], now_ist_str, session_tag, forming["close"], ob["spread_bps"], ob["tot_d20"], "Liquidity stress detected", event_fields)

            if len(candles) >= 52:
                closed = candles[-2]
                closed_ms = closed["open_time"]

                if closed_ms != last_logged_5m_ms:
                    last_logged_5m_ms = closed_ms

                    o, h, l, c = closed["open"], closed["high"], closed["low"], closed["close"]
                    rng = max(h - l, 1e-9)
                    body_pct = ((c - o) / max(o, 1e-9)) * 100.0
                    upper_wick_pct = ((h - max(o, c)) / max(o, 1e-9)) * 100.0
                    lower_wick_pct = ((min(o, c) - l) / max(o, 1e-9)) * 100.0
                    clv = (c - l) / rng

                    net_d = closed["net_delta_usd"]
                    absorption_signal = "NONE"
                    if net_d <= -250_000.0 and c >= o and clv >= 0.60:
                        absorption_signal = "BULL_ABSORB"
                    elif net_d >= 250_000.0 and c <= o and clv <= 0.40:
                        absorption_signal = "BEAR_ABSORB"

                    closed_slice = candles[:-1]
                    cvd_15m = sum(x["net_delta_usd"] for x in closed_slice[-3:])
                    cvd_1h = sum(x["net_delta_usd"] for x in closed_slice[-12:])
                    cvd_4h = sum(x["net_delta_usd"] for x in closed_slice[-48:])

                    avg_5m_vol_1h = sum(x["volume"] for x in closed_slice[-13:-1]) / 12.0
                    vol_ratio_1h = closed["volume"] / max(avg_5m_vol_1h, 1e-9)

                    if vol_ratio_1h >= VOL_SPIKE_MULT:
                        log_shock_event("VOL_EXPLOSION", now_ist_str, session_tag, c, vol_ratio_1h, closed["quote_vol_usd"], "5m volume >= 2.5x 1h avg", event_fields)

                    hi_1h = max(x["high"] for x in closed_slice[-13:-1])
                    lo_1h = min(x["low"] for x in closed_slice[-13:-1])
                    hi_4h = max(x["high"] for x in closed_slice[-49:-1])
                    lo_4h = min(x["low"] for x in closed_slice[-49:-1])

                    day_start = (closed_ms // 86_400_000) * 86_400_000
                    day_c = [x for x in closed_slice if x["open_time"] >= day_start] or closed_slice[-12:]
                    vwap = sum(x["close"] * x["volume"] for x in day_c) / max(sum(x["volume"] for x in day_c), 1e-9)

                    vwap_dist_pct = ((c - vwap) / max(vwap, 1e-9)) * 100.0
                    hi1h_dist_pct = ((c - hi_1h) / max(hi_1h, 1e-9)) * 100.0
                    lo1h_dist_pct = ((c - lo_1h) / max(lo_1h, 1e-9)) * 100.0
                    hi4h_dist_pct = ((c - hi_4h) / max(hi_4h, 1e-9)) * 100.0
                    lo4h_dist_pct = ((c - lo_4h) / max(lo_4h, 1e-9)) * 100.0

                    deriv = fetch_derivatives_metrics(c)
                    curr_oi = deriv["oi_eth"]
                    if prev_oi_eth is not None and prev_oi_eth > 0 and curr_oi > 0:
                        oi_chg_eth = curr_oi - prev_oi_eth
                        oi_chg_pct = (oi_chg_eth / prev_oi_eth) * 100.0
                    else:
                        oi_chg_eth = 0.0
                        oi_chg_pct = 0.0
                    if curr_oi > 0:
                        prev_oi_eth = curr_oi

                    oi_regime = "NEUTRAL"
                    if c > o and oi_chg_pct > 0.05:
                        oi_regime = "LONG_BUILDUP"
                    elif c < o and oi_chg_pct > 0.05:
                        oi_regime = "SHORT_BUILDUP"
                    elif c > o and oi_chg_pct < -0.05:
                        oi_regime = "SHORT_COVERING"
                    elif c < o and oi_chg_pct < -0.05:
                        oi_regime = "LONG_LIQUIDATION"

                    avg_i5 = sum(acc_imb5) / len(acc_imb5) if acc_imb5 else ob["imb_5"]
                    avg_i20 = sum(acc_imb20) / len(acc_imb20) if acc_imb20 else ob["imb_20"]
                    max_sprd_5m = max(acc_spreads) if acc_spreads else ob["spread_bps"]

                    candle_close_ist = datetime.fromtimestamp((closed_ms + 300_000) / 1000.0, tz=IST).strftime("%Y-%m-%d %H:%M:%S IST")
                    candle_close_utc = datetime.fromtimestamp((closed_ms + 300_000) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

                    append_csv(CANDLES_5M_CSV, candle_fields, {
                        "ts_ist": candle_close_ist,
                        "ts_utc": candle_close_utc,
                        "candle_open_ms": closed_ms,
                        "session": session_tag,
                        "open": round(o, 2),
                        "high": round(h, 2),
                        "low": round(l, 2),
                        "close": round(c, 2),
                        "volume_eth": round(closed["volume"], 4),
                        "quote_vol_usd": round(closed["quote_vol_usd"], 2),
                        "trades_count": closed["trades_count"],
                        "body_pct": round(body_pct, 4),
                        "upper_wick_pct": round(upper_wick_pct, 4),
                        "lower_wick_pct": round(lower_wick_pct, 4),
                        "clv": round(clv, 3),
                        "absorption_signal": absorption_signal,
                        "taker_buy_usd": round(closed["taker_buy_usd"], 2),
                        "taker_sell_usd": round(closed["taker_sell_usd"], 2),
                        "candle_net_delta_usd": round(net_d, 2),
                        "cvd_15m_usd": round(cvd_15m, 2),
                        "cvd_1h_usd": round(cvd_1h, 2),
                        "cvd_4h_usd": round(cvd_4h, 2),
                        "vol_ratio_1h": round(vol_ratio_1h, 3),
                        "vwap_dist_pct": round(vwap_dist_pct, 4),
                        "hi1h_dist_pct": round(hi1h_dist_pct, 4),
                        "lo1h_dist_pct": round(lo1h_dist_pct, 4),
                        "hi4h_dist_pct": round(hi4h_dist_pct, 4),
                        "lo4h_dist_pct": round(lo4h_dist_pct, 4),
                        "oi_eth": round(curr_oi, 2),
                        "oi_usd": round(deriv["oi_usd"], 0),
                        "oi_source": deriv["oi_source"],
                        "oi_chg_5m_eth": round(oi_chg_eth, 2),
                        "oi_chg_5m_pct": round(oi_chg_pct, 4),
                        "oi_regime": oi_regime,
                        "perp_mark_px": round(deriv["perp_mark_px"], 2),
                        "funding_rate": deriv["funding_rate"],
                        "perp_spot_basis_bps": round(deriv["perp_spot_basis_bps"], 2),
                        "delta_mark_px": round(deriv["delta_mark_px"], 2),
                        "delta_oi_pct": round(deriv["delta_oi_pct"], 3),
                        "delta_funding_rate": deriv["delta_funding_rate"],
                        "delta_turnover_24h": round(deriv["delta_turnover_24h"], 0),
                        "spread_bps": round(ob["spread_bps"], 2),
                        "max_spread_bps_5m": round(max_sprd_5m, 2),
                        "imb_top5": round(ob["imb_5"], 3),
                        "avg_imb_top5_5m": round(avg_i5, 3),
                        "imb_top20": round(ob["imb_20"], 3),
                        "avg_imb_top20_5m": round(avg_i20, 3),
                        "total_depth_20_usd": round(ob["tot_d20"], 0),
                        "max_bid_wall_usd": round(ob["max_bid_usd"], 0),
                        "peak_bid_wall_5m": round(acc_peak_bid_wall, 0),
                        "max_bid_wall_dist_bps": round(ob["max_bid_bps"], 2),
                        "max_ask_wall_usd": round(ob["max_ask_usd"], 0),
                        "peak_ask_wall_5m": round(acc_peak_ask_wall, 0),
                        "max_ask_wall_dist_bps": round(ob["max_ask_bps"], 2),
                        "spoof_pulls_5m": acc_spoof_pulls,
                        "book_ok": ob["book_ok"],
                        "book_reason": ob["book_reason"],
                    })

                    LATEST_STATS["status"] = "running"
                    LATEST_STATS["last_ist"] = candle_close_ist
                    LATEST_STATS["last_close"] = round(c, 2)
                    LATEST_STATS["last_net_delta_usd"] = round(net_d, 2)
                    LATEST_STATS["last_oi_eth"] = round(curr_oi, 2)
                    LATEST_STATS["last_oi_regime"] = oi_regime
                    LATEST_STATS["last_spread_bps"] = round(ob["spread_bps"], 2)
                    LATEST_STATS["last_error"] = "none"

                    print("Logged 5m candle:", candle_close_ist, "Close:", round(c, 2), "OI_src:", deriv["oi_source"], flush=True)

                    acc_spoof_pulls = 0
                    acc_imb5 = []
                    acc_imb20 = []
                    acc_spreads = []
                    acc_peak_bid_wall = 0.0
                    acc_peak_ask_wall = 0.0

            if (time.time() - last_heartbeat_epoch) >= HEARTBEAT_HOURS * 3600:
                last_heartbeat_epoch = time.time()
                c_cnt = count_lines(CANDLES_5M_CSV)
                e_cnt = count_lines(EVENTS_CSV)
                cap = "6h Backup | 5m Candles: " + str(c_cnt) + " | Shock Events: " + str(e_cnt) + " | ETH $" + str(round(forming["close"], 2))
                send_telegram_file(CANDLES_5M_CSV, cap)

        except Exception as e:
            err_msg = str(e)
            LATEST_STATS["status"] = "error"
            LATEST_STATS["last_error"] = err_msg
            print("Loop error:", err_msg, flush=True)
            if "418" in err_msg or "429" in err_msg:
                time.sleep(300)

        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    run_loop()
