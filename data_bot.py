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
SYMBOL_OKX_SPOT = "ETH-USDT"
SYMBOL_OKX_SWAP = "ETH-USDT-SWAP"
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

API_STATE = {
    "binance_spot_skip_until": 0.0,
    "binance_fapi_skip_until": 0.0,
}
EVENT_COOLDOWNS = {}

LATEST_STATS = {
    "status": "starting",
    "data_source": "INIT",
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
            html = "<html><body style='font-family:sans-serif;padding:20px;'><h2>ETH 5m Smart-Money Collector</h2><p>Feed: <b>" + str(LATEST_STATS["data_source"]) + "</b> | Last 5m: " + str(LATEST_STATS["last_ist"]) + " | Close: $" + str(LATEST_STATS["last_close"]) + " | Regime: " + str(LATEST_STATS["last_oi_regime"]) + "</p><p><b>5m Candles Logged:</b> " + str(c_cnt) + " (" + str(c_kb) + " KB) - <a href='/download/candles_5m_log.csv'>Download 5m CSV</a></p><p><b>Market Shock Events:</b> " + str(e_cnt) + " (" + str(e_kb) + " KB) - <a href='/download/events_log.csv'>Download Events CSV</a></p><p>Status: " + str(LATEST_STATS["status"]) + " | Last Error: " + str(LATEST_STATS["last_error"]) + "</p></body></html>"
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
            "data_source": LATEST_STATS["data_source"],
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


def fetch_okx_klines_5m(limit: int = 65):
    url = "https://www.okx.com/api/v5/market/candles?instId=" + SYMBOL_OKX_SPOT + "&bar=5m&limit=" + str(limit)
    raw = http_get_json(url, timeout=8)
    rows = raw.get("data", [])
    rows.reverse()

    taker_map = {}
    try:
        t_url = "https://www.okx.com/api/v5/rubik/stat/taker-volume?ccy=ETH&instType=SPOT&period=5m"
        t_raw = http_get_json(t_url, timeout=6)
        for item in t_raw.get("data", []):
            taker_map[int(item[0])] = (float(item[1]), float(item[2]))
    except Exception:
        pass

    candles = []
    for k in rows:
        ts_ms = int(k[0])
        o = float(k[1])
        h = float(k[2])
        l = float(k[3])
        c = float(k[4])
        v = float(k[5])
        q_vol = float(k[7]) if len(k) > 7 and k[7] else (v * c)

        if ts_ms in taker_map:
            sell_eth, buy_eth = taker_map[ts_ms]
            taker_buy_quote = buy_eth * c
            taker_sell_quote = sell_eth * c
        else:
            rng = max(h - l, 1e-9)
            buy_ratio = min(max((c - l) / rng, 0.05), 0.95)
            taker_buy_quote = q_vol * buy_ratio
            taker_sell_quote = max(0.0, q_vol - taker_buy_quote)

        net_delta_usd = taker_buy_quote - taker_sell_quote
        candles.append({
            "open_time": ts_ms,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": v,
            "quote_vol_usd": q_vol,
            "trades_count": 0,
            "taker_buy_usd": taker_buy_quote,
            "taker_sell_usd": taker_sell_quote,
            "net_delta_usd": net_delta_usd,
        })
    return candles


def fetch_spot_klines_5m(limit: int = 65):
    now_ep = time.time()
    if now_ep >= API_STATE["binance_spot_skip_until"]:
        try:
            url = "https://data-api.binance.vision/api/v3/klines?symbol=" + SYMBOL_BINANCE + "&interval=5m&limit=" + str(limit)
            raw = http_get_json(url, timeout=6)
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
            return candles, "BINANCE"
        except Exception as e:
            err_s = str(e)
            if "418" in err_s or "429" in err_s or "451" in err_s or "403" in err_s:
                API_STATE["binance_spot_skip_until"] = now_ep + 1800.0
                print("Binance Spot blocked (" + err_s + "), switching to OKX feed", flush=True)

    return fetch_okx_klines_5m(limit=limit), "OKX"


def fetch_okx_orderbook():
    raw = http_get_json("https://www.okx.com/api/v5/market/books?instId=" + SYMBOL_OKX_SPOT + "&sz=20", timeout=8)
    arr = raw.get("data", [])
    item = arr[0] if arr else {}
    bids = [(float(x[0]), float(x[1])) for x in item.get("bids", [])]
    asks = [(float(x[0]), float(x[1])) for x in item.get("asks", [])]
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


def fetch_spot_orderbook():
    now_ep = time.time()
    if now_ep >= API_STATE["binance_spot_skip_until"]:
        try:
            depth = http_get_json("https://data-api.binance.vision/api/v3/depth?symbol=" + SYMBOL_BINANCE + "&limit=20", timeout=6)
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
        except Exception as e:
            err_s = str(e)
            if "418" in err_s or "429" in err_s or "451" in err_s or "403" in err_s:
                API_STATE["binance_spot_skip_until"] = now_ep + 1800.0

    return fetch_okx_orderbook()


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
    if now_ep >= API_STATE["binance_fapi_skip_until"]:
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
                API_STATE["binance_fapi_skip_until"] = now_ep + 1800.0

    if res["oi_eth"] <= 0:
        try:
            okx_oi = http_get_json("https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId=" + SYMBOL_OKX_SWAP, timeout=6)
            arr = okx_oi.get("data", [])
            if arr:
                oi_eth = float(arr[0].get("oiCcy", 0.0))
                if oi_eth > 0:
                    res["oi_eth"] = oi_eth
                    res["oi_usd"] = oi_eth * spot_px
                    res["oi_source"] = "OKX"

            okx_fr = http_get_json("https://www.okx.com/api/v5/public/funding-rate?instId=" + SYMBOL_OKX_SWAP, timeout=6)
            f_arr = okx_fr.get("data", [])
            if f_arr:
                res["funding_rate"] = float(f_arr[0].get("fundingRate", 0.0))

            okx_tk = http_get_json("https://www.okx.com/api/v5/market/ticker?instId=" + SYMBOL_OKX_SWAP, timeout=6)
            t_arr = okx_tk.get("data", [])
            if t_arr and t_arr[0].get("last"):
                m_px = float(t_arr[0]["last"])
                res["perp_mark_px"] = m_px
                if spot_px > 0:
                    res["perp_spot_basis_bps"] = ((m_px - spot_px) / spot_px) * 10_000.0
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


def r
