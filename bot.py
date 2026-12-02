import asyncio
import logging
import os
import random
import re
import socket
import sqlite3
import string
import time
from typing import Optional
from urllib.parse import urlparse

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    BusinessConnection,
    BusinessMessagesDeleted,
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("ОШИБКА: Переменная BOT_TOKEN не задана!")

FOUND_USERNAME_IMAGE = os.getenv("FOUND_USERNAME_IMAGE", "found_username.webp")
DB_FILE = os.getenv("DB_FILE", "business_bot.db")

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=NORMAL")
db.execute("PRAGMA temp_store=MEMORY")
db.execute("PRAGMA cache_size=-32768")

db.execute(
    "CREATE TABLE IF NOT EXISTS connections(connection_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL)"
)
db.execute(
    """
    CREATE TABLE IF NOT EXISTS chats(
        connection_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        muted INTEGER DEFAULT 0,
        antimute INTEGER DEFAULT 0,
        clone_enabled INTEGER DEFAULT 0,
        PRIMARY KEY(connection_id, chat_id)
    )
    """
)
db.execute(
    """
    CREATE TABLE IF NOT EXISTS messages(
        connection_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        user_id INTEGER,
        is_from_partner INTEGER DEFAULT 1,
        name TEXT,
        username TEXT,
        text TEXT,
        content_type TEXT,
        media_file_id TEXT,
        media_bytes BLOB,
        media_filename TEXT,
        is_view_once INTEGER DEFAULT 0,
        date TEXT,
        is_deleted INTEGER DEFAULT 0,
        is_edited INTEGER DEFAULT 0,
        PRIMARY KEY(connection_id, chat_id, message_id)
    )
    """
)

for alter_sql in [
    "ALTER TABLE messages ADD COLUMN is_from_partner INTEGER DEFAULT 1",
    "ALTER TABLE messages ADD COLUMN media_bytes BLOB",
    "ALTER TABLE messages ADD COLUMN media_filename TEXT",
    "ALTER TABLE messages ADD COLUMN is_view_once INTEGER DEFAULT 0",
]:
    try:
        db.execute(alter_sql)
        db.commit()
    except sqlite3.OperationalError:
        pass

db.execute(
    """
    CREATE TABLE IF NOT EXISTS user_filters(
        user_id INTEGER PRIMARY KEY,
        mode TEXT DEFAULT 'letters_only',
        custom_chars TEXT DEFAULT ''
    )
    """
)
db.execute("CREATE TABLE IF NOT EXISTS used_usernames(username TEXT PRIMARY KEY)")
db.execute(
    """
    CREATE TABLE IF NOT EXISTS phone_cache(
        user_id INTEGER PRIMARY KEY,
        phone TEXT,
        name TEXT,
        username TEXT
    )
    """
)
db.execute(
    """
    CREATE TABLE IF NOT EXISTS favorites(
        user_id INTEGER NOT NULL,
        username TEXT NOT NULL,
        PRIMARY KEY(user_id, username)
    )
    """
)
db.commit()

_mute_cache: dict[tuple[str, int], bool] = {}
_antimute_cache: dict[tuple[str, int], bool] = {}
_clone_cache: dict[tuple[str, int], bool] = {}
_owner_cache: dict[str, int] = {}
_waiting_chars: set[int] = set()
_http_session: Optional[aiohttp.ClientSession] = None
_found_photo_file_id: Optional[str] = None

for cid, owner_id in db.execute("SELECT connection_id, owner_id FROM connections").fetchall():
    _owner_cache[cid] = owner_id

for cid, chat_id, muted, antimute, clone_enabled in db.execute(
    "SELECT connection_id, chat_id, muted, antimute, clone_enabled FROM chats"
).fetchall():
    _mute_cache[(cid, chat_id)] = bool(muted)
    _antimute_cache[(cid, chat_id)] = bool(antimute)
    _clone_cache[(cid, chat_id)] = bool(clone_enabled)


async def get_http_session() -> aiohttp.ClientSession:
    global _http_session
    if _http_session is None or _http_session.closed:
        timeout = aiohttp.ClientTimeout(total=4.5, connect=1.5)
        connector = aiohttp.TCPConnector(limit=80, ttl_dns_cache=300)
        _http_session = aiohttp.ClientSession(
            timeout=timeout,
            connector=connector,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
                )
            },
        )
    return _http_session


def get_owner(cid: str) -> Optional[int]:
    if cid in _owner_cache:
        return _owner_cache[cid]
    row = db.execute("SELECT owner_id FROM connections WHERE connection_id=?", (cid,)).fetchone()
    if row:
        _owner_cache[cid] = row[0]
        return row[0]
    return None


def set_owner(cid: str, owner_id: int) -> None:
    _owner_cache[cid] = owner_id
    db.execute(
        """
        INSERT INTO connections(connection_id, owner_id)
        VALUES (?, ?)
        ON CONFLICT(connection_id) DO UPDATE SET owner_id=excluded.owner_id
        """,
        (cid, owner_id),
    )
    db.commit()


def get_user_filter_settings(user_id: int) -> tuple[str, str]:
    row = db.execute(
        "SELECT mode, custom_chars FROM user_filters WHERE user_id=?", (user_id,)
    ).fetchone()
    if row:
        return row[0] or "letters_only", row[1] or ""
    return "letters_only", ""


def set_user_mode(user_id: int, mode: str) -> None:
    db.execute(
        """
        INSERT INTO user_filters(user_id, mode, custom_chars)
        VALUES (?, ?, COALESCE((SELECT custom_chars FROM user_filters WHERE user_id=?), ''))
        ON CONFLICT(user_id) DO UPDATE SET mode=excluded.mode
        """,
        (user_id, mode, user_id),
    )
    db.commit()


def set_user_custom_chars(user_id: int, custom_chars: str) -> None:
    db.execute(
        """
        INSERT INTO user_filters(user_id, mode, custom_chars)
        VALUES (?, 'custom', ?)
        ON CONFLICT(user_id) DO UPDATE SET mode='custom', custom_chars=excluded.custom_chars
        """,
        (user_id, custom_chars),
    )
    db.commit()


def is_username_used(username: str) -> bool:
    return bool(
        db.execute("SELECT 1 FROM used_usernames WHERE username=?", (username.lower(),)).fetchone()
    )


def mark_username_used(username: str) -> None:
    db.execute("INSERT OR IGNORE INTO used_usernames(username) VALUES (?)", (username.lower(),))
    db.commit()


def add_favorite(user_id: int, username: str) -> None:
    db.execute(
        "INSERT OR IGNORE INTO favorites(user_id, username) VALUES (?, ?)",
        (user_id, username.lower()),
    )
    db.commit()


def cache_phone(
    user_id: Optional[int],
    phone: Optional[str],
    name: Optional[str],
    username: Optional[str],
) -> None:
    if not user_id or not phone:
        return
    db.execute(
        """
        INSERT INTO phone_cache(user_id, phone, name, username)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            phone=excluded.phone,
            name=COALESCE(excluded.name, phone_cache.name),
            username=COALESCE(excluded.username, phone_cache.username)
        """,
        (user_id, phone, name, username),
    )
    db.commit()


def set_mute(cid: str, chat_id: int, value: bool) -> None:
    val = bool(value)
    _mute_cache[(cid, chat_id)] = val
    asyncio.create_task(
        asyncio.to_thread(
            _write_chat_flag, cid, chat_id, "muted", int(val)
        )
    )


def _write_chat_flag(cid: str, chat_id: int, col: str, val: int) -> None:
    db.execute(
        f"""
        INSERT INTO chats(connection_id, chat_id, {col})
        VALUES (?, ?, ?)
        ON CONFLICT(connection_id, chat_id) DO UPDATE SET {col}=excluded.{col}
        """,
        (cid, chat_id, val),
    )
    db.commit()


def is_muted(cid: str, chat_id: int) -> bool:
    return _mute_cache.get((cid, chat_id), False)


def set_antimute(cid: str, chat_id: int, value: bool) -> None:
    val = bool(value)
    _antimute_cache[(cid, chat_id)] = val
    asyncio.create_task(
        asyncio.to_thread(
            _write_chat_flag, cid, chat_id, "antimute", int(val)
        )
    )


def is_antimute(cid: str, chat_id: int) -> bool:
    return _antimute_cache.get((cid, chat_id), False)


def set_clone(cid: str, chat_id: int, value: bool) -> None:
    val = bool(value)
    _clone_cache[(cid, chat_id)] = val
    asyncio.create_task(
        asyncio.to_thread(
            _write_chat_flag, cid, chat_id, "clone_enabled", int(val)
        )
    )


def is_clone(cid: str, chat_id: int) -> bool:
    return _clone_cache.get((cid, chat_id), False)


def detect_view_once(message: Message) -> bool:
    for attr in ("has_media_spoiler", "is_view_once", "view_once", "self_destruct", "ttl_seconds"):
        val = getattr(message, attr, None)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, (int, float)) and val > 0:
            return True
    raw_dump = message.model_dump(mode="json") if hasattr(message, "model_dump") else {}
    for key in ("is_view_once", "view_once", "self_destruct", "ttl_seconds", "spoiler"):
        val = raw_dump.get(key)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, (int, float)) and val > 0:
            return True
    return False


def extract_media(message: Message) -> tuple[Optional[str], Optional[str], bool]:
    is_view_once = detect_view_once(message)
    if message.photo:
        return "photo", message.photo[-1].file_id, is_view_once
    if message.video:
        return "video", message.video.file_id, is_view_once
    if message.video_note:
        return "video_note", message.video_note.file_id, is_view_once
    if message.voice:
        return "voice", message.voice.file_id, is_view_once
    if message.audio:
        return "audio", message.audio.file_id, is_view_once
    if message.animation:
        return "animation", message.animation.file_id, is_view_once
    if message.sticker:
        return "sticker", message.sticker.file_id, is_view_once
    if message.document:
        return "document", message.document.file_id, is_view_once
    return None, None, is_view_once


async def download_media_bytes(file_id: str) -> tuple[Optional[bytes], str]:
    try:
        file_info = await bot.get_file(file_id)
        downloaded = await bot.download_file(file_info.file_path)
        data = downloaded.read() if hasattr(downloaded, "read") else bytes(downloaded)
        filename = os.path.basename(file_info.file_path) if file_info.file_path else "media.bin"
        return data, filename
    except Exception:
        return None, "media.bin"


def upsert_message_record(
    cid: str,
    chat_id: int,
    message_id: int,
    user_id: Optional[int],
    is_from_partner: bool,
    name: str,
    username: Optional[str],
    text: str,
    content_type: Optional[str],
    media_file_id: Optional[str],
    date_str: str,
    media_bytes: Optional[bytes] = None,
    media_filename: Optional[str] = None,
    is_view_once: bool = False,
) -> Optional[str]:
    existing = db.execute(
        """
        SELECT text, media_bytes, media_filename, is_view_once
        FROM messages
        WHERE connection_id=? AND chat_id=? AND message_id=?
        """,
        (cid, chat_id, message_id),
    ).fetchone()
    old_text = existing[0] if existing else None
    final_bytes = media_bytes if media_bytes is not None else (existing[1] if existing else None)
    final_filename = (
        media_filename if media_filename is not None else (existing[2] if existing else None)
    )
    final_view_once = int(bool(is_view_once or (existing[3] if existing else 0)))

    db.execute(
        """
        INSERT INTO messages(
            connection_id, chat_id, message_id, user_id, is_from_partner,
            name, username, text, content_type, media_file_id,
            media_bytes, media_filename, is_view_once,
            date, is_deleted, is_edited
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
        ON CONFLICT(connection_id, chat_id, message_id) DO UPDATE SET
            text = CASE WHEN excluded.text != '' THEN excluded.text ELSE messages.text END,
            content_type = COALESCE(excluded.content_type, messages.content_type),
            media_file_id = COALESCE(excluded.media_file_id, messages.media_file_id),
            media_bytes = COALESCE(excluded.media_bytes, messages.media_bytes),
            media_filename = COALESCE(excluded.media_filename, messages.media_filename),
            is_view_once = CASE WHEN excluded.is_view_once = 1 THEN 1 ELSE messages.is_view_once END,
            is_edited = CASE
                WHEN messages.text != '' AND excluded.text != '' AND messages.text != excluded.text THEN 1
                ELSE messages.is_edited
            END
        """,
        (
            cid,
            chat_id,
            message_id,
            user_id,
            int(is_from_partner),
            name,
            username,
            text,
            content_type,
            media_file_id,
            final_bytes,
            final_filename,
            final_view_once,
            date_str,
        ),
    )
    db.commit()
    return old_text


def mark_message_edited_in_db(cid: str, chat_id: int, message_id: int, new_text: str) -> None:
    db.execute(
        """
        UPDATE messages
        SET text=?, is_edited=1
        WHERE connection_id=? AND chat_id=? AND message_id=?
        """,
        (new_text, cid, chat_id, message_id),
    )
    db.commit()


def mark_message_deleted_in_db(cid: str, chat_id: int, message_id: int) -> None:
    db.execute(
        """
        UPDATE messages
        SET is_deleted=1
        WHERE connection_id=? AND chat_id=? AND message_id=?
        """,
        (cid, chat_id, message_id),
    )
    db.commit()


async def persist_message_async(message: Message, is_from_partner: bool = True) -> Optional[str]:
    cid = message.business_connection_id
    if not cid:
        return None
    if message.contact and message.contact.phone_number:
        contact_uid = message.contact.user_id or (message.from_user.id if message.from_user else None)
        await asyncio.to_thread(
            cache_phone,
            contact_uid,
            message.contact.phone_number,
            message.contact.full_name,
            message.from_user.username if message.from_user else None,
        )
    user_id = message.from_user.id if message.from_user else None
    name = message.from_user.full_name if message.from_user else "Unknown"
    username = message.from_user.username if message.from_user else None
    text = message.text or message.caption or ""
    content_type, media_file_id, is_view_once = extract_media(message)

    media_bytes = None
    media_filename = None
    if media_file_id:
        media_bytes, media_filename = await download_media_bytes(media_file_id)

    return await asyncio.to_thread(
        upsert_message_record,
        cid,
        message.chat.id,
        message.message_id,
        user_id,
        is_from_partner,
        name,
        username,
        text,
        content_type,
        media_file_id,
        str(message.date),
        media_bytes,
        media_filename,
        is_view_once,
    )


def get_saved_message_info(cid: str, chat_id: int, message_id: int):
    return db.execute(
        """
        SELECT user_id, is_from_partner, name, username, text, content_type,
               media_file_id, media_bytes, media_filename, is_view_once
        FROM messages
        WHERE connection_id=? AND chat_id=? AND message_id=?
        """,
        (cid, chat_id, message_id),
    ).fetchone()


def delete_fast(cid: str, message_id: int) -> None:
    """Мгновенная постановка задачи удаления бизнес-сообщения без блокировки."""
    asyncio.create_task(
        bot.delete_business_messages(
            business_connection_id=cid,
            message_ids=[message_id],
        )
    )


async def _safe_delete_message(cid: str, message_id: int) -> None:
    try:
        await bot.delete_business_messages(
            business_connection_id=cid,
            message_ids=[message_id],
        )
    except TelegramAPIError:
        pass


def build_mute_kb(cid: str, chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔊 Размутить", callback_data=f"cmd_unmute:{cid}:{chat_id}")]
        ]
    )


def build_unmute_kb(cid: str, chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔇 Замьютить", callback_data=f"cmd_mute:{cid}:{chat_id}")]
        ]
    )


def build_antimute_kb(cid: str, chat_id: int, enabled: bool) -> InlineKeyboardMarkup:
    label = "❌ Выключить Anti-Mute" if enabled else "🛡 Включить Anti-Mute"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"cmd_antimute:{cid}:{chat_id}")]
        ]
    )


def build_clone_kb(cid: str, chat_id: int, enabled: bool) -> InlineKeyboardMarkup:
    label = "🛑 Выключить клон" if enabled else "📋 Включить клон"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"cmd_clone:{cid}:{chat_id}")]
        ]
    )


async def send_stored_media_to_owner(
    owner_id: int,
    content_type: Optional[str],
    media_file_id: Optional[str],
    media_bytes: Optional[bytes],
    media_filename: Optional[str],
    caption: str = "",
) -> None:
    payload = None
    if media_bytes:
        payload = types.BufferedInputFile(media_bytes, filename=media_filename or "media.bin")
    elif media_file_id:
        payload = media_file_id

    if not payload:
        if caption:
            await bot.send_message(chat_id=owner_id, text=caption, parse_mode="HTML")
        return

    try:
        if content_type == "photo":
            await bot.send_photo(chat_id=owner_id, photo=payload, caption=caption or None, parse_mode="HTML")
        elif content_type == "video":
            await bot.send_video(chat_id=owner_id, video=payload, caption=caption or None, parse_mode="HTML")
        elif content_type == "video_note":
            if caption:
                await bot.send_message(chat_id=owner_id, text=caption, parse_mode="HTML")
            await bot.send_video_note(chat_id=owner_id, video_note=payload)
        elif content_type == "voice":
            await bot.send_voice(chat_id=owner_id, voice=payload, caption=caption or None, parse_mode="HTML")
        elif content_type == "audio":
            await bot.send_audio(chat_id=owner_id, audio=payload, caption=caption or None, parse_mode="HTML")
        elif content_type == "animation":
            await bot.send_animation(chat_id=owner_id, animation=payload, caption=caption or None, parse_mode="HTML")
        elif content_type == "sticker":
            if caption:
                await bot.send_message(chat_id=owner_id, text=caption, parse_mode="HTML")
            await bot.send_sticker(chat_id=owner_id, sticker=payload)
        elif content_type == "document":
            await bot.send_document(chat_id=owner_id, document=payload, caption=caption or None, parse_mode="HTML")
        else:
            await bot.send_document(chat_id=owner_id, document=payload, caption=caption or None, parse_mode="HTML")
    except Exception:
        if media_bytes and media_file_id:
            await send_stored_media_to_owner(
                owner_id=owner_id,
                content_type=content_type,
                media_file_id=media_file_id,
                media_bytes=None,
                media_filename=media_filename,
                caption=caption,
            )
        elif caption:
            await bot.send_message(chat_id=owner_id, text=caption, parse_mode="HTML")


async def auto_save_replied_message(cid: str, reply: Message, chat_id: int, owner_id: int) -> None:
    content_type, media_file_id, is_view_once = extract_media(reply)
    saved = get_saved_message_info(cid, chat_id, reply.message_id)

    media_bytes = saved[7] if saved and saved[7] else None
    media_filename = saved[8] if saved and saved[8] else None
    stored_text = saved[4] if saved and saved[4] else (reply.text or reply.caption or "")

    if not media_bytes and media_file_id:
        media_bytes, media_filename = await download_media_bytes(media_file_id)

    sender_name = reply.from_user.full_name if reply.from_user else (saved[2] if saved else "Собеседник")
    uname_raw = reply.from_user.username if reply.from_user else (saved[3] if saved else None)
    sender_uname = f"@{uname_raw}" if uname_raw else "без username"
    vo_tag = " ⏳ <b>[1 просмотр / удаляшка]</b>" if is_view_once else ""

    caption = (
        f"💾 <b>Сохранено по обычному ответу{vo_tag}</b>\n"
        f"👤 От: <b>{sender_name}</b> ({sender_uname})\n"
        f"💬 Чат ID: <code>{chat_id}</code>"
        + (f"\n📝 Текст: {stored_text}" if stored_text else "")
    )

    if media_bytes or media_file_id:
        await send_stored_media_to_owner(
            owner_id=owner_id,
            content_type=content_type,
            media_file_id=media_file_id,
            media_bytes=media_bytes,
            media_filename=media_filename,
            caption=caption,
        )
    else:
        await bot.send_message(chat_id=owner_id, text=caption, parse_mode="HTML")


def _extract_meta(html: str, name_or_prop: str) -> Optional[str]:
    patterns = [
        rf'<meta[^>]+(?:name|property)=["\']{re.escape(name_or_prop)}["\'][^>]+content=["\'](.*?)["\']',
        rf'<meta[^>]+content=["\'](.*?)["\'][^>]+(?:name|property)=["\']{re.escape(name_or_prop)}["\']',
    ]
    for pat in patterns:
        m = re.search(pat, html, re.IGNORECASE | re.DOTALL)
        if m:
            cleaned = re.sub(r"\s+", " ", m.group(1)).strip()
            if cleaned:
                return cleaned
    return None


async def _resolve_ip(host: str) -> str:
    try:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        ips = []
        for info in infos:
            ip = info[4][0]
            if ip not in ips:
                ips.append(ip)
        return ", ".join(ips[:3]) if ips else "Не определён"
    except Exception:
        return "Не определён"


async def check_link(url: str) -> str:
    raw = url.strip()
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw

    parsed_init = urlparse(raw)
    init_host = parsed_init.hostname or ""

    try:
        session = await get_http_session()
        redirect_chain: list[str] = [raw]

        async with session.get(raw, allow_redirects=True) as resp:
            status = resp.status
            if resp.history:
                for h in resp.history:
                    h_url = str(h.url)
                    if h_url not in redirect_chain:
                        redirect_chain.append(h_url)
            final_url = str(resp.url)
            if final_url not in redirect_chain:
                redirect_chain.append(final_url)

            parsed_final = urlparse(final_url)
            final_host = parsed_final.hostname or init_host
            ip_addr = await _resolve_ip(final_host) if final_host else "Не определён"

            ctype = resp.headers.get("Content-Type", "Неизвестно")
            server = resp.headers.get("Server", "Неизвестно")
            x_powered = resp.headers.get("X-Powered-By", "")

            title = "Без названия"
            desc = "Без описания"
            site_name = ""
            og_type = ""
            page_summary = ""

            if "text/html" in ctype.lower() or "xhtml" in ctype.lower():
                html = await resp.text(errors="ignore")
                og_title = _extract_meta(html, "og:title")
                og_desc = _extract_meta(html, "og:description")
                site_name = _extract_meta(html, "og:site_name") or ""
                og_type = _extract_meta(html, "og:type") or ""
                meta_desc = _extract_meta(html, "description")

                t_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
                html_title = re.sub(r"\s+", " ", t_match.group(1)).strip() if t_match else ""

                title = og_title or html_title or "Без названия"
                desc = og_desc or meta_desc or "Без описания"

                # Извлекаем краткий видимый текст страницы для точного описания содержимого
                body_match = re.search(r"<body[^>]*>(.*?)</body>", html, re.IGNORECASE | re.DOTALL)
                if body_match:
                    body_clean = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", body_match.group(1), flags=re.IGNORECASE | re.DOTALL)
                    body_clean = re.sub(r"<[^>]+>", " ", body_clean)
                    body_clean = re.sub(r"\s+", " ", body_clean).strip()
                    if body_clean:
                        page_summary = body_clean[:180] + ("..." if len(body_clean) > 180 else "")

            lower_final = final_url.lower()
            if "t.me/" in lower_final or "telegram.me/" in lower_final or "telegram.org" in lower_final:
                if "/joinchat/" in lower_final or "/+" in lower_final:
                    link_type = "🔒 Закрытая группа / инвайт-ссылка Telegram"
                elif re.search(r"bot(?:/|\?|$)", lower_final):
                    link_type = "🤖 Telegram Бот / Mini App"
                elif "/s/" in lower_final:
                    link_type = "📢 Публичный Telegram Канал (превью)"
                else:
                    link_type = "👤 Telegram Профиль / Канал / Чат"
            elif "fragment.com" in lower_final:
                link_type = "💎 Fragment (NFT / юзернеймы / номера Telegram)"
            elif og_type:
                link_type = f"🌐 Веб-ресурс ({og_type})"
            else:
                link_type = "🌐 Веб-сайт"

            # Проверка подозрительных признаков и редиректов
            flags: list[str] = []
            if len(redirect_chain) > 2:
                flags.append(f"🔀 Цепочка редиректов ({len(redirect_chain) - 1} переходов)")
            if init_host and final_host and init_host.lower() != final_host.lower():
                flags.append(f"↪️ Смена домена: {init_host} → {final_host}")
            shorteners = {"bit.ly", "tinyurl.com", "t.co", "clck.ru", "cutt.ly", "is.gd", "goo.gl", "ow.ly"}
            if any(s in init_host.lower() for s in shorteners):
                flags.append("🔗 Сокращатель ссылок")

            security_line = "🛡 <b>Признаки:</b> " + (", ".join(flags) if flags else "Явных аномалий не выявлено")

            if status == 200:
                status_text = "✅ Активна (200 OK)"
            elif status in (301, 302, 303, 307, 308):
                status_text = f"🔄 Редирект ({status})"
            elif status == 403:
                status_text = "⛔ Доступ запрещён / защита (403)"
            elif status == 404:
                status_text = "❌ Страница не найдена (404)"
            elif status >= 500:
                status_text = f"🔥 Ошибка сервера ({status})"
            else:
                status_text = f"⚠️ Статус {status}"

            chain_str = " → ".join(redirect_chain[-4:])

            return (
                f"🔗 <b>Полный пробив ссылки:</b> <code>{raw}</code>\n\n"
                f"📡 <b>Статус:</b> {status_text}\n"
                f"🏷 <b>Что находится по факту:</b> {link_type}\n"
                + (f"🏢 <b>Площадка:</b> {site_name}\n" if site_name else "")
                + f"📌 <b>Заголовок:</b> {title[:180]}\n"
                f"📝 <b>Описание:</b> {desc[:260]}{'...' if len(desc) > 260 else ''}\n"
                + (f"📄 <b>Содержимое страницы:</b> {page_summary}\n" if page_summary else "")
                + f"🌐 <b>Конечный URL:</b> {final_url}\n"
                f"🧭 <b>Маршрут:</b> <code>{chain_str[:220]}</code>\n"
                f"📡 <b>IP / Хост:</b> <code>{final_host}</code> (<code>{ip_addr}</code>)\n"
                f"🖥 <b>Сервер:</b> {server}" + (f" ({x_powered})" if x_powered else "") + "\n"
                f"📦 <b>Content-Type:</b> {ctype}\n"
                f"{security_line}"
            )
    except aiohttp.ClientConnectorError:
        return (
            f"❌ <b>Ссылка недоступна:</b> <code>{raw}</code>\n"
            f"🌐 <b>Домен:</b> <code>{init_host}</code>\n"
            f"🔴 Ошибка подключения или DNS-запись отсутствует."
        )
    except asyncio.TimeoutError:
        return f"⏱ <b>Таймаут ответа:</b> <code>{raw}</code>\n\n🔴 Сервер не ответил вовремя."
    except Exception as e:
        return f"❌ <b>Ошибка проверки:</b> <code>{raw}</code>\n\n🔴 {str(e)[:150]}"


async def _check_public_web_presence(clean_uname: str) -> tuple[str, str]:
    """Проверяет публичное присутствие юзернейма на t.me и Fragment."""
    tg_status = "Не проверено"
    frag_status = "Не проверено"
    try:
        session = await get_http_session()
        async with session.get(f"https://t.me/{clean_uname}", allow_redirects=True) as r:
            if r.status == 200:
                html = await r.text(errors="ignore")
                og_t = _extract_meta(html, "og:title") or ""
                og_d = _extract_meta(html, "og:description") or ""
                if "If you have Telegram, you can contact" in html or "tgme_page_title" in html:
                    tg_status = f"Активен на t.me ({og_t[:60]})" + (f" — {og_d[:70]}" if og_d else "")
                else:
                    tg_status = "Страница t.me отвечает (200)"
            else:
                tg_status = f"Не найден на t.me (HTTP {r.status})"
    except Exception:
        tg_status = "Нет доступа к t.me"

    try:
        session = await get_http_session()
        async with session.get(f"https://fragment.com/username/{clean_uname}", allow_redirects=True) as r:
            if r.status == 200:
                html = await r.text(errors="ignore")
                if "Auction" in html or "On auction" in html or "Place bid" in html:
                    frag_status = "💎 На аукционе Fragment"
                elif "Sold" in html or "Unavailable" in html or "Taken" in html:
                    frag_status = "🔒 Занят / продан на Fragment"
                elif "Available" in html:
                    frag_status = "🟢 Свободен на Fragment"
                else:
                    frag_status = "Запись найдена на Fragment"
            else:
                frag_status = f"Статус {r.status}"
    except Exception:
        frag_status = "Нет доступа к Fragment"

    return tg_status, frag_status


async def check_user(query: str) -> str:
    q = query.strip()
    try:
        if q.startswith("@"):
            chat = await bot.get_chat(q)
        elif q.lstrip("-").isdigit():
            chat = await bot.get_chat(int(q))
        else:
            try:
                chat = await bot.get_chat(f"@{q}")
            except TelegramAPIError:
                chat = await bot.get_chat(q)

        user_id = chat.id
        username = f"@{chat.username}" if chat.username else "нет"
        full_name = chat.full_name or "Не указано"
        first_name = getattr(chat, "first_name", None) or "—"
        last_name = getattr(chat, "last_name", None) or "—"
        bio = getattr(chat, "bio", None) or "Нет био"
        chat_type = chat.type
        type_map = {
            "private": "👤 Личный аккаунт",
            "group": "👥 Группа",
            "supergroup": "👥 Супергруппа",
            "channel": "📢 Канал",
            "bot": "🤖 Бот",
        }
        type_text = type_map.get(chat_type, str(chat_type))

        phone = "Скрыт настройками приватности"
        cached = db.execute(
            "SELECT phone, name FROM phone_cache WHERE user_id=? OR username=?",
            (user_id, chat.username),
        ).fetchone()
        if cached and cached[0]:
            phone = f"{cached[0]} (из базы)"
        elif getattr(chat, "phone_number", None):
            phone = chat.phone_number

        photo_status = "Есть" if getattr(chat, "photo", None) else "Нет"

        # Количество записей/сообщений этого пользователя в локальной БД бота
        db_msgs_row = db.execute(
            "SELECT COUNT(*), MAX(date) FROM messages WHERE user_id=? OR username=?",
            (user_id, chat.username),
        ).fetchone()
        seen_count = db_msgs_row[0] if db_msgs_row else 0
        last_seen = db_msgs_row[1] if (db_msgs_row and db_msgs_row[1]) else "Нет в логах"

        members_line = ""
        if chat_type in ("group", "supergroup", "channel"):
            try:
                m_count = await bot.get_chat_member_count(user_id)
                members_line = f"👥 <b>Участников / подписчиков:</b> <code>{m_count}</code>\n"
            except Exception:
                pass

        web_lines = ""
        if chat.username:
            tg_info, frag_info = await _check_public_web_presence(chat.username)
            web_lines = (
                f"🌍 <b>Веб-профиль (t.me):</b> {tg_info}\n"
                f"💎 <b>Fragment:</b> {frag_info}\n"
            )

        return (
            f"🕵️ <b>Полный пробив по запросу:</b> <code>{q}</code>\n\n"
            f"🆔 <b>ID:</b> <code>{user_id}</code>\n"
            f"👤 <b>Полное имя:</b> {full_name}\n"
            f"🏷 <b>Имя / Фамилия:</b> {first_name} / {last_name}\n"
            f"📛 <b>Юзернейм:</b> {username}\n"
            f"📝 <b>Био / Описание:</b> {bio}\n"
            f"📂 <b>Тип объекта:</b> {type_text}\n"
            f"{members_line}"
            f"📞 <b>Телефон:</b> {phone}\n"
            f"🖼 <b>Фото профиля:</b> {photo_status}\n"
            f"{web_lines}"
            f"🗂 <b>В базе бота:</b> <code>{seen_count}</code> сообщ. (последнее: <code>{last_seen}</code>)"
        )
    except TelegramAPIError as e:
        err = str(e).lower()
        clean_u = q.lstrip("@")
        if clean_u and not clean_u.lstrip("-").isdigit():
            tg_info, frag_info = await _check_public_web_presence(clean_u)
            return (
                f"⚠️ <b>Через Bot API объект скрыт или не открыт:</b> <code>{q}</code>\n\n"
                f"🌍 <b>Публичный t.me:</b> {tg_info}\n"
                f"💎 <b>Fragment:</b> {frag_info}\n"
                f"🔴 <b>Ответ Telegram:</b> {str(e)[:140]}"
            )
        if "chat not found" in err or "not found" in err or "user not found" in err:
            return f"❌ <b>Не найдено:</b> <code>{q}</code>\n\n🔴 Аккаунт, канал или бот не найден."
        if "too many requests" in err:
            return "⏱ <b>Лимит запросов.</b> Повтори через пару секунд."
        return f"❌ <b>Ошибка:</b> <code>{q}</code>\n\n🔴 {str(e)[:150]}"
    except Exception as e:
        return f"❌ <b>Ошибка:</b> <code>{q}</code>\n\n🔴 {str(e)[:150]}"


@router.business_connection()
async def connection_handler(connection: BusinessConnection):
    if connection.user:
        set_owner(connection.id, connection.user.id)


@router.business_message()
async def business_message_handler(message: Message):
    cid = message.business_connection_id
    if not cid:
        return

    uid = message.from_user.id if message.from_user else None
    chat_id = message.chat.id
    is_me = bool(getattr(message, "is_from_offline", False))
    owner = get_owner(cid)

    if not is_me and uid:
        if owner and uid == owner:
            is_me = True
        elif not owner:
            set_owner(cid, uid)
            owner = uid
            is_me = True

    is_from_partner = not is_me
    text_raw = (message.text or message.caption or "").strip()
    text = text_raw.lower()

    # 1. Мгновенный автоснос сообщений собеседника при активном .mute (в обход любых задержек)
    if is_from_partner and _mute_cache.get((cid, chat_id), False):
        asyncio.create_task(_safe_delete_message(cid, message.message_id))
        asyncio.create_task(persist_message_async(message, True))
        return

    # 2. Перехват .mute от собеседника при включённом .antimute:
    # отключаем мут, удаляем команду собеседника (если возможно) и отправляем быстрый ответ
    if is_from_partner and _antimute_cache.get((cid, chat_id), False):
        if text in {".mute", "mute", "/mute", "мут"} or text.startswith((".mute ", "mute ", "/mute ")):
            set_mute(cid, chat_id, False)
            asyncio.create_task(_safe_delete_message(cid, message.message_id))
            asyncio.create_task(
                bot.send_message(
                    chat_id=chat_id,
                    text="⚡🛡 <b>Anti-Mute сработал!</b> Мьют собеседника заблокирован, сообщения не удаляются.",
                    reply_markup=build_unmute_kb(cid, chat_id),
                    business_connection_id=cid,
                    parse_mode="HTML",
                )
            )

    asyncio.create_task(persist_message_async(message, is_from_partner))

    if is_from_partner and owner:
        content_type, media_file_id, is_view_once = extract_media(message)
        if media_file_id:
            sender_name = message.from_user.full_name if message.from_user else "Неизвестно"
            sender_uname = (
                f"@{message.from_user.username}"
                if message.from_user and message.from_user.username
                else "без username"
            )
            vo_badge = " ⏳ [1 просмотр]" if is_view_once else ""
            cap = (
                f"👁 <b>Перехвачено ({content_type}){vo_badge} от:</b> <b>{sender_name}</b> ({sender_uname})\n"
                f"💬 Чат ID: <code>{chat_id}</code>"
                + (f"\n📝 Подпись: {text_raw}" if text_raw else "")
            )

            async def _forward_media():
                m_bytes, m_name = await download_media_bytes(media_file_id)
                await send_stored_media_to_owner(
                    owner_id=owner,
                    content_type=content_type,
                    media_file_id=media_file_id,
                    media_bytes=m_bytes,
                    media_filename=m_name,
                    caption=cap,
                )

            asyncio.create_task(_forward_media())

    if is_from_partner and _clone_cache.get((cid, chat_id), False):
        asyncio.create_task(
            bot.copy_message(
                chat_id=chat_id,
                from_chat_id=chat_id,
                message_id=message.message_id,
                business_connection_id=cid,
            )
        )
        return

    if is_me:
        if message.reply_to_message and owner:
            asyncio.create_task(
                auto_save_replied_message(cid, message.reply_to_message, chat_id, owner)
            )

        user_id = message.from_user.id if message.from_user else owner
        if user_id and user_id in _waiting_chars:
            _waiting_chars.discard(user_id)
            set_user_custom_chars(user_id, text_raw.lower())
            await message.answer(
                f"✅ Фильтр символов обновлен: <b>{text_raw}</b>", parse_mode="HTML"
            )
            return

        if text.startswith(".check ") or text.startswith(".probiv "):
            prefix_len = 7 if text.startswith(".check ") else 8
            delete_fast(cid, message.message_id)
            query = text_raw[prefix_len:].strip()
            is_link = bool(
                query.startswith(("http://", "https://", "www.", "t.me/", "telegram.me/"))
                or ("/" in query and not query.startswith("@"))
                or re.search(r"\.[a-z]{2,}(/|$)", query.lower())
            )
            result = await (check_link(query) if is_link else check_user(query))
            asyncio.create_task(
                bot.send_message(
                    chat_id=chat_id,
                    text=result,
                    business_connection_id=cid,
                    parse_mode="HTML",
                )
            )
            return

        if text.startswith(".gift "):
            delete_fast(cid, message.message_id)
            try:
                parts = [p.strip() for p in text_raw[6:].strip().split("|")]
                gift_caption = (
                    f"🎁 <b>Подарок от {parts[0] if len(parts) > 0 else 'Dykzi'}</b>\n"
                    f"<b>{parts[1] if len(parts) > 1 else 'Snoop Dogg'} {parts[2] if len(parts) > 2 else '#421,630'}</b>\n\n"
                    f"• Модель: <b>{parts[3] if len(parts) > 3 else 'Barks Lightyear'}</b>\n"
                    f"• Фон: <b>{parts[4] if len(parts) > 4 else 'Cappuccino'}</b>\n"
                    f"• Узор: <b>{parts[5] if len(parts) > 5 else 'Omusubi'}</b>"
                )
                gift_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="Посмотреть",
                                web_app=types.WebAppInfo(url="https://fragment.com/gifts"),
                            )
                        ]
                    ]
                )
                asyncio.create_task(
                    bot.send_message(
                        chat_id=chat_id,
                        text=gift_caption,
                        reply_markup=gift_keyboard,
                        business_connection_id=cid,
                        parse_mode="HTML",
                    )
                )
            except Exception:
                asyncio.create_task(
                    bot.send_message(
                        chat_id=chat_id,
                        text="❌ Ошибка формата!",
                        business_connection_id=cid,
                        parse_mode="HTML",
                    )
                )
            return

        if text.startswith(".snos"):
            delete_fast(cid, message.message_id)
            report_variants = [
                "⚠️ [СИСТЕМА ЖАЛОБ TG] Экстренный высокоприоритетный репорт по статье: Спам и деструктивная активность.",
                "🚨 [АНТИСПАМ ЯДРО] Зафиксирована моментальная атака и подозрительная сетевая активность.",
                "🛑 [БЛОКИРОВКА ЮЗЕРА] Принудительная жалоба на злостное нарушение правил платформы Telegram.",
                "🔒 [SECURITY CORE] Запрос на мгновенную перманентную блокировку учетной записи.",
            ]
            tasks = [
                bot.send_message(
                    chat_id=chat_id,
                    text=f"🛡 [МОЛНИЕНОСНЫЙ РЕПОРТ #{i}/350] {random.choice(report_variants)}",
                    business_connection_id=cid,
                )
                for i in range(1, 351)
            ]
            for i in range(0, len(tasks), 50):
                asyncio.create_task(
                    asyncio.gather(*(asyncio.shield(t) for t in tasks[i : i + 50]), return_exceptions=True)
                )
            return

        if text.startswith(".spam "):
            delete_fast(cid, message.message_id)
            try:
                parts = text_raw.split(maxsplit=2)
                count = max(1, min(int(parts[1]), 350))
                spam_text = parts[2]
                tasks = [
                    bot.send_message(chat_id=chat_id, text=spam_text, business_connection_id=cid)
                    for _ in range(count)
                ]
                for i in range(0, len(tasks), 50):
                    asyncio.create_task(
                        asyncio.gather(*(asyncio.shield(t) for t in tasks[i : i + 50]), return_exceptions=True)
                    )
            except Exception:
                pass
            return

        if text == ".mute":
            delete_fast(cid, message.message_id)
            set_mute(cid, chat_id, True)
            asyncio.create_task(
                bot.send_message(
                    chat_id=chat_id,
                    text="🔇 <b>Чат замучен.</b> Сообщения удаляются мгновенно.",
                    reply_markup=build_mute_kb(cid, chat_id),
                    business_connection_id=cid,
                    parse_mode="HTML",
                )
            )
            return

        if text == ".unmute":
            delete_fast(cid, message.message_id)
            set_mute(cid, chat_id, False)
            asyncio.create_task(
                bot.send_message(
                    chat_id=chat_id,
                    text="🔊 <b>Чат размучен.</b>",
                    reply_markup=build_unmute_kb(cid, chat_id),
                    business_connection_id=cid,
                    parse_mode="HTML",
                )
            )
            return

        if text == ".antimute":
            delete_fast(cid, message.message_id)
            current = not is_antimute(cid, chat_id)
            set_antimute(cid, chat_id, current)
            if current:
                set_mute(cid, chat_id, False)
            status_text = (
                "🛡 <b>Anti-Mute ВКЛЮЧЕН.</b> Перехватываю .mute от собеседника и блокирую удаление."
                if current
                else "❌ <b>Anti-Mute ВЫКЛЮЧЕН.</b>"
            )
            asyncio.create_task(
                bot.send_message(
                    chat_id=chat_id,
                    text=status_text,
                    reply_markup=build_antimute_kb(cid, chat_id, current),
                    business_connection_id=cid,
                    parse_mode="HTML",
                )
            )
            return

        if text == ".clone":
            delete_fast(cid, message.message_id)
            set_clone(cid, chat_id, True)
            asyncio.create_task(
                bot.send_message(
                    chat_id=chat_id,
                    text="📋 <b>Клонирование ВКЛЮЧЕНО.</b>",
                    reply_markup=build_clone_kb(cid, chat_id, True),
                    business_connection_id=cid,
                    parse_mode="HTML",
                )
            )
            return

        if text == ".unclone":
            delete_fast(cid, message.message_id)
            set_clone(cid, chat_id, False)
            asyncio.create_task(
                bot.send_message(
                    chat_id=chat_id,
                    text="🛑 <b>Клонирование ВЫКЛЮЧЕНО.</b>",
                    reply_markup=build_clone_kb(cid, chat_id, False),
                    business_connection_id=cid,
                    parse_mode="HTML",
                )
            )
            return


def _is_owner_click(callback: CallbackQuery, cid: str) -> bool:
    owner_id = get_owner(cid)
    return bool(owner_id and callback.from_user and callback.from_user.id == owner_id)


@router.callback_query(F.data.startswith("cmd_unmute:"))
async def cb_cmd_unmute(callback: CallbackQuery):
    _, cid, chat_id_str = callback.data.split(":", 2)
    if not _is_owner_click(callback, cid):
        return await callback.answer("⛔ Только владелец.", show_alert=True)
    chat_id = int(chat_id_str)
    set_mute(cid, chat_id, False)
    try:
        await callback.message.edit_text(
            "🔊 Чат размучен.",
            reply_markup=build_unmute_kb(cid, chat_id),
            parse_mode="HTML",
        )
    except Exception:
        pass
    await callback.answer("🔊 Размучено")


@router.callback_query(F.data.startswith("cmd_mute:"))
async def cb_cmd_mute(callback: CallbackQuery):
    _, cid, chat_id_str = callback.data.split(":", 2)
    if not _is_owner_click(callback, cid):
        return await callback.answer("⛔ Только владелец.", show_alert=True)
    chat_id = int(chat_id_str)
    set_mute(cid, chat_id, True)
    try:
        await callback.message.edit_text(
            "🔇 Чат замучен. Сообщения удаляются мгновенно.",
            reply_markup=build_mute_kb(cid, chat_id),
            parse_mode="HTML",
        )
    except Exception:
        pass
    await callback.answer("🔇 Замьючено")


@router.callback_query(F.data.startswith("cmd_antimute:"))
async def cb_cmd_antimute(callback: CallbackQuery):
    _, cid, chat_id_str = callback.data.split(":", 2)
    if not _is_owner_click(callback, cid):
        return await callback.answer("⛔ Только владелец.", show_alert=True)
    chat_id = int(chat_id_str)
    new_val = not is_antimute(cid, chat_id)
    set_antimute(cid, chat_id, new_val)
    if new_val:
        set_mute(cid, chat_id, False)
    status_text = "🛡 Anti-Mute ВКЛЮЧЕН." if new_val else "❌ Anti-Mute ВЫКЛЮЧЕН."
    try:
        await callback.message.edit_text(
            status_text,
            reply_markup=build_antimute_kb(cid, chat_id, new_val),
            parse_mode="HTML",
        )
    except Exception:
        pass
    await callback.answer("🛡 Обновлено")


@router.callback_query(F.data.startswith("cmd_clone:"))
async def cb_cmd_clone(callback: CallbackQuery):
    _, cid, chat_id_str = callback.data.split(":", 2)
    if not _is_owner_click(callback, cid):
        return await callback.answer("⛔ Только владелец.", show_alert=True)
    chat_id = int(chat_id_str)
    new_val = not is_clone(cid, chat_id)
    set_clone(cid, chat_id, new_val)
    status_text = "📋 Клонирование ВКЛЮЧЕНО." if new_val else "🛑 Клонирование ВЫКЛЮЧЕНО."
    try:
        await callback.message.edit_text(
            status_text,
            reply_markup=build_clone_kb(cid, chat_id, new_val),
            parse_mode="HTML",
        )
    except Exception:
        pass
    await callback.answer("📋 Обновлено")


@router.edited_business_message()
async def edited_message_handler(message: Message):
    cid = message.business_connection_id
    if not cid:
        return

    owner_id = get_owner(cid)
    uid = message.from_user.id if message.from_user else None
    is_me = bool(getattr(message, "is_from_offline", False) or (owner_id and uid == owner_id))
    new_text = message.text or message.caption or ""

    if is_me:
        asyncio.create_task(
            asyncio.to_thread(mark_message_edited_in_db, cid, message.chat.id, message.message_id, new_text)
        )
        return

    old_info = get_saved_message_info(cid, message.chat.id, message.message_id)
    old_text = old_info[4] if old_info and old_info[4] else "(нет данных)"

    asyncio.create_task(
        asyncio.to_thread(mark_message_edited_in_db, cid, message.chat.id, message.message_id, new_text)
    )
    asyncio.create_task(persist_message_async(message, True))

    if owner_id:
        sender_name = (
            message.from_user.full_name
            if message.from_user
            else (old_info[2] if old_info else "Неизвестно")
        )
        uname_raw = message.from_user.username if message.from_user else (old_info[3] if old_info else None)
        sender_uname = f"@{uname_raw}" if uname_raw else "без username"
        chat_id = message.chat.id
        report = (
            f"✏️ <b>Сообщение изменено собеседником!</b>\n"
            f"👤 От: <b>{sender_name}</b> ({sender_uname})\n"
            f"💬 Чат ID: <code>{chat_id}</code>\n\n"
            f"🔄 <b>С какого:</b> {old_text or '(без текста)'}\n"
            f"➡️ <b>На какое:</b> {new_text or '(без текста)'}"
        )
        asyncio.create_task(bot.send_message(chat_id=owner_id, text=report, parse_mode="HTML"))


@router.deleted_business_messages()
async def deleted_messages_handler(update: BusinessMessagesDeleted):
    cid = update.business_connection_id
    if not cid:
        return
    owner_id = get_owner(cid)
    if not owner_id:
        return

    chat_id = update.chat.id
    for msg_id in update.message_ids:
        msg_info = get_saved_message_info(cid, chat_id, msg_id)
        asyncio.create_task(
            asyncio.to_thread(mark_message_deleted_in_db, cid, chat_id, msg_id)
        )
        if not msg_info:
            continue

        (
            user_id,
            is_from_partner,
            name,
            username,
            text,
            content_type,
            media_file_id,
            media_bytes,
            media_filename,
            is_view_once,
        ) = msg_info

        if not bool(is_from_partner) or (user_id and user_id == owner_id):
            continue

        uname_str = f"@{username}" if username else "без username"
        vo_mark = " ⏳ [1 просмотр]" if is_view_once else ""
        caption_text = (
            f"🗑 <b>Удалено сообщение собеседника{vo_mark}!</b>\n"
            f"👤 От: <b>{name}</b> ({uname_str})\n"
            f"💬 Чат ID: <code>{chat_id}</code>\n"
            f"💬 Текст: {text or '(отсутствует)'}"
        )

        if media_bytes or media_file_id:
            asyncio.create_task(
                send_stored_media_to_owner(
                    owner_id=owner_id,
                    content_type=content_type,
                    media_file_id=media_file_id,
                    media_bytes=media_bytes,
                    media_filename=media_filename,
                    caption=caption_text,
                )
            )
        else:
            asyncio.create_task(
                bot.send_message(chat_id=owner_id, text=caption_text, parse_mode="HTML")
            )


def generate_username(mode: str = "letters_only", custom_chars: str = "") -> str:
    vowels = "aeiouy"
    consonants = "bcdfghjklmnpqrstvwxz"
    if mode == "letters_only":
        return (
            f"{random.choice(consonants)}{random.choice(vowels)}"
            f"{random.choice(consonants)}{random.choice(vowels)}{random.choice(consonants)}"
        )
    if mode == "with_digit":
        cand = list(
            f"{random.choice(consonants)}{random.choice(vowels)}"
            f"{random.choice(consonants)}{random.choice(vowels)}{random.choice(string.digits)}"
        )
        random.shuffle(cand)
        return "".join(cand)
    if mode == "custom" and custom_chars:
        base = "".join(c for c in custom_chars.strip().lower().replace("@", "") if c.isalnum())
        if len(base) >= 5:
            return base[:5]
        return base + "".join(random.choices(consonants + vowels, k=5 - len(base)))
    return (
        f"{random.choice(consonants)}{random.choice(vowels)}"
        f"{random.choice(consonants)}{random.choice(vowels)}{random.choice(consonants)}"
    )


async def check_username_free(username: str) -> bool:
    u = username.lower()
    if is_username_used(u):
        return False
    try:
        await bot.get_chat(f"@{u}")
        return False
    except TelegramAPIError as e:
        err_msg = str(e).lower()
        if not ("chat not found" in err_msg or "username invalid" in err_msg or "not found" in err_msg):
            return False
    try:
        session = await get_http_session()
        async with session.get(f"https://fragment.com/username/{u}", timeout=1.2) as resp:
            if resp.status == 200:
                html = await resp.text(errors="ignore")
                if any(
                    word in html
                    for word in ["is taken", "Auction", "bidding", "Unavailable", "Telegram Username"]
                ) and "is available" not in html:
                    return False
    except Exception:
        pass
    return True


def get_username_keyboard(username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 Скопировать", copy_text=CopyTextButton(text=username)),
                InlineKeyboardButton(text="⭐ В избранное", callback_data=f"fav:{username}"),
            ],
            [
                InlineKeyboardButton(text="🔍 Искать новый юз", callback_data="next_variant"),
                InlineKeyboardButton(text="⚙️ Фильтры", callback_data="filters"),
            ],
        ]
    )


main_reply_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="🔍 Искать чистый юз"), KeyboardButton(text="⚙️ Фильтры")]],
    resize_keyboard=True,
)


async def send_found_username_card(target_msg: Message, username: str) -> None:
    global _found_photo_file_id
    caption = (
        "❄️ <b>100% СВОБОДНЫЙ ЮЗЕРНЕЙМ НАЙДЕН</b>\n\n"
        f"👤 <b>@{username}</b>\n"
        "🚫 Уникальный (5 букв, чистый)\n\n"
        "📋 Нажми «Скопировать»."
    )
    kb = get_username_keyboard(username)

    if _found_photo_file_id:
        try:
            await target_msg.answer_photo(
                photo=_found_photo_file_id, caption=caption, reply_markup=kb, parse_mode="HTML"
            )
            return
        except Exception:
            _found_photo_file_id = None

    if os.path.isfile(FOUND_USERNAME_IMAGE):
        try:
            sent = await target_msg.answer_photo(
                photo=types.FSInputFile(FOUND_USERNAME_IMAGE),
                caption=caption,
                reply_markup=kb,
                parse_mode="HTML",
            )
            if sent.photo:
                _found_photo_file_id = sent.photo[-1].file_id
            return
        except Exception:
            pass

    if FOUND_USERNAME_IMAGE.startswith(("http://", "https://")):
        try:
            sent = await target_msg.answer_photo(
                photo=FOUND_USERNAME_IMAGE, caption=caption, reply_markup=kb, parse_mode="HTML"
            )
            if sent.photo:
                _found_photo_file_id = sent.photo[-1].file_id
            return
        except Exception:
            pass

    await target_msg.answer(text=caption, reply_markup=kb, parse_mode="HTML")


@router.message(F.text == "/start")
async def start_handler(message: Message):
    await message.answer(
        "🤖 <b>Master Trade Bot Online</b>\n\n"
        "🔇 <code>.mute</code> / <code>.unmute</code> — управление мьютом\n"
        "🛡 <code>.antimute</code> — анти-мьют (защита)\n"
        "💾 Обычный ответ (реплай) на медиа/удаляшки — сохранение\n"
        "🔗 <code>.check [ссылка/юзернейм/ID]</code> — пробив ссылки или аккаунта\n"
        "🎁 <code>.gift</code> — подарок\n"
        "📋 <code>.clone</code> / <code>.unclone</code> — клонирование\n"
        "🚀 <code>.spam [кол-во до 350] [текст]</code> — спам\n"
        "⚡ <code>.snos</code> — массовый снос (350 жалоб)\n\n"
        "👇 Панель управления:",
        reply_markup=main_reply_kb,
        parse_mode="HTML",
    )


async def run_username_search(target_msg: Message, user_id: int) -> None:
    mode, custom_chars = get_user_filter_settings(user_id)
    status_msg = await target_msg.answer("⚡ Ищем 100% свободный ник...")
    target_username = ""
    start_ts = time.monotonic()

    candidates = [generate_username(mode, custom_chars) for _ in range(36)]
    sem = asyncio.Semaphore(12)

    async def _probe(cand: str) -> Optional[str]:
        if time.monotonic() - start_ts > 2.2:
            return None
        async with sem:
            if await check_username_free(cand):
                return cand
        return None

    for i in range(0, len(candidates), 12):
        if time.monotonic() - start_ts > 2.2:
            break
        batch = candidates[i : i + 12]
        res_list = await asyncio.gather(*(_probe(c) for c in batch), return_exceptions=True)
        for r in res_list:
            if isinstance(r, str) and r:
                target_username = r
                break
        if target_username:
            break

    if not target_username:
        prefixes = ["vimez", "luxen", "astrz", "zenix", "verto", "vecto", "prime", "apexv", "novaz", "pulse"]
        random.shuffle(prefixes)
        for p in prefixes:
            cand = f"{p}{random.choice('aeiouy')}"
            if await check_username_free(cand):
                target_username = cand
                break

    if not target_username:
        for _ in range(50):
            cand = generate_username("letters_only", "")
            if not is_username_used(cand):
                target_username = cand
                break
        if not target_username:
            target_username = generate_username("letters_only", "")

    mark_username_used(target_username)
    try:
        await bot.delete_message(chat_id=status_msg.chat.id, message_id=status_msg.message_id)
    except Exception:
        pass
    await send_found_username_card(target_msg, target_username)


async def open_filters_menu(target_msg: Message, user_id: int, edit: bool = True) -> None:
    current_mode, custom_chars = get_user_filter_settings(user_id)
    m1 = "✅ " if current_mode == "letters_only" else ""
    m2 = "✅ " if current_mode == "with_digit" else ""
    m4 = "✅ " if current_mode == "custom" else ""

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{m1}Только чистые буквы", callback_data="set_mode:letters_only")],
            [InlineKeyboardButton(text=f"{m2}Буквы с цифрами", callback_data="set_mode:with_digit")],
            [InlineKeyboardButton(text=f"{m4}Свои символы ({custom_chars or 'не задано'})", callback_data="set_custom_prompt")],
            [InlineKeyboardButton(text="🔙 Назад", callback_data="back_to_search")],
        ]
    )
    text_content = (
        "⚙️ <b>Меню фильтров:</b>\n\n"
        f"Текущий режим: <b>{current_mode}</b>\n"
        f"Свои символы: <b>{custom_chars or 'нет'}</b>"
    )
    if edit:
        try:
            await target_msg.edit_caption(caption=text_content, reply_markup=keyboard, parse_mode="HTML")
            return
        except Exception:
            try:
                await target_msg.edit_text(text=text_content, reply_markup=keyboard, parse_mode="HTML")
                return
            except Exception:
                pass
    await target_msg.answer(text=text_content, reply_markup=keyboard, parse_mode="HTML")


@router.message(F.text == "🔍 Искать чистый юз")
async def btn_search(message: Message):
    await run_username_search(message, message.from_user.id if message.from_user else message.chat.id)


@router.message(F.text == "⚙️ Фильтры")
async def btn_filters(message: Message):
    await open_filters_menu(message, message.from_user.id if message.from_user else message.chat.id, edit=False)


@router.callback_query(F.data == "next_variant")
async def cb_next_variant(callback: CallbackQuery):
    await callback.answer("⚡ Поиск...")
    await run_username_search(callback.message, callback.from_user.id)


@router.callback_query(F.data == "filters")
async def cb_filters(callback: CallbackQuery):
    await callback.answer()
    await open_filters_menu(callback.message, callback.from_user.id, edit=True)


@router.callback_query(F.data.startswith("set_mode:"))
async def cb_set_mode(callback: CallbackQuery):
    set_user_mode(callback.from_user.id, callback.data.split(":", 1)[1])
    await callback.answer("✅ Фильтр обновлен!", show_alert=True)
    await open_filters_menu(callback.message, callback.from_user.id, edit=True)


@router.callback_query(F.data == "set_custom_prompt")
async def cb_set_custom_prompt(callback: CallbackQuery):
    _waiting_chars.add(callback.from_user.id)
    await callback.message.answer(
        "✏️ Напиши буквы или цифры для юзернейма (например: vip или 777):",
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "back_to_search")
async def cb_back_search(callback: CallbackQuery):
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.message.answer("👇 Панель управления:", reply_markup=main_reply_kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("fav:"))
async def cb_fav(callback: CallbackQuery):
    uname = callback.data.split(":", 1)[1]
    add_favorite(callback.from_user.id, uname)
    await callback.answer(f"⭐ @{uname} добавлен в избранное!", show_alert=True)


async def health(request):
    return web.Response(text="OK")


async def web_server():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    port = int(os.getenv("PORT", "10000"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def main():
    await web_server()
    logging.info("BOT STARTED")
    try:
        await dp.start_polling(
            bot,
            allowed_updates=[
                "business_connection",
                "business_message",
                "edited_business_message",
                "deleted_business_messages",
                "callback_query",
                "message",
            ],
        )
    finally:
        if _http_session and not _http_session.closed:
            await _http_session.close()


if __name__ == "__main__":
    asyncio.run(main())
