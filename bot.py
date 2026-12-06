"""Watermark bot: image bhejo -> corner mein text (upar) + logo (neeche) lagke wapas.
Logo = repo mein watermark.png, text = Render ke Environment mein WATERMARK_TEXT.

NAYA: Episode cover feature
 - Channel me poster aaye (ya poster ko bot ke private chat me forward karo) -> MongoDB me save
 - Bot ko video bhejo -> show/episode detect -> poster pe watermark -> video usi cover ke saath wapas
"""
import asyncio
import io
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps
from pymongo import MongoClient
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
log = logging.getLogger("wmbot")

# ================================================================ CONFIG (Render Environment se)
BOT_TOKEN = os.environ["BOT_TOKEN"]
WM_FILE = os.getenv("WATERMARK_FILE", "watermark.png")      # logo (repo mein, PNG transparent best)
WM_TEXT = os.getenv("WATERMARK_TEXT")                       # text jo logo ke upar aayega
POSITION = os.getenv("WATERMARK_POS", "bottom-right")       # top-left | top-right | bottom-left | bottom-right
SCALE = float(os.getenv("WATERMARK_SCALE", "0.22"))         # watermark ki chaudai (image ki chaudai ka hissa)
OPACITY = float(os.getenv("WATERMARK_OPACITY", "0.85"))     # 0.1 halka ... 1.0 poora saaf
MARGIN = float(os.getenv("WATERMARK_MARGIN", "0.02"))       # kone se doori
TEXT_RATIO = float(os.getenv("WATERMARK_TEXT_RATIO", "0.85"))
GAP = float(os.getenv("WATERMARK_GAP", "0.04"))
FONT_FILE = os.getenv("WATERMARK_FONT")                     # repo mein .ttf/.otf font file ka naam, jaise Poppins-Bold.ttf
TEXT_COLOR = os.getenv("WATERMARK_TEXT_COLOR", "#FFFFFF")   # text ka rang (hex ya naam)
STROKE_COLOR = os.getenv("WATERMARK_STROKE_COLOR", "#000000")  # text ke outline ka rang
STROKE = int(os.getenv("WATERMARK_STROKE", "5"))            # outline ki motai (0 = bina outline)
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USERS", "").replace(",", " ").split() if x.isdigit()}
# ALLOWED_USERS khali = sab use kar sakte hain

MONGO_URI = os.getenv("MONGO_URI")                          # NAYA: MongoDB Atlas connection string


# ================================================================ WATERMARK
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _key(name):
    """Naam ko saaf karo: spaces, dash, dots hata ke chhote letters (extension chhod ke)."""
    return re.sub(r"[^a-z0-9]", "", os.path.splitext(name)[0].lower())


def find_font_file():
    """WATERMARK_FONT ka naam thoda galat ho (space, capital) tab bhi file dhundh leta hai.
    Variable na ho to repo mein jo .ttf/.otf mile wahi use hoti hai."""
    fonts = sorted(f for f in os.listdir(BASE_DIR) if f.lower().endswith((".ttf", ".otf")))
    if not FONT_FILE:
        return os.path.join(BASE_DIR, fonts[0]) if fonts else None
    exact = os.path.join(BASE_DIR, FONT_FILE)
    if os.path.exists(exact):
        return exact
    want = _key(FONT_FILE)
    for f in fonts:
        if _key(f) == want:
            return os.path.join(BASE_DIR, f)
    for f in fonts:
        if want and want in _key(f):
            return os.path.join(BASE_DIR, f)
    return None


def get_font(size=120):
    path = find_font_file()
    if path:
        try:
            log.info("Font use ho raha hai: %s", os.path.basename(path))
            return ImageFont.truetype(path, size)
        except Exception as e:
            log.warning("Font load nahi hua (%s): %s. Default font use ho raha hai.", path, e)
    elif FONT_FILE:
        log.warning("Font file nahi mili: %s (repo mein upload karo). Default font use ho raha hai.", FONT_FILE)
    return ImageFont.load_default(size=size)


def text_mark(text):
    font = get_font(120)
    fill = ImageColor.getrgb(TEXT_COLOR) + (255,)
    stroke_fill = ImageColor.getrgb(STROKE_COLOR) + (255,)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    box = probe.textbbox((0, 0), text, font=font, stroke_width=STROKE)
    w, h = box[2] - box[0], box[3] - box[1]
    img = Image.new("RGBA", (w + 24, h + 24), (0, 0, 0, 0))
    ImageDraw.Draw(img).text(
        (12 - box[0], 12 - box[1]), text, font=font,
        fill=fill, stroke_width=STROKE, stroke_fill=stroke_fill,
    )
    return img


def build_mark():
    """Text upar, uske neeche logo. Sirf logo ya sirf text bhi chalega."""
    logo = Image.open(WM_FILE).convert("RGBA") if os.path.exists(WM_FILE) else None
    text = WM_TEXT if WM_TEXT is not None else ("" if logo else "@YourChannel")
    text = text.strip()
    if not text:
        return logo if logo else text_mark("@YourChannel")
    t = text_mark(text)
    if not logo:
        return t

    W = 600
    logo = logo.resize((W, max(1, int(logo.height * W / logo.width))), Image.LANCZOS)
    tw = int(W * TEXT_RATIO)
    th = int(t.height * tw / t.width)
    cap = int(W * 0.22)
    if th > cap:
        tw, th = int(tw * cap / th), cap
    t = t.resize((max(1, tw), max(1, th)), Image.LANCZOS)
    gap = int(W * GAP)

    canvas = Image.new("RGBA", (W, th + gap + logo.height), (0, 0, 0, 0))
    canvas.alpha_composite(t, ((W - t.width) // 2, 0))
    canvas.alpha_composite(logo, (0, th + gap))
    return canvas


BASE_MARK = build_mark()


def apply_watermark(data: bytes):
    """image bytes -> (watermarked bytes, extension)"""
    src = Image.open(io.BytesIO(data))
    fmt = (src.format or "JPEG").upper()
    img = ImageOps.exif_transpose(src).convert("RGBA")
    W, H = img.size

    mw = max(40, int(W * SCALE))
    mh = max(1, int(BASE_MARK.height * mw / BASE_MARK.width))
    mark = BASE_MARK.resize((mw, mh), Image.LANCZOS)
    alpha = mark.getchannel("A").point(lambda p: int(p * OPACITY))
    mark.putalpha(alpha)

    m = int(W * MARGIN)
    x = m if "left" in POSITION else W - mw - m
    y = m if "top" in POSITION else H - mh - m
    img.alpha_composite(mark, (max(0, x), max(0, y)))

    out = io.BytesIO()
    if fmt == "PNG":
        img.save(out, "PNG")
        return out.getvalue(), "png"
    img.convert("RGB").save(out, "JPEG", quality=95, subsampling=0)
    return out.getvalue(), "jpg"


# ================================================================ EPISODE COVER (NAYA)
STOP = {"and", "the", "of", "a", "to", "in", "on", "at", "for", "with"}
SE_RE = re.compile(r"S(\d{1,2})[\s._\-]*E(\d{1,4})", re.I)
_posters = None


def posters():
    """MongoDB collection (pehli baar use pe connect hota hai). MONGO_URI na ho to None."""
    global _posters
    if _posters is None and MONGO_URI:
        _posters = MongoClient(MONGO_URI, serverSelectionTimeoutMS=8000)["botdb"]["posters"]
    return _posters


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def toks(s):
    return set(re.findall(r"[a-z0-9]+", s.lower())) - STOP


def field(caption, name):
    m = re.search(rf"^{name}\s*:\s*(.+)$", caption, re.I | re.M)
    return m.group(1).strip() if m else None


def to_int(s):
    m = re.search(r"\d+", s or "")
    return int(m.group()) if m else None


def parse_poster(caption):
    """Poster caption (Show Name / Season Number / Episode Number / Episode Title) se data nikalta hai."""
    if not caption:
        return None
    show = field(caption, "Show Name")
    title = field(caption, "Episode Title")
    if not show or not title:
        return None
    return {
        "show": norm(show),
        "show_raw": show,
        "title": title,
        "season": to_int(field(caption, "Season Number")),
        "ep": to_int(field(caption, "Episode Number")),
        "date": field(caption, "Release Date"),
    }


def save_poster_sync(info, file_id):
    if info["ep"] is not None:
        key = f"{info['show']}|{info['season'] or 0}|{info['ep']}"
    else:
        key = f"{info['show']}|{norm(info['title'])}"
    doc = dict(info, file_id=file_id, ts=time.time())
    posters().update_one({"_id": key}, {"$set": doc}, upsert=True)


def find_poster_sync(text):
    """video ke naam/caption se poster dhundta hai -> (doc, note). Nahi mila to (None, reason)."""
    col = posters()
    flat = norm(text)
    shows = sorted(col.distinct("show"), key=len, reverse=True)
    show = next((s for s in shows if s and s in flat), None)
    if not show:
        return None, "Is video ka show database me nahi mila (pehle uska poster save karo)."

    # Tareeka 1: season + episode number (S01E39)
    m = SE_RE.search(text)
    if m:
        season, ep = int(m.group(1)), int(m.group(2))
        doc = col.find_one({"show": show, "season": season, "ep": ep}) \
            or col.find_one({"show": show, "ep": ep})
        if doc:
            return doc, ""

    # Tareeka 2: episode title ke words
    cands = list(col.find({"show": show}).sort("ts", -1))
    ft = toks(text)

    def score(d):
        t = toks(d["title"]) - toks(d["show_raw"])
        return len(t & ft) / len(t) if t else 0

    best = max(cands, key=score)
    if score(best) >= 0.6:
        return best, ""

    # Tareeka 3: sabse naya poster
    return cands[0], f"Exact match nahi mila, '{cands[0]['title']}' wala sabse naya poster lagaya."


# ================================================================ HANDLERS
def allowed(update: Update) -> bool:
    u = update.effective_user
    return not ALLOWED or (u is not None and u.id in ALLOWED)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await update.message.reply_text(
        "🖼 Koi bhi image bhejo, main watermark laga ke wapas bhej dunga.\n"
        "🎬 Episode ki video bhejo, main uska poster watermark karke cover laga dunga.\n\n"
        "💡 Full quality chahiye to image ko <b>File / Document</b> ki tarah bhejo.",
        parse_mode="HTML",
    )


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    info = parse_poster(msg.caption)

    # Channel ka poster: chupchap database me save (channel me kuch reply nahi karta)
    if update.channel_post is not None:
        if info and posters() is not None:
            try:
                await asyncio.to_thread(save_poster_sync, info, msg.photo[-1].file_id)
                log.info("Poster saved: %s - %s", info["show_raw"], info["title"])
            except Exception:
                log.exception("poster save fail")
        return

    if not allowed(update):
        return

    # Private chat me poster forward kiya (caption me Show Name/Episode Title) -> save
    if info and posters() is not None:
        try:
            await asyncio.to_thread(save_poster_sync, info, msg.photo[-1].file_id)
            await msg.reply_text(f"✅ Saved: {info['show_raw']} - {info['title']}")
        except Exception as e:
            log.exception("poster save fail")
            await msg.reply_text(f"❌ Poster save nahi hua: {e}")
        return

    # Normal image -> watermark
    try:
        f = await msg.photo[-1].get_file()
        data = bytes(await f.download_as_bytearray())
        out, _ = await asyncio.to_thread(apply_watermark, data)
        await msg.reply_photo(io.BytesIO(out))
    except Exception as e:
        log.exception("photo fail")
        await msg.reply_text(f"❌ Image process nahi hui: {e}")


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    doc = update.message.document
    try:
        f = await doc.get_file()
        data = bytes(await f.download_as_bytearray())
        out, ext = await asyncio.to_thread(apply_watermark, data)
        base = os.path.splitext(doc.file_name or "image")[0]
        await update.message.reply_document(io.BytesIO(out), filename=f"{base}_wm.{ext}")
    except Exception as e:
        log.exception("document fail")
        await update.message.reply_text(f"❌ Image process nahi hui: {e}")


async def on_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Video aayi -> show/episode detect -> poster pe watermark -> video cover ke saath wapas."""
    if not allowed(update):
        return
    msg = update.message
    if posters() is None:
        return await msg.reply_text("❌ MONGO_URI set nahi hai (Render Environment me daalo).")
    v = msg.video
    text = f"{v.file_name or ''} {msg.caption or ''}"
    try:
        doc, note = await asyncio.to_thread(find_poster_sync, text)
        if not doc:
            return await msg.reply_text(f"❌ {note}")

        f = await context.bot.get_file(doc["file_id"])
        data = bytes(await f.download_as_bytearray())
        img, ext = await asyncio.to_thread(apply_watermark, data)
        mime = "image/png" if ext == "png" else "image/jpeg"

        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo",
                data={
                    "chat_id": msg.chat_id,
                    "video": v.file_id,
                    "cover": "attach://cover",
                    "caption": msg.caption or "",
                },
                files={"cover": (f"cover.{ext}", img, mime)},
            )
        res = r.json()
        if not res.get("ok"):
            return await msg.reply_text(f"❌ Telegram error: {str(res)[:300]}")
        if note:
            await msg.reply_text(f"⚠️ {note}")
    except Exception as e:
        log.exception("video fail")
        await msg.reply_text(f"❌ Video process nahi hui: {e}")


# ================================================================ MAIN
def start_health_server():
    """Render jaise free hosts ke liye (PORT set ho tabhi)."""
    port = os.getenv("PORT")
    if not port:
        return

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("0.0.0.0", int(port)), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Health server port %s pe chalu", port)


def main():
    start_health_server()
    # Python 3.14 mein event loop khud nahi banta, isliye pehle bana do
    asyncio.set_event_loop(asyncio.new_event_loop())
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.Document.IMAGE & filters.ChatType.PRIVATE, on_document))
    app.add_handler(MessageHandler(filters.VIDEO & filters.ChatType.PRIVATE, on_video))
    log.info("Watermark bot chalu ho gaya")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
