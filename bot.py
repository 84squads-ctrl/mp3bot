# Telegram-бот для музыкантов:
#   • ссылка (YouTube, TikTok, Instagram, Pinterest, SoundCloud, VK, Spotify, Apple Music, Яндекс Музыка)
#     или просто название трека → MP3;
#   • кнопка «BPM и тональность» под каждым MP3;
#   • обязательная подписка на каналы и статистика /stats для владельца.
# Нужны: Python 3.10+, библиотеки python-telegram-bot, yt-dlp, numpy и программа ffmpeg.

import asyncio
import html
import json
import logging
import os
import random
import re
import subprocess
import tempfile
import time
import urllib.request

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

# ===================== НАСТРОЙКИ =====================

# Токен от @BotFather берётся ТОЛЬКО из переменной окружения BOT_TOKEN (в коде токена нет).
TOKEN = os.environ.get("BOT_TOKEN")
if not TOKEN:
    raise SystemExit("Не задана переменная окружения BOT_TOKEN (токен от @BotFather).")

# ⬇️ Каналы, на которые нужно подписаться.
#   id    — @имя канала (для закрытого канала — числовой id вида -1001234567890)
#   url   — ссылка, по которой человек перейдёт в канал
#   title — название кнопки
# ВАЖНО: бота нужно добавить АДМИНИСТРАТОРОМ в каждый из этих каналов,
# иначе Telegram не даст ему проверить подписку.
# Обязательная подписка выключена (24.11.2026): список пустой — бот никого не просит подписываться.
# Чтобы включить снова, верните каналы, например:
#   {"id": "@carnis_s", "url": "https://t.me/carnis_s", "title": "Биты 1"},
#   {"id": "@wndrkaind1", "url": "https://t.me/wndrkaind1", "title": "Биты 2"},
#   {"id": "@kennywhy", "url": "https://t.me/kennywhy", "title": "Биты 3"},
CHANNELS = []

# Telegram позволяет ботам отправлять файлы до 50 МБ.
# MP3 128 кбит/с ≈ 1 МБ в минуту, поэтому ограничим длину 45 минутами.
MAX_DURATION = 45 * 60
MAX_FILE_SIZE = 49 * 1024 * 1024

# =====================================================

URL_RE = re.compile(r"https?://\S+")
VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|live/|embed/)([\w-]{11})")
MUSIC_SERVICES = ("open.spotify.com", "spotify.link", "music.apple.com", "music.yandex.")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("mp3bot")
# Не печатать адреса запросов — в них виден токен
logging.getLogger("httpx").setLevel(logging.WARNING)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Подпись под каждым MP3: при пересылке в чатах она работает как реклама бота
BOT_SIGN = "🎵 скачано через @skachatbitvmp3bot"
CAPTION_LIMIT = 1000  # у Telegram лимит 1024, берём с запасом (эмодзи считаются за 2 знака)


def make_caption(body: str = "") -> str:
    """Подпись к MP3: текст сверху (BPM, статус), строка с ботом всегда последней.
    Если не влезает в лимит Telegram, обрезается текст, но не строка с ботом."""
    body = (body or "").strip()
    if not body:
        return BOT_SIGN
    room = CAPTION_LIMIT - len(BOT_SIGN) - 2
    if len(body) > room:
        body = body[: room - 1].rstrip() + "…"
    return f"{body}\n\n{BOT_SIGN}"


BTN_KB_BPM = InlineKeyboardButton("🎚 BPM и тональность", callback_data="bpm")
BTN_KB_TUNE = InlineKeyboardButton("🎛 Детюн", callback_data="tune")


def analysis_keyboard(skip=()):
    """Кнопки анализа под MP3. skip — какие уже не показывать ('bpm', 'tune')."""
    row = [b for b in (BTN_KB_BPM, BTN_KB_TUNE) if b.callback_data not in skip]
    return InlineKeyboardMarkup([row]) if row else None


BPM_KEYBOARD = analysis_keyboard(skip={"tune"})  # одна кнопка: BPM, тональность и детюн сразу

# Меню-кнопки внизу чата
BTN_DOWNLOAD = "🎵 Скачать MP3"
BTN_BPM = "🎚 BPM и тональность"
BTN_HELP = "❓ Помощь"
BTN_STATS = "📊 Статистика"
BTN_CONTACT = "💬 Связаться с нами"
MENU_BUTTONS = {BTN_DOWNLOAD, BTN_BPM, BTN_HELP, BTN_STATS, BTN_CONTACT}
AUDIO_EXT = (".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac", ".aiff", ".aif")


# ---------- Проверка подписки ----------

async def missing_channels(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> list[dict]:
    """Вернуть список каналов, на которые человек ещё НЕ подписан."""
    missing = []
    for ch in CHANNELS:
        try:
            member = await context.bot.get_chat_member(ch["id"], user_id)
            subscribed = member.status in ("member", "administrator", "creator") or (
                member.status == "restricted" and getattr(member, "is_member", False)
            )
            if not subscribed:
                missing.append(ch)
        except TelegramError as e:
            # Обычно это значит, что бот не админ в канале или @имя указано неверно.
            # Такой канал пропускаем, чтобы не блокировать людей из-за ошибки в настройках.
            log.warning("Не могу проверить подписку на %s: %s", ch["id"], e)
    return missing


def subscribe_keyboard(channels: list[dict]) -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(f"📢 {ch['title']}", url=ch["url"])] for ch in channels]
    buttons.append([InlineKeyboardButton("✅ Я подписался", callback_data="check_sub")])
    return InlineKeyboardMarkup(buttons)


SUBSCRIBE_TEXT = (
    "Бот бесплатный 🎧\n"
    "Чтобы пользоваться, подпишись на каналы ниже и нажми «✅ Я подписался»."
)


# ---------- Кэш ----------
# Готовые MP3 (по ссылке или запросу) и результаты анализа BPM.
# Хранится в cache.json рядом с ботом.
CACHE_FILE = os.path.join(BASE_DIR, "cache.json")


def load_cache() -> dict:
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


CACHE = load_cache()


def save_cache() -> None:
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(CACHE, f)
    except OSError as e:
        log.warning("Не удалось сохранить кэш: %s", e)


def is_youtube(url: str) -> bool:
    return "youtube.com" in url or "youtu.be" in url


def is_music_service(url: str) -> bool:
    return any(s in url for s in MUSIC_SERVICES)


def cache_key(text: str, url: str | None) -> str:
    if url:
        if is_youtube(url):
            m = VIDEO_ID_RE.search(url)
            if m:
                return m.group(1)
        return "u:" + url.split("?")[0].rstrip("/").lower()
    return "q:" + " ".join(text.lower().split())[:200]


# ---------- Статистика ----------
# Кто и когда пользовался ботом. Хранится в stats.json рядом с ботом.
# Команда /stats показывает цифры только владельцу (owners).
# Первый, кто отправит /stats, становится владельцем.
STATS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stats.json")


def load_stats() -> dict:
    try:
        with open(STATS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data.setdefault("owners", [])
    data.setdefault("users", {})   # id -> [первый визит, последний визит] (unix-время)
    data.setdefault("conv", {})    # "ГГГГ-ММ-ДД" -> сколько MP3 отправлено
    data.setdefault("src", {})     # id -> метка, с которой пользователь пришёл впервые (задача 2)
    return data


STATS = load_stats()


def save_stats() -> None:
    try:
        with open(STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(STATS, f)
    except OSError as e:
        log.warning("Не удалось сохранить статистику: %s", e)


# Метка из ссылки t.me/skachatbitvmp3bot?start=<метка>: латиница, цифры, _ и -, до 32 знаков
SOURCE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def clean_source(arg: str | None) -> str:
    """Проверить метку из /start. Пустая или неправильная — значит пришёл напрямую."""
    if arg and SOURCE_RE.match(arg):
        return arg.lower()
    return "direct"


def track_user(user_id: int, source: str | None = None) -> None:
    """Отметить визит. Источник запоминается только для нового пользователя
    и потом никогда не перезаписывается."""
    now = int(time.time())
    uid = str(user_id)
    if uid in STATS["users"]:
        STATS["users"][uid][1] = now
    else:
        STATS["users"][uid] = [now, now]
        STATS["src"][uid] = source or "direct"
    save_stats()


def track_conversion() -> None:
    day = time.strftime("%Y-%m-%d")
    STATS["conv"][day] = STATS["conv"].get(day, 0) + 1
    save_stats()


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not STATS["owners"]:
        STATS["owners"].append(uid)
        save_stats()
        await update.message.reply_text("👑 Ты теперь владелец бота — только тебе доступна статистика.",
                                        reply_markup=main_menu(uid))
    elif uid not in STATS["owners"]:
        return  # для обычных пользователей команды как будто нет

    now = time.time()
    day_start = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
    users = STATS["users"].values()
    total = len(STATS["users"])
    new_today = sum(1 for first, _ in users if first >= day_start)
    active_today = sum(1 for _, last in users if last >= day_start)
    active_30 = sum(1 for _, last in users if last >= now - 30 * 86400)
    conv_today = STATS["conv"].get(time.strftime("%Y-%m-%d"), 0)
    days_30 = {time.strftime("%Y-%m-%d", time.localtime(now - i * 86400)) for i in range(30)}
    conv_30 = sum(n for d, n in STATS["conv"].items() if d in days_30)

    # Источники новых пользователей за 30 дней (задача 2)
    sources = {}
    for u, (first, _) in STATS["users"].items():
        if first >= now - 30 * 86400:
            label = STATS["src"].get(u, "до_меток")  # пришли до 24.11.2026, источник неизвестен
            sources[label] = sources.get(label, 0) + 1
    if sources:
        src_lines = "\n".join(f"• {k} — {v}" for k, v in sorted(sources.items(), key=lambda kv: (-kv[1], kv[0])))
    else:
        src_lines = "пока нет"

    await update.message.reply_text(
        "📊 Статистика бота\n\n"
        f"👥 Всего пользователей: {total}\n"
        f"🗓 Активных за 30 дней: {active_30}\n"
        f"🔥 Активных сегодня: {active_today}\n"
        f"🆕 Новых сегодня: {new_today}\n\n"
        f"🎵 MP3 сегодня: {conv_today}\n"
        f"🎵 MP3 за 30 дней: {conv_30}\n\n"
        f"📣 Источники за 30 дней (новые пользователи):\n{src_lines}"
    )



# ---------- Совладельцы ----------
# Владелец пишет /invite → получает одноразовый код на 1 час.
# Друг отправляет боту «/join КОД» → тоже становится владельцем.

async def invite(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id not in STATS["owners"]:
        return
    code = str(random.randint(100000, 999999))
    STATS["invite"] = [code, int(time.time()) + 3600]
    save_stats()
    await update.message.reply_text(
        "🔑 Код для совладельца (действует 1 час, один раз):\n\n"
        f"/join {code}\n\n"
        "Перешли эту строку другу — пусть отправит её боту."
    )


async def join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    inv = STATS.get("invite")
    code = context.args[0] if context.args else ""
    if not inv or code != inv[0] or time.time() > inv[1]:
        return  # неверный или просроченный код — молчим, как будто команды нет
    if uid not in STATS["owners"]:
        STATS["owners"].append(uid)
    STATS.pop("invite", None)
    save_stats()
    await update.message.reply_text("👑 Готово! Теперь ты тоже владелец — тебе доступна /stats.",
                                    reply_markup=main_menu(uid))


async def reply_to_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Владелец отвечает клиенту через бота: /reply ID текст ответа."""
    if update.effective_user.id not in STATS.get("owners", []):
        return
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text("Формат: /reply ID_пользователя текст ответа")
        return
    user_id = int(context.args[0])
    answer = " ".join(context.args[1:])[:3500]
    try:
        await context.bot.send_message(user_id, "💬 Ответ команды:\n\n" + answer)
        await update.message.reply_text("Ответ отправлен через бота ✅")
    except TelegramError:
        await update.message.reply_text("Не удалось отправить ответ. Возможно, пользователь заблокировал бота.")


async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Подготовить рассылку всем пользователям: /broadcast текст сообщения."""
    uid = update.effective_user.id
    if uid not in STATS.get("owners", []):
        return
    text = (update.message.text or "").partition(" ")[2].strip()
    if not text:
        await update.message.reply_text("Напиши так:\n/broadcast Текст сообщения")
        return
    if len(text) > 4000:
        await update.message.reply_text("Сообщение слишком длинное. Сократи его до 4000 знаков.")
        return

    context.user_data["broadcast_draft"] = {"kind": "text", "text": text}
    preview = text if len(text) <= 2500 else text[:2499] + "…"
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Отправить всем", callback_data="broadcast_confirm"),
        InlineKeyboardButton("❌ Отмена", callback_data="broadcast_cancel"),
    ]])
    await update.message.reply_text(
        f"📣 Получателей: {len(STATS.get('users', {}))}\n\n"
        f"Проверь сообщение:\n\n{preview}",
        reply_markup=keyboard,
    )


async def broadcast_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Подготовить рассылку фото или GIF с подписью /broadcast текст."""
    uid = update.effective_user.id
    if uid not in STATS.get("owners", []):
        return
    msg = update.message
    match = re.match(r"^/broadcast(?:@\w+)?(?:\s+(.*))?$", (msg.caption or "").strip(), re.I | re.S)
    if not match:
        return
    caption = (match.group(1) or "").strip()
    if len(caption) > 1000:
        await msg.reply_text("Подпись слишком длинная. Сократи её до 1000 знаков.")
        return

    if msg.photo:
        kind = "photo"
        file_id = msg.photo[-1].file_id
        media_name = "фото"
    elif msg.animation:
        kind = "animation"
        file_id = msg.animation.file_id
        media_name = "GIF"
    else:
        return

    context.user_data["broadcast_draft"] = {
        "kind": kind,
        "file_id": file_id,
        "caption": caption,
    }
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Отправить всем", callback_data="broadcast_confirm"),
        InlineKeyboardButton("❌ Отмена", callback_data="broadcast_cancel"),
    ]])
    preview = caption or "без подписи"
    await msg.reply_text(
        f"📣 Получателей: {len(STATS.get('users', {}))}\n"
        f"Вложение: {media_name}\n\nПодпись:\n{preview}",
        reply_markup=keyboard,
    )


async def broadcast_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Подтвердить или отменить подготовленную владельцем рассылку."""
    query = update.callback_query
    uid = query.from_user.id
    if uid not in STATS.get("owners", []):
        await query.answer("Недоступно", show_alert=True)
        return
    if query.data == "broadcast_cancel":
        context.user_data.pop("broadcast_draft", None)
        await query.answer("Рассылка отменена")
        await query.edit_message_text("Рассылка отменена.")
        return

    draft = context.user_data.pop("broadcast_draft", None)
    if not draft:
        await query.answer("Черновик уже устарел", show_alert=True)
        return
    await query.answer()
    await query.edit_message_text("⏳ Отправляю рассылку…")

    sent = 0
    failed = 0
    for user_id in list(STATS.get("users", {})):
        try:
            chat_id = int(user_id)
            if draft["kind"] == "photo":
                await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=draft["file_id"],
                    caption=draft["caption"] or None,
                )
            elif draft["kind"] == "animation":
                await context.bot.send_animation(
                    chat_id=chat_id,
                    animation=draft["file_id"],
                    caption=draft["caption"] or None,
                )
            else:
                await context.bot.send_message(chat_id=chat_id, text=draft["text"])
            sent += 1
        except (TelegramError, ValueError):
            failed += 1
        await asyncio.sleep(0.05)
    await query.edit_message_text(
        f"✅ Рассылка завершена.\n\nДоставлено: {sent}\nНе доставлено: {failed}"
    )


# ---------- Spotify / Apple Music / Яндекс Музыка ----------
# Из этих сервисов скачать звук напрямую нельзя (он защищён).
# Поэтому узнаём название трека со страницы и ищем его на YouTube.

def _fetch_page(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept-Language": "ru,en;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read(800_000).decode("utf-8", "ignore")


def _meta(page: str, prop: str) -> str:
    p = re.escape(prop)
    m = (re.search(r'<meta[^>]+(?:property|name)="%s"[^>]*content="([^"]*)"' % p, page)
         or re.search(r'<meta[^>]+content="([^"]*)"[^>]*(?:property|name)="%s"' % p, page))
    return html.unescape(m.group(1)).strip() if m else ""


JUNK = ["on Apple Music", "– Apple Music", "- Apple Music", "Apple Music",
        "слушать онлайн на Яндекс Музыке", "на Яндекс Музыке", "Яндекс Музыка", "Яндекс Музыке",
        "Слушать онлайн", "слушать онлайн", "| Spotify", "Spotify", "\u200e"]


def _clean(q: str) -> str:
    for j in JUNK:
        q = q.replace(j, " ")
    q = re.sub(r"\s+", " ", q).strip(" .–—-|·")
    if len(q) < 3 or "собираем музыку" in q.lower() or "captcha" in q.lower():
        return ""
    return q


def track_query(url: str) -> str:
    """Узнать «Исполнитель - Трек» по ссылке на музыкальный сервис. Пустая строка — не вышло."""
    if "music.yandex." in url:
        try:  # у yt-dlp есть поддержка Яндекс Музыки — пробуем сначала её
            with YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True}) as ydl:
                info = ydl.extract_info(url, download=False)
            artist = info.get("artist") or info.get("uploader") or ""
            track = info.get("track") or info.get("title") or ""
            q = f"{artist} - {track}".strip(" -")
            if q:
                return q
        except Exception as e:
            log.info("Яндекс Музыка через yt-dlp не вышла: %s", e)
    try:
        page = _fetch_page(url)
    except Exception as e:
        log.warning("Не удалось открыть %s: %s", url, e)
        return ""
    m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S)
    title_tag = html.unescape(m.group(1)).strip() if m else ""
    if "spotify" in url:
        m = re.match(r"(.+?) - song(?: and lyrics)? by (.+?) \| Spotify", title_tag)
        if m:
            return f"{m.group(2)} - {m.group(1)}"
        t, desc = _meta(page, "og:title"), _meta(page, "og:description")
        if t and desc:  # описание вида «Исполнитель · Альбом · Song · 2024»
            return _clean(f"{desc.split('·')[0]} - {t}")
        return _clean(t)
    return _clean(_meta(page, "og:title") or title_tag)


# ---------- Скачивание и конвертация ----------

def _skip_filter(info, *, incomplete):
    """Не скачивать трансляции и слишком длинные видео."""
    if info.get("is_live"):
        return "live"
    if (info.get("duration") or 0) > MAX_DURATION:
        return "too long"
    return None


def download_mp3(target: str, folder: str):
    """Скачать звук (ссылка или «ytsearch1:запрос») и перевести в MP3. Вернуть (путь или None, info)."""
    opts = {
        "format": "bestaudio/best",
        "outtmpl": os.path.join(folder, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "playlist_items": "1",
        "quiet": True,
        "no_warnings": True,
        "match_filter": _skip_filter,
        "writethumbnail": True,   # превью видео — для обложки MP3 (если не скачается, MP3 всё равно будет)
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "128"}
        ],
    }
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target, download=True)
    if info and "entries" in info:  # поиск или плейлист — берём первый трек
        entries = [e for e in (info.get("entries") or []) if e]
        info = entries[0] if entries else {}
    mp3s = [f for f in os.listdir(folder) if f.endswith(".mp3")]
    return (os.path.join(folder, mp3s[0]) if mp3s else None), (info or {})


IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")


def add_cover(mp3_path: str, folder: str, title: str = "", artist: str = ""):
    """Вшить превью видео в MP3 как обложку и сделать маленькую картинку для Telegram.
    Вернуть путь к картинке для Telegram или None. Если что-то не вышло — MP3 остаётся как был."""
    imgs = [os.path.join(folder, f) for f in os.listdir(folder) if f.lower().endswith(IMG_EXT)]
    if not imgs:
        return None
    src = imgs[0]
    cover = os.path.join(folder, "cover.jpg")
    thumb = os.path.join(folder, "thumb.jpg")
    square = "crop='min(iw,ih)':'min(iw,ih)'"   # квадрат по центру — как обложка альбома
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vf", f"{square},scale=600:600",
                        "-frames:v", "1", "-q:v", "3", cover], check=True, timeout=60)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", cover, "-vf", "scale=320:320",
                        "-frames:v", "1", "-q:v", "5", thumb], check=True, timeout=60)
        tagged = mp3_path + ".tmp.mp3"
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", mp3_path, "-i", cover,
               "-map", "0:a", "-map", "1:v", "-c", "copy", "-id3v2_version", "3",
               "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
        if title:
            cmd += ["-metadata", f"title={title}"]
        if artist:
            cmd += ["-metadata", f"artist={artist}"]
        subprocess.run(cmd + [tagged], check=True, timeout=120)
        if os.path.getsize(tagged) > 0:
            os.replace(tagged, mp3_path)
    except Exception as e:
        log.warning("Обложку вшить не удалось: %s", e)
    if os.path.exists(thumb) and os.path.getsize(thumb) <= 200 * 1024:
        return thumb
    return None


def _safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", name or "audio").strip()
    return (name[:80] or "audio")


async def _cleanup(msg) -> None:
    """Удалить сообщение пользователя (ссылку/название), чтобы в чате оставались только MP3."""
    if msg is None:
        return
    try:
        await msg.delete()
    except TelegramError:
        pass  # нет прав или сообщение уже удалено — не страшно


async def process_request(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str, user_msg=None) -> bool:
    """Сделать MP3 по ссылке или названию. Вернуть True, если MP3 отправлен.
    user_msg — сообщение пользователя: после успешной отправки оно удаляется."""
    bot = context.bot
    m = URL_RE.search(text)
    url = m.group(0).rstrip(").,!»\"'") if m else None
    key = cache_key(text, url)

    # Быстрый путь: уже делали такой MP3
    if key in CACHE:
        try:
            await bot.send_audio(chat_id, CACHE[key], caption=make_caption(), reply_markup=BPM_KEYBOARD)
            track_conversion()
            await _cleanup(user_msg)
            return True
        except TelegramError:
            CACHE.pop(key, None)

    status = await bot.send_message(chat_id, "⏳ Скачиваю и конвертирую…")

    try:
        if url is None:
            target = f"ytsearch1:{text.strip()}"
            await status.edit_text(f"🔎 Ищу: {text.strip()[:100]}")
        elif is_music_service(url):
            if any(p in url for p in ("/playlist", "/album", "/artist")) and "?i=" not in url and "/track" not in url:
                await status.edit_text("Пришли ссылку на один трек — альбомы и плейлисты я не скачиваю.")
                return
            query = await asyncio.to_thread(track_query, url)
            if not query:
                await status.edit_text(
                    "😕 Не смог узнать название трека по этой ссылке.\n"
                    "Пришли название текстом, например: Kanye West - Runaway — я найду."
                )
                return
            await status.edit_text(f"🔎 Ищу: {query[:100]}")
            target = f"ytsearch1:{query}"
        else:
            target = url

        with tempfile.TemporaryDirectory() as tmp:
            path, info = await asyncio.to_thread(download_mp3, target, tmp)

            if not path:
                if info.get("is_live"):
                    msg = "Это прямая трансляция — её нельзя скачать."
                elif (info.get("duration") or 0) > MAX_DURATION:
                    msg = f"Это длиннее {MAX_DURATION // 60} минут — такой MP3 не пролезет в лимит Telegram (50 МБ)."
                elif url is None:
                    msg = "😕 Ничего не нашёл. Попробуй написать по-другому: «Исполнитель - Трек»."
                else:
                    msg = "😕 Не получилось сделать MP3. Попробуй другую ссылку."
                await status.edit_text(msg)
                return
            if os.path.getsize(path) > MAX_FILE_SIZE:
                await status.edit_text("Файл получился больше 50 МБ — Telegram не даст его отправить.")
                return

            title = (info.get("track") or info.get("title") or "audio")[:64]
            performer = info.get("artist") or info.get("uploader") or info.get("channel")
            thumb = await asyncio.to_thread(add_cover, path, tmp, title, performer or "")
            if os.path.getsize(path) > MAX_FILE_SIZE:
                await status.edit_text("Файл получился больше 50 МБ — Telegram не даст его отправить.")
                return
            await status.edit_text("📤 Отправляю…")
            thumb_file = open(thumb, "rb") if thumb else None
            with open(path, "rb") as f:
                sent = await bot.send_audio(
                    chat_id,
                    f,
                    title=title,
                    performer=performer,
                    duration=int(info.get("duration") or 0),
                    filename=f"{_safe_name(title)}.mp3",
                    caption=make_caption(),
                    reply_markup=BPM_KEYBOARD,
                    thumbnail=thumb_file,
                )
            if thumb_file:
                thumb_file.close()
            CACHE[key] = sent.audio.file_id
            # название и описание видео — по ним кнопки 🎚/🎛 сначала ищут BPM, тональность и детюн
            CACHE["m:" + sent.audio.file_unique_id] = {
                "t": " ".join(x for x in (performer, info.get("title")) if x),
                "d": (info.get("description") or "")[:3000],
            }
            save_cache()
            track_conversion()

        await status.delete()
        await _cleanup(user_msg)
        return True

    except DownloadError as e:
        log.warning("yt-dlp error: %s", e)
        await status.edit_text(
            "😕 Не получилось скачать. Возможно, ссылка закрытая, удалена или сервис временно "
            "не отдаёт файл. Попробуй ещё раз чуть позже или другую ссылку."
        )
    except Exception:
        log.exception("Ошибка")
        await status.edit_text("😕 Что-то пошло не так. Попробуй ещё раз.")


# ---------- BPM и тональность ----------
# Сначала ищем в названии («140 BPM, C Min»), недостающее определяем по звуку.

ANALYSIS_SR = 22050
NOTES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
FLAT_TO_SHARP = {"DB": "C#", "EB": "D#", "GB": "F#", "AB": "G#", "BB": "A#"}

# ---- 1. Из названия: "FAMOUS #136 BPM, C Min", "[158bpm Emin]", "F#min" ----
BPM_RE = re.compile(r"(\d{2,3})\s*bpm", re.I)
BPM_RE2 = re.compile(r"bpm\s*[:=\-–—]?\s*(\d{2,3})(?!\d)", re.I)      # «BPM: 140», «bpm - 140»
# Детюн/строй, как его пишут битмейкеры: «430hz», «432 Hz», «A=430», «-30 cents», «детюн -40»
TUNE_HZ_RE = re.compile(r"(?<![\d.,])(4[1-6]\d(?:[.,]\d{1,2})?)\s*(?:hz|гц)(?![a-zа-я])", re.I)
TUNE_A_RE = re.compile(r"(?<![A-Za-z])A4?\s*=\s*(4[1-6]\d(?:[.,]\d{1,2})?)", re.I)
TUNE_CENTS_RE = re.compile(r"(?:detune|детюн|tuning|tuned|строй)?[\s:]*([+\-−]?\d{1,2})\s*(?:cents?|ct|центов|цента|цент)(?![a-zа-я])", re.I)
TUNE_WORD_RE = re.compile(r"(?:detune|детюн)\D{0,6}?([+\-−]?\d{1,2})(?!\d)", re.I)


def parse_tuning(text: str):
    """Детюн в центах, если битмейкер указал его в названии/описании, иначе None."""
    import math
    if not text:
        return None
    for rx in (TUNE_A_RE, TUNE_HZ_RE):
        m = rx.search(text)
        if m:
            hz = float(m.group(1).replace(",", "."))
            if 415 <= hz <= 466:
                return round(1200 * math.log2(hz / 440.0))
    for rx in (TUNE_CENTS_RE, TUNE_WORD_RE):
        m = rx.search(text)
        if m:
            c = int(m.group(1).replace("−", "-"))
            if -99 <= c <= 99:
                return c
    return None


def meta_text(uid: str, fallback: str = "") -> str:
    """Название + описание бита (сохраняются при скачивании). Название идёт первым — у него приоритет."""
    m = CACHE.get("m:" + uid) or {}
    parts = [m.get("t") or fallback, m.get("d") or ""]
    return "\n".join(x for x in parts if x)
KEY_RE = re.compile(
    r"(?<![A-Za-z])([A-G])\s?(#|b|♯|♭)?\s?((?i:minor|major|min|maj|moll|dur)|m|M)(?![A-Za-z])"
)


def parse_title(title: str):
    bpm = key = None
    if title:
        for rx in (BPM_RE, BPM_RE2):
            m = rx.search(title)
            if m and 50 <= int(m.group(1)) <= 220:
                bpm = int(m.group(1))
                break
        for m in KEY_RE.finditer(title):
            note = m.group(1).upper()
            acc = (m.group(2) or "").lower()
            if acc in ("#", "♯"):
                note += "#"
            elif acc in ("b", "♭"):
                note = FLAT_TO_SHARP.get(note + "B", note)
            mode = "maj" if m.group(3) == "M" else m.group(3).lower()  # "CM" = до мажор, "Cm" = до минор
            key = f"{note} {'minor' if mode in ('min', 'minor', 'moll', 'm') else 'major'}"
            break
    return bpm, key


# ---- 2. По звуку ----
def _load(path: str, offset=15, duration=150):
    import numpy as np
    cmd = ["ffmpeg", "-v", "quiet", "-ss", str(offset), "-t", str(duration), "-i", path,
           "-ac", "1", "-ar", str(ANALYSIS_SR), "-f", "f32le", "-"]
    raw = subprocess.run(cmd, capture_output=True, timeout=120).stdout
    y = np.frombuffer(raw, dtype=np.float32)
    if len(y) < ANALYSIS_SR * 10 and offset:  # трек короткий — берём с начала
        return _load(path, 0, duration)
    return y


def _stft_mag(y, n_fft, hop):
    import numpy as np
    win = np.hanning(n_fft).astype(np.float32)
    n = 1 + (len(y) - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(n)[:, None]
    return np.abs(np.fft.rfft(y[idx] * win, axis=1))


def estimate_bpm(y):
    import numpy as np
    hop, n_fft = 256, 1024
    S = np.log1p(100 * _stft_mag(y, n_fft, hop))
    flux = np.maximum(0, np.diff(S, axis=0)).sum(axis=1)
    flux = flux - np.convolve(flux, np.ones(16) / 16, mode="same")  # убираем медленный фон
    flux = np.maximum(flux, 0)
    fps = ANALYSIS_SR / hop
    ac = np.correlate(flux, flux, mode="full")[len(flux) - 1:]
    ac = ac / (ac[0] + 1e-9)

    def at(lag):  # значение автокорреляции в дробной точке
        i = int(lag)
        if i + 1 >= len(ac):
            return 0.0
        f = lag - i
        return (1 - f) * ac[i] + f * ac[i + 1]

    best, best_score = 120, -1e18
    for bpm10 in range(600, 2001):  # 60.0 … 200.0 BPM с шагом 0.1
        bpm = bpm10 / 10
        lag = 60 * fps / bpm
        score = at(lag) + 0.5 * at(2 * lag) + 0.25 * at(4 * lag) + 0.5 * at(lag / 2)
        weight = np.exp(-0.5 * (np.log2(bpm / 125) / 0.9) ** 2)
        if score * weight > best_score:
            best, best_score = bpm, score * weight
    return int(round(best))


# Профили Крумхансла–Шмуклера
MAJOR = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
MINOR = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]


def estimate_key(y):
    import numpy as np
    n_fft, hop = 8192, 4096
    S = _stft_mag(y, n_fft, hop) ** 2
    freqs = np.fft.rfftfreq(n_fft, 1 / ANALYSIS_SR)
    ok = (freqs > 55) & (freqs < 2000)
    pcs = (np.round(12 * np.log2(freqs[ok] / 440.0)) + 9) % 12
    energy = S[:, ok]
    energy = energy / (energy.sum(axis=1, keepdims=True) + 1e-9)  # каждый кадр одинаково важен
    chroma = np.zeros(12)
    for pc in range(12):
        chroma[pc] = energy[:, pcs == pc].sum()
    best, best_r = None, -2
    for tonic in range(12):
        for prof, name in ((MAJOR, "major"), (MINOR, "minor")):
            r = np.corrcoef(chroma, np.roll(prof, tonic))[0, 1]
            if r > best_r:
                best, best_r = f"{NOTES[tonic]} {name}", r
    return best


FLAT_NAMES = {"Db": "C#", "Eb": "D#", "Gb": "F#", "Ab": "G#", "Bb": "A#"}


def _load_full(path: str):
    """Весь трек моно 44.1 кГц (до 6 минут) — для Essentia."""
    import numpy as np
    cmd = ["ffmpeg", "-v", "quiet", "-t", "360", "-i", path, "-ac", "1", "-ar", "44100", "-f", "f32le", "-"]
    raw = subprocess.run(cmd, capture_output=True, timeout=180).stdout
    return np.frombuffer(raw, dtype=np.float32).copy()


def _essentia_bpm(path: str) -> int:
    """Темп по библиотеке Essentia (метод multifeature сверяет несколько признаков ритма)."""
    import essentia.standard as es
    audio = _load_full(path)
    if len(audio) < 44100 * 5:
        raise ValueError("слишком короткий трек")
    return int(round(es.RhythmExtractor2013(method="multifeature")(audio)[0]))


def analyze(path: str, title: str = "", tune_hint=None):
    """Вернуть (bpm, key, источник_bpm, источник_key).
    Сначала из названия, недостающее — по звуку.
    BPM: Essentia, а если её нет — запасной способ.
    Тональность: с поправкой на детюн бита (25.11.2026)."""
    bpm, key = parse_title(title)
    src_bpm = src_key = "title"
    if bpm is None or key is None:
        y = _load(path)
        if bpm is None:
            try:
                bpm = _essentia_bpm(path)
            except Exception as e:
                log.warning("Essentia недоступна (%s) — запасной способ для BPM", e)
                bpm = estimate_bpm(y)
            src_bpm = "audio"
        if key is None:
            tune_cents = tune_hint
            if tune_cents is None:
                try:
                    tune_cents, _ = estimate_tuning(y)
                except Exception:
                    tune_cents = 0
            key, src_key = estimate_key_tuned(y, tune_cents), "audio"
    return bpm, key, src_bpm, src_key


def format_bpm(bpm, key, src_bpm, src_key) -> str:
    bpm_text = f"{bpm} BPM"
    if src_bpm == "audio":
        alt = bpm // 2 if bpm >= 120 else bpm * 2
        bpm_text = f"≈{bpm} BPM (или {alt})"
    text = f"🎚 {bpm_text} · {key}"
    if src_bpm == "title" and src_key == "title":
        text += "\nУказано в названии или описании бита"
    elif "audio" in (src_bpm, src_key):
        text += "\nОпределено по звуку — может немного ошибаться"
    return text


# ---------- Детюн (отклонение строя от A = 440 Гц) ----------

def _frames(y, n_fft, hop):
    import numpy as np
    win = np.hanning(n_fft).astype(np.float32)
    n = 1 + (len(y) - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(n)[:, None]
    return np.abs(np.fft.rfft(y[idx] * win, axis=1))


def estimate_tuning(y):
    """Детюн в центах и уверенность 0…1.
    Берём спектральные пики, уточняем частоту параболой, строим гистограмму
    отклонений от сетки A = 440 Гц и ищем самое частое отклонение (моду) —
    так устойчивее, чем среднее, когда в бите есть звуки с разным строем.
    Если строй почти на полтона выше (> +35 ц), считаем это понижением
    (например −55 ц ≈ 426 Гц): битмейкеры строй почти всегда понижают."""
    import math
    import numpy as np
    n_fft, hop = 8192, 2048
    if len(y) < n_fft * 4:
        raise ValueError("слишком короткий трек")
    S = _frames(y, n_fft, hop)
    k_lo, k_hi = int(60 * n_fft / ANALYSIS_SR), int(2000 * n_fft / ANALYSIS_SR)
    hist = np.zeros(100)
    for m in S[:, k_lo:k_hi]:
        if m.max() < 1e-4:
            continue
        lm = np.log(m + 1e-12)
        pk = np.where((m[1:-1] > m[:-2]) & (m[1:-1] >= m[2:]) & (m[1:-1] > m.max() * 0.08))[0] + 1
        for p in pk[np.argsort(m[pk])[-20:]]:
            a, b, c = lm[p - 1], lm[p], lm[p + 1]
            f = (k_lo + p + 0.5 * (a - c) / (a - 2 * b + c + 1e-12)) * ANALYSIS_SR / n_fft
            hist[int((1200 * math.log2(f / 440.0)) % 100) % 100] += float(m[p])
    if hist.sum() == 0:
        raise ValueError("нет тональных звуков")
    x = np.arange(-12, 13)
    g = np.exp(-0.5 * (x / 4.0) ** 2)
    sm = np.array([np.dot(hist[(i + x) % 100], g) for i in range(100)])
    mode = int(np.argmax(sm))
    win_idx = (mode + x) % 100
    ang = 2 * math.pi * win_idx / 100
    acc = np.sum(hist[win_idx] * np.exp(1j * ang))
    cents = (math.atan2(acc.imag, acc.real) / (2 * math.pi) * 100) % 100   # 0…100
    if cents > 50:
        cents -= 100                                                      # −50…+50
    if cents > 35:
        cents -= 100                                                      # почти полтона вверх → понижение
    strength = float(hist[win_idx].sum() / hist.sum())                    # доля звуков у моды
    return round(cents), min(1.0, strength * 2)


def estimate_key_tuned(y, tune_cents=0.0):
    """Тональность с поправкой на детюн: сетка нот строится от реального строя бита,
    а не от 440 Гц, поэтому перестроенные биты не «съезжают» на полтона."""
    import numpy as np
    n_fft, hop = 8192, 4096
    S = _frames(y, n_fft, hop) ** 2
    fr = np.fft.rfftfreq(n_fft, 1 / ANALYSIS_SR)
    ok = (fr > 55) & (fr < 2000)
    semis = 12 * np.log2(fr[ok] / (440 * 2 ** (tune_cents / 1200))) + 9    # 0 = C
    E = S[:, ok]
    e = (E / (E.sum(1, keepdims=True) + 1e-9)).sum(0)
    lo = np.floor(semis)
    w_hi = np.clip((semis - lo - 0.25) / 0.5, 0, 1)
    ch = np.zeros(12)
    np.add.at(ch, lo.astype(int) % 12, e * (1 - w_hi))
    np.add.at(ch, (lo.astype(int) + 1) % 12, e * w_hi)
    best, best_r = None, -2
    for tonic in range(12):
        for prof, name in ((MAJOR, "major"), (MINOR, "minor")):
            r = np.corrcoef(ch, np.roll(prof, tonic))[0, 1]
            if r > best_r:
                best, best_r = f"{NOTES[tonic]} {name}", r
    return best


def analyze_tuning(path: str):
    return estimate_tuning(_load(path))


def format_tune(cents: int, strength: float, src: str = "audio") -> str:
    if src == "title":
        hz = 440 * 2 ** (cents / 1200)
        if abs(cents) <= 4:
            return "🎛 Детюн: 0 центов — стандартный строй (A = 440 Гц), указано в названии или описании бита"
        return (f"🎛 Детюн: {cents:+d} центов (A = {hz:.0f} Гц) — указано в названии или описании бита\n"
                f"В автотюне выставь строй A = {hz:.0f} Гц")
    if abs(cents) <= 4:
        text = "🎛 Детюн: 0 центов — стандартный строй (A = 440 Гц)"
    else:
        hz = 440 * 2 ** (cents / 1200)
        text = f"🎛 Детюн: {cents:+d} центов (A ≈ {hz:.1f} Гц)"
        if abs(cents) >= 15:
            text += f"\nВ автотюне выставь строй A = {hz:.0f} Гц"
    if strength < 0.5:
        text += "\nОпределено неуверенно: в бите мало тональных звуков"
    return text


def analysis_caption(uid: str, pending: str = "") -> str:
    """Подпись под MP3: всё, что уже определено (BPM, детюн), плюс статус и строка с ботом."""
    lines = []
    if "a3:" + uid in CACHE:
        lines.append(format_bpm(*CACHE["a3:" + uid]))
    if stated_tuning_of(uid):
        lines.append(format_tune(*stated_tuning_of(uid)))
    if pending:
        lines.append(pending)
    return make_caption("\n\n".join(lines))


def done_skip(uid: str, also=()):
    skip = set(also)
    if "a3:" + uid in CACHE:
        skip.add("bpm")
    if "t2:" + uid in CACHE:
        skip.add("tune")
    return skip


async def tune_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    msg = query.message
    audio = msg.audio if msg else None
    if not audio:
        await query.answer("Не вижу аудио 🤔", show_alert=True)
        return
    uid = audio.file_unique_id
    await query.answer("Определяю детюн…")
    await query.edit_message_caption(analysis_caption(uid, "⏳ Определяю детюн…"),
                                     reply_markup=analysis_keyboard(done_skip(uid, {"tune"})))
    try:
        if "t2:" + uid not in CACHE:
            stated = parse_tuning(meta_text(uid, " ".join(x for x in (audio.performer, audio.title) if x)))
            if stated is not None:
                CACHE["t2:" + uid] = [stated, 1.0, "title"]
                save_cache()
        if "t2:" + uid not in CACHE:
            if audio.file_size and audio.file_size > 20 * 1024 * 1024:
                raise ValueError("too big")
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "a.mp3")
                tg_file = await context.bot.get_file(audio.file_id)
                await tg_file.download_to_drive(path)
                cents, strength = await asyncio.to_thread(analyze_tuning, path)
            CACHE["t2:" + uid] = [cents, round(strength, 2)]
            save_cache()
        await query.edit_message_caption(analysis_caption(uid), reply_markup=analysis_keyboard(done_skip(uid)))
    except ValueError:
        await query.edit_message_caption(analysis_caption(uid, "Файл слишком большой для анализа (больше 20 МБ)."),
                                         reply_markup=analysis_keyboard(done_skip(uid, {"tune"})))
    except Exception:
        log.exception("Ошибка детюна")
        await query.edit_message_caption(analysis_caption(uid, "😕 Не получилось определить детюн. Попробуй ещё раз."),
                                         reply_markup=analysis_keyboard(done_skip(uid)))


async def get_full_analysis(context, file_id, file_size, uid, title):
    """BPM, тональность и детюн.
    Детюн берётся ТОЛЬКО из названия/описания: если битмейкер его не указал, он не показывается
    (по звуку строй оценивается лишь внутри — для поправки при определении тональности).
    Звук скачивается, только если BPM или тональности нет в тексте. Кэш: a3: и t2:."""
    akey, tkey = "a3:" + uid, "t2:" + uid
    stated_tune = parse_tuning(title)
    if stated_tune is not None:
        CACHE[tkey] = [stated_tune, 1.0, "title"]
    if akey not in CACHE:
        bpm, key = parse_title(title)
        if bpm is not None and key is not None:
            CACHE[akey] = [bpm, key, "title", "title"]
    if akey not in CACHE:
        if file_size and file_size > 20 * 1024 * 1024:
            raise ValueError("too big")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.audio")
            tg_file = await context.bot.get_file(file_id)
            await tg_file.download_to_drive(path)
            # если строй указан — поправка для тональности из текста, иначе analyze оценит его сам
            CACHE[akey] = list(await asyncio.to_thread(analyze, path, title, stated_tune))
    save_cache()
    return CACHE[akey], stated_tuning_of(uid)


def stated_tuning_of(uid: str):
    """Детюн, указанный в названии/описании (только такой показываем), иначе None."""
    t = CACHE.get("t2:" + uid)
    return t if t and len(t) > 2 and t[2] == "title" else None


async def bpm_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка «🎚 BPM и тональность»: показывает BPM, тональность и детюн."""
    query = update.callback_query
    msg = query.message
    audio = msg.audio if msg else None
    if not audio:
        await query.answer("Не вижу аудио 🤔", show_alert=True)
        return
    await query.answer("Определяю…")
    uid = audio.file_unique_id
    await query.edit_message_caption(analysis_caption(uid, "⏳ Определяю BPM и тональность…"), reply_markup=None)
    try:
        title = meta_text(uid, " ".join(x for x in (audio.performer, audio.title) if x))
        await get_full_analysis(context, audio.file_id, audio.file_size, uid, title)
        await query.edit_message_caption(analysis_caption(uid), reply_markup=None)
    except ValueError:
        await query.edit_message_caption(analysis_caption(uid, "Файл слишком большой для анализа (больше 20 МБ)."),
                                         reply_markup=None)
    except Exception:
        log.exception("Ошибка анализа")
        await query.edit_message_caption(analysis_caption(uid, "😕 Не получилось определить. Попробуй ещё раз."),
                                         reply_markup=BPM_KEYBOARD)


# ---------- Меню ----------

def main_menu(user_id: int) -> ReplyKeyboardMarkup:
    rows = [[BTN_DOWNLOAD, BTN_BPM], [BTN_HELP, BTN_CONTACT]]
    if user_id in STATS["owners"]:
        rows[1].append(BTN_STATS)
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    track_user(update.effective_user.id)
    await update.message.reply_text("Меню 👇", reply_markup=main_menu(update.effective_user.id))


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(WELCOME, reply_markup=main_menu(update.effective_user.id))


async def menu_button(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    uid = update.effective_user.id
    if text == BTN_DOWNLOAD:
        await update.message.reply_text(
            "Кидай ссылку (YouTube, TikTok, Instagram, Spotify, Яндекс Музыка…) "
            "или напиши название: «Исполнитель - Трек» 🎵"
        )
    elif text == BTN_BPM:
        await update.message.reply_text(
            "Скинь мне бит файлом — MP3 или WAV (до 20 МБ), и я определю BPM и тональность 🎚\n"
            "Если в названии файла указан строй (например 430hz), покажу и детюн для автотюна.\n"
            "Кнопка 🎚 есть и под каждым MP3, который я присылаю."
        )
    elif text == BTN_CONTACT:
        context.user_data["contact_mode"] = True
        await update.message.reply_text("Напиши сообщение для команды. Я передам его владельцам бота, и они смогут ответить тебе здесь.")
    elif text == BTN_STATS and uid in STATS["owners"]:
        await stats(update, context)
    else:
        await help_cmd(update, context)


# ---------- BPM для присланных файлов ----------

async def handle_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    uid = update.effective_user.id
    track_user(uid)
    f = msg.audio or msg.document or msg.voice
    if not f:
        return
    name = getattr(f, "file_name", None) or ""
    if msg.document and not ((msg.document.mime_type or "").startswith("audio/")
                             or name.lower().endswith(AUDIO_EXT)):
        await msg.reply_text("Это не похоже на аудио. Скинь бит в MP3 или WAV 🎧")
        return

    missing = await missing_channels(context, uid)
    if missing:
        await msg.reply_text(SUBSCRIBE_TEXT + "\nПотом пришли файл ещё раз.",
                             reply_markup=subscribe_keyboard(missing))
        return

    if f.file_size and f.file_size > 20 * 1024 * 1024:
        await msg.reply_text(
            "Файл больше 20 МБ — Telegram не даёт ботам скачивать такие.\n"
            "Пришли бит в MP3 (он весит в разы меньше WAV)."
        )
        return

    status = await msg.reply_text("⏳ Определяю BPM и тональность…")
    title = " ".join(x for x in (getattr(f, "performer", None), getattr(f, "title", None), name) if x)
    try:
        CACHE["m:" + f.file_unique_id] = {"t": title, "d": ""}
        a, t = await get_full_analysis(context, f.file_id, f.file_size, f.file_unique_id, title)
        await status.edit_text(format_bpm(*a) + ("\n\n" + format_tune(*t) if t else ""))
    except Exception:
        log.exception("Ошибка анализа файла")
        await status.edit_text("😕 Не получилось определить. Проверь, что это аудиофайл, и попробуй ещё раз.")


async def tune_file_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка «Детюн» под ответом на присланный пользователем файл."""
    query = update.callback_query
    msg = query.message
    ref = CACHE.get(f"fid:{msg.chat_id}:{msg.message_id}")
    if not ref:
        await query.answer("Пришли файл ещё раз 🙏", show_alert=True)
        return
    file_id, uid = ref
    base = msg.text or ""
    await query.answer("Определяю детюн…")
    await query.edit_message_text(base + "\n\n⏳ Определяю детюн…")
    try:
        if "t2:" + uid not in CACHE:
            stated = parse_tuning(meta_text(uid))
            if stated is not None:
                CACHE["t2:" + uid] = [stated, 1.0, "title"]
        if "t2:" + uid not in CACHE:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "input")
                tg_file = await context.bot.get_file(file_id)
                await tg_file.download_to_drive(path)
                cents, strength = await asyncio.to_thread(analyze_tuning, path)
            CACHE["t2:" + uid] = [cents, round(strength, 2)]
            save_cache()
        await query.edit_message_text(base + "\n\n" + format_tune(*CACHE["t2:" + uid]))
    except Exception:
        log.exception("Ошибка детюна файла")
        await query.edit_message_text(base + "\n\n😕 Не получилось определить детюн.",
                                      reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎛 Детюн", callback_data="tunef")]]))


# ---------- Обработчики ----------

WELCOME = (
    "Привет! 🎧 Я делаю MP3 из ссылки или названия трека.\n\n"
    "Кидай ссылку на:\n"
    "• YouTube, TikTok, Instagram, Pinterest, SoundCloud, VK\n"
    "• Spotify, Apple Music, Яндекс Музыку\n"
    "…или просто напиши название: «Исполнитель - Трек».\n\n"
    "Под каждым MP3 есть кнопка 🎚 — BPM и тональность, а если битмейкер указал строй, то и детюн.\n"
    "А ещё можно просто скинуть свой бит в MP3 или WAV — определю BPM и тональность.\n"
    f"Ограничение: до {MAX_DURATION // 60} минут."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # /start <метка> из ссылки t.me/skachatbitvmp3bot?start=<метка>
    track_user(update.effective_user.id, clean_source(context.args[0] if context.args else None))
    missing = await missing_channels(context, update.effective_user.id)
    if missing:
        await update.message.reply_text(SUBSCRIBE_TEXT, reply_markup=subscribe_keyboard(missing))
        return
    await update.message.reply_text(WELCOME, reply_markup=main_menu(update.effective_user.id))


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    track_user(update.effective_user.id)
    text = (msg.text or "").strip()
    if text in MENU_BUTTONS:
        await menu_button(update, context, text)
        return
    if context.user_data.pop("contact_mode", False):
        owners = STATS.get("owners", [])
        if not owners:
            await msg.reply_text("Команда пока не настроила получение обращений. Попробуй позже.")
            return
        delivered = False
        for owner_id in owners:
            try:
                await context.bot.send_message(
                    chat_id=owner_id,
                    text=f"💬 Обращение через бота\nОтветить: /reply {update.effective_user.id} текст\n\n{text[:3500]}",
                )
                delivered = True
            except TelegramError:
                log.warning("Не удалось доставить обращение владельцу %s", owner_id)
        await msg.reply_text("Сообщение передано команде ✅" if delivered else "Не получилось передать сообщение. Попробуй позже.")
        return
    if len(text) < 2:
        await msg.reply_text("Пришли ссылку или название трека 🙂")
        return

    missing = await missing_channels(context, update.effective_user.id)
    if missing:
        # Запомним запрос, чтобы сразу выполнить его после подписки
        context.user_data["pending"] = text
        await msg.reply_text(SUBSCRIBE_TEXT, reply_markup=subscribe_keyboard(missing))
        return

    await process_request(context, msg.chat_id, text, user_msg=msg)


async def check_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    missing = await missing_channels(context, query.from_user.id)

    if missing:
        await query.answer("Ты ещё не подписался на все каналы 🙏", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=subscribe_keyboard(missing))
        except TelegramError:
            pass  # клавиатура не изменилась — это нормально
        return

    await query.answer("Спасибо! ✅")
    await query.edit_message_text("Готово, доступ открыт ✅")
    await context.bot.send_message(query.message.chat_id, "Присылай ссылку, название трека или свой бит файлом 👇",
                                   reply_markup=main_menu(query.from_user.id))

    pending = context.user_data.pop("pending", None)
    if pending:
        await process_request(context, query.message.chat_id, pending)


async def set_commands(app) -> None:
    """Кнопка «Меню» слева от поля ввода в Telegram."""
    await app.bot.set_my_commands([
        BotCommand("start", "Запустить бота"),
        BotCommand("menu", "Показать меню"),
        BotCommand("help", "Что умеет бот"),
    ])


def main() -> None:
    app = (
        Application.builder()
        .token(TOKEN)
        .read_timeout(120)
        .write_timeout(120)
        .concurrent_updates(True)  # несколько человек могут пользоваться одновременно
        .post_init(set_commands)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("invite", invite))
    app.add_handler(CommandHandler("join", join))
    app.add_handler(CommandHandler("reply", reply_to_user))
    app.add_handler(CommandHandler("broadcast", broadcast))
    app.add_handler(CallbackQueryHandler(broadcast_button, pattern="^broadcast_(confirm|cancel)$"))
    app.add_handler(MessageHandler(filters.PHOTO | filters.ANIMATION, broadcast_media))
    app.add_handler(CallbackQueryHandler(check_subscription, pattern="^check_sub$"))
    app.add_handler(CallbackQueryHandler(bpm_button, pattern="^bpm$"))
    app.add_handler(CallbackQueryHandler(tune_button, pattern="^tune$"))
    app.add_handler(CallbackQueryHandler(tune_file_button, pattern="^tunef$"))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.AUDIO | filters.Document.ALL | filters.VOICE, handle_file))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    log.info("Бот запущен.")
    app.run_polling()


if __name__ == "__main__":
    main()
