import os, re, json, time, base64, html, threading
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
N_PHOTOS = 3                 # wajib tepat 3 foto (3 timeframe)
SESSION_TTL = 1800           # sesi foto kedaluwarsa 30 menit
MAX_DIST = {"XAUUSD": 0.02, "BTCUSD": 0.03}
MIN_RR, MIN_PROB = 1.5, 65   # eksekusi hanya bila peluang sisi dominan >= 65% dan RR >= 1.5

SYSTEM = """Kamu analis trading profesional (price action + SMC). Kamu menerima TIGA foto chart candlestick dari market yang sama dengan timeframe berbeda (urutan gambar acak) dan nama market.
Langkah:
1) Deteksi timeframe tiap gambar dari label/sumbu waktu (mis. M5, M15, H1, H4, D1). Urutkan mental dari HTF ke LTF.
2) Baca harga terakhir dari sumbu/label harga.
3) HTF: bias & tren utama. TF tengah: struktur (HH/HL/LH/LL, BOS/CHoCH, supply/demand, liquidity). LTF: konfirmasi & presisi entry. Gunakan juga indikator/zona yang tergambar.
4) Gabungkan ketiganya (confluence) menjadi peluang BUY vs SELL sesuai keadaan market saat ini.
Aturan ketat:
- prob_buy + prob_sell = 100. Jika TF saling bertentangan atau market sideways, peluang dibuat mendekati seimbang.
- signal = keputusan eksekusi SEKARANG. BUY/SELL hanya bila sisi dominan searah HTF + struktur dan ada konfirmasi di LTF; selain itu WAIT.
- setup = rencana terbaik untuk sisi dengan peluang lebih besar. SELALU isi setup walau signal=WAIT (sebagai skenario bersyarat), dengan tipe order (limit/stop/market) yang paling masuk akal. Isi trigger dengan syarat konkret yang harus terpenuhi sebelum entry (zona harga + pola candle/TF konfirmasi), contoh: "Tunggu retest 3677-3680 + candle M5 bullish close".
- SL di balik struktur/zona invalidasi. TP1 & TP2 di level likuiditas/zona berlawanan. RR TP1 minimal 1.5.
- Semua harga harus sesuai skala sumbu chart. Jangan mengarang angka yang tidak terbaca.
- Jika gambar bukan chart, bukan market yang sama, atau dua gambar punya timeframe sama, set chart_valid=false dan signal=WAIT.
- Jawab HANYA JSON valid tanpa teks lain:
{"chart_valid":true|false,"last_price":number,"tf":[{"tf":"H4","bias":"bullish|bearish|range","note":"maks 12 kata"},{"tf":"H1","bias":"...","note":"..."},{"tf":"M15","bias":"...","note":"..."}],"prob_buy":0-100,"prob_sell":0-100,"signal":"BUY|SELL|WAIT","setup":{"side":"BUY|SELL","order":"buy limit|sell limit|buy stop|sell stop|buy market|sell market","entry":number,"sl":number,"tp1":number,"tp2":number,"trigger":"syarat konkret maks 20 kata"},"reason":"maks 3 kalimat bahasa Indonesia, TANPA angka entry/SL/TP"}"""

sessions = {}   # chat_id -> {"files": [], "ts": float, "status": msg_id, "warned": bool}
lock = threading.Lock()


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


def ask_ai(sym, imgs):
    content = [{"type": "text", "text": f"Market: {sym}. Berikut {len(imgs)} chart dengan timeframe berbeda. Analisa gabungan dan beri JSON."}]
    for img, mime in imgs:
        b64 = base64.b64encode(img).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    payload = {
        "model": AI_MODEL,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}],
        "temperature": 0.2,
        "max_tokens": 1500,
    }
    r = requests.post(
        AI_BASE_URL + AI_ENDPOINT,
        headers={"Authorization": f"Bearer {AI_API_KEY}", "Content-Type": "application/json"},
        json=payload,
        timeout=240,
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


def get_setup(sym, s, pb, ps):
    """Rencana entry/SL/TP untuk sisi dominan; None bila tidak valid."""
    st = s.get("setup") or {}
    side = str(st.get("side", "")).upper()
    if side not in ("BUY", "SELL"):
        side = "BUY" if pb >= ps else "SELL"
    try:
        e, sl, tp1, tp2 = (num(st[k]) for k in ("entry", "sl", "tp1", "tp2"))
        last = num(s.get("last_price", e))
    except Exception:
        return None
    ok = (sl < e < tp1 <= tp2) if side == "BUY" else (tp2 <= tp1 < e < sl)
    if not ok:
        return None
    if last > 0 and abs(e - last) / last > MAX_DIST[sym]:
        return None
    return {"side": side, "order": str(st.get("order", f"{side.lower()} limit")),
            "entry": e, "sl": sl, "tp1": tp1, "tp2": tp2, "rr": abs(tp1 - e) / abs(e - sl),
            "trigger": str(st.get("trigger", "")).strip()}


def decide(sym, s):
    """return (signal, note, setup, prob_buy, prob_sell)"""
    if s.get("chart_valid") is False:
        return "WAIT", "gambar bukan chart / TF sama / beda market", None, None, None
    try:
        pb, ps = num(s["prob_buy"]), num(s["prob_sell"])
        pb = round(pb / (pb + ps) * 100)
        ps = 100 - pb
    except Exception:
        return "WAIT", "peluang tidak terbaca", None, None, None
    setup = get_setup(sym, s, pb, ps)
    sig = str(s.get("signal", "WAIT")).upper()
    if sig not in ("BUY", "SELL"):
        return "WAIT", "syarat trigger belum terpenuhi", setup, pb, ps
    if (pb if sig == "BUY" else ps) < MIN_PROB:
        return "WAIT", f"peluang {sig} < {MIN_PROB}%", setup, pb, ps
    if setup is None or setup["side"] != sig:
        return "WAIT", "level entry/SL/TP tidak valid", setup, pb, ps
    if setup["rr"] < MIN_RR:
        return "WAIT", f"RR {setup['rr']:.2f} < {MIN_RR}", setup, pb, ps
    return sig, "", setup, pb, ps


def setup_lines(st):
    ic = "🟢" if st["side"] == "BUY" else "🔴"
    return (
        f"{ic} Entry: {html.escape(st['order'])} di <code>{st['entry']:g}</code>\n"
        f"🛑 SL: <code>{st['sl']:g}</code>\n"
        f"🎯 TP1: <code>{st['tp1']:g}</code> (RR {st['rr']:.1f})\n"
        f"🎯 TP2: <code>{st['tp2']:g}</code>"
        + (f"\n⏳ Trigger: {html.escape(st['trigger'])}" if st["trigger"] else "")
    )


def format_msg(sym, s):
    sig, note, st, pb, ps = decide(sym, s)
    lines = [f"📊 <b>{sym}</b> — Analisa 3 TF", f"Harga: {html.escape(str(s.get('last_price', '-')))}"]
    for t in s.get("tf", [])[:3]:
        b = str(t.get("bias", "")).lower()
        ic = "🟢" if b.startswith("bull") else "🔴" if b.startswith("bear") else "⚪"
        lines.append(f"{ic} {html.escape(str(t.get('tf', '?')))}: {html.escape(b)} — {html.escape(str(t.get('note', '')))}")
    if pb is not None:
        lines.append(f"\n🎯 Peluang: <b>BUY {pb}%</b> | <b>SELL {ps}%</b>")
    reason = html.escape(str(s.get("reason", "-")))
    if sig == "WAIT":
        lines.append(f"\n⚪ <b>WAIT</b>\n{reason}")
        if st:
            lines.append(f"\n📌 <b>Peluang {st['side']}</b> (skenario, tunggu konfirmasi):\n{setup_lines(st)}")
        if note:
            lines.append(f"\nℹ️ Catatan: {html.escape(note)}")
    else:
        icon = "🟢" if sig == "BUY" else "🔴"
        lines.append(f"\n{icon} <b>{sig} {sym}</b>\n{setup_lines(st)}\n\n{reason}")
    lines.append("\n⚠️ Bukan saran finansial. Gunakan manajemen risiko.")
    return "\n".join(lines)


def allowed(msg, user_id=None):
    return msg["chat"]["id"] in ALLOWED or (user_id or msg.get("from", {}).get("id")) in ALLOWED


KB = {"inline_keyboard": [[
    {"text": "🥇 XAUUSD", "callback_data": "XAUUSD"},
    {"text": "₿ BTCUSD", "callback_data": "BTCUSD"},
]]}


def send(cid, text, **kw):
    return tg("sendMessage", json={"chat_id": cid, "text": text, "parse_mode": "HTML", **kw})


def on_message(m):
    if not allowed(m):
        return
    cid = m["chat"]["id"]
    text = str(m.get("text", ""))
    if text.startswith("/reset"):
        with lock:
            sessions.pop(cid, None)
        send(cid, f"Direset. Kirim {N_PHOTOS} foto chart (3 timeframe).")
        return
    if text.startswith("/start"):
        send(cid, f"Kirim <b>{N_PHOTOS} foto chart</b> (3 timeframe berbeda, 1 market), lalu pilih XAUUSD / BTCUSD.\n/reset untuk mengulang.")
        return
    fid = None
    if m.get("photo"):
        fid = m["photo"][-1]["file_id"]
    elif m.get("document") and str(m["document"].get("mime_type", "")).startswith("image/"):
        fid = m["document"]["file_id"]
    if not fid:
        return

    warn = False
    with lock:
        s = sessions.get(cid)
        if not s or time.time() - s["ts"] > SESSION_TTL:
            s = sessions[cid] = {"files": [], "ts": time.time(), "status": None, "warned": False}
        if len(s["files"]) >= N_PHOTOS:
            warn, s["warned"] = (not s["warned"]), True
            n = None
        else:
            s["files"].append(fid)
            s["ts"] = time.time()
            n = len(s["files"])
        status = s["status"]
    if n is None:
        if warn:
            send(cid, f"Sudah {N_PHOTOS} foto. Pilih market di atas atau kirim /reset.")
        return
    full = n == N_PHOTOS
    txt = f"✅ {N_PHOTOS} foto lengkap. Pilih market:" if full else f"📷 Foto {n}/{N_PHOTOS} diterima. Kirim {N_PHOTOS - n} lagi."
    kw = {"reply_markup": KB} if full else {}
    if status is None:
        res = send(cid, txt, **kw)
        with lock:
            if cid in sessions:
                sessions[cid]["status"] = res["message_id"]
    else:
        tg("editMessageText", json={"chat_id": cid, "message_id": status, "text": txt, "parse_mode": "HTML", **kw})


def on_callback(cb):
    msg = cb["message"]
    if not allowed(msg, cb["from"]["id"]):
        return
    sym = cb.get("data")
    if sym not in SYMS:
        return
    try:
        tg("answerCallbackQuery", json={"callback_query_id": cb["id"]})
    except Exception:
        pass
    cid, mid = msg["chat"]["id"], msg["message_id"]

    def edit(text):
        tg("editMessageText", json={"chat_id": cid, "message_id": mid, "text": text, "parse_mode": "HTML"})

    with lock:
        s = sessions.get(cid)
        if s and len(s["files"]) == N_PHOTOS and time.time() - s["ts"] <= SESSION_TTL:
            files = s["files"]
            sessions.pop(cid)
        else:
            files = None
    if files is None:
        edit(f"Foto belum lengkap atau kedaluwarsa. Kirim {N_PHOTOS} foto chart.")
        return
    edit(f"⏳ Menganalisa {sym} ({N_PHOTOS} TF)...")
    try:
        imgs = [retry(lambda f=f: download(f)) for f in files]
        s = retry(lambda: ask_ai(sym, imgs))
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
                safe(on_message, u["message"])   # berurutan agar urutan foto terjaga
            elif "callback_query" in u:
                pool.submit(safe, on_callback, u["callback_query"])
    pool.shutdown(wait=True)
    if offset:
        try:
            tg("getUpdates", json={"offset": offset, "timeout": 0})
        except Exception:
            pass
    print("Deadline tercapai, keluar.", flush=True)


if __name__ == "__main__":
    main()
