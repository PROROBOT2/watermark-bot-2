import os, re, io, time
import httpx
from pymongo import MongoClient
from PIL import Image, ImageDraw, ImageFont
from telegram import Update
from telegram.ext import MessageHandler, filters, ContextTypes

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
posters = MongoClient(os.environ["MONGO_URI"])["botdb"]["posters"]

STOP = {"and", "the", "of", "a", "to", "in", "on", "at", "for", "with"}
SE_RE = re.compile(r"S(\d{1,2})[\s._\-]*E(\d{1,4})", re.I)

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

def add_watermark(img_bytes: bytes) -> bytes:
    # >>> YAHAN apna purana watermark code lagao <<<
    # Abhi temporary simple text watermark hai.
    img = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    size = max(18, img.width // 18)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", size)
    except Exception:
        font = ImageFont.load_default()
    d.text((img.width - 20, img.height - 20), "@YourChannel",
           font=font, fill=(255, 255, 255, 170), anchor="rd")
    out = Image.alpha_composite(img, layer).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=90)
    return buf.getvalue()


# 1) Poster save karna (channel post ya forwarded photo)
async def save_poster(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.channel_post or update.message
    if update.message and update.effective_user.id != OWNER_ID:
        return
    info = parse_poster(msg.caption)
    if not info:
        if update.message:
            await msg.reply_text("Caption me 'Show Name:' aur 'Episode Title:' nahi mila.")
        return
    if info["ep"] is not None:
        key = f"{info['show']}|{info['season'] or 0}|{info['ep']}"
    else:
        key = f"{info['show']}|{norm(info['title'])}"
    info["file_id"] = msg.photo[-1].file_id
    info["ts"] = time.time()
    posters.update_one({"_id": key}, {"$set": info}, upsert=True)
    if update.message:
        await msg.reply_text(f"Saved: {info['show_raw']} - {info['title']}")


# 2) Video aane pe cover lagana
async def on_video(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if update.effective_user.id != OWNER_ID:
        return
    v = msg.video
    text = f"{v.file_name or ''} {msg.caption or ''}"
    flat = norm(text)

    shows = sorted(posters.distinct("show"), key=len, reverse=True)
    show = next((s for s in shows if s in flat), None)
    if not show:
        return await msg.reply_text("Is video ka show database me nahi mila.")

    best, note = None, ""

    # Tareeka 1: season + episode number
    m = SE_RE.search(text)
    if m:
        season, ep = int(m.group(1)), int(m.group(2))
        best = posters.find_one({"show": show, "season": season, "ep": ep}) \
            or posters.find_one({"show": show, "ep": ep})

    # Tareeka 2: episode title ke words
    if not best:
        cands = list(posters.find({"show": show}).sort("ts", -1))
        ft = toks(text)

        def score(d):
            t = toks(d["title"]) - toks(d["show_raw"])
            return len(t & ft) / len(t) if t else 0

        best = max(cands, key=score)
        if score(best) < 0.6:
            best = cands[0]
            note = f"Match nahi hua, '{best['title']}' wala sabse naya poster lagaya."

    tg_file = await ctx.bot.get_file(best["file_id"])
    img = add_watermark(bytes(await tg_file.download_as_bytearray()))

    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo",
            data={
                "chat_id": msg.chat_id,
                "video": v.file_id,
                "cover": "attach://cover",
                "caption": msg.caption or "",
            },
            files={"cover": ("cover.jpg", img, "image/jpeg")},
        )
    if not r.json().get("ok"):
        return await msg.reply_text(f"Error: {r.text[:300]}")
    if note:
        await msg.reply_text(note)


def register(app):
    app.add_handler(
        MessageHandler(
            (filters.UpdateType.CHANNEL_POST | filters.FORWARDED) & filters.PHOTO,
            save_poster,
        ),
        group=1,
    )
    app.add_handler(
        MessageHandler(filters.VIDEO & filters.ChatType.PRIVATE, on_video),
        group=1,
    )
