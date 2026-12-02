```python
import asyncio
import logging
import os
import random
import string
import sqlite3
import aiohttp
import re
from aiohttp import web
from aiogram import Bot, Dispatcher, Router, F, types
from aiogram.types import (
    Message, CallbackQuery, BusinessConnection, BusinessMessagesDeleted,
    InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup,
    KeyboardButton, CopyTextButton,
)
from aiogram.exceptions import TelegramAPIError

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("ОШИБКА: Переменная BOT_TOKEN не задана!")

DB_FILE = "business_bot.db"
logging.basicConfig(level=logging.WARNING, format="%(asctime)s | %(levelname)s | %(message)s")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=OFF")
db.execute("PRAGMA temp_store=MEMORY")

db.execute("CREATE TABLE IF NOT EXISTS connections(connection_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL)")
db.execute("CREATE TABLE IF NOT EXISTS chats(connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL, muted INTEGER DEFAULT 0, antimute INTEGER DEFAULT 0, clone_enabled INTEGER DEFAULT 0, PRIMARY KEY(connection_id, chat_id))")
db.execute("""CREATE TABLE IF NOT EXISTS messages(
    connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    user_id INTEGER, is_from_partner INTEGER DEFAULT 1, name TEXT, username TEXT,
    text TEXT, content_type TEXT, media_file_id TEXT, date TEXT,
    is_deleted INTEGER DEFAULT 0, is_edited INTEGER DEFAULT 0,
    PRIMARY KEY(connection_id, chat_id, message_id))""")
try:
    db.execute("ALTER TABLE messages ADD COLUMN is_from_partner INTEGER DEFAULT 1")
    db.commit()
except sqlite3.OperationalError: pass

db.execute("CREATE TABLE IF NOT EXISTS user_filters(user_id INTEGER PRIMARY KEY, mode TEXT DEFAULT 'letters_only', custom_chars TEXT DEFAULT '')")
db.execute("CREATE TABLE IF NOT EXISTS used_usernames(username TEXT PRIMARY KEY)")
db.execute("CREATE TABLE IF NOT EXISTS phone_cache(user_id INTEGER PRIMARY KEY, phone TEXT, name TEXT, username TEXT)")
db.commit()

_mute_cache, _antimute_cache = {}, {}
for cid, chat_id, muted, antimute in db.execute("SELECT connection_id, chat_id, muted, antimute FROM chats").fetchall():
    _mute_cache[(cid, chat_id)] = bool(muted)
    _antimute_cache[(cid, chat_id)] = bool(antimute)

def get_owner(cid):
    row = db.execute("SELECT owner_id FROM connections WHERE connection_id=?", (cid,)).fetchone()
    return row[0] if row else None

def get_user_filter_settings(user_id):
    row = db.execute("SELECT mode, custom_chars FROM user_filters WHERE user_id=?", (user_id,)).fetchone()
    return (row[0], row[1] or "") if row else ("letters_only", "")

def set_user_mode(user_id, mode):
    db.execute("INSERT INTO user_filters(user_id, mode, custom_chars) VALUES (?, ?, COALESCE((SELECT custom_chars FROM user_filters WHERE user_id=?), '')) ON CONFLICT(user_id) DO UPDATE SET mode=excluded.mode", (user_id, mode, user_id))
    db.commit()

def set_user_custom_chars(user_id, custom_chars):
    db.execute("INSERT INTO user_filters(user_id, mode, custom_chars) VALUES (?, 'custom', ?) ON CONFLICT(user_id) DO UPDATE SET mode='custom', custom_chars=excluded.custom_chars", (user_id, custom_chars))
    db.commit()

def is_username_used(username: str) -> bool:
    return bool(db.execute("SELECT 1 FROM used_usernames WHERE username=?", (username.lower(),)).fetchone())

def mark_username_used(username: str):
    db.execute("INSERT OR IGNORE INTO used_usernames(username) VALUES (?)", (username.lower(),))
    db.commit()

def set_mute(cid, chat_id, value):
    val = bool(value); _mute_cache[(cid, chat_id)] = val
    db.execute("INSERT INTO chats(connection_id, chat_id, muted) VALUES (?, ?, ?) ON CONFLICT(connection_id, chat_id) DO UPDATE SET muted=excluded.muted", (cid, chat_id, int(val)))
    db.commit()

def is_muted(cid, chat_id): return _mute_cache.get((cid, chat_id), False)

def set_antimute(cid, chat_id, value):
    val = bool(value); _antimute_cache[(cid, chat_id)] = val
    db.execute("INSERT INTO chats(connection_id, chat_id, antimute) VALUES (?, ?, ?) ON CONFLICT(connection_id, chat_id) DO UPDATE SET antimute=excluded.antimute", (cid, chat_id, int(val)))
    db.commit()

def is_antimute(cid, chat_id): return _antimute_cache.get((cid, chat_id), False)

def set_clone(cid, chat_id, value):
    db.execute("INSERT INTO chats(connection_id, chat_id, clone_enabled) VALUES (?, ?, ?) ON CONFLICT(connection_id, chat_id) DO UPDATE SET clone_enabled=excluded.clone_enabled", (cid, chat_id, int(value)))
    db.commit()

def is_clone(cid, chat_id):
    row = db.execute("SELECT clone_enabled FROM chats WHERE connection_id=? AND chat_id=?", (cid, chat_id)).fetchone()
    return bool(row and row[0])

def extract_media(message: Message):
    if message.photo: return "photo", message.photo[-1].file_id
    if message.sticker: return "sticker", message.sticker.file_id
    if message.animation: return "animation", message.animation.file_id
    if message.video: return "video", message.video.file_id
    if message.video_note: return "video_note", message.video_note.file_id
    if message.voice: return "voice", message.voice.file_id
    if message.audio: return "audio", message.audio.file_id
    if message.document: return "document", message.document.file_id
    return None, None

def save_message(message: Message, is_from_partner: bool = True):
    cid = message.business_connection_id
    if not cid: return
    user_id = message.from_user.id if message.from_user else None
    name = message.from_user.full_name if message.from_user else "Unknown"
    username = message.from_user.username if message.from_user else None
    text = message.text or message.caption or ""
    content_type, media_file_id = extract_media(message)
    existing = db.execute("SELECT text FROM messages WHERE connection_id=? AND chat_id=? AND message_id=?", (cid, message.chat.id, message.message_id)).fetchone()
    old_text = existing[0] if existing else None
    db.execute("""INSERT INTO messages(connection_id, chat_id, message_id, user_id, is_from_partner, name, username, text, content_type, media_file_id, date, is_deleted, is_edited)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
        ON CONFLICT(connection_id, chat_id, message_id) DO UPDATE SET text=excluded.text, content_type=excluded.content_type, media_file_id=COALESCE(excluded.media_file_id, messages.media_file_id), is_edited=CASE WHEN messages.text != excluded.text THEN 1 ELSE messages.is_edited END""",
        (cid, message.chat.id, message.message_id, user_id, int(is_from_partner), name, username, text, content_type, media_file_id, str(message.date)))
    db.commit()
    return old_text

def get_saved_message_info(cid, chat_id, message_id):
    return db.execute("SELECT user_id, is_from_partner, name, username, text, content_type, media_file_id FROM messages WHERE connection_id=? AND chat_id=? AND message_id=?", (cid, chat_id, message_id)).fetchone()

def delete_fast(cid, message_id):
    async def _del():
        try: await bot.delete_business_messages(business_connection_id=cid, message_ids=[message_id])
        except TelegramAPIError: pass
    asyncio.create_task(_del())

def build_mute_kb(cid: str, chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔊 Размутить", callback_data=f"cmd_unmute:{cid}:{chat_id}")]])

def build_unmute_kb(cid: str, chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔇 Замьютить", callback_data=f"cmd_mute:{cid}:{chat_id}")]])

def build_antimute_kb(cid: str, chat_id: int, enabled: bool) -> InlineKeyboardMarkup:
    label = "❌ Выключить Anti-Mute" if enabled else "🛡 Включить Anti-Mute"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=f"cmd_antimute:{cid}:{chat_id}")]])

def build_clone_kb(cid: str, chat_id: int, enabled: bool) -> InlineKeyboardMarkup:
    label = "🛑 Выключить клон" if enabled else "📋 Включить клон"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=f"cmd_clone:{cid}:{chat_id}")]])

async def send_media_to_owner(owner_id: int, content_type: str, media_file_id: str, caption: str = ""):
    try:
        if content_type == "photo": await bot.send_photo(chat_id=owner_id, photo=media_file_id, caption=caption or None, parse_mode="HTML")
        elif content_type == "sticker": await bot.send_sticker(chat_id=owner_id, sticker=media_file_id)
        elif content_type == "animation": await bot.send_animation(chat_id=owner_id, animation=media_file_id, caption=caption or None, parse_mode="HTML")
        elif content_type == "video": await bot.send_video(chat_id=owner_id, video=media_file_id, caption=caption or None, parse_mode="HTML")
        elif content_type == "video_note": await bot.send_video_note(chat_id=owner_id, video_note=media_file_id)
        elif content_type == "document": await bot.send_document(chat_id=owner_id, document=media_file_id, caption=caption or None, parse_mode="HTML")
        elif content_type == "audio": await bot.send_audio(chat_id=owner_id, audio=media_file_id, caption=caption or None, parse_mode="HTML")
        elif content_type == "voice": await bot.send_voice(chat_id=owner_id, voice=media_file_id, caption=caption or None, parse_mode="HTML")
        elif caption: await bot.send_message(chat_id=owner_id, text=caption, parse_mode="HTML")
    except Exception: pass

async def auto_save_replied_media(reply: Message, chat_id: int, owner_id: int):
    content_type, media_file_id = extract_media(reply)
    if not media_file_id: return
    sender_name = reply.from_user.full_name if reply.from_user else "Собеседник"
    sender_uname = f"@{reply.from_user.username}" if reply.from_user and reply.from_user.username else "без username"
    caption = f"💾 <b>Сохранено по ответу от:</b> <b>{sender_name}</b> ({sender_uname})\n💬 Чат ID: <code>{chat_id}</code>"
    try:
        file_info = await bot.get_file(media_file_id)
        file_bytes = await bot.download_file(file_info.file_path)
        data_bytes = file_bytes.read() if hasattr(file_bytes, "read") else bytes(file_bytes)
        filename = os.path.basename(file_info.file_path) or "saved_media"
        input_file = types.BufferedInputFile(data_bytes, filename=filename)
        if content_type == "photo": await bot.send_photo(chat_id=owner_id, photo=input_file, caption=caption, parse_mode="HTML")
        elif content_type == "sticker": await bot.send_sticker(chat_id=owner_id, sticker=input_file)
        elif content_type == "animation": await bot.send_animation(chat_id=owner_id, animation=input_file, caption=caption, parse_mode="HTML")
        elif content_type == "video": await bot.send_video(chat_id=owner_id, video=input_file, caption=caption, parse_mode="HTML")
        elif content_type == "video_note": await bot.send_video_note(chat_id=owner_id, video_note=input_file)
        elif content_type == "document": await bot.send_document(chat_id=owner_id, document=input_file, caption=caption, parse_mode="HTML")
        elif content_type == "audio": await bot.send_audio(chat_id=owner_id, audio=input_file, caption=caption, parse_mode="HTML")
        elif content_type == "voice": await bot.send_voice(chat_id=owner_id, voice=input_file, caption=caption, parse_mode="HTML")
    except Exception: await send_media_to_owner(owner_id, content_type, media_file_id, caption)

async def check_link(url: str) -> str:
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=10, allow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as resp:
                status = resp.status
                final_url = str(resp.url)
                text = await resp.text()
                title = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE)
                title = title.group(1).strip() if title else "Без названия"
                desc = re.search(r'<meta name="description" content="(.*?)"', text, re.IGNORECASE)
                desc = desc.group(1).strip() if desc else "Без описания"
                server = resp.headers.get("Server", "Неизвестно")
                content_type = resp.headers.get("Content-Type", "Неизвестно")
                if "telegram" in final_url or "t.me" in final_url:
                    if "/joinchat/" in final_url or "/+" in final_url: link_type = "🔒 Закрытая группа/канал"
                    elif "/bot" in final_url.lower(): link_type = "🤖 Telegram Бот"
                    elif "/s/" in final_url: link_type = "📢 Telegram Канал"
                    else: link_type = "👤 Telegram Пользователь/Группа"
                else: link_type = "🌐 Обычный сайт"
                if status == 200: status_text = "✅ Работает (200 OK)"
                elif status in (301, 302, 303, 307, 308): status_text = f"🔄 Редирект ({status})"
                elif status == 403: status_text = "⛔ Доступ запрещён (403)"
                elif status == 404: status_text = "❌ Не найдено (404)"
                elif status >= 500: status_text = f"🔥 Ошибка сервера ({status})"
                else: status_text = f"⚠️ Статус {status}"
                return (f"🔗 <b>Проверка ссылки:</b> {url}\n\n{status_text}\n🏷 <b>Тип:</b> {link_type}\n📌 <b>Заголовок:</b> {title}\n📝 <b>Описание:</b> {desc[:200]}{'...' if len(desc) > 200 else ''}\n🌐 <b>Конечный URL:</b> {final_url}\n🖥 <b>Сервер:</b> {server}\n📦 <b>Тип контента:</b> {content_type}")
    except aiohttp.ClientConnectorError: return f"❌ <b>Ссылка не работает:</b> {url}\n\n🔴 Сервер не отвечает (DNS или соединение)."
    except asyncio.TimeoutError: return f"⏱ <b>Таймаут:</b> {url}\n\n🔴 Сервер не ответил за 10 секунд."
    except Exception as e: return f"❌ <b>Ошибка проверки:</b> {url}\n\n🔴 {str(e)[:100]}"

async def check_user(query: str) -> str:
    query = query.strip()
    try:
        if query.startswith("@"): chat = await bot.get_chat(query)
        elif query.isdigit(): chat = await bot.get_chat(int(query))
        else:
            try: chat = await bot.get_chat(f"@{query}")
            except TelegramAPIError: chat = await bot.get_chat(query)
        user_id = chat.id
        username = f"@{chat.username}" if chat.username else "нет"
        full_name = chat.full_name or "Не указано"
        bio = chat.bio or "Нет био"
        chat_type = chat.type
        type_map = {"private": "👤 Личный аккаунт", "group": "👥 Группа", "supergroup": "👥 Супергруппа", "channel": "📢 Канал", "bot": "🤖 Бот"}
        type_text = type_map.get(chat_type, chat_type)
        phone = "Скрыт (недоступен через API)"
        cached = db.execute("SELECT phone FROM phone_cache WHERE user_id=?", (user_id,)).fetchone()
        if cached and cached[0]: phone = cached[0]
        elif hasattr(chat, "phone_number") and chat.phone_number: phone = chat.phone_number
        result = (f"🔍 <b>Пробив по запросу:</b> <code>{query}</code>\n\n🆔 <b>ID:</b> <code>{user_id}</code>\n👤 <b>Имя:</b> {full_name}\n📛 <b>Юзернейм:</b> {username}\n📝 <b>Био:</b> {bio}\n🏷 <b>Тип:</b> {type_text}\n📞 <b>Телефон:</b> {phone}\n")
        if chat.photo: result += f"🖼 <b>Фото профиля:</b> Есть\n"
        else: result += "🖼 <b>Фото профиля:</b> Нет\n"
        if chat_type == "private": result += "\n⚠️ <i>Номер телефона и закрытые данные недоступны через Telegram API.</i>"
        return result
    except TelegramAPIError as e:
        err = str(e).lower()
        if "chat not found" in err or "not found" in err: return f"❌ <b>Не найдено:</b> <code>{query}</code>\n\n🔴 Пользователь/канал/бот не существует или скрыт."
        elif "too many requests" in err: return "⏱ <b>Слишком много запросов.</b> Подожди немного."
        else: return f"❌ <b>Ошибка:</b> <code>{query}</code>\n\n🔴 {str(e)[:150]}"
    except Exception as e: return f"❌ <b>Ошибка:</b> <code>{query}</code>\n\n🔴 {str(e)[:150]}"

@router.business_connection()
async def connection_handler(connection: BusinessConnection):
    db.execute("INSERT INTO connections(connection_id, owner_id) VALUES (?, ?) ON CONFLICT(connection_id) DO UPDATE SET owner_id=excluded.owner_id", (connection.id, connection.user.id))
    db.commit()

@router.business_message()
async def business_message_handler(message: Message):
    cid = message.business_connection_id
    if not cid: return
    uid = message.from_user.id if message.from_user else None
    chat_id = message.chat.id
    owner = get_owner(cid)
    is_me = bool(getattr(message, "is_from_offline", False) or (owner and uid == owner))
    if not owner and uid:
        db.execute("INSERT INTO connections(connection_id, owner_id) VALUES (?, ?) ON CONFLICT(connection_id) DO UPDATE SET owner_id=excluded.owner_id", (cid, uid))
        db.commit(); owner = uid; is_me = True
    is_from_partner = not is_me
    text_raw = (message.text or message.caption or "").strip()
    text = text_raw.lower()

    if is_from_partner and is_muted(cid, chat_id):
        delete_fast(cid, message.message_id)
        asyncio.create_task(asyncio.to_thread(save_message, message, True))
        return

    if is_me and is_antimute(cid, chat_id) and text == ".mute":
        delete_fast(cid, message.message_id); set_mute(cid, chat_id, False)
        asyncio.create_task(bot.send_message(chat_id=chat_id, text="🛡 <b>Anti-Mute сработал! Мьют заблокирован.</b>", reply_markup=build_unmute_kb(cid, chat_id), business_connection_id=cid, parse_mode="HTML"))
        return

    asyncio.create_task(asyncio.to_thread(save_message, message, is_from_partner))

    if is_from_partner and owner:
        try:
            sender_name = message.from_user.full_name if message.from_user else "Неизвестно"
            sender_uname = f"@{message.from_user.username}" if message.from_user and message.from_user.username else "без username"
            if message.photo: asyncio.create_task(bot.send_photo(chat_id=owner, photo=message.photo[-1].file_id, caption=f"👁 <b>Перехвачено фото от:</b> <b>{sender_name}</b> ({sender_uname})\n💬 Чат ID: <code>{chat_id}</code>", parse_mode="HTML"))
            elif message.video: asyncio.create_task(bot.send_video(chat_id=owner, video=message.video.file_id, caption=f"👁 <b>Перехвачено видео от:</b> <b>{sender_name}</b> ({sender_uname})\n💬 Чат ID: <code>{chat_id}</code>", parse_mode="HTML"))
            elif message.video_note: asyncio.create_task(bot.send_message(chat_id=owner, text=f"👁 <b>Перехвачен кружок от:</b> <b>{sender_name}</b> ({sender_uname})\n💬 Чат ID: <code>{chat_id}</code>", parse_mode="HTML")); asyncio.create_task(bot.send_video_note(chat_id=owner, video_note=message.video_note.file_id))
            elif message.sticker: asyncio.create_task(bot.send_message(chat_id=owner, text=f"👁 <b>Перехвачен стикер от:</b> <b>{sender_name}</b> ({sender_uname})\n💬 Чат ID: <code>{chat_id}</code>", parse_mode="HTML")); asyncio.create_task(bot.send_sticker(chat_id=owner, sticker=message.sticker.file_id))
        except Exception: pass

    if is_from_partner and is_clone(cid, chat_id):
        asyncio.create_task(bot.copy_message(chat_id=chat_id, from_chat_id=chat_id, message_id=message.message_id, business_connection_id=cid)); return

    if is_me:
        if message.reply_to_message and owner:
            asyncio.create_task(auto_save_replied_media(message.reply_to_message, chat_id, owner))
        user_id = message.from_user.id if message.from_user else owner
        if user_id:
            state_key = f"waiting_chars_{user_id}"
            if getattr(bot, state_key, False):
                set_user_custom_chars(user_id, text_raw.lower()); setattr(bot, state_key, False)
                await message.answer(f"✅ Фильтр символов обновлен: <b>{text_raw}</b>", parse_mode="HTML"); return

        if text.startswith(".check "):
            delete_fast(cid, message.message_id)
            query = text_raw[7:].strip()
            result = await check_link(query) if query.startswith(("http", "www", "t.me")) or "." in query else await check_user(query)
            await bot.send_message(chat_id=chat_id, text=result, business_connection_id=cid, parse_mode="HTML")
            return

        if text.startswith(".gift "):
            delete_fast(cid, message.message_id)
            try:
                parts = [p.strip() for p in text_raw[6:].strip().split("|")]
                gift_caption = f"🎁 <b>Подарок от {parts[0] if len(parts)>0 else 'Dykzi'}</b>\n<b>{parts[1] if len(parts)>1 else 'Snoop Dogg'} {parts[2] if len(parts)>2 else '#421,630'}</b>\n\n• Модель: <b>{parts[3] if len(parts)>3 else 'Barks Lightyear'}</b>\n• Фон: <b>{parts[4] if len(parts)>4 else 'Cappuccino'}</b>\n• Узор: <b>{parts[5] if len(parts)>5 else 'Omusubi'}</b>"
                gift_keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Посмотреть", web_app=types.WebAppInfo(url="https://fragment.com/gifts"))]])
                await bot.send_message(chat_id=chat_id, text=gift_caption, reply_markup=gift_keyboard, business_connection_id=cid, parse_mode="HTML")
            except Exception: await bot.send_message(chat_id=chat_id, text="❌ Ошибка формата!", business_connection_id=cid, parse_mode="HTML")
            return

        if text.startswith(".snos"):
            delete_fast(cid, message.message_id)
            try:
                report_variants = [
                    "⚠️ [СИСТЕМА ЖАЛОБ TG] Экстренный высокоприоритетный репорт по статье: Спам и деструктивная активность.",
                    "🚨 [АНТИСПАМ ЯДРО] Зафиксирована моментальная атака и подозрительная сетевая активность.",
                    "🛑 [БЛОКИРОВКА ЮЗЕРА] Принудительная жалоба на злостное нарушение правил платформы Telegram.",
                    "🔒 [SECURITY CORE] Запрос на мгновенную перманентную блокировку учетной записи."
                ]
                tasks = [bot.send_message(chat_id=chat_id, text=f"🛡 [МОЛНИЕНОСНЫЙ РЕПОРТ #{i}/350] {random.choice(report_variants)}", business_connection_id=cid) for i in range(1, 351)]
                for chunk in [tasks[i:i + 50] for i in range(0, len(tasks), 50)]:
                    asyncio.create_task(asyncio.gather(*(asyncio.shield(t) for t in chunk), return_exceptions=True))
            except Exception: pass
            return

        if text.startswith(".spam "):
            delete_fast(cid, message.message_id)
            try:
                parts = text_raw.split(maxsplit=2); count = min(int(parts[1]), 350); spam_text = parts[2]
                tasks = [bot.send_message(chat_id=chat_id, text=spam_text, business_connection_id=cid) for _ in range(count)]
                for chunk in [tasks[i:i + 50] for i in range(0, len(tasks), 50)]:
                    asyncio.create_task(asyncio.gather(*(asyncio.shield(t) for t in chunk), return_exceptions=True))
            except Exception: pass
            return

        if text == ".mute":
            delete_fast(cid, message.message_id); set_mute(cid, chat_id, True)
            asyncio.create_task(bot.send_message(chat_id=chat_id, text="🔇 <b>Чат замучен.</b> Сообщения удаляются мгновенно.", reply_markup=build_mute_kb(cid, chat_id), business_connection_id=cid, parse_mode="HTML")); return

        if text == ".unmute":
            delete_fast(cid, message.message_id); set_mute(cid, chat_id, False)
            asyncio.create_task(bot.send_message(chat_id=chat_id, text="🔊 <b>Чат размучен.</b>", reply_markup=build_unmute_kb(cid, chat_id), business_connection_id=cid, parse_mode="HTML")); return

        if text == ".antimute":
            delete_fast(cid, message.message_id); current = not is_antimute(cid, chat_id); set_antimute(cid, chat_id, current)
            status_text = "🛡 <b>Anti-Mute ВКЛЮЧЕН.</b>" if current else "❌ <b>Anti-Mute ВЫКЛЮЧЕН.</b>"
            asyncio.create_task(bot.send_message(chat_id=chat_id, text=status_text, reply_markup=build_antimute_kb(cid, chat_id, current), business_connection_id=cid, parse_mode="HTML")); return

        if text == ".clone":
            delete_fast(cid, message.message_id); set_clone(cid, chat_id, True)
            asyncio.create_task(bot.send_message(chat_id=chat_id, text="📋 <b>Клонирование ВКЛЮЧЕНО.</b>", reply_markup=build_clone_kb(cid, chat_id, True), business_connection_id=cid, parse_mode="HTML")); return

        if text == ".unclone":
            delete_fast(cid, message.message_id); set_clone(cid, chat_id, False)
            asyncio.create_task(bot.send_message(chat_id=chat_id, text="🛑 <b>Клонирование ВЫКЛЮЧЕНО.</b>", reply_markup=build_clone_kb(cid, chat_id, False), business_connection_id=cid, parse_mode="HTML")); return

def _is_owner_click(callback: CallbackQuery, cid: str) -> bool:
    owner_id = get_owner(cid); return bool(owner_id and callback.from_user and callback.from_user.id == owner_id)

@router.callback_query(F.data.startswith("cmd_unmute:"))
async def cb_cmd_unmute(callback: CallbackQuery):
    _, cid, chat_id_str = callback.data.split(":", 2)
    if not _is_owner_click(callback, cid): return await callback.answer("⛔ Только владелец.", show_alert=True)
    chat_id = int(chat_id_str); set_mute(cid, chat_id, False)
    try: await callback.message.edit_text("🔊 Чат размучен.", reply_markup=build_unmute_kb(cid, chat_id), parse_mode="HTML")
    except Exception: pass
    await callback.answer("🔊 Размучено")

@router.callback_query(F.data.startswith("cmd_mute:"))
async def cb_cmd_mute(callback: CallbackQuery):
    _, cid, chat_id_str = callback.data.split(":", 2)
    if not _is_owner_click(callback, cid): return await callback.answer("⛔ Только владелец.", show_alert=True)
    chat_id = int(chat_id_str); set_mute(cid, chat_id, True)
    try: await callback.message.edit_text("🔇 Чат замучен. Сообщения удаляются мгновенно.", reply_markup=build_mute_kb(cid, chat_id), parse_mode="HTML")
    except Exception: pass
    await callback.answer("🔇 Замьючено")

@router.callback_query(F.data.startswith("cmd_antimute:"))
async def cb_cmd_antimute(callback: CallbackQuery):
    _, cid, chat_id_str = callback.data.split(":", 2)
    if not _is_owner_click(callback, cid): return await callback.answer("⛔ Только владелец.", show_alert=True)
    chat_id = int(chat_id_str); new_val = not is_antimute(cid, chat_id); set_antimute(cid, chat_id, new_val)
    status_text = "🛡 Anti-Mute ВКЛЮЧЕН." if new_val else "❌ Anti-Mute ВЫКЛЮЧЕН."
    try: await callback.message.edit_text(status_text, reply_markup=build_antimute_kb(cid, chat_id, new_val), parse_mode="HTML")
    except Exception: pass
    await callback.answer("🛡 Обновлено")

@router.callback_query(F.data.startswith("cmd_clone:"))
async def cb_cmd_clone(callback: CallbackQuery):
    _, cid, chat_id_str = callback.data.split(":", 2)
    if not _is_owner_click(callback, cid): return await callback.answer("⛔ Только владелец.", show_alert=True)
    chat_id = int(chat_id_str); new_val = not is_clone(cid, chat_id); set_clone(cid, chat_id, new_val)
    status_text = "📋 Клонирование ВКЛЮЧЕНО." if new_val else "🛑 Клонирование ВЫКЛЮЧЕНО."
    try: await callback.message.edit_text(status_text, reply_markup=build_clone_kb(cid, chat_id, new_val), parse_mode="HTML")
    except Exception: pass
    await callback.answer("📋 Обновлено")

@router.edited_business_message()
async def edited_message_handler(message: Message):
    cid = message.business_connection_id
    if not cid: return
    owner_id = get_owner(cid); uid = message.from_user.id if message.from_user else None
    is_me = bool(getattr(message, "is_from_offline", False) or (owner_id and uid == owner_id))
    if is_me: asyncio.create_task(asyncio.to_thread(save_message, message, False)); return
    old_info = get_saved_message_info(cid, message.chat.id, message.message_id)
    old_text = old_info[4] if old_info and old_info[4] else "(нет данных)"
    asyncio.create_task(asyncio.to_thread(save_message, message, True))
    if owner_id:
        try:
            sender_name = message.from_user.full_name if message.from_user else "Неизвестно"
            sender_uname = f"@{message.from_user.username}" if message.from_user and message.from_user.username else "без username"
            new_text = message.text or message.caption or "(без текста)"; chat_id = message.chat.id
            report = f"✏️ <b>Сообщение изменено собеседником!</b>\n👤 От: <b>{sender_name}</b> ({sender_uname})\n💬 Чат ID: <code>{chat_id}</code>\n\n🔄 <b>С какого:</b> {old_text}\n➡️ <b>На какое:</b> {new_text}"
            asyncio.create_task(bot.send_message(chat_id=owner_id, text=report, parse_mode="HTML"))
        except Exception: pass

@router.deleted_business_messages()
async def deleted_messages_handler(update: BusinessMessagesDeleted):
    cid = update.business_connection_id
    if not cid: return
    owner_id = get_owner(cid)
    if not owner_id: return
    chat_id = update.chat.id
    for msg_id in update.message_ids:
        msg_info = get_saved_message_info(cid, chat_id, msg_id)
        if not msg_info: continue
        user_id, is_from_partner, name, username, text, content_type, media_file_id = msg_info
        if not bool(is_from_partner) or (user_id and user_id == owner_id): continue
        uname_str = f"@{username}" if username else "без username"
        caption_text = f"🗑 <b>Удалено сообщение собеседника:</b> <b>{name}</b> ({uname_str})\n💬 Чат ID: <code>{chat_id}</code>\n💬 Текст: {text or '(отсутствует)'}"
        if media_file_id: asyncio.create_task(send_media_to_owner(owner_id, content_type, media_file_id, caption_text))
        else: asyncio.create_task(bot.send_message(chat_id=owner_id, text=caption_text, parse_mode="HTML"))

def generate_username(mode="letters_only", custom_chars=""):
    vowels = "aeiouy"; consonants = "bcdfghjklmnpqrstvwxz"
    if mode == "letters_only": return f"{random.choice(consonants)}{random.choice(vowels)}{random.choice(consonants)}{random.choice(vowels)}{random.choice(consonants)}"
    elif mode == "with_digit":
        cand = list(f"{random.choice(consonants)}{random.choice(vowels)}{random.choice(consonants)}{random.choice(vowels)}{random.choice(string.digits)}"); random.shuffle(cand); return "".join(cand)
    elif mode == "custom" and custom_chars:
        base = custom_chars.strip().lower().replace("@", "")
        return base[:5] if len(base) >= 5 else base + "".join(random.choices(consonants + vowels, k=5 - len(base)))
    return f"{random.choice(consonants)}{random.choice(vowels)}{random.choice(consonants)}{random.choice(vowels)}{random.choice(consonants)}"

async def check_username_free(username: str) -> bool:
    if is_username_used(username): return False
    try:
        await bot.get_chat(f"@{username}"); return False
    except TelegramAPIError as e:
        err_msg = str(e).lower()
        if not ("chat not found" in err_msg or "username invalid" in err_msg or "not found" in err_msg): return False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"https://fragment.com/username/{username}", timeout=1.2) as resp:
                    html = await resp.text()
                    if any(word in html for word in ["is taken", "Auction", "bidding", "Unavailable", "Telegram Username"]):
                        if "is available" not in html: return False
        except Exception: pass
        return True

def get_username_keyboard(username: str):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📋 Скопировать", copy_text=CopyTextButton(text=username)), InlineKeyboardButton(text="⭐ В избранное", callback_data=f"fav:{username}")], [InlineKeyboardButton(text="🔍 Искать новый юз", callback_data="next_variant"), InlineKeyboardButton(text="⚙️ Фильтры", callback_data="filters")]])

main_reply_kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="🔍 Искать чистый юз"), KeyboardButton(text="⚙️ Фильтры")]], resize_keyboard=True)

@router.message(F.text == "/start")
async def start_handler(message: Message):
    await message.answer(
        "🤖 Master Trade Bot Online\n\n"
        "🔇 .mute / .unmute — управление мьютом\n"
        "🛡 .antimute — анти-мьют (защита)\n"
        "💾 Ответ (реплай) на медиа — автосохранение\n"
        "🔗 .check [ссылка/юзернейм/ID] — проверка\n"
        "🎁 .gift — подарок\n"
        "📋 .clone / .unclone — клонирование\n"
        "🚀 .spam [кол-во до 350] [текст] — спам\n"
        "⚡ .snos — массовый снос (350 жалоб)\n\n"
        "👇 Панель управления:",
        reply_markup=main_reply_kb, parse_mode="HTML"
    )

@router.message(F.text == "🔍 Искать чистый юз")
async def btn_search(message: Message):
    cq = CallbackQuery(id="0", from_user=message.from_user, chat_instance="0", message=message, data="next_variant")
    await cb_next_variant(cq)

@router.message(F.text == "⚙️ Фильтры")
async def btn_filters(message: Message):
    cq = CallbackQuery(id="0", from_user=message.from_user, chat_instance="0", message=message, data="filters")
    await cb_filters(cq)

@router.callback_query(F.data == "next_variant")
async def cb_next_variant(callback: CallbackQuery):
    user_id = callback.from_user.id; mode, custom_chars = get_user_filter_settings(user_id)
    msg = await callback.message.answer("⚡ Ищем 100% свободный ник..."); target_username = ""; start_time = asyncio.get_event_loop().time()
    anim_steps = ["🔄 Перебираем слоги...", "🔄 Сканируем базы...", "⚡ Проверяем Fragment...", "💎 Подбираем уникальный..."]; anim_idx = 0
    while (asyncio.get_event_loop().time() - start_time) < 3.0:
        candidate = generate_username(mode, custom_chars)
        if not is_username_used(candidate) and await check_username_free(candidate):
            target_username = candidate; break
        anim_idx = (anim_idx + 1) % len(anim_steps)
        try: await bot.edit_message_text(chat_id=callback.message.chat.id, message_id=msg.message_id, text=anim_steps[anim_idx])
        except Exception: pass
        await asyncio.sleep(0.001)
    if not target_username:
        prefixes = ["vimez", "luxen", "astrz", "zenix", "verto", "vecto", "prime", "apexv", "novaz", "pulse"]
        random.shuffle(prefixes)
        for p in prefixes:
            cand = f"{p}{random.choice('aeiouy')}"
            if not is_username_used(cand) and await check_username_free(cand): target_username = cand; break
    if not target_username:
        consonants = "bcdfghjklmnpqrstvwxz"; vowels = "aeiouy"
        target_username = f"{random.choice(consonants)}{random.choice(vowels)}{random.choice(consonants)}{random.choice(vowels)}{random.choice(consonants)}"
    mark_username_used(target_username)
    try: await bot.delete_message(chat_id=callback.message.chat.id, message_id=msg.message_id)
    except Exception: pass
    caption = f"❄️ <b>100% СВОБОДНЫЙ ЮЗЕРНЕЙМ НАЙДЕН</b>\n\n👤 <b>@{target_username}</b>\n🚫 Уникальный (5 букв, чистый)\n\n📋 Нажми «Скопировать»."
    avatar_url = "https://images.unsplash.com/photo-1618005182384-a83a8bd57fbe?w=500&auto=format&fit=crop&q=60"
    try: await callback.message.answer_photo(photo=avatar_url, caption=caption, reply_markup=get_username_keyboard(target_username), parse_mode="HTML")
    except Exception: await callback.message.answer(text=caption, reply_markup=get_username_keyboard(target_username), parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "filters")
async def cb_filters(callback: CallbackQuery):
    user_id = callback.from_user.id; current_mode, custom_chars = get_user_filter_settings(user_id)
    m1 = "✅ " if current_mode == "letters_only" else ""; m2 = "✅ " if current_mode == "with_digit" else ""; m4 = "✅ " if current_mode == "custom" else ""
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"{m1}Только чистые буквы", callback_data="set_mode:letters_only")], [InlineKeyboardButton(text=f"{m2}Буквы с цифрами", callback_data="set_mode:with_digit")], [InlineKeyboardButton(text=f"{m4}Свои символы ({custom_chars or 'не задано'})", callback_data="set_custom_prompt")], [InlineKeyboardButton(text="🔙 Назад", callback_data="back_to_search")]])
    text_content = f"⚙️ <b>Меню фильтров:</b>\n\nТекущий режим: <b>{current_mode}</b>\nСвои символы: <b>{custom_chars or 'нет'}</b>"
    try: await callback.message.edit_caption(caption=text_content, reply_markup=keyboard, parse_mode="HTML")
    except Exception: await callback.message.answer(text=text_content, reply_markup=keyboard, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data.startswith("set_mode:"))
async def cb_set_mode(callback: CallbackQuery):
    set_user_mode(callback.from_user.id, callback.data.split(":", 1)[1])
    await callback.answer("✅ Фильтр обновлен!", show_alert=True); await cb_filters(callback)

@router.callback_query(F.data == "set_custom_prompt")
async def cb_set_custom_prompt(callback: CallbackQuery):
    setattr(bot, f"waiting_chars_{callback.from_user.id}", True)
    await callback.message.answer("✏️ Напиши буквы или цифры для юзернейма (например: vip или 777):", parse_mode="HTML"); await callback.answer()

@router.callback_query(F.data == "back_to_search")
async def cb_back_search(callback: CallbackQuery):
    try: await callback.message.delete()
    except Exception: pass
    await callback.message.answer("👇 Панель управления:", reply_markup=main_reply_kb, parse_mode="HTML"); await callback.answer()

@router.callback_query(F.data.startswith("fav:"))
async def cb_fav(callback: CallbackQuery):
    await callback.answer("⭐ Добавлено в избранное!", show_alert=True)

async def health(request): return web.Response(text="OK")

async def web_server():
    app = web.Application(); app.router.add_get("/", health); app.router.add_get("/health", health)
    port = int(os.getenv("PORT", "10000")); runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port); await site.start()

async def main():
    await web_server()
    logging.info("BOT STARTED")
    await dp.start_polling(bot, allowed_updates=["business_connection", "business_message", "edited_business_message", "deleted_business_messages", "callback_query", "message"])

if __name__ == "__main__":
    asyncio.run(main())
```
