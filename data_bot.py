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
OKX_SPOT = "ETH-USDT"
OKX_SWAP = "ETH-USDT-SWAP"
DELTA_SYM = "ETHUSD"

POLL_SEC = 15
BACKUP_HOURS = 6
MIN_DEPTH20_USD = 250_000.0
MAX_SPREAD_BPS = 8.0
SPOOF_RATIO = 0.25
DELTA_SURGE_USD = 1_500_000.0
VOL_SPIKE_MULT = 2.5

DATA_DIR = os.getenv("DATA_DIR", "bot_data")
CANDLES_CSV = os.path.join(DATA_DIR, "candles_5m_log.csv")
EVENTS_CSV = os.path.join(DATA_DIR, "events_log.csv")
TG_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
PORT = int(os.getenv("PORT", "10000"))
# ==========================================

os.makedirs(DATA_DIR, exist_ok=True)
IST = timezone(timedelta(hours=5, minutes=30))
COOLDOWNS = {}
STATS = {
    "status": "starting",
    "candles_5m": 0,
    "events": 0,
    "last_ist": "",
    "last_close": 0.0,
    "last_delta_usd": 0.0,
    "last_oi_eth": 0.0,
    "oi_regime": "NEUTRAL",
    "last_error": "none",
}


def row_count(path):
    if not os.path.exists(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            return max(0, sum(1 for _ in f) - 1)
    except Exception:
        return 0


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        p = urllib.parse.urlparse(self.path).path
        if p == "/files":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            cc, ec = row_count(CANDLES_CSV), row_count(EVENTS_CSV)
            ckb = round(os.path.getsize(CANDLES_CSV) / 1024.0, 1) if os.path.exists(CANDLES_CSV) else 0.0
            ekb = round(os.path.getsize(EVENTS_CSV) / 1024.0, 1) if os.path.exists(EVENTS_CSV) else 0.0
            html = "<html><body style='font-family:sans-serif;padding:20px;'><h2>ETH 5m Smart-Money Collector</h2><p>Last 5m: " + str(STATS["last_ist"]) + " | Close: $" + str(STATS["last_close"]) + " | Regime: " + str(STATS["oi_regime"]) + "</p><p><b>5m Candles:</b> " + str(cc) + " (" + str(ckb) + " KB) - <a href='/download/candles_5m_log.csv'>Download 5m CSV</a></p><p><b>Shock Events:</b> " + str(ec) + " (" + str(ekb) + " KB) - <a href='/download/events_log.csv'>Download Events CSV</a></p><p>Status: " + str(STATS["status"]) + " | Error: " + str(STATS["last_error"]) + "</p></body></html>"
            self.wfile.write(html.encode("utf-8"))
            return
        if p.startswith("/download/"):
            fn = os.path.basename(p)
            mp = {"candles_5m_log.csv": CANDLES_CSV, "events_log.csv": EVENTS_CSV}
            if fn in mp and os.path.exists(mp[fn]):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", "attachment; filename=" + fn)
                self.end_headers()
                with open(mp[fn], "rb") as f:
                    self.wfile.write(f.read())
                return
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not ready")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        STATS["candles_5m"] = row_count(CANDLES_CSV)
        STATS["events"] = row_count(EVENTS_CSV)
        self.wfile.write(json.dumps(STATS).encode("utf-8"))

    def log_message(self, fmt, *args):
        return


def get_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def tg_msg(text):
    if not TG_TOKEN or not TG_CHAT:
        return
    try:
        data = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": text}).encode("utf-8")
        req = urllib.request.Request("https://api.telegram.org/bot" + TG_TOKEN + "/sendMessage", data=data, method="POST")
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read()
    except Exception:
        pass


def tg_file(path, caption):
    if not TG_TOKEN or not TG_CHAT or not os.path.exists(path):
        return
    try:
        b = "----Boundary7MA4YWxkTrZu0gW"
        with open(path, "rb") as f:
            fb = f.read()
        body = (
            ("--" + b + "\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n" + TG_CHAT + "\r\n").encode("utf-8")
            + ("--" + b + "\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n" + caption + "\r\n").encode("utf-8")
            + ("--" + b + "\r\nContent-Disposition: form-data; name=\"document\"; filename=\"" + os.path.basename(path) + "\"\r\nContent-Type: text/csv\r\n\r\n").encode("utf-8")
            + fb
            + ("\r\n--" + b + "--\r\n").encode("utf-8")
        )
        req = urllib.request.Request("https://api.telegram.org/bot" + TG_TOKEN + "/sendDocument", data=body, method="POST")
        req.add_header("Content-Type", "multipart/form-data; boundary=" + b)
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
    except Exception:
        pass


def add_csv(path, fields, row):
    exists = os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            w.writeheader()
        w.writerow(row)


def session_name(dt_utc):
    h = dt_utc.hour
    if h < 7:
        return "ASIAN"
    if h < 12:
        return "LONDON_EARLY"
    if h < 17:
        return "LONDON_US_OVERLAP"
    if h < 21:
        return "US_MAIN"
    return "LATE_US"


def fetch_candles_5m():
    raw = get_json("https://www.okx.com/api/v5/market/candles?instId=" + OKX_SPOT + "&bar=5m&limit=65")
    rows = raw.get("data", [])
    rows.reverse()
    tmap = {}
    try:
        tr = get_json("https://www.okx.com/api/v5/rubik/stat/taker-volume?ccy=ETH&instType=SPOT&period=5m", timeout=5)
        for x in tr.get("data", []):
            tmap[int(x[0])] = (float(x[1]), float(x[2]))
    except Exception:
        pass
    out = []
    for k in rows:
        ts = int(k[0])
        o, h, l, c, v = float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])
        qv = float(k[7]) if len(k) > 7 and k[7] else (v * c)
        if ts in tmap:
            se, be = tmap[ts]
            tb, tsell = be * c, se * c
        else:
            br = min(max((c - l) / max(h - l, 1e-9), 0.05), 0.95)
            tb = qv * br
            tsell = max(0.0, qv - tb)
        out.append({"ms": ts, "o": o, "h": h, "l": l, "c": c, "v": v, "qv": qv, "tb": tb, "ts": tsell, "delta": tb - tsell})
    return out


def fetch_book_and_deriv(spot_px):
    bk = get_json("https://www.okx.com/api/v5/market/books?instId=" + OKX_SPOT + "&sz=20")
    it = bk.get("data", [{}])[0]
    bids = [(float(x[0]), float(x[1])) for x in it.get("bids", [])]
    asks = [(float(x[0]), float(x[1])) for x in it.get("asks", [])]
    bb = bids[0][0] if bids else 0.0
    ba = asks[0][0] if asks else 0.0
    mid = (bb + ba) / 2.0 if (bb and ba) else spot_px

    d = {"oi_eth": 0.0, "oi_usd": 0.0, "fr": 0.0, "basis_bps": 0.0, "d_mark": spot_px, "d_oi_pct": 0.0, "d_fr": 0.0}
    try:
        oi = get_json("https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId=" + OKX_SWAP, timeout=5).get("data", [])
        if oi:
            d["oi_eth"] = float(oi[0].get("oiCcy", 0.0))
            d["oi_usd"] = d["oi_eth"] * spot_px
        fr = get_json("https://www.okx.com/api/v5/public/funding-rate?instId=" + OKX_SWAP, timeout=5).get("data", [])
        if fr:
            d["fr"] = float(fr[0].get("fundingRate", 0.0))
        tk = get_json("https://www.okx.com/api/v5/market/ticker?instId=" + OKX_SWAP, timeout=5).get("data", [])
        if tk and tk[0].get("last") and spot_px > 0:
            d["basis_bps"] = ((float(tk[0]["last"]) - spot_px) / spot_px) * 10_000.0
    except Exception:
        pass
    try:
        dt = get_json("https://api.india.delta.exchange/v2/tickers/" + DELTA_SYM, timeout=5).get("result", {})
        if dt.get("mark_price"):
            d["d_mark"] = float(dt["mark_price"])
        if dt.get("oi_change_percentage"):
            d["d_oi_pct"] = float(dt["oi_change_percentage"])
        if dt.get("funding_rate"):
            d["d_fr"] = float(dt["funding_rate"])
    except Exception:
        pass
    return {"ts": time.time(), "bb": bb, "ba": ba, "mid": mid, "bids": bids, "asks": asks}, d


def log_event(etype, ist_s, sess, px, m1, m2, detail, efields):
    now = time.time()
    if now - COOLDOWNS.get(etype, 0.0) < 300.0:
        return
    COOLDOWNS[etype] = now
    add_csv(EVENTS_CSV, efields, {"ts_ist": ist_s, "session": sess, "event_type": etype, "price": round(px, 2), "m1": round(m1, 2), "m2": round(m2, 2), "detail": detail})


def run_loop():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    snaps = []
    last_ms = None
    prev_oi = None
    last_bkp = time.time()
    spoofs, i5_list, i20_list, sprd_list, pk_bid, pk_ask = 0, [], [], [], 0.0, 0.0

    cfields = [
        "ts_ist", "ts_utc", "open_ms", "session", "open", "high", "low", "close",
        "vol_eth", "quote_usd", "body_pct", "uwick_pct", "lwick_pct", "clv", "absorb",
        "taker_buy_usd", "taker_sell_usd", "net_delta_usd", "cvd_15m", "cvd_1h", "cvd_4h",
        "vol_ratio_1h", "vwap_dist_pct", "hi1h_dist_pct", "lo1h_dist_pct",
        "oi_eth", "oi_usd", "oi_chg_5m_pct", "oi_regime", "funding_rate", "basis_bps",
        "delta_mark", "delta_oi_pct", "delta_fr", "spread_bps", "max_spread_5m",
        "imb_top5", "imb_top20", "depth20_usd", "max_bid_wall", "peak_bid_5m",
        "max_ask_wall", "peak_ask_5m", "spoof_pulls_5m",
    ]
    efields = ["ts_ist", "session", "event_type", "price", "m1", "m2", "detail"]

    print("Collector started (OKX + Delta)...", flush=True)
    tg_msg("5m Smart-Money Collector live | OKX + Delta Exchange active")

    while True:
        try:
            nu = datetime.now(timezone.utc)
            ni = nu.astimezone(IST)
            ist_s = ni.strftime("%Y-%m-%d %H:%M:%S IST")
            sess = session_name(nu)

            candles = fetch_candles_5m()
            form = candles[-1]
            book, deriv = fetch_book_and_deriv(form["c"])
            snaps.append(book)
            snaps = snaps[-10:]

            bids, asks, mid = book["bids"], book["asks"], book["mid"]
            bd5, ad5 = sum(p * q for p, q in bids[:5]), sum(p * q for p, q in asks[:5])
            bd20, ad20 = sum(p * q for p, q in bids[:20]), sum(p * q for p, q in asks[:20])
            tot20 = bd20 + ad20
            imb5 = (bd5 - ad5) / max(bd5 + ad5, 1e-9)
            imb20 = (bd20 - ad20) / max(tot20, 1e-9)
            sprd = ((book["ba"] - book["bb"]) / max(mid, 1e-9)) * 10_000.0
            mbid = max((p * q for p, q in bids[:20]), default=0.0)
            mask = max((p * q for p, q in asks[:20]), default=0.0)

            spoof_now = False
            if len(snaps) >= 2 and (book["ts"] - snaps[-2]["ts"]) < 20.0:
                for side_key, curr_side in [("asks", asks), ("bids", bids)]:
                    prev_side = snaps[-2].get(side_key, [])[:10]
                    if prev_side:
                        tpx, tqty = max(prev_side, key=lambda x: x[1])
                        wusd = tpx * tqty
                        cqty = next((q for p, q in curr_side[:15] if abs(p - tpx) < 1e-6), 0.0)
                        if wusd > tot20 * 0.20 and cqty < tqty * SPOOF_RATIO and (form["qv"] * 0.15) < wusd * SPOOF_RATIO:
                            spoof_now = True

            if spoof_now:
                spoofs += 1
                log_event("WHALE_SPOOF", ist_s, sess, form["c"], mbid, mask, "Wall pulled before fill", efields)
            if abs(form["delta"]) >= DELTA_SURGE_USD:
                log_event("DELTA_SURGE_5M", ist_s, sess, form["c"], form["delta"], form["qv"], "Heavy 5m taker flow", efields)
            if sprd > MAX_SPREAD_BPS or tot20 < MIN_DEPTH20_USD:
                log_event("LIQUIDITY_STRESS", ist_s, sess, form["c"], sprd, tot20, "Wide spread or thin book", efields)

            i5_list.append(imb5)
            i20_list.append(imb20)
            sprd_list.append(sprd)
            pk_bid = max(pk_bid, mbid)
            pk_ask = max(pk_ask, mask)

            if len(candles) >= 52:
                cl = candles[-2]
                if cl["ms"] != last_ms:
                    last_ms = cl["ms"]
                    o, h, l, c = cl["o"], cl["h"], cl["l"], cl["c"]
                    bp = ((c - o) / max(o, 1e-9)) * 100.0
                    uw = ((h - max(o, c)) / max(o, 1e-9)) * 100.0
                    lw = ((min(o, c) - l) / max(o, 1e-9)) * 100.0
                    clv = (c - l) / max(h - l, 1e-9)
                    ab = "BULL_ABSORB" if (cl["delta"] <= -250_000 and c >= o and clv >= 0.6) else ("BEAR_ABSORB" if (cl["delta"] >= 250_000 and c <= o and clv <= 0.4) else "NONE")

                    sl = candles[:-1]
                    c15 = sum(x["delta"] for x in sl[-3:])
                    c1h = sum(x["delta"] for x in sl[-12:])
                    c4h = sum(x["delta"] for x in sl[-48:])
                    vr = cl["v"] / max(sum(x["v"] for x in sl[-13:-1]) / 12.0, 1e-9)
                    if vr >= VOL_SPIKE_MULT:
                        log_event("VOL_EXPLOSION", ist_s, sess, c, vr, cl["qv"], "5m vol >= 2.5x 1h avg", efields)

                    hi1, lo1 = max(x["h"] for x in sl[-13:-1]), min(x["l"] for x in sl[-13:-1])
                    ds = (cl["ms"] // 86_400_000) * 86_400_000
                    dc = [x for x in sl if x["ms"] >= ds] or sl[-12:]
                    vwap = sum(x["c"] * x["v"] for x in dc) / max(sum(x["v"] for x in dc), 1e-9)

                    coi = deriv["oi_eth"]
                    oip = ((coi - prev_oi) / prev_oi) * 100.0 if (prev_oi and prev_oi > 0 and coi > 0) else 0.0
                    if coi > 0:
                        prev_oi = coi
                    reg = "LONG_BUILDUP" if (c > o and oip > 0.05) else ("SHORT_BUILDUP" if (c < o and oip > 0.05) else ("SHORT_COVERING" if (c > o and oip < -0.05) else ("LONG_LIQUIDATION" if (c < o and oip < -0.05) else "NEUTRAL")))

                    c_ist = datetime.fromtimestamp((cl["ms"] + 300_000) / 1000.0, tz=IST).strftime("%Y-%m-%d %H:%M:%S IST")
                    c_utc = datetime.fromtimestamp((cl["ms"] + 300_000) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

                    add_csv(CANDLES_CSV, cfields, {
                        "ts_ist": c_ist, "ts_utc": c_utc, "open_ms": cl["ms"], "session": sess,
                        "open": round(o, 2), "high": round(h, 2), "low": round(l, 2), "close": round(c, 2),
                        "vol_eth": round(cl["v"], 4), "quote_usd": round(cl["qv"], 2),
                        "body_pct": round(bp, 4), "uwick_pct": round(uw, 4), "lwick_pct": round(lw, 4),
                        "clv": round(clv, 3), "absorb": ab,
                        "taker_buy_usd": round(cl["tb"], 2), "taker_sell_usd": round(cl["ts"], 2),
                        "net_delta_usd": round(cl["delta"], 2), "cvd_15m": round(c15, 2),
                        "cvd_1h": round(c1h, 2), "cvd_4h": round(c4h, 2), "vol_ratio_1h": round(vr, 3),
                        "vwap_dist_pct": round(((c - vwap) / max(vwap, 1e-9)) * 100.0, 4),
                        "hi1h_dist_pct": round(((c - hi1) / max(hi1, 1e-9)) * 100.0, 4),
                        "lo1h_dist_pct": round(((c - lo1) / max(lo1, 1e-9)) * 100.0, 4),
                        "oi_eth": round(coi, 2), "oi_usd": round(deriv["oi_usd"], 0),
                        "oi_chg_5m_pct": round(oip, 4), "oi_regime": reg,
                        "funding_rate": deriv["fr"], "basis_bps": round(deriv["basis_bps"], 2),
                        "delta_mark": round(deriv["d_mark"], 2), "delta_oi_pct": round(deriv["d_oi_pct"], 3),
                        "delta_fr": deriv["d_fr"], "spread_bps": round(sprd, 2),
                        "max_spread_5m": round(max(sprd_list) if sprd_list else sprd, 2),
                        "imb_top5": round(imb5, 3), "imb_top20": round(imb20, 3),
                        "depth20_usd": round(tot20, 0), "max_bid_wall": round(mbid, 0),
                        "peak_bid_5m": round(pk_bid, 0), "max_ask_wall": round(mask, 0),
                        "peak_ask_5m": round(pk_ask, 0), "spoof_pulls_5m": spoofs,
                    })

                    STATS["status"] = "running"
                    STATS["last_ist"] = c_ist
                    STATS["last_close"] = round(c, 2)
                    STATS["last_delta_usd"] = round(cl["delta"], 2)
                    STATS["last_oi_eth"] = round(coi, 2)
                    STATS["oi_regime"] = reg
                    STATS["last_error"] = "none"
                    print("Logged 5m:", c_ist, "Close:", round(c, 2), "OI:", round(coi, 1), flush=True)
                    spoofs, i5_list, i20_list, sprd_list, pk_bid, pk_ask = 0, [], [], [], 0.0, 0.0

            if (time.time() - last_bkp) >= BACKUP_HOURS * 3600:
                last_bkp = time.time()
                tg_file(CANDLES_CSV, "6h Backup | 5m Candles: " + str(row_count(CANDLES_CSV)) + " | ETH $" + str(round(form["c"], 2)))

        except Exception as e:
            STATS["status"] = "error"
            STATS["last_error"] = str(e)
            print("Loop error:", e, flush=True)

        time.sleep(POLL_SEC)


if __name__ == "__main__":
    run_loop()
