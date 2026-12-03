import os, re, json, time, base64, html, sys
import requests
from concurrent.futures import ThreadPoolExecutor

# ===== CONFIG (GitHub Secrets / env) =====
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://garinc.my.id").rstrip("/")
AI_ENDPOINT = os.getenv("AI_ENDPOINT", "/v1/chat/completions")
AI_API_KEY = os.environ["AI_API_KEY"]
AI_MODEL = os.getenv("AI_MODEL", "claude-opus-5")
TG_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED = {int(x) for x in os.environ["TELEGRAM_CHAT_ID"].replace(" ", "").split(",") if x}
DEADLINE = float(os.getenv("DEADLINE", time.time() + 17400))

API = f"https://api.telegram.org/bot{TG_TOKEN}"
SYMS = ["XAUUSD", "BTCUSD"]
MAX_DIST = {"XAUUSD": 0.02, "BTCUSD": 0.03}  # jarak maks entry dari harga terakhir di chart
MIN_RR, MIN_CONF = 1.5, 70

SYSTEM = """Kamu analis trading profesional (price action + SMC). Kamu menerima SATU foto chart candlestick dan nama market.
Langkah:
1) Deteksi timeframe dari label chart (mis. M5, M15, H1, H4). Jika tidak terlihat, perkirakan dari jarak candle/sumbu waktu.
2) Baca harga terakhir dari sumbu harga/label harga.
3) Analisa struktur: tren, HH/HL/LH/LL, BOS/CHoCH, supply/demand, liquidity sweep, support/resistance, premium/discount. Gunakan juga indikator/gambar zona yang ada di chart.
4) Putuskan sinyal sesuai timeframe yang terdeteksi.
Aturan ketat:
- BUY/SELL hanya bila struktur jelas dan ada konfirmasi. Jika sideways/tidak jelas/berlawanan arah -> WAIT.
- SL di balik struktur/zona invalidasi. TP1 & TP2 di level likuiditas/zona berlawanan. RR TP1 minimal 1.5.
- Semua harga harus sesuai skala sumbu chart. Jangan mengarang angka yang tidak terbaca.
- Jika gambar bukan chart atau jelas tidak sesuai market yang dipilih, set chart_valid=false dan signal=WAIT.
- Jawab HANYA JSON valid tanpa teks lain:
{"chart_valid":true|false,"timeframe":"M15","last_price":number,"bias":"bullish|bearish|range","signal":"BUY|SELL|WAIT","entry":number,"sl":number,"tp1":number,"tp2":number,"confidence":0-100,"reason":"maks 3 kalimat bahasa Indonesia"}
Untuk WAIT isi entry/sl/tp dengan 0."""


def retry(fn, tries=3, delay=8):
    for i in range(1, tries + 1):
        try:
            return fn()
        except Exception as e:
            print(f"[retry {i}/{tries}] {type(e).__name__}: {e}", flush=True)
            if i == tries:
                raise
            time.sleep(delay * i)


def tg(method, timeout=60, **kw):
    r = requests.post(f"{API}/{method}", timeout=timeout, **kw)
    j = r.json()
    if not j.get("ok"):
        raise RuntimeError(f"Telegram {method}: {j.get('description')}")
    return j["result"]


def download(file_id):
    info = tg("getFile", json={"file_id": file_id})
    if info.get("file_size", 0) > 10 * 1024 * 1024:
        raise RuntimeError("File terlalu besar (maks 10MB)")
    path = info["file_path"]
    r = requests.get(f"https://api.telegram.org/file/bot{TG_TOKEN}/{path}", timeout=60)
    r.raise_for_status()
    ext = path.lower().rsplit(".", 1)[-1]
    mime = {"png": "image/png", "webp": "image/webp"}.get(ext, "image/jpeg")
    return r.content, mime


def ask_ai(sym, img, mime):
    b64 = base64.b64encode(img).decode()
    payload = {
        "model": AI_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": [
                {"type": "text", "text": f"Market: {sym}. Analisa chart ini dan beri sinyal JSON."},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]},
        ],
        "temperature": 0.2,
        "max_tokens": 1200,
    }
    r = requests.post(
        AI_BASE_URL + AI_ENDPOINT,
        headers={"Authorization": f"Bearer {AI_API_KEY}", "Content-Type": "application/json"},
        json=payload,
        timeout=180,
    )
    if r.status_code != 200:
        raise RuntimeError(f"AI HTTP {r.status_code}: {r.text[:200]}")
    txt = r.json()["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise RuntimeError(f"AI tidak mengembalikan JSON: {txt[:200]}")
    return json.loads(m.group(0))


def num(v):
    return float(str(v).replace(",", ""))


def validate(sym, s):
    if s.get("chart_valid") is False:
        return "WAIT", f"gambar bukan chart / tidak sesuai {sym}", 0.0
    sig = str(s.get("signal", "WAIT")).upper()
    if sig not in ("BUY", "SELL"):
        return "WAIT", "", 0.0
    try:
        e, sl, tp1, tp2 = (num(s[k]) for k in ("entry", "sl", "tp1", "tp2"))
        conf = float(s.get("confidence", 0))
        last = num(s.get("last_price", e))
    except Exception:
        return "WAIT", "angka tidak terbaca", 0.0
    ok = (sl < e < tp1 <= tp2) if sig == "BUY" else (tp2 <= tp1 < e < sl)
    if not ok:
        return "WAIT", "level SL/TP tidak logis", 0.0
    rr = abs(tp1 - e) / abs(e - sl)
    if rr < MIN_RR:
        return "WAIT", f"RR {rr:.2f} < {MIN_RR}", rr
    if conf < MIN_CONF:
        return "WAIT", f"confidence {conf:.0f} < {MIN_CONF}", rr
    if last > 0 and abs(e - last) / last > MAX_DIST[sym]:
        return "WAIT", "entry terlalu jauh dari harga", rr
    return sig, "", rr


def format_msg(sym, s):
    sig, note, rr = validate(sym, s)
    tf = html.escape(str(s.get("timeframe", "?")))
    bias = html.escape(str(s.get("bias", "-")))
    reason = html.escape(str(s.get("reason", "-")))
    last = s.get("last_price", "-")
    if sig == "WAIT":
        extra = f"\nCatatan: {html.escape(note)}" if note else ""
        return f"⚪ <b>WAIT {sym}</b> ({tf})\nHarga: {last} | Bias: {bias}\n{reason}{extra}"
    icon = "🟢" if sig == "BUY" else "🔴"
    return (
        f"{icon} <b>{sig} {sym}</b> ({tf})\n"
        f"Harga: {last} | Bias: {bias}\n"
        f"Entry: <code>{num(s['entry']):g}</code>\n"
        f"SL: <code>{num(s['sl']):g}</code>\n"
        f"TP1: <code>{num(s['tp1']):g}</code>\n"
        f"TP2: <code>{num(s['tp2']):g}</code>\n"
        f"RR: {rr:.2f} | Confidence: {s.get('confidence', 0)}%\n\n{reason}\n\n"
        f"⚠️ Bukan saran finansial. Gunakan manajemen risiko."
    )


def allowed(msg):
    return msg["chat"]["id"] in ALLOWED or msg.get("from", {}).get("id") in ALLOWED


def on_message(m):
    if not allowed(m):
        return
    fid = None
    if m.get("photo"):
        fid = m["photo"][-1]["file_id"]
    elif m.get("document") and str(m["document"].get("mime_type", "")).startswith("image/"):
        fid = m["document"]["file_id"]
    if not fid:
        if str(m.get("text", "")).startswith("/start"):
            tg("sendMessage", json={"chat_id": m["chat"]["id"], "text": "Kirim foto chart, lalu pilih market."})
        return
    kb = {"inline_keyboard": [[
        {"text": "🥇 XAUUSD", "callback_data": "XAUUSD"},
        {"text": "₿ BTCUSD", "callback_data": "BTCUSD"},
    ]]}
    tg("sendMessage", json={
        "chat_id": m["chat"]["id"],
        "text": "Pilih market untuk chart ini:",
        "reply_to_message_id": m["message_id"],
        "reply_markup": kb,
    })


def on_callback(cb):
    msg = cb["message"]
    if not allowed(msg) and cb["from"]["id"] not in ALLOWED:
        return
    sym = cb.get("data")
    if sym not in SYMS:
        return
    try:
        tg("answerCallbackQuery", json={"callback_query_id": cb["id"]})
    except Exception:
        pass
    chat_id, mid = msg["chat"]["id"], msg["message_id"]

    def edit(text):
        tg("editMessageText", json={"chat_id": chat_id, "message_id": mid, "text": text, "parse_mode": "HTML"})

    orig = msg.get("reply_to_message") or {}
    fid = None
    if orig.get("photo"):
        fid = orig["photo"][-1]["file_id"]
    elif orig.get("document"):
        fid = orig["document"]["file_id"]
    if not fid:
        edit("Chart tidak ditemukan. Kirim ulang fotonya.")
        return
    edit(f"⏳ Menganalisa {sym}...")
    try:
        img, mime = retry(lambda: download(fid))
        s = retry(lambda: ask_ai(sym, img, mime))
        edit(format_msg(sym, s))
    except Exception as e:
        print(f"ERR {sym}: {e}", flush=True)
        edit(f"❌ Gagal analisa: {html.escape(str(e)[:200])}")


def safe(fn, arg):
    try:
        fn(arg)
    except Exception as e:
        print(f"ERR handler: {type(e).__name__}: {e}", flush=True)


def main():
    tg("deleteWebhook", json={"drop_pending_updates": False})
    pool = ThreadPoolExecutor(4)
    offset = None
    print("Bot aktif", flush=True)
    while time.time() < DEADLINE:
        try:
            ups = tg("getUpdates", timeout=45, json={
                "offset": offset, "timeout": 30, "allowed_updates": ["message", "callback_query"]})
        except Exception as e:
            print(f"poll error: {e}", flush=True)
            time.sleep(5)
            continue
        for u in ups:
            offset = u["update_id"] + 1
            if "message" in u:
                pool.submit(safe, on_message, u["message"])
            elif "callback_query" in u:
                pool.submit(safe, on_callback, u["callback_query"])
    pool.shutdown(wait=True)
    if offset:  # konfirmasi update terakhir agar tidak diproses ulang
        try:
            tg("getUpdates", json={"offset": offset, "timeout": 0})
        except Exception:
            pass
    print("Deadline tercapai, keluar.", flush=True)


if __name__ == "__main__":
    main()
