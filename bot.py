"""
========================================
🎵 خفيف آلظل — بوت الموسيقى
========================================

هذا هو الكود الكامل للبوت. يمكن تشغيله على أي استضافة:

1. أنشئ ملف `requirements.txt`:
   python-telegram-bot==21.9
   yt-dlp
   ffmpeg

2. عيّن متغير البيئة:
   TELEGRAM_BOT_TOKEN=<token_بتاعك>

3. شغل: python bot.py

تم تحسين: Retry 3x لو Broken Pipe + Markdown escape + دعم الجروبات
"""

import os
import io
import glob as glob_module
import sqlite3
import logging
import tempfile
import time
import asyncio
from datetime import datetime
from functools import partial
import random

import yt_dlp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes
)

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

TOKEN     = os.environ.get("TELEGRAM_BOT_TOKEN")
ADMIN_IDS = [6338032930, 1792590272]
BOT_NAME  = "خفيف آلظل"
DB_PATH   = "music.db"

FOOTER = f"\n\n╚═══ 🎵 *{BOT_NAME}* 🎵 ═══╝"
CREDIT = f"🔨 *تم بناء هذا البوت بواسطة:* ✨ *{BOT_NAME}* ✨"

# ═══════════════════════════════════════════════════════════
#                        DATABASE
# ═══════════════════════════════════════════════════════════

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id        INTEGER PRIMARY KEY,
            username       TEXT    DEFAULT '',
            full_name      TEXT    DEFAULT '',
            downloads      INTEGER DEFAULT 0,
            banned         INTEGER DEFAULT 0,
            ban_reason     TEXT    DEFAULT '',
            referrer_id    INTEGER DEFAULT NULL,
            referral_count INTEGER DEFAULT 0,
            joined_at      TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS songs (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            title          TEXT,
            artist         TEXT    DEFAULT '',
            duration       INTEGER DEFAULT 0,
            youtube_url    TEXT    DEFAULT '',
            download_count INTEGER DEFAULT 0,
            added_at       TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS favorites (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id  INTEGER,
            title    TEXT,
            artist   TEXT,
            added_at TEXT DEFAULT (datetime('now')),
            UNIQUE(user_id, title)
        );
        CREATE TABLE IF NOT EXISTS support_tickets (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER,
            message     TEXT,
            status      TEXT    DEFAULT 'open',
            admin_reply TEXT    DEFAULT '',
            created_at  TEXT    DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    conn.close()

def db(query, params=(), *, fetchone=False, fetchall=False):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute(query, params)
    conn.commit()
    if fetchone:
        row = c.fetchone()
        conn.close()
        return dict(row) if row else None
    if fetchall:
        rows = c.fetchall()
        conn.close()
        return [dict(r) for r in rows]
    conn.close()

def get_user(uid):       return db("SELECT * FROM users WHERE user_id=?", (uid,), fetchone=True)
def get_all_ids():       return [r["user_id"] for r in (db("SELECT user_id FROM users WHERE banned=0", fetchall=True) or [])]
def get_top_songs():     return db("SELECT * FROM songs ORDER BY download_count DESC LIMIT 10", fetchall=True)
def get_favorites(uid):  return db("SELECT * FROM favorites WHERE user_id=? ORDER BY added_at DESC LIMIT 20", (uid,), fetchall=True)
def get_tickets(uid=None):
    if uid: return db("SELECT * FROM support_tickets WHERE user_id=? ORDER BY created_at DESC LIMIT 5", (uid,), fetchall=True)
    return db("SELECT * FROM support_tickets ORDER BY created_at DESC LIMIT 15", fetchall=True)

def get_stats():
    total   = db("SELECT COUNT(*) as c FROM users",                             fetchone=True)["c"]
    banned  = db("SELECT COUNT(*) as c FROM users WHERE banned=1",              fetchone=True)["c"]
    songs   = db("SELECT COUNT(*) as c FROM songs",                             fetchone=True)["c"]
    tot_dl  = db("SELECT COALESCE(SUM(downloads),0) as s FROM users",           fetchone=True)["s"]
    tk_open = db("SELECT COUNT(*) as c FROM support_tickets WHERE status='open'",fetchone=True)["c"]
    return total, banned, songs, tot_dl, tk_open

def register_user(uid, username, full_name, referrer_id=None):
    existing = get_user(uid)
    if existing:
        db("UPDATE users SET username=?, full_name=? WHERE user_id=?", (username or "", full_name, uid))
        return False
    db("INSERT OR IGNORE INTO users (user_id, username, full_name, referrer_id) VALUES (?,?,?,?)",
       (uid, username or "", full_name, referrer_id))
    if referrer_id and referrer_id != uid:
        db("UPDATE users SET referral_count=referral_count+1 WHERE user_id=?", (referrer_id,))
    return True

def log_song(title, artist, duration, url):
    existing = db("SELECT id FROM songs WHERE title=?", (title,), fetchone=True)
    if existing:
        db("UPDATE songs SET download_count=download_count+1 WHERE id=?", (existing["id"],))
    else:
        db("INSERT INTO songs (title, artist, duration, youtube_url, download_count) VALUES (?,?,?,?,1)",
           (title, artist, duration, url))

# ═══════════════════════════════════════════════════════════
#                       MUSIC ENGINE
# ═══════════════════════════════════════════════════════════

_DL_OPTS_BASE = {
    "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
    "format":          "hls_mp3/http_mp3/bestaudio/best",
    "noplaylist":      True,
    "quiet":           True,
    "no_warnings":     True,
    "noprogress":      True,
    "nocheckcertificate": True,
    "socket_timeout":  20,
}

_SEARCH_OPTS_BASE = {
    "noplaylist":      True,
    "quiet":           True,
    "no_warnings":     True,
    "noprogress":      True,
    "nocheckcertificate": True,
    "socket_timeout":  15,
    "skip_download":   True,
}

def _sc_search(query: str, n: int = 5) -> list[dict]:
    try:
        opts = {**_SEARCH_OPTS_BASE, "default_search": f"scsearch{n}"}
        with yt_dlp.YoutubeDL(opts) as ydl:
            raw = ydl.extract_info(query, download=False)
        entries = raw.get("entries", [raw]) if "entries" in raw else [raw]
        return [e for e in entries if e and e.get("webpage_url")]
    except Exception as e:
        logger.warning(f"[sc_search] '{query}': {e}")
        return []

def _pick_best(entries: list[dict], min_dur: int = 60) -> dict | None:
    long = [e for e in entries if (e.get("duration") or 0) >= min_dur]
    pool = long if long else entries
    if not pool:
        return None
    return max(pool, key=lambda e: e.get("duration") or 0)

def _escape_md(text: str) -> str:
    return text.replace("\\", "\\\\").replace("_", "\\_").replace("*", "\\*").replace("[", "\\[").replace("]", "\\]").replace("`", "\\`")

def _download_entry(entry: dict, tmpdir: str, attempt: int = 1) -> dict:
    opts = {**_DL_OPTS_BASE, "outtmpl": f"{tmpdir}/%(title)s.%(ext)s"}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([entry["webpage_url"]])
    except Exception as e:
        logger.warning(f"Download attempt {attempt} failed: {e}")
        if "Broken pipe" in str(e) or "Connection reset" in str(e) or "IncompleteRead" in str(e):
            if attempt < 3:
                time.sleep(2 * attempt)
                return _download_entry(entry, tmpdir, attempt + 1)
        raise
    files = glob_module.glob(f"{tmpdir}/*.mp3")
    if not files:
        raise Exception("No mp3 after download")
    return entry

def _ydl_download(query: str, tmpdir: str) -> dict:
    entries = _sc_search(query, n=5)
    if not any((e.get("duration") or 0) >= 60 for e in entries):
        entries += _sc_search(f"{query} official", n=3)
    if not entries:
        entries = _sc_search(query, n=5)
    best = _pick_best(entries, min_dur=60)
    if not best:
        best = _pick_best(entries, min_dur=0)
    if not best:
        raise Exception(f"No results found for: {query}")
    return _download_entry(best, tmpdir)

async def download_song(query: str, retries: int = 3):
    loop = asyncio.get_running_loop()
    for attempt in range(1, retries + 1):
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                info = await loop.run_in_executor(None, partial(_ydl_download, query, tmpdir))
                files = glob_module.glob(f"{tmpdir}/*.mp3")
                if not files:
                    continue
                title    = info.get("title", query)[:60]
                artist   = info.get("uploader", "")[:40]
                duration = info.get("duration", 0)
                url      = info.get("webpage_url", "")
                with open(files[0], "rb") as f:
                    audio_bytes = f.read()
                return {"data": audio_bytes, "title": title, "artist": artist,
                        "duration": duration, "url": url}
        except Exception as e:
            logger.warning(f"download_song attempt {attempt}/{retries}: {e}")
            if attempt < retries:
                await asyncio.sleep(2 * attempt)
    return None

def fmt_duration(secs):
    if not secs: return "—"
    m, s = divmod(int(secs), 60)
    return f"{m}:{s:02d}"

# ═══════════════════════════════════════════════════════════
#                      KEYBOARDS
# ═══════════════════════════════════════════════════════════

def main_kb(is_admin=False):
    rows = [
        [InlineKeyboardButton("🟦 🎵 ابحث عن أغنية 🎵",  callback_data="search"),
         InlineKeyboardButton("🟦 🎤 أغاني فنان 🎤",     callback_data="artist")],
        [InlineKeyboardButton("🟥 🔥 الأكثر طلباً 🔥",   callback_data="top"),
         InlineKeyboardButton("🟩 💖 مفضلتي 💖",         callback_data="favorites")],
        [InlineKeyboardButton("🟨 📻 محطات الراديو 📻",  callback_data="radio"),
         InlineKeyboardButton("🟦 🎭 حالة موسيقية 🎭",   callback_data="status_music")],
        [InlineKeyboardButton("🟧 👥 دعوة صحاب 👥",      callback_data="referral"),
         InlineKeyboardButton("🟦 👤 حسابي 👤",          callback_data="account")],
        [InlineKeyboardButton("🟨 📞 الدعم الفني 📞",    callback_data="support"),
         InlineKeyboardButton("⬜ ℹ️ عن البوت ℹ️",       callback_data="about")],
    ]
    if is_admin:
        rows.append([InlineKeyboardButton("🟫 🔐 ✦ لوحة تحكم خفيف آلظل ✦ 🔐 🟫", callback_data="admin")])
    return InlineKeyboardMarkup(rows)

def admin_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🟦 📩 رسالة لمستخدم 📩",     callback_data="adm_msg"),
         InlineKeyboardButton("🟦 👑 كبار المستخدمين 👑",   callback_data="adm_users")],
        [InlineKeyboardButton("🟦 🔍 بحث بالاسم 🔍",       callback_data="adm_search_name"),
         InlineKeyboardButton("🟦 🔍 بحث بالـ ID 🔍",      callback_data="adm_search_id")],
        [InlineKeyboardButton("🟥 🚫 حظر مستخدم 🚫",       callback_data="adm_ban"),
         InlineKeyboardButton("🟩 ✅ فك حظر مستخدم ✅",    callback_data="adm_unban")],
        [InlineKeyboardButton("🟦 📋 قائمة المحظورين 📋",   callback_data="adm_banned_list"),
         InlineKeyboardButton("🟨 🎫 تذاكر الدعم 🎫",      callback_data="adm_tickets")],
        [InlineKeyboardButton("─────  📊  الإحصائيات  📊  ─────", callback_data="noop")],
        [InlineKeyboardButton("🟦 📊 إحصائيات عامة 📊",     callback_data="adm_stats"),
         InlineKeyboardButton("🟩 📈 إحصائيات تفصيلية 📈",  callback_data="adm_music_stats")],
        [InlineKeyboardButton("🟥 🔥 أكثر الأغاني تحميلاً 🔥",  callback_data="adm_top_songs")],
        [InlineKeyboardButton("─────  🛠  الأدوات  🛠  ─────", callback_data="noop")],
        [InlineKeyboardButton("🟩 📢 بث رسالة للكل 📢",     callback_data="adm_broadcast"),
         InlineKeyboardButton("🟦 💾 نسخ احتياطي DB 💾",    callback_data="adm_backup")],
        [InlineKeyboardButton("🟩 ✅ رجوع ✅",                  callback_data="main")],
    ])

def back(to="main"):
    return InlineKeyboardMarkup([[InlineKeyboardButton("🟩 ✅ رجوع 🔙", callback_data=to)]])

def back_admin():
    return back("admin")

# ═══════════════════════════════════════════════════════════
#                       HANDLERS
# ═══════════════════════════════════════════════════════════

def is_group_chat(update: Update) -> bool:
    return update.effective_chat and update.effective_chat.type in ("group", "supergroup", "channel")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user     = update.effective_user
    args     = context.args or []
    ref_id   = None
    if args and args[0].startswith("ref_"):
        try:
            ref_id = int(args[0][4:])
        except Exception:
            pass
    is_new   = register_user(user.id, user.username, user.full_name, ref_id)
    is_admin = user.id in ADMIN_IDS
    u        = get_user(user.id)
    if u and u.get("banned"):
        await update.message.reply_text(f"🚫 أنت محظور من استخدام بوت {BOT_NAME}.")
        return
    if is_group_chat(update):
        bot_info = await context.bot.get_me()
        await update.message.reply_text(
            f"🎵 *{BOT_NAME}* — بوت الموسيقى\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📲 اكتب `/play اسم الأغنية`\n"
            f"💬 أو تكلمني على الخاص 👇\n@{bot_info.username}",
            parse_mode="Markdown")
        return
    bonus = "🎁 *أهلاً بيك! استمتع بأقوى بوت موسيقى!*\n\n" if is_new else ""
    text = f"""╔══════════════════════════╗
║  🎵✨  *{BOT_NAME}*  ✨🎵  ║
║    👑  *بوت الموسيقى*  👑    ║
╚══════════════════════════╝

{bonus}━━━━━━━━━━━━━━━━━━━━━━━━
🔥 *أقوى بوت موسيقى على تيليجرام!*
━━━━━━━━━━━━━━━━━━━━━━━━

🎵  ابحث وحمّل أي أغنية فوراً
🎤  أغاني أي فنان في ثانية
🔥  شوف الأغاني الأكثر طلباً
💖  احتفظ بمفضلتك الخاصة
📻  استمع لأقوى محطات الراديو
🎭  شارك حالتك الموسيقية

━━━━━━━━━━━━━━━━━━━━━━━━
{CREDIT}
━━━━━━━━━━━━━━━━━━━━━━━━
👇 *اختار من القايمة:*"""
    await update.message.reply_text(text, reply_markup=main_kb(is_admin), parse_mode="Markdown")

async def play_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user  = update.effective_user
    query = " ".join(context.args).strip() if context.args else ""
    u     = get_user(user.id)
    register_user(user.id, user.username, user.full_name)
    if u and u.get("banned"):
        await update.message.reply_text(f"🚫 أنت محظور من {BOT_NAME}.")
        return
    if not query:
        await update.message.reply_text(f"🎵 اكتب اسم الأغنية بعد الأمر:\n`/play اسم الأغنية`", parse_mode="Markdown")
        return
    loading = await update.message.reply_text(f"🔍 *جاري البحث عن:*\n🎵 `{query}`\n⏳ ثواني...", parse_mode="Markdown")
    await _do_download(loading, context, user, query, group_mode=is_group_chat(update))

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query    = update.callback_query
    await query.answer()
    user     = update.effective_user
    data     = query.data
    is_admin = user.id in ADMIN_IDS
    u        = get_user(user.id)
    if u and u.get("banned") and data != "main":
        await query.answer(f"🚫 أنت محظور من {BOT_NAME}!", show_alert=True)
        return
    if data == "noop":
        return

    if data == "main":
        await query.edit_message_text(f"╔══════════════════════════╗\n║  🎵✨  *{BOT_NAME}*  ✨🎵  ║\n╚══════════════════════════╝\n\n👇 *اختار من القايمة:*", reply_markup=main_kb(is_admin), parse_mode="Markdown")

    elif data == "search":
        context.user_data["waiting_for"] = "search"
        await query.edit_message_text(f"🎵 *ابحث عن أغنية*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n🔍 اكتب اسم الأغنية أو الفنان:\n_(مثال: محمد حماقي أنا مش كافر)_\n{FOOTER}", reply_markup=back(), parse_mode="Markdown")

    elif data == "artist":
        context.user_data["waiting_for"] = "artist"
        await query.edit_message_text(f"🎤 *أغاني فنان*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n✍️ اكتب اسم الفنان:\n_(مثال: عمرو دياب — تامر حسني — محمد منير)_\n{FOOTER}", reply_markup=back(), parse_mode="Markdown")

    elif data == "top":
        songs   = get_top_songs() or []
        medals  = ["🥇","🥈","🥉","4️⃣","5️⃣","6️⃣","7️⃣","8️⃣","9️⃣","🔟"]
        text    = f"🔥 *الأغاني الأكثر طلباً*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        rows    = []
        if not songs:
            text += "🎵 مفيش أغاني لسه!\nابدأ بتحميل أغانيك المفضلة ✨"
        else:
            for i, s in enumerate(songs):
                text += f"{medals[i]}  *{s['title']}*\n"
                if s.get("artist"):
                    text += f"      🎤 {s['artist']}\n"
                text += f"      📥 {s['download_count']} تحميل\n\n"
                rows.append([InlineKeyboardButton(f"📥  {s['title'][:35]}", callback_data=f"dl_top_{s['id']}")])
        rows.append([InlineKeyboardButton("╚═══ 🔙  رجوع  ═══╝", callback_data="main")])
        text += FOOTER
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode="Markdown")

    elif data.startswith("dl_top_"):
        sid  = int(data.split("_")[2])
        song = db("SELECT * FROM songs WHERE id=?", (sid,), fetchone=True)
        if song:
            context.user_data["waiting_for"] = "search"
            await query.edit_message_text(f"🎵 *{song['title']}*\n⏳ جاري التحميل...\n{FOOTER}", parse_mode="Markdown")
            await _do_download(query.message, context, user, song["title"])

    elif data == "favorites":
        favs = get_favorites(user.id) or []
        if not favs:
            text = f"💖 *مفضلتي*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\nمفيش أغاني لسه 😢\n
أضف أغاني من القايمة! 🎵{FOOTER}"
        else:
            text = f"💖 *مفضلتي ({len(favs)})*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            for f in favs:
                text += f"🎵 *{f['title']}*\n   ⏰ {str(f['added_at'])[:10]}\n\n"
        await query.edit_message_text(text, reply_markup=back(), parse_mode="Markdown")

    elif data == "radio":
        stations = [
            ("🟦 Radio Sawa — بث مباشر", "http://stream.zeno.fm/0tr9ha8fmy8uv"),
            ("🟦 Nogoum FM — نجوم اف ام", "https://audio.nrpstream.com/listen/nogoumfm/radio.mp3"),
            ("🟦 Quran Kareem — القرآن الكريم", "https://stream.radiojar.com/8s5u5tpdtwzuv"),
            ("🟦 Nile FM — نيل اف ام", "https://audio.nrpstream.com/listen/nilefm/radio.mp3"),
            ("🟦 MBC FM — ام بي سي اف ام", "https://audio.nrpstream.com/listen/mbcfm/radio.mp3"),
            ("🟦 95 FM — إذاعة القرآن الكريم", "https://audio.nrpstream.com/listen/quranfm/radio.mp3"),
        ]
        rows = [[InlineKeyboardButton(name, url=url)] for name, url in stations]
        rows.append([InlineKeyboardButton("╚═══ 🔙  رجوع  ═══╝", callback_data="main")])
        await query.edit_message_text(f"📻 *محطات الراديو — {BOT_NAME}*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\nاختار محطة واستمتع! 🎧\n{FOOTER}", reply_markup=InlineKeyboardMarkup(rows), parse_mode="Markdown")

    elif data == "status_music":
        context.user_data["waiting_for"] = "status_song"
        await query.edit_message_text(f"🎭 *حالتي الموسيقية*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\nاكتب أغنيتك الحالية وشاركها!\n{FOOTER}", reply_markup=back(), parse_mode="Markdown")

    elif data == "referral":
        bot_info = await context.bot.get_me()
        link = f"https://t.me/{bot_info.username}?start=ref_{user.id}"
        await query.edit_message_text(f"👥 *دعوة صحابك*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n🔗 {link}\n\nكل صاحب بيدخل = نقطة للمستقبل!\n{FOOTER}", reply_markup=back(), parse_mode="Markdown")

    elif data == "account":
        u = get_user(user.id)
        if not u:
            text = "❌ مفيش بيانات! ابدأ من /start"
        else:
            joined = str(u["joined_at"])[:10]
            text = f"""👤 *حسابي — {BOT_NAME}*
━━━━━━━━━━━━━━━━━━━━━━━━
🆔  `{user.id}`
👤  {user.full_name}
📥  تحميلاتك:  *{u["downloads"]} أغنية*
👥  دعوات:     *{u["referral_count"]} صاحب*
📅  انضممت:   *{joined}*
━━━━━━━━━━━━━━━━━━━━━━━━
💖  مفضلتي: /favorites{FOOTER}"""
        await query.edit_message_text(text, reply_markup=back(), parse_mode="Markdown")

    elif data == "support":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✉️  ارسل تذكرة",      callback_data="new_ticket"),
             InlineKeyboardButton("📋  تذاكري",           callback_data="my_tickets")],
            [InlineKeyboardButton("❓  الأسئلة الشايعة",  callback_data="faq"),
             InlineKeyboardButton("╚═══ 🔙  رجوع  ═══╝", callback_data="main")],
        ])
        await query.edit_message_text(f"📞 *الدعم الفني — {BOT_NAME}*\n━━━━━━━━━━━━━━━━━━━━━━━━\nإزاي نقدر نساعدك؟{FOOTER}", reply_markup=kb, parse_mode="Markdown")

    elif data == "faq":
        await query.edit_message_text(
            f"❓ *الأسئلة الشايعة*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"1️⃣ *أغنية مش لاقيها؟*\nجرب بالإنجليزي أو أضف اسم الفنان\n\n"
            f"2️⃣ *التحميل بطيئ؟*\nالوقت بيختلف حسب حجم الملف والنت\n\n"
            f"3️⃣ *عايز حالة موسيقية؟*\nارجع للقايمة واختار 🎭\n\n"
            f"4️⃣ *عايز أبلغ عن مشكلة؟*\nارجع للدعم وارسل تذكرة\n{FOOTER}",
            reply_markup=back(), parse_mode="Markdown"
        )

    elif data == "about":
        await query.edit_message_text(
            f"ℹ️ *عن {BOT_NAME}*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"🎵 *بوت الموسيقى الأقوى على تيليجرام!*\n\n"
            f"✅ بحث وتحميل فوري\n"
            f"✅ مفضلة شخصية\n"
            f"✅ إحصائيات وإدارة\n"
            f"✅ راديو ومحطات\n\n"
            f"📊 المستخدمين: {get_stats()[0]}\n"
            f"📊 التحميلات: {get_stats()[3]}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🔨 *صنع بحب* — {BOT_NAME} ❤️\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🤖 للتصويت: @ {BOT_NAME}Bot{FOOTER}",
            reply_markup=back(), parse_mode="Markdown"
        )

    elif data == "new_ticket":
        context.user_data["waiting_for"] = "ticket"
        await query.edit_message_text(f"🎫 *تذكرة جديدة*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\nاكتب المشكلة أو الاقتراح:\n{FOOTER}", reply_markup=back(), parse_mode="Markdown")

    elif data == "my_tickets":
        tickets = get_tickets(user.id)
        if not tickets:
            text = f"🎫 *تذاكري*\n━━━━━━━━━━━━━━━━━━━━━━━━\nمفيش تذاكر لسه! ✅{FOOTER}"
        else:
            text = f"🎫 *تذاكري ({len(tickets)})*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            for t in tickets:
                status = "✅" if t["status"] == "resolved" else "🟡"
                text += f"{status} *#{t['id']}*\n💬 {t['message'][:50]}\n\n"
        await query.edit_message_text(text, reply_markup=back(), parse_mode="Markdown")

    elif data == "admin":
        if not is_admin:
            await query.answer("🚫 مينفعش!", show_alert=True)
            return
        await query.edit_message_text(f"🔐 *لوحة تحكم {BOT_NAME}*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n👇 اختار أداة:", reply_markup=admin_kb(), parse_mode="Markdown")

    elif data == "adm_stats" and is_admin:
        total, banned, songs, tot_dl, tk_open = get_stats()
        text = f"📊 *إحصائيات {BOT_NAME}*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n👥 المستخدمين: {total}\n🚫 المحظورين: {banned}\n🎵 الأغاني: {songs}\n📥 التحميلات: {tot_dl}\n🎫 التذاكر المفتوحة: {tk_open}\n\n━━━━━━━━━━━━━━━━━━━━━━━━\n"
        await query.edit_message_text(text, reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_music_stats" and is_admin:
        top_songs = get_top_songs()
        text = f"📈 *إحصائيات موسيقية*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        if not top_songs:
            text += "🎵 مفيش بيانات لسه!"
        else:
            for s in top_songs[:10]:
                text += f"📥 {s['download_count']} — {s['title']}\n"
        text += f"\n━━━━━━━━━━━━━━━━━━━━━━━━\n"
        await query.edit_message_text(text, reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_top_songs" and is_admin:
        top_songs = get_top_songs()
        text = f"🔥 *أكثر الأغاني تحميلاً*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        if not top_songs:
            text += "🎵 مفيش أغاني لسه!"
        else:
            for i, s in enumerate(top_songs[:10]):
                text += f"{i+1}. {s['title']} — {s['download_count']} تحميل\n"
        text += f"\n━━━━━━━━━━━━━━━━━━━━━━━━\n"
        await query.edit_message_text(text, reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_users" and is_admin:
        top_users = db("SELECT * FROM users ORDER BY downloads DESC LIMIT 10", fetchall=True)
        text = f"👑 *كبار المستخدمين*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        if not top_users:
            text += "👤 مفيش مستخدمين لسه!"
        else:
            for i, u in enumerate(top_users):
                text += f"{i+1}. {u['full_name']} — {u['downloads']} تحميل\n"
        text += f"\n━━━━━━━━━━━━━━━━━━━━━━━━\n"
        await query.edit_message_text(text, reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_banned_list" and is_admin:
        banned_users = db("SELECT * FROM users WHERE banned=1", fetchall=True)
        text = f"🚫 *المحظورين*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        if not banned_users:
            text += "✅ مفيش محظورين!"
        else:
            for u in banned_users:
                text += f"👤 {u['full_name']} (`{u['user_id']}`)\n💬 {u['ban_reason']}\n\n"
        text += f"\n━━━━━━━━━━━━━━━━━━━━━━━━\n"
        await query.edit_message_text(text, reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_ban" and is_admin:
        context.user_data["waiting_for"] = "ban_user"
        await query.edit_message_text(f"🚫 *حظر مستخدم*\nاكتب: `ID  السبب`", reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_unban" and is_admin:
        context.user_data["waiting_for"] = "unban_user"
        await query.edit_message_text(f"✅ *فك حظر*\nاكتب ID المستخدم:", reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_search_name" and is_admin:
        context.user_data["waiting_for"] = "search_name"
        await query.edit_message_text(f"🔍 *بحث بالاسم*\nاكتب اسم المستخدم:", reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_search_id" and is_admin:
        context.user_data["waiting_for"] = "search_id"
        await query.edit_message_text(f"🔍 *بحث بالـ ID*\nاكتب ID المستخدم:", reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_tickets" and is_admin:
        tickets = get_tickets()
        status_map = {"open": "🟡", "resolved": "✅", "closed": "🔴"}
        if not tickets:
            text = f"🎫 *تذاكر الدعم*\n━━━━━━━━━━━━━━━━━━━━━━━━\nمفيش تذاكر ✅"
        else:
            text = f"🎫 *آخر التذاكر ({len(tickets)}):*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            for t in tickets:
                text += f"{status_map.get(t['status'],'🔵')} *#{t['id']}* (`{t['user_id']}`)\n💬 {t['message'][:60]}\n\n"
        await query.edit_message_text(text, reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_broadcast" and is_admin:
        context.user_data["waiting_for"] = "broadcast"
        await query.edit_message_text(f"📢 *بث رسالة*\nاكتب الرسالة:", reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_msg" and is_admin:
        context.user_data["waiting_for"] = "msg_user"
        await query.edit_message_text(f"📩 *رسالة لمستخدم*\nاكتب: `ID  الرسالة`", reply_markup=back_admin(), parse_mode="Markdown")

    elif data == "adm_backup" and is_admin:
        total, banned, songs, tot_dl, _ = get_stats()
        all_u = db("SELECT user_id, full_name, username, downloads, referral_count FROM users", fetchall=True) or []
        lines = [f"💾 نسخة احتياطية {BOT_NAME} — {datetime.now().strftime('%Y-%m-%d %H:%M')}\n",
                 f"المستخدمين: {total} | المحظورين: {banned} | إجمالي التحميلات: {tot_dl}\n\n"]
        for u2 in all_u:
            lines.append(f"ID:{u2['user_id']} | {u2['full_name']} | @{u2['username']} | 📥{u2['downloads']} | 👥{u2['referral_count']}\n")
        backup = io.BytesIO("".join(lines).encode("utf-8"))
        backup.name = f"backup_{datetime.now().strftime('%Y%m%d_%H%M')}.txt"
        await context.bot.send_document(chat_id=user.id, document=backup, caption=f"💾 نسخة احتياطية {BOT_NAME}\n👥 {total} مستخدم")
        await query.edit_message_text(f"✅ *اتبعت النسخة الاحتياطية!*", reply_markup=back_admin(), parse_mode="Markdown")

# ═══════════════════════════════════════════════════════════
#                   DOWNLOAD HELPER
# ═══════════════════════════════════════════════════════════

async def _do_download(message, context, user, query_text, add_to_fav=False, group_mode=False):
    chat_id = message.chat_id if group_mode else user.id
    try:
        result = await download_song(query_text)
    except Exception as e:
        logger.error(f"Download failed: {e}")
        result = None
    if not result:
        err_text = f"❌ *مش لاقي:* `{query_text}`\nجرب تكتبها بالإنجليزي أو تضيف اسم الفنان"
        try:
            await message.edit_text(err_text, parse_mode="Markdown")
        except Exception:
            await context.bot.send_message(chat_id, err_text, parse_mode="Markdown")
        return

    title    = result["title"]
    artist   = result["artist"]
    duration = result["duration"]
    url      = result["url"]

    log_song(title, artist, duration, url)
    db("UPDATE users SET downloads=downloads+1 WHERE user_id=?", (user.id,))

    safe_title = _escape_md(title)
    safe_artist = _escape_md(artist) if artist else ""

    if group_mode:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🎵 خفيف آلظل", url=f"https://t.me/{(await context.bot.get_me()).username}"),
        ]])
    else:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🟢 💖 ضيف للمفضلة", callback_data=f"fav_{title[:30]}"),
             InlineKeyboardButton("🟦 🔍 ابحث تاني",   callback_data="search")],
            [InlineKeyboardButton("🟩 🏠 القايمة الرئيسية", callback_data="main")],
        ])

    caption = f"🎵 *{safe_title}*\n{'🎤 ' + safe_artist + chr(10) if safe_artist else ''}⏱️ {fmt_duration(duration)}\n━━━━━━━━━━━━━━━━━━━━━━━━\n{CREDIT}"

    audio_io = io.BytesIO(result["data"])
    audio_io.name = f"{title[:40]}.mp3"

    try:
        await message.delete()
    except Exception:
        pass

    try:
        await context.bot.send_audio(chat_id=chat_id, audio=audio_io, caption=caption, title=title,
                                     performer=artist or BOT_NAME, duration=duration, reply_markup=kb, parse_mode="Markdown")
    except Exception as e:
        logger.error(f"send_audio failed: {e}")
        await context.bot.send_message(chat_id, f"❌ تعذر الارسال! البوت برضه يقوم\n🎵 *{safe_title}*\n{CREDIT}", parse_mode="Markdown", reply_markup=kb)

# ═══════════════════════════════════════════════════════════
#                   TEXT MESSAGE HANDLER
# ═══════════════════════════════════════════════════════════

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user     = update.effective_user
    text     = update.message.text or ""
    is_admin = user.id in ADMIN_IDS
    waiting  = context.user_data.get("waiting_for")
    u        = get_user(user.id)

    if u and u.get("banned"):
        await update.message.reply_text(f"🚫 أنت محظور من {BOT_NAME}.")
        return
    if not waiting:
        await update.message.reply_text(f"🎵 *{BOT_NAME}*\n👇 اختار من القايمة:", reply_markup=main_kb(is_admin), parse_mode="Markdown")
        return

    context.user_data.pop("waiting_for", None)

    if waiting in ("search", "artist"):
        label  = "ابحث عن أغنية" if waiting == "search" else "أغاني فنان"
        query_text = text if waiting == "search" else f"{text} أغاني"
        loading = await update.message.reply_text(f"🔍 *جاري البحث...*\n🎵 `{text}`\n⏳ انتظر ثواني...{FOOTER}", parse_mode="Markdown")
        loading2 = await context.bot.edit_message_text(chat_id=loading.chat_id, message_id=loading.message_id,
            text=f"📥 *جاري التحميل...*\n🎵 `{text}`\n━━━━━━━━━━━━━━━━━━━━━━━━\n⏳ يستغرق من 10 إلى 30 ثانية\n🎶 استنى وهتاخد أغنيتك جاهزة!{FOOTER}", parse_mode="Markdown")
        await _do_download(loading2, context, user, query_text)

    elif waiting == "status_song":
        status_text = f"🎵 *{text}* 🎵\n\n🎭 حالتي الموسيقية دلوقتي\n━━━━━━━━━━━━━━━━━━━━━━━━\n{CREDIT}"
        await update.message.reply_text(status_text, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔍  حمّل الأغنية دي", callback_data="search")],
            [InlineKeyboardButton("╚═══ 🏠  القايمة  ═══╝", callback_data="main")]
        ]), parse_mode="Markdown")

    elif waiting == "ticket":
        db("INSERT INTO support_tickets (user_id, message) VALUES (?,?)", (user.id, text))
        for admin_id in ADMIN_IDS:
            try:
                await context.bot.send_message(admin_id, f"🎫 *تذكرة جديدة — {BOT_NAME}!*\n👤 {user.full_name} (`{user.id}`)\n\n💬 {text}", parse_mode="Markdown")
            except Exception:
                pass
        await update.message.reply_text(f"✅ *وصلتنا تذكرتك!*\nهنرد عليك في أقرب وقت ممكن 🙏{FOOTER}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("╚═══ 🏠  القايمة  ═══╝", callback_data="main")]]), parse_mode="Markdown")

    elif waiting == "broadcast" and is_admin:
        ids = get_all_ids()
        success = 0
        for uid in ids:
            try:
                await context.bot.send_message(uid, f"📢 *رسالة من إدارة {BOT_NAME}:*\n\n{text}", parse_mode="Markdown")
                success += 1
            except Exception:
                pass
        await update.message.reply_text(f"✅ *اتبعت الرسالة*\n📊 وصلت لـ *{success}/{len(ids)}* مستخدم", parse_mode="Markdown")

    elif waiting == "msg_user" and is_admin:
        parts = text.split(maxsplit=1)
        if len(parts) == 2:
            try:
                tid = int(parts[0])
                await context.bot.send_message(tid, f"📩 *رسالة من إدارة {BOT_NAME}:*\n\n{parts[1]}", parse_mode="Markdown")
                await update.message.reply_text("✅ اتبعت!")
            except Exception:
                await update.message.reply_text("❌ تعذر الإرسال.")

    elif waiting == "ban_user" and is_admin:
        parts = text.split(maxsplit=1)
        try:
            tid    = int(parts[0])
            reason = parts[1] if len(parts) > 1 else "مش محدد"
            db("UPDATE users SET banned=1, ban_reason=? WHERE user_id=?", (reason, tid))
            target = get_user(tid)
            name   = target["full_name"] if target else str(tid)
            await update.message.reply_text(f"🚫 تم حظر *{name}*\nالسبب: {reason}", parse_mode="Markdown")
            try:
                await context.bot.send_message(tid, f"🚫 *تم حظرك من {BOT_NAME}*\nالسبب: {reason}", parse_mode="Markdown")
            except Exception:
                pass
        except Exception:
            await update.message.reply_text("❌ الصيغة غلط: `ID السبب`", parse_mode="Markdown")

    elif waiting == "unban_user" and is_admin:
        try:
            tid = int(text.strip())
            db("UPDATE users SET banned=0, ban_reason='' WHERE user_id=?", (tid,))
            target = get_user(tid)
            name   = target["full_name"] if target else str(tid)
            await update.message.reply_text(f"✅ تم فك حظر *{name}*", parse_mode="Markdown")
            try:
                await context.bot.send_message(tid, f"✅ *تم رفع الحظر عنك في {BOT_NAME}!*\nمرحباً بيك تاني 🎵", parse_mode="Markdown")
            except Exception:
                pass
        except Exception:
            await update.message.reply_text("❌ اكتب ID صح", parse_mode="Markdown")

    elif waiting == "search_name" and is_admin:
        results = db("SELECT * FROM users WHERE full_name LIKE ?", (f"%{text}%",), fetchall=True) or []
        if not results:
            await update.message.reply_text(f"🔍 مفيش نتايج لـ '{text}'")
        else:
            msg = f"🔍 *نتايج '{text}':*\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            for r in results[:5]:
                msg += f"👤 *{r['full_name']}* (`{r['user_id']}`)\n     @{r['username']} — 📥 {r['downloads']}\n\n"
            await update.message.reply_text(msg, parse_mode="Markdown")

    elif waiting == "search_id" and is_admin:
        try:
            tid    = int(text.strip())
            result = get_user(tid)
            if not result:
                await update.message.reply_text(f"🔍 مفيش مستخدم بالـ ID {tid}")
            else:
                msg = f"""🔍 *نتيجة البحث:*
━━━━━━━━━━━━━━━━━━━━━━━━
👤  *{result['full_name']}*
🆔  `{result['user_id']}` — @{result['username']}
📥  التحميلات: {result['downloads']} أغنية
👥  الدعوات:   {result['referral_count']}
🚫  محظور:     {'نعم ⛔' if result['banned'] else 'لا ✅'}
📅  انضم:      {str(result['joined_at'])[:10]}"""
                await update.message.reply_text(msg, parse_mode="Markdown")
        except Exception:
            await update.message.reply_text("❌ اكتب ID رقمي صح", parse_mode="Markdown")

    else:
        await update.message.reply_text(f"🎵 *{BOT_NAME}*\n👇 اختار من القايمة:", reply_markup=main_kb(is_admin), parse_mode="Markdown")


# ── Add to favorites via callback ──────────────────────────
async def fav_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user  = update.effective_user
    data  = query.data
    if data.startswith("fav_"):
        title = data[4:]
        try:
            db("INSERT OR IGNORE INTO favorites (user_id, title, artist) VALUES (?,?,?)", (user.id, title, ""))
            await query.answer("💖 تمت الإضافة للمفضلة!", show_alert=True)
        except Exception:
            await query.answer("❌ مش قادر يضيف!", show_alert=True)
    else:
        await query.answer()


# ═══════════════════════════════════════════════════════════
#                   GROUP MESSAGE HANDLER
# ═══════════════════════════════════════════════════════════

async def handle_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user    = update.effective_user
    message = update.message
    text    = (message.text or "").strip()
    is_admin = user.id in ADMIN_IDS

    triggers = [
        "يا زعيم", "يازعيم",
        "يا معلم", "يامعلم",
        "يا أسطى", "يا اسطى", "يا أستى",
        "يا باشا", "يا فندم",
    ]
    matched_trigger = None
    for t in triggers:
        if text.startswith(t):
            matched_trigger = t
            break
    if not matched_trigger:
        return

    query = text[len(matched_trigger):].strip()
    for skip in ["ابحث عن", "ابحث", "جيبلي", "جيب", "حمّل", "حمل", "هات", "دور على", "دور", "عايز", "عاوز"]:
        if query.startswith(skip):
            query = query[len(skip):].strip()
            break

    if not query:
        if is_admin:
            empty_replies = [
                "🫡 أيوه يا بيه! اؤمرني! إيه الأغنية اللي هنجيبها؟",
                "👑 تحت أمرك يا أدمن! قول بس إيه اللي تحبه؟",
                "🎩 يا سلام عليك يا باشا! إيه أوامرك الموسيقية؟ 😄",
                "🫡 على راسي يا أفندم! قولي الأغنية وأنا جايبها في ثانية!",
            ]
        else:
            empty_replies = [
                "😂 أيوه يا زعيم! بس قولي إيه الأغنية اللي عايزها؟",
                "🤣 يخرب بيتك! قولي إيه الأغنية يا معلم!",
                "😄 ها؟ إيه اللي عايزه؟ قول بقى!",
                "🎵 انا هنا يا أسطى! بس اسمي مش فالفال — قولي الأغنية! 😂",
                "🤦 عملت ضجة كبيرة ومجتش بالأغنية 😂 قول إيه اللي تحب!",
                "😅 ناديتني؟ أيوه أنا! إيه خدمتك يا سيدي؟",
            ]
        await message.reply_text(f"{random.choice(empty_replies)}\n\n📝 مثال: *يا زعيم عمرو دياب نور العين*", parse_mode="Markdown")
        return

    register_user(user.id, user.username, user.full_name)
    u = get_user(user.id)
    if u and u.get("banned"):
        return

    if is_admin:
        loading_msgs = [
            f"🫡 أمرك يا باشا! جاري جيب *{query}* دلوقتي...",
            f"👑 على عيني يا أفندم! بدور على *{query}*...",
            f"🎩 تحت أمرك! بجيبلك *{query}* في ثانية...",
        ]
    else:
        loading_msgs = [
            f"🎵 حاضر يا زعيم! بدور على: *{query}*...",
            f"😎 يلا يا معلم! بجيبلك *{query}* دلوقتي...",
            f"🔍 تمر يا أسطى! شايل *{query}* دلوقتي...",
            f"🎶 ثانية بس يا كبير! بدور على *{query}*...",
        ]

    loading = await message.reply_text(f"{random.choice(loading_msgs)}\n⏳ ثواني...", parse_mode="Markdown")
    await _do_download(loading, context, user, query, group_mode=True)


# ═══════════════════════════════════════════════════════════
#                        MAIN
# ═══════════════════════════════════════════════════════════

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error(f"Exception while handling update: {context.error}", exc_info=context.error)
    if isinstance(update, Update) and update.effective_user:
        try:
            if update.callback_query:
                await update.callback_query.answer("❌ حصل خطأ، جرب تاني!", show_alert=True)
            elif update.message:
                await update.message.reply_text("❌ حصل خطأ مؤقت، جرب تاني من القايمة الرئيسية 👇", reply_markup=main_kb(update.effective_user.id in ADMIN_IDS))
        except Exception:
            pass

def main():
    init_db()
    application = Application.builder().token(TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler(["play", "song", "p"], play_command))
    application.add_handler(CallbackQueryHandler(fav_callback,  pattern=r"^fav_"))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, handle_message))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & (filters.ChatType.GROUP | filters.ChatType.SUPERGROUP), handle_group_message))
    application.add_error_handler(error_handler)
    logger.info(f"🎵 {BOT_NAME} — Bot started!")
    print(f"🎵 {BOT_NAME} — البوت شغال!")
    application.run_polling(drop_pending_updates=True,
                            allowed_updates=["message", "callback_query", "my_chat_member"])

if __name__ == "__main__":
    main()
