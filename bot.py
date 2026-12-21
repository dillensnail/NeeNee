"""Тайный Санта: бот Telegram + сервер мини-приложения в одном процессе."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                           MenuButtonWebApp, Message, ReplyKeyboardMarkup, WebAppInfo)
from aiohttp import web

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_ID = int(os.environ.get("ADMIN_ID") or 0)
# служебный чат, куда бот тихо кладёт файлы из «Почты», чтобы получить file_id
STORAGE_CHAT_ID = int(os.environ.get("STORAGE_CHAT_ID", "0")) or ADMIN_ID
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip().rstrip("/")
if WEBAPP_URL and not WEBAPP_URL.startswith("http"):
    WEBAPP_URL = "https://" + WEBAPP_URL
# DB_PATH обязателен: без него бот не стартует, чтобы не потерять базу на эфемерной ФС
DB_PATH = os.environ.get("DB_PATH", "")
PORT = int(os.environ.get("PORT", "8080"))
ROOT = Path(__file__).resolve().parent
VERSION = "версия 27"
BTN_ABOUT = "❓ Что это за бот"
BTN_SEND = "📤 Всё верно, отправить"
BTN_REDO = "🗑 Собрать заново"
IDEAS = ("🎨 арт или рисунок\n🧩 мудборд\n✂️ коллаж\n📷 фото\n🎬 видео")


def find_page():
    """Ищет index.html в любой папке проекта, регистр букв не важен."""
    found = [p for p in ROOT.rglob("*")
             if p.name.lower() == "index.html" and p.is_file()
             and not any(part.startswith(".") for part in p.relative_to(ROOT).parts)]
    return min(found, key=lambda p: len(p.parts), default=None)

BTN_WISH = "🎁 Сыграть в тайного Санту"
BTN_WISH_ONLY = "✨ Загадать желание, без Санты"
BTN_SANTA = "🎅 Побыть дополнительно Сантой для кого-то"
# старые подписи: у людей на телефонах клавиатура может быть ещё прежней
LEGACY_WISH = "🎁 Загадать желание"
LEGACY_SANTA = "🎅 Стать Сантой"
BTN_KIND = "💌 Обменяться добрыми словами"
BTN_REFUSE = "🙅 Отказаться от желания"
BTN_DONE = "✅ Отправить подарок"
MAX_PARTS = 10
# 900 + «🎨 Автор работы: » + 80 символов автора укладывается в 1024 (лимит caption)
GIFT_TEXT_MAX = 900
REFUSE_LIMIT = 3  # сколько раз за сутки можно отказаться от желания
REPORT_REASONS = ["18+ контент", "Оскорбления или дискриминация", "Насилие и шок-контент",
                  "Реклама и самопиар", "Другое нарушение"]
MAX_FILE = 20 * 1024 * 1024  # больше Telegram не даст боту скачать
REVIEW_SECONDS = 24 * 3600
STALE_SECONDS = 72 * 3600  # через сколько желание отнимается у молчащего Санты
TABLES = {"wish": "wishes", "gift": "gifts", "message": "messages"}
SENDERS = {"wish": "author_id", "gift": "sender_id", "message": "sender_id"}
MEDIA = ("photo", "video", "animation", "audio", "voice", "document")
MENU = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_WISH)],
              [KeyboardButton(text=BTN_WISH_ONLY)],
              [KeyboardButton(text=BTN_SANTA)],
              [KeyboardButton(text=BTN_KIND)],
              [KeyboardButton(text=BTN_ABOUT)]],
    resize_keyboard=True)

# approved: -1 значит скрыто создателем
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, state TEXT);
CREATE TABLE IF NOT EXISTS wishes(id INTEGER PRIMARY KEY, author_id INTEGER, wish_text TEXT,
  santa_id INTEGER, done INTEGER DEFAULT 0, approved INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS gifts(id INTEGER PRIMARY KEY, wish_id INTEGER, sender_id INTEGER,
  recipient_id INTEGER, content_type TEXT, text TEXT, file_id TEXT,
  seen INTEGER DEFAULT 0, thanked INTEGER DEFAULT 0, approved INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, sender_id INTEGER,
  recipient_id INTEGER, content_type TEXT DEFAULT 'text', text TEXT, file_id TEXT,
  seen INTEGER DEFAULT 0, thanked INTEGER DEFAULT 0, approved INTEGER DEFAULT 1);
"""


def connect_db(path):
    """Открывает SQLite в WAL-режиме. Никаких фолбэков: если путь не открылся,
    падаем громко. Помни: WAL создаёт рядом -wal и -shm — бэкапь их вместе с базой
    (или делай `sqlite3 santa.db '.backup out.db'`)."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    try:
        conn = sqlite3.connect(path)
        conn.execute("SELECT 1")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error as e:
        raise SystemExit(f"Не смог открыть SQLite {path}: {e}. Проверь путь и права.")
    logging.info("SQLite DB opened: %s (WAL sidecars -wal/-shm лежат рядом, бэкапь их вместе с базой)", path)
    return conn


if not DB_PATH:
    raise SystemExit("DB_PATH не задан. Пример: DB_PATH=santa.db (локально) или DB_PATH=/data/santa.db (прод с volume).")
db = connect_db(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript(SCHEMA)
db.executescript("""
CREATE TABLE IF NOT EXISTS parts(id INTEGER PRIMARY KEY, gift_id INTEGER, draft_user INTEGER,
  kind TEXT, file_id TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS videos(id INTEGER PRIMARY KEY, kind TEXT, file_id TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, kind TEXT, item_id INTEGER, action TEXT,
  source TEXT, created REAL);
CREATE TABLE IF NOT EXISTS refusals(id INTEGER PRIMARY KEY, user_id INTEGER, wish_id INTEGER, created REAL);
CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY, kind TEXT, item_id INTEGER,
  reporter_id INTEGER, reason TEXT, created REAL);
CREATE TABLE IF NOT EXISTS wish_refs(id INTEGER PRIMARY KEY, wish_id INTEGER, kind TEXT, file_id TEXT);
""")
for table, column in (("users", "username TEXT"), ("users", "banned INTEGER DEFAULT 0"),
                      ("wishes", "created REAL"), ("gifts", "created REAL"),
                      ("messages", "created REAL"), ("gifts", "credit TEXT"),
                      ("reports", "status TEXT DEFAULT 'new'"), ("wishes", "ref_file_id TEXT"),
                      ("wishes", "taken REAL")):
    try:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
    except sqlite3.OperationalError:
        pass  # колонка уже есть

# Индексы под все горячие выборки. Добавлены после ALTER TABLE, чтобы колонки уже были.
db.executescript("""
CREATE INDEX IF NOT EXISTS idx_wishes_santa     ON wishes(santa_id, done, approved);
CREATE INDEX IF NOT EXISTS idx_wishes_author    ON wishes(author_id);
CREATE INDEX IF NOT EXISTS idx_gifts_wish       ON gifts(wish_id);
CREATE INDEX IF NOT EXISTS idx_gifts_sender     ON gifts(sender_id);
CREATE INDEX IF NOT EXISTS idx_gifts_recipient  ON gifts(recipient_id, approved, seen);
CREATE INDEX IF NOT EXISTS idx_messages_sender  ON messages(sender_id);
CREATE INDEX IF NOT EXISTS idx_messages_recip   ON messages(recipient_id, approved, seen);
CREATE INDEX IF NOT EXISTS idx_parts_draft      ON parts(draft_user);
CREATE INDEX IF NOT EXISTS idx_parts_gift       ON parts(gift_id);
CREATE INDEX IF NOT EXISTS idx_refusals_user    ON refusals(user_id, created);
CREATE INDEX IF NOT EXISTS idx_reports_item     ON reports(kind, item_id);
CREATE INDEX IF NOT EXISTS idx_wish_refs_wish   ON wish_refs(wish_id);
""")

router = Router()
LAST_WISH_GROUP = {}  # альбом, с которого принято желание: опоздавшие фото из него молча пропускаем
ALBUMS = {}  # (user_id, media_group_id) -> {'text', 'files'}: альбом собирается пару секунд
_match_words_lock = None  # asyncio.Lock: создаётся лениво в первом вызове match_words


def run(sql, *args):
    with db:
        return db.execute(sql, args)


def one(sql, *args):
    return db.execute(sql, args).fetchone()


def set_state(user_id, state):
    run("INSERT INTO users(id,state) VALUES(?,?) "
        "ON CONFLICT(id) DO UPDATE SET state=excluded.state", user_id, state)


def remember(user):
    run("INSERT INTO users(id,username) VALUES(?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username", user.id, user.username)


def is_banned(user_id):
    return bool(one("SELECT 1 FROM users WHERE id=? AND banned=1", user_id))


def who(user_id):
    """Подпись отправителя. Показывается только создателю."""
    user = one("SELECT username FROM users WHERE id=?", user_id)
    name = f"@{user['username']}" if user and user["username"] else "без @"
    return f"{name} · id {user_id}"


def pair_status():
    """Полная картина пар: кто кому дарит и что получилось."""
    rows = db.execute("""
        SELECT w.id AS wish_id, w.author_id, w.santa_id, w.done, w.created,
               g.id AS gift_id, g.approved AS gift_approved, g.seen, g.thanked
        FROM wishes w
        LEFT JOIN gifts g ON g.wish_id = w.id AND g.approved IN (0, 1)
        WHERE w.approved = 1
        ORDER BY w.id
    """).fetchall()
    result = []
    for r in rows:
        has_santa = r["santa_id"] is not None
        has_gift = r["gift_id"] is not None
        delivered = bool(has_gift and r["gift_approved"] == 1)
        result.append({
            "wish_id": r["wish_id"],
            "recipient_id": r["author_id"],
            "recipient": who(r["author_id"]),
            "santa_id": r["santa_id"],
            "santa": who(r["santa_id"]) if has_santa else None,
            "has_santa": has_santa,
            "sent": has_gift,
            "received": delivered,
            "done": bool(r["done"]),
            "gift_approved": r["gift_approved"],
            "gift_id": r["gift_id"],
            "created": r["created"],
        })
    return result


# (?<!\w) вместо (?<![\w.]): «foo.t.me» тоже ловится, «not.me» нет
CONTACT_RE = re.compile(r"@\w|https?://|www\.|(?<!\w)t\.me(?!\w)|telegram\.(me|org)|tg://", re.I)


def has_contact(text):
    """Ссылки и @юзернеймы: нарушают анонимность и правило про рекламу."""
    return bool(CONTACT_RE.search(text or ""))


def full_text(row):
    """Текст записи вместе с подписью автора работы (если указан)."""
    text = row["text"] or ""
    credit = row["credit"] if "credit" in row.keys() else None
    return f"{text}\n\n🎨 Автор работы: {credit}".strip() if credit else text


def clean_credit(value):
    """Имя автора без ссылок и @. None, если не подходит."""
    value = " ".join(str(value).split())[:80]
    if not value or "@" in value or has_contact(value):
        return None
    return value


def split_draft(rows):
    credit = next((r["text"] for r in reversed(rows) if r["kind"] == "credit"), None)
    return credit, [r for r in rows if r["kind"] != "credit"]


def in_gift(user_id):
    user = one("SELECT state FROM users WHERE id=?", user_id)
    return bool(user and user["state"] == "gift")


def parse_cb(data, size):
    """Безопасно разбирает callback_data: None, если формат не тот."""
    parts = (data or "").split(":")
    return parts if len(parts) == size else None


def log_decision(kind, item_id, action, source="создатель"):
    run("INSERT INTO decisions(kind,item_id,action,source,created) VALUES(?,?,?,?,?)",
        kind, item_id, action, source, time.time())


def report_count(user_id, status=None):
    """Жалобы на материалы этого человека; со status: только с этим решением."""
    extra, args = (" AND r.status=?", (status,)) if status else ("", ())
    return sum(one(f"SELECT COUNT(*) AS n FROM reports r JOIN {table} x "
                   f"ON r.kind=? AND x.id=r.item_id WHERE x.sender_id=?{extra}",
                   kind, user_id, *args)["n"]
               for kind, table in (("gift", "gifts"), ("message", "messages")))


def do_ban(target, banned):
    log_decision("user", target, "ban" if banned else "unban")
    run("INSERT INTO users(id,banned) VALUES(?,?) "
        "ON CONFLICT(id) DO UPDATE SET banned=excluded.banned, state=NULL", target, banned)
    if banned:
        run("UPDATE wishes SET approved=-1 WHERE author_id=?", target)
        run("UPDATE gifts SET approved=-1 WHERE sender_id=?", target)
        run("UPDATE messages SET approved=-1 WHERE sender_id=?", target)
        # Возвращаем в пул ВСЕ желания, которые этот Санта взял (и не сдал),
        # включая те, что он пометил done=1: иначе желание навсегда «приклеится»
        # к забаненному и его никто не увидит.
        run("UPDATE wishes SET santa_id=NULL, done=0 WHERE santa_id=?", target)
        # черновики подарков больше никому не нужны
        run("DELETE FROM parts WHERE draft_user=?", target)


def release_wish(wish_id, santa_id):
    """Возвращает желание в пул. Этот Санта его больше не получит.
    created=0 в refusals: такой отказ не съедает суточный лимит человека."""
    run("UPDATE wishes SET santa_id=NULL, done=0, taken=NULL WHERE id=? AND santa_id=?", wish_id, santa_id)
    run("INSERT INTO refusals(user_id,wish_id,created) VALUES(?,?,0)", santa_id, wish_id)
    run("DELETE FROM parts WHERE draft_user=?", santa_id)
    run("UPDATE users SET state=NULL WHERE id=? AND state='gift'", santa_id)


def violator_card(target, reason):
    """Карточку можно переслать админам других чатов."""
    return ("🚫 Нарушение правил\n\n"
            f"Пользователь: {who(target)}\n"
            f"Причина: {reason}\n"
            f"Дата: {time.strftime('%d.%m.%Y %H:%M', time.gmtime())} (UTC)\n"
            "Решение: постоянная блокировка в боте.")


async def guard(handler, message, data):
    remember(message.from_user)
    if is_banned(message.from_user.id):
        await message.answer("Доступ к боту закрыт.")
        return
    return await handler(message, data)


def open_button(kind, item_id):
    rows = []
    if WEBAPP_URL:
        url = f"{WEBAPP_URL}/?type={kind}&delivery_id={item_id}"
        rows.append([InlineKeyboardButton(text="Открыть ✨", web_app=WebAppInfo(url=url))])
    rows.append([InlineKeyboardButton(text="🚩 Пожаловаться", callback_data=f"rp:{kind}:{item_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def notify(bot, user_id, text, markup=None):
    try:
        await bot.send_message(user_id, text, reply_markup=markup)
        return True
    except Exception:
        logging.exception("Не удалось написать пользователю %s", user_id)
        return False


async def release_stale(bot):
    """Отнимает желания у Сант, которые молчат дольше STALE_SECONDS.
    Желания, взятые до появления колонки taken (taken IS NULL), не трогаем."""
    rows = db.execute(
        "SELECT id, santa_id FROM wishes WHERE santa_id IS NOT NULL AND done=0 AND approved=1 "
        "AND taken IS NOT NULL AND taken<? AND NOT EXISTS "
        "(SELECT 1 FROM gifts g WHERE g.wish_id=wishes.id AND g.approved=0)",
        (time.time() - STALE_SECONDS,)).fetchall()
    for r in rows:
        release_wish(r["id"], r["santa_id"])
        await notify(bot, r["santa_id"], "⏳ Желание вернулось в общий список: прошло слишком "
                                         "много времени. Можно взять другое.", MENU)


async def _send_wish_task(bot, user_id, wish, keep_draft=False):
    """Общая часть выдачи задания: клавиатура, текст, референсы.
    True, если основное сообщение с желанием доставлено.
    keep_draft: не трогать уже собранный черновик подарка."""
    keyboard = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_DONE)],
                  [KeyboardButton(text=BTN_REFUSE)]],
        resize_keyboard=True)
    refs = wish_refs(wish)
    sent = await notify(bot, user_id,
                        f"🎅 Тебе выпало желание:\n\n{wish['wish_text']}"
                        + ("\n\n📎 Референсы ниже" if refs else ""), keyboard)
    if not sent:
        return False
    set_state(user_id, "gift")
    if not keep_draft:
        run("DELETE FROM parts WHERE draft_user=?", user_id)
    for ref in refs:
        try:
            await send_part(bot, user_id, ref["kind"], ref["file_id"])
        except Exception:
            logging.exception("Не удалось отправить референс")
    return True


async def give_task(bot, user_id):
    """True: выдано. None: свободных желаний нет. False: желание есть, но не доставилось."""
    existing = current_wish(user_id)
    wish = existing or take_wish(user_id)
    if not wish:
        return None
    if not await _send_wish_task(bot, user_id, wish, keep_draft=bool(existing)):
        if not existing:  # новое желание не доставили: возвращаем в пул
            run("UPDATE wishes SET santa_id=NULL, taken=NULL WHERE id=? AND santa_id=?",
                wish["id"], user_id)
        return False
    return True


async def assign_wish_to_santa(bot, wish, santa_id):
    """Принудительно назначает желание Санте. False, если не удалось доставить."""
    run("UPDATE wishes SET santa_id=?, done=0, taken=? WHERE id=?", santa_id, time.time(), wish["id"])
    fresh = one("SELECT * FROM wishes WHERE id=?", wish["id"])
    if not await _send_wish_task(bot, santa_id, fresh):
        run("UPDATE wishes SET santa_id=NULL, done=0, taken=NULL WHERE id=? AND santa_id=?",
            wish["id"], santa_id)
        return False
    return True


def gift_parts(gift):
    rows = db.execute("SELECT * FROM parts WHERE gift_id=? ORDER BY id", (gift["id"],)).fetchall()
    if rows:
        return [dict(r) for r in rows]
    if gift["file_id"]:  # подарки, отправленные до обновления
        return [{"id": 0, "kind": gift["content_type"], "file_id": gift["file_id"], "text": ""}]
    return []


async def send_part(bot, chat_id, kind, file_id):
    if kind not in MEDIA:
        kind = "document"
    try:
        return await getattr(bot, f"send_{kind}")(chat_id, file_id)
    except Exception:
        if kind == "document":
            raise
        return await bot.send_document(chat_id, file_id)  # например, фото, которое Telegram не принял


async def review(bot, kind, item_id):
    """Присылает создателю превью с кнопками."""
    row = one(f"SELECT * FROM {TABLES[kind]} WHERE id=?", item_id)
    title = {"wish": "Желание", "gift": "Подарок", "message": "Добрые слова"}[kind]
    text = row["wish_text"] if kind == "wish" else full_text(row)
    try:
        await bot.send_message(ADMIN_ID, f"🔎 {title} #{item_id}\nОт: {who(row[SENDERS[kind]])}"
                                         f"\n\n{text or '(без текста)'}"[:4000])
        if kind == "gift":
            for part in gift_parts(row):
                await send_part(bot, ADMIN_ID, part["kind"], part["file_id"])
        if kind == "wish":
            for ref in wish_refs(row):
                await send_part(bot, ADMIN_ID, ref["kind"], ref["file_id"])
        buttons = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Одобрить", callback_data=f"m:ok:{kind}:{item_id}"),
            InlineKeyboardButton(text="↩️ Вернуть", callback_data=f"m:no:{kind}:{item_id}")]])
        await bot.send_message(ADMIN_ID, f"{title} #{item_id}: решить? Без ответа пройдёт через 24 часа.",
                               reply_markup=buttons)
    except Exception:
        logging.exception("Не удалось отправить на проверку")


async def publish(bot, kind, item_id):
    """Одобряет запись и доставляет получателю."""
    row = one(f"SELECT * FROM {TABLES[kind]} WHERE id=?", item_id)
    if not row or row["approved"] == 1 or is_banned(row[SENDERS[kind]]):
        return False
    run(f"UPDATE {TABLES[kind]} SET approved=1 WHERE id=?", item_id)
    if kind == "wish":
        pass  # одобрение молчаливое: человек не должен знать, что была проверка
    elif kind == "message":
        if row["recipient_id"] is None:
            await match_words(bot)
    else:
        if row["wish_id"]:
            run("UPDATE wishes SET done=1 WHERE id=?", row["wish_id"])
            wish = one("SELECT wish_text FROM wishes WHERE id=?", row["wish_id"])
            if wish:  # напоминаем, что именно человек загадывал
                await notify(bot, row["recipient_id"], f"✨ Ты загадывал:\n\n{wish['wish_text']}")
        delivered = await notify(bot, row["recipient_id"], "🎁 Тебе пришёл подарок от тайного Санты!",
                                 open_button("gift", item_id))
        if not delivered:
            await notify(bot, ADMIN_ID, f"⚠️ Подарок #{item_id} не доставлен: {who(row['recipient_id'])} "
                                        "не получает сообщения (возможно, заблокировал бота).")
        if not WEBAPP_URL and delivered:
            for part in gift_parts(row):
                await send_part(bot, row["recipient_id"], part["kind"], part["file_id"])
            if full_text(row):
                await notify(bot, row["recipient_id"], full_text(row))
    return True


async def reject(bot, kind, item_id):
    """Возвращает запись отправителю."""
    row = one(f"SELECT * FROM {TABLES[kind]} WHERE id=?", item_id)
    if not row or row["approved"] == -1:
        return False
    run(f"UPDATE {TABLES[kind]} SET approved=-1 WHERE id=?", item_id)
    if kind == "gift" and row["wish_id"]:
        run("UPDATE wishes SET done=0 WHERE id=?", row["wish_id"])
        bad = one("SELECT COUNT(*) AS n FROM gifts WHERE wish_id=? AND sender_id=? AND approved=-1",
                  row["wish_id"], row["sender_id"])["n"]
        if bad >= 2:  # два возврата подряд: желание уходит другому Санте
            release_wish(row["wish_id"], row["sender_id"])
    await notify(bot, row[SENDERS[kind]],
                 "Ай-ай-ай, ты был плохим мальчиком/девочкой. Санта проверил, и ты оказался "
                 "в списке плохих детишек! Поэтому ты получаешь мешок угля! "
                 "В следующий раз веди себя хорошо 🎁")
    return True


async def submit(bot, kind, item_id):
    row = one(f"SELECT * FROM {TABLES[kind]} WHERE id=?", item_id)
    if row[SENDERS[kind]] == ADMIN_ID:
        await publish(bot, kind, item_id)
    else:
        await review(bot, kind, item_id)


async def auto_approve(bot):
    while True:
        try:
            for kind, table in TABLES.items():
                rows = db.execute(f"SELECT id FROM {table} WHERE approved=0 AND created<?",
                                  (time.time() - REVIEW_SECONDS,)).fetchall()
                for row in rows:
                    try:
                        if await publish(bot, kind, row["id"]):
                            log_decision(kind, row["id"], "approve", "автоодобрение")
                    except Exception:
                        logging.exception("Автоодобрение не удалось")
            await release_stale(bot)
        except Exception:
            logging.exception("Сбой цикла автоодобрения")
        await asyncio.sleep(300)


def wish_refs(wish):
    """Фото-референсы к желанию."""
    rows = db.execute("SELECT * FROM wish_refs WHERE wish_id=? ORDER BY id", (wish["id"],)).fetchall()
    if rows:
        return [dict(r) for r in rows]
    if wish["ref_file_id"]:  # желания из прошлой версии: одно фото
        return [{"id": 0, "kind": "photo", "file_id": wish["ref_file_id"]}]
    return []


def current_wish(user_id):
    """Желание, по которому этот Санта ещё не отправил подарок.
    NOT EXISTS вместо NOT IN: у прямых подарков wish_id=NULL, и NOT IN с NULL
    в подзапросе возвращает пусто для ВСЕХ."""
    return one(
        "SELECT * FROM wishes WHERE santa_id=? AND done=0 AND approved=1 AND NOT EXISTS "
        "(SELECT 1 FROM gifts g WHERE g.wish_id=wishes.id AND g.approved=0)", user_id)


def take_wish(user_id):
    """Атомарный захват желания: условие в WHERE + rowcount защищают
    от гонки, если бот когда-нибудь запустится в нескольких процессах."""
    wish = current_wish(user_id)
    if wish:
        return wish
    candidate = one(
        "SELECT * FROM wishes WHERE santa_id IS NULL AND done=0 AND approved=1 "
        "AND author_id!=? AND id NOT IN (SELECT wish_id FROM refusals WHERE user_id=?) "
        "ORDER BY created ASC LIMIT 1", user_id, user_id)
    if not candidate:
        return None
    cur = run("UPDATE wishes SET santa_id=?, taken=? WHERE id=? AND santa_id IS NULL",
              user_id, time.time(), candidate["id"])
    if cur.rowcount != 1:
        return None
    return one("SELECT * FROM wishes WHERE id=?", candidate["id"])


async def create_gift(bot, wish, sender_id, text, parts, credit=None):
    if one("SELECT 1 FROM gifts WHERE wish_id=? AND approved IN (0,1)", wish["id"]):
        return False  # на это желание подарок уже есть
    if sender_id != ADMIN_ID and not one(
            "SELECT 1 FROM wishes WHERE id=? AND santa_id=? AND done=0 AND approved=1",
            wish["id"], sender_id):
        return False  # желание закрыто или от него отказались
    content_type = parts[0][0] if parts else "text"
    file_id = parts[0][1] if parts else None
    gift_id = run(
        "INSERT INTO gifts(wish_id,sender_id,recipient_id,content_type,text,file_id,approved,created,credit) "
        "VALUES(?,?,?,?,?,?,0,?,?)", wish["id"], sender_id, wish["author_id"], content_type,
        text, file_id, time.time(), credit).lastrowid
    for kind, part_file, part_text in parts:
        run("INSERT INTO parts(gift_id,kind,file_id,text) VALUES(?,?,?,?)",
            gift_id, kind, part_file, part_text)
    await submit(bot, "gift", gift_id)
    return True


async def match_words(bot):
    """Раздаёт добрые слова так, чтобы каждый получил примерно столько, сколько отправил.
    UPDATE'ы делаем пачкой ДО первого await: иначе второй publish() увидит часть ещё
    не розданных сообщений и перераспределит их, задвоив уведомления."""
    global _match_words_lock
    if _match_words_lock is None:
        _match_words_lock = asyncio.Lock()
    async with _match_words_lock:
        waiting = db.execute("SELECT * FROM messages WHERE recipient_id IS NULL "
                             "AND approved=1 ORDER BY id").fetchall()
        if not waiting:
            return
        sent = {r["u"]: r["n"] for r in db.execute(
            "SELECT sender_id AS u, COUNT(*) AS n FROM messages WHERE approved=1 "
            "AND sender_id NOT IN (SELECT id FROM users WHERE banned=1) GROUP BY sender_id")}
        got = {r["u"]: r["n"] for r in db.execute(
            "SELECT recipient_id AS u, COUNT(*) AS n FROM messages "
            "WHERE approved=1 AND recipient_id IS NOT NULL GROUP BY recipient_id")}
        pairs = {(r["s"], r["u"]): r["n"] for r in db.execute(
            "SELECT sender_id AS s, recipient_id AS u, COUNT(*) AS n FROM messages "
            "WHERE approved=1 AND recipient_id IS NOT NULL GROUP BY sender_id, recipient_id")}
        tries = max(10, min(200, 200000 // (len(waiting) * max(1, len(sent)))))
        best = None
        for _ in range(tries):
            order = list(waiting)
            random.shuffle(order)
            recv, plan = dict(got), []
            for msg in order:
                sender = msg["sender_id"]
                candidates = [u for u in sent if u != sender]
                if not candidates:
                    continue
                pick = max(candidates, key=lambda u: (sent[u] - recv.get(u, 0),
                                                      -pairs.get((sender, u), 0), random.random()))
                recv[pick] = recv.get(pick, 0) + 1
                plan.append((msg, pick))
            score = (len(order) - len(plan)) * 1000 + sum((recv.get(u, 0) - sent[u]) ** 2 for u in sent)
            if best is None or score < best[0]:
                best = (score, plan)
            if score == 0:
                break
        # Сначала ВСЕ UPDATE без await, потом уведомления
        updates = []
        for msg, user_id in best[1]:
            run("UPDATE messages SET recipient_id=? WHERE id=?", user_id, msg["id"])
            updates.append((user_id, msg["id"], msg["text"]))
        for user_id, msg_id, msg_text in updates:
            await notify(bot, user_id, "💌 Тебе пришли добрые слова!",
                         open_button("message", msg_id))
            if not WEBAPP_URL:
                await notify(bot, user_id, msg_text)


def extract(message):
    """Возвращает (тип, текст, file_id) или None, если формат не подходит."""
    caption = message.caption or ""
    if message.text:
        return "text", message.text, None
    if message.photo:
        return "photo", caption, message.photo[-1].file_id
    if message.animation:
        return "animation", caption, message.animation.file_id
    if message.video:
        return "video", caption, message.video.file_id
    if message.document:
        is_image = (message.document.mime_type or "").startswith("image/")
        return "photo" if is_image else "document", caption, message.document.file_id
    if message.voice:
        return "voice", caption, message.voice.file_id
    if message.audio:
        return "audio", caption, message.audio.file_id
    return None


@router.message(Command("ban", "unban"), F.from_user.id == ADMIN_ID)
async def ban(message: Message, command: CommandObject):
    args = (command.args or "").split(maxsplit=1)
    if not args or not args[0].isdecimal() or int(args[0]) == ADMIN_ID:
        await message.answer("Напиши так: /ban 123456789 причина (или /unban 123456789)")
        return
    target, banned = int(args[0]), command.command == "ban"
    do_ban(target, int(banned))
    if banned:
        reason = args[1] if len(args) > 1 else "нарушение правил"
        await message.answer(f"Забанен ✅\n\n{violator_card(target, reason)}\n\n"
                             "Карточку можно переслать админам других чатов.")
    else:
        await message.answer(f"Разбанен: {who(target)}")


async def send_greeting(message, text):
    """Приветствие со случайным видео создателя, если они добавлены."""
    video = one("SELECT * FROM videos ORDER BY RANDOM() LIMIT 1")
    try:
        if video and video["kind"] == "video_note":  # у кружков не бывает подписи
            await message.answer_video_note(video["file_id"])
        elif video:
            send = message.answer_animation if video["kind"] == "animation" else message.answer_video
            await send(video["file_id"], caption=text, reply_markup=MENU)
            return
    except Exception:
        logging.exception("Не удалось отправить видео приветствия")
    await message.answer(text, reply_markup=MENU)


@router.message(CommandStart())
async def start(message: Message):
    set_state(message.from_user.id, None)
    await send_greeting(message, (
        "🎅 Йо-хо-хо! Слышишь смех за окном? Это Санта спешит к тебе!\n"
        "В этом году ты хорошо себя вёл, а значит, тебя ждёт особенный подарок 🎁\n\n"
        "Загадай желание, стань для кого-то тайным Сантой или поделись "
        "новогодним настроением с другими ✨"))


@router.message(Command("cancel"))
async def cancel(message: Message):
    set_state(message.from_user.id, None)
    run("DELETE FROM parts WHERE draft_user=?", message.from_user.id)
    await message.answer("Отменено.", reply_markup=MENU)


@router.message(F.text == BTN_REFUSE)
async def ask_refuse(message: Message):
    if not current_wish(message.from_user.id):
        await message.answer("Сейчас у тебя нет взятого желания.", reply_markup=MENU)
        return
    buttons = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, отказаться", callback_data="rf:yes"),
        InlineKeyboardButton(text="Нет, продолжу", callback_data="rf:no")]])
    await message.answer("Отказаться от этого желания? Оно вернётся в общий список, "
                         f"и его получит другой Санта. Отказаться можно не больше {REFUSE_LIMIT} раз в сутки.",
                         reply_markup=buttons)


WISH_PROMPT = (
    "Привет! Готов загадать своё желание Санте? Что такое, не знаешь, что загадать? "
    "Давай подскажу!\n\n"
    "В этом году Санта наготовил кучу виртуальных подарков для тебя, поэтому проси что угодно. "
    "Например:\n"
    "<blockquote>• арт или рисунок\n• мудборд\n• коллаж\n• фото\n• видео\n• музыку\n"
    "• и иные подарки</blockquote>\n"
    "Напиши своё желание. Например: «мудборд в зимнем стиле» или «арт с котом в шарфе». "
    "И твой Санта обязательно пришлёт тебе что-нибудь!\n\n"
    "Можно приложить фото-референсы (до 10): отправь их альбомом, а желание напиши в подписи.")


async def send_wish_prompt(message, state, extra):
    set_state(message.from_user.id, state)
    await message.answer(WISH_PROMPT + extra, parse_mode="HTML")


@router.message(F.text.in_({BTN_WISH, LEGACY_WISH}))
async def ask_wish(message: Message):
    await send_wish_prompt(message, "wish",
                           "\n\nВ ответ ты получишь чужое желание, которое сможешь исполнить 🎅")


@router.message(F.text == BTN_WISH_ONLY)
async def ask_wish_only(message: Message):
    await send_wish_prompt(message, "wish_only",
                           "\n\nЧужое желание в ответ не придёт: ты просто загадываешь.")


@router.message(F.text.in_({BTN_SANTA, LEGACY_SANTA}))
async def santa(message: Message, bot: Bot):
    result = await give_task(bot, message.from_user.id)
    if result is None:
        await message.answer("Свободных желаний пока нет. Загляни позже ❄️")
    elif result is False:
        await message.answer("Не получилось отправить желание, попробуй ещё раз.")


@router.message(F.text == BTN_KIND)
async def ask_words(message: Message):
    set_state(message.from_user.id, "words")
    await message.answer("Напиши добрые слова незнакомому человеку, а он напишет тебе! "
                         "Подари частичку новогоднего настроения другому 🎅❤️")


@router.message(Command("history"), F.from_user.id == ADMIN_ID)
async def history(message: Message):
    kinds = {"wish": "желание", "gift": "подарок", "message": "слова", "user": "пользователь", "report": "жалоба"}
    names = {"approve": "✅ одобрено", "reject": "↩️ возвращено", "ban": "🚫 бан", "unban": "разбан", "dismiss": "✅ отклонена"}
    rows = db.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT 20").fetchall()
    lines = [f"{time.strftime('%d.%m %H:%M', time.gmtime(r['created']))} · "
             f"{kinds.get(r['kind'], r['kind'])} #{r['item_id']} · {names.get(r['action'], r['action'])}"
             f" · {r['source']}" for r in rows]
    await message.answer("Последние решения (время UTC):\n" + "\n".join(lines) if lines
                         else "Решений пока нет.")


@router.message(Command("wishes"), F.from_user.id == ADMIN_ID)
async def admin_wishes_cmd(message: Message):
    """Все желания: кто загадал, кто Санта, есть ли подарок."""
    rows = db.execute("""
        SELECT w.*, g.id AS gift_id, g.approved AS gift_approved
        FROM wishes w
        LEFT JOIN gifts g ON g.wish_id = w.id AND g.approved IN (0, 1)
        WHERE w.approved = 1
        ORDER BY w.id DESC LIMIT 40
    """).fetchall()
    if not rows:
        await message.answer("Желаний пока нет.")
        return
    lines = []
    for w in rows:
        santa = who(w["santa_id"]) if w["santa_id"] else "❌ нет Санты"
        if w["gift_id"] is None:
            gift = "❌ нет подарка"
        elif w["gift_approved"] == 1:
            gift = f"✅ подарок #{w['gift_id']} доставлен"
        elif w["gift_approved"] == 0:
            gift = f"⏳ подарок #{w['gift_id']} на модерации"
        else:
            gift = f"↩️ подарок #{w['gift_id']} возвращён"
        lines.append(f"#{w['id']} · {who(w['author_id'])} · {gift}\n"
                     f"   Санта: {santa}\n"
                     f"   «{(w['wish_text'] or '')[:70]}»")
    await message.answer("\n\n".join(lines)[:4000])


@router.message(Command("pairs"), F.from_user.id == ADMIN_ID)
async def admin_pairs_cmd(message: Message):
    """Сводка пар: кто получил, кто нет."""
    pairs = pair_status()
    if not pairs:
        await message.answer("Пар пока нет.")
        return
    ok = sum(1 for p in pairs if p["received"])
    total = len(pairs)
    head = (f"📊 Желаний: {total}\n✅ Получили: {ok}\n"
            f"❌ Без подарка: {total - ok}\n")
    bad = [p for p in pairs if not p["received"]]
    lines = [head]
    for p in bad[:30]:
        santa = p["santa"] or "❌ нет"
        sent = "отправлен" if p["sent"] else "нет"
        lines.append(f"⚠️ #{p['wish_id']} {p['recipient']}\n"
                     f"   Санта: {santa} · подарок: {sent}")
    await message.answer("\n".join(lines)[:4000])


@router.message(Command("rematch"), F.from_user.id == ADMIN_ID)
async def admin_rematch_cmd(message: Message, bot: Bot):
    """Назначает Сант для желаний, которые остались без исполнителя.
    Кандидаты: только те, кто раньше уже доводил задание до конца (done=1).
    Это не даёт назначать чужие желания случайным людям и тем, кто выбрал
    «загадать желание, без Санты»."""
    wishes = db.execute("""
        SELECT * FROM wishes
        WHERE approved = 1 AND done = 0 AND santa_id IS NULL
        ORDER BY created ASC
    """).fetchall()
    if not wishes:
        await message.answer("Все желания уже имеют Санту ✨")
        return
    assigned, skipped = 0, 0
    for wish in wishes:
        santa = one("""
            SELECT u.id FROM users u
            WHERE u.banned = 0 AND u.id != ?
            AND (u.state IS NULL)
            AND u.id IN (SELECT DISTINCT santa_id FROM wishes
                         WHERE santa_id IS NOT NULL AND done = 1)
            AND u.id NOT IN (
                SELECT santa_id FROM wishes
                WHERE santa_id IS NOT NULL AND done = 0 AND approved = 1
            )
            AND u.id NOT IN (SELECT user_id FROM refusals WHERE wish_id = ?)
            ORDER BY RANDOM() LIMIT 1
        """, wish["author_id"], wish["id"])
        if not santa:
            skipped += 1
            continue
        if await assign_wish_to_santa(bot, wish, santa["id"]):
            assigned += 1
        else:
            skipped += 1
    text = f"🎅 Назначено Сант: {assigned}"
    if skipped:
        text += f"\n❌ Не хватило свободных Сант для: {skipped}"
    await message.answer(text)


@router.message(Command("release"), F.from_user.id == ADMIN_ID)
async def release_cmd(message: Message, command: CommandObject, bot: Bot):
    """Забирает желание у Санты и возвращает в общий список: /release 12"""
    arg = (command.args or "").strip()
    wish = one("SELECT * FROM wishes WHERE id=? AND santa_id IS NOT NULL AND done=0",
               int(arg)) if arg.isdecimal() else None
    if not wish:
        await message.answer("Напиши так: /release 12 (номер желания, у которого есть Санта "
                             "и которое не исполнено)")
        return
    release_wish(wish["id"], wish["santa_id"])
    await notify(bot, wish["santa_id"], "Желание у тебя забрали и вернули в общий список ↩️", MENU)
    await message.answer(f"Желание #{wish['id']} освобождено, Санта был: {who(wish['santa_id'])}")


@router.message(Command("music"), F.from_user.id == ADMIN_ID)
async def ask_music(message: Message):
    set_state(message.from_user.id, "music")
    await message.answer("Пришли аудиофайл с песней (до 20 МБ). /nomusic отключит музыку.")


@router.message(Command("nomusic"), F.from_user.id == ADMIN_ID)
async def no_music(message: Message):
    run("DELETE FROM settings WHERE key='music'")
    await message.answer("Музыка отключена.")


@router.message(Command("video"), F.from_user.id == ADMIN_ID)
async def ask_video(message: Message):
    set_state(message.from_user.id, "video")
    await message.answer("Присылай видео для приветствия по одному или сразу несколько (можно гифки и кружки). "
                         "Когда закончишь, нажми /ready. Удалить все: /novideo")


@router.message(Command("ready"), F.from_user.id == ADMIN_ID)
async def video_ready(message: Message):
    set_state(message.from_user.id, None)
    count = one("SELECT COUNT(*) AS n FROM videos")["n"]
    await message.answer(f"Готово! Видео в приветствии: {count}. Проверь: /start", reply_markup=MENU)


@router.message(Command("novideo"), F.from_user.id == ADMIN_ID)
async def no_video(message: Message):
    run("DELETE FROM videos")
    await message.answer("Все видео из приветствия убраны.")


async def adding_video(message: Message):
    # обязательно async: обычную функцию aiogram запускает в другом потоке, а SQLite этого не терпит
    user = one("SELECT state FROM users WHERE id=?", ADMIN_ID)
    return bool(user and user["state"] == "video")


@router.message(F.from_user.id == ADMIN_ID, F.video | F.animation | F.video_note,
                adding_video)
async def add_video(message: Message):
    for kind in ("video_note", "animation", "video"):
        media = getattr(message, kind)
        if media:
            run("INSERT OR IGNORE INTO videos(kind,file_id) VALUES(?,?)", kind, media.file_id)
            break
    if not message.media_group_id:
        await message.answer("Добавила ✅ Ещё или /ready")


ABOUT_TEXT = """🎄 <b>Что это за бот?</b>

<blockquote>Бот для анонимного обмена виртуальными творческими подарками: рисунки, коллажи, мудборды, фото, видео, музыка и прочее.</blockquote>

<b>Что здесь можно делать</b>

<blockquote>🎁 <b>Сыграть в тайного Санту.</b> Загадай желание, и в ответ получишь чужое, которое сможешь исполнить. Твоё желание исполнит другой участник.

✨ <b>Загадать желание, без Санты.</b> Просто загадываешь, ничего исполнять в ответ не нужно.

🎅 <b>Побыть дополнительно Сантой.</b> Если тебе нравится выполнять задания, можешь взять дополнительно одно. Но взамен тебе не будут делать твоё желание в обмен. Это односторонняя сделка.

💌 <b>Добрые слова.</b> Пишешь приятное незнакомцу и получаешь слова от другого участника.

📬 Подарки приходят в приложение «Почта». Там их можно открыть и анонимно поблагодарить Санту.</blockquote>

📌 <b>Правила</b>

<blockquote>• Суть тайного Санты в том, что ты не знаешь, кто тебе отправляет подарок. Поэтому не указывай свои юзы. Но если вы кидаете ЧУЖУЮ работу, то кредиты желательно закинуть.

• У нас тайный Санта только на то, что можно скинуть в бота. То есть виртуальные творческие подарки: арты и прочее. Просить деньги, НФТ, звёзды и прочее нельзя.

• Когда отправляете что-то, не кидайте ничего 18+ формата, включая порно и гуро. Также подобное нельзя попросить, например «нарисуй мне порно с сш».

• Желания выдаются случайно. Если оно неприятно, от него можно отказаться (до 3 раз в сутки).

• Взял желание — постарайся его исполнить.

• Без оскорблений, пожеланий смерти, призывов к смерти и подобного треш-контента. Также без рофл-запросов и байтов.</blockquote>

ℹ️ <b>Полезно знать</b>

<blockquote>• Подарок нарушает правила? Нажми «🚩 Пожаловаться» под ним, и нарушителя забанят.

• Помимо бана в боте за треш-контент и прочее, вы получите бан во всех КФ и чатах, где этот бот используется.

• Если очень хотите узнать, кто ваш Санта, напишите в поддержку. Если Санта согласится, то дадим юз. Если нет, то увы, нет.

• Если остались вопросы, то велком в поддержку: @Santa2007_Bot</blockquote>"""

@router.message(F.text == BTN_ABOUT)
async def about(message: Message):
    set_state(message.from_user.id, None)
    await message.answer(ABOUT_TEXT, parse_mode="HTML", reply_markup=MENU)


async def gift_draft(message):
    """(wish, credit, rows) или None, если ответ с причиной уже отправлен."""
    user_id = message.from_user.id
    if not in_gift(user_id):
        await message.answer("Сначала возьми желание.", reply_markup=MENU)
        return None
    wish = current_wish(user_id)
    if not wish:
        set_state(user_id, None)
        run("DELETE FROM parts WHERE draft_user=?", user_id)
        await message.answer("Это желание уже закрыто. Возьми новое.", reply_markup=MENU)
        return None
    credit, rows = split_draft(db.execute("SELECT * FROM parts WHERE draft_user=? ORDER BY id",
                                          (user_id,)).fetchall())
    if not rows:
        await message.answer("Пришли хотя бы что-нибудь 🎁")
        return None
    return wish, credit, rows


@router.message(F.text == BTN_DONE)
async def preview(message: Message, bot: Bot):
    user_id = message.from_user.id
    draft = await gift_draft(message)
    if not draft:
        return
    _, credit, rows = draft
    await message.answer("👀 Вот что получит человек:")
    for row in rows:
        if row["file_id"]:
            await send_part(bot, user_id, row["kind"], row["file_id"])
    text = "\n".join(r["text"] for r in rows if r["text"])[:GIFT_TEXT_MAX]
    if credit:
        text = f"{text}\n\n🎨 Автор работы: {credit}".strip()
    if text:
        await message.answer(text)
    keyboard = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_SEND)],
                                             [KeyboardButton(text=BTN_REDO)],
                                             [KeyboardButton(text=BTN_REFUSE)]],
                                   resize_keyboard=True)
    await message.answer("Отправляем? Можно ещё что-то добавить или собрать заново.", reply_markup=keyboard)


@router.message(F.text == BTN_REDO)
async def redo(message: Message, bot: Bot):
    run("DELETE FROM parts WHERE draft_user=?", message.from_user.id)
    if not await give_task(bot, message.from_user.id):
        await message.answer("Это желание уже закрыто.", reply_markup=MENU)


@router.message(F.text == BTN_SEND)
async def done(message: Message, bot: Bot):
    user_id = message.from_user.id
    draft = await gift_draft(message)
    if not draft:
        return
    wish, credit, rows = draft
    text = "\n".join(r["text"] for r in rows if r["text"])[:GIFT_TEXT_MAX]
    parts = [(r["kind"], r["file_id"], "") for r in rows if r["file_id"]]
    created = await create_gift(bot, wish, user_id, text, parts, credit)
    set_state(user_id, None)
    run("DELETE FROM parts WHERE draft_user=?", user_id)
    if not created:
        await message.answer("Это желание уже закрыто или от него отказались, подарок не отправлен 🎁",
                             reply_markup=MENU)
        return
    await message.answer("Подарок отправлен 🎄",
                         reply_markup=MENU)


async def create_wish(bot, user_id, state, text, files):
    """Сохраняет желание с фото-референсами и отправляет на проверку."""
    set_state(user_id, None)
    item_id = run("INSERT INTO wishes(author_id,wish_text,approved,created) VALUES(?,?,0,?)",
                  user_id, text, time.time()).lastrowid
    for kind, file_id in files:
        run("INSERT INTO wish_refs(wish_id,kind,file_id) VALUES(?,?,?)", item_id, kind, file_id)
    await notify(bot, user_id, "Желание отправлено ✨")
    await submit(bot, "wish", item_id)
    if state == "wish":
        result = await give_task(bot, user_id)
        if result is None:
            await notify(bot, user_id, f"Ответных желаний пока нет. Нажми «{BTN_SANTA}» позже.")
        elif result is False:
            await notify(bot, user_id, f"Не получилось отправить тебе чужое желание. "
                                       f"Нажми «{BTN_SANTA}» ещё раз.")


@router.message()
async def content(message: Message, bot: Bot):
    user_id = message.from_user.id
    user = one("SELECT state FROM users WHERE id=?", user_id)
    state = user["state"] if user else None
    data = extract(message)
    if not state or not data:
        if message.media_group_id and LAST_WISH_GROUP.get(user_id) == message.media_group_id:
            return  # остальные фото альбома: желание уже принято с первым
        await message.answer("Выбери действие на клавиатуре 👇", reply_markup=MENU)
        return
    content_type, text, file_id = data
    if (text and user_id != ADMIN_ID and state in ("wish", "wish_only", "words", "gift") and has_contact(text)
            and not (state == "gift" and text.lower().startswith("автор:"))):
        await message.answer("Без ссылок, @юзернеймов и рекламы, пожалуйста: так сохраняется анонимность. "
                             "Убери их и пришли снова.")
        return

    if state == "music" and user_id == ADMIN_ID:
        if not message.audio or (message.audio.file_size or 0) > MAX_FILE:
            await message.answer("Нужен именно аудиофайл (музыка) до 20 МБ.")
            return
        run("INSERT OR REPLACE INTO settings(key,value) VALUES('music',?)", file_id)
        set_state(user_id, None)
        await message.answer("Песня подключена 🎶 Открой приложение заново.", reply_markup=MENU)
        return

    if state == "video":
        await message.answer("Это не видео, сообщение не сохранено. Пришли видео, гифку или кружок. Когда закончишь, нажми /ready.")
        return

    if state in ("wish", "wish_only", "words"):
        allowed = ("text",) if state == "words" else ("text", "photo")
        if content_type not in allowed or len(text) > 1000:
            await message.answer("Здесь нужен текст до 1000 символов." if state == "words" else
                                 "Напиши желание текстом (до 1000 символов). "
                                 "Можно приложить фото-референсы с подписью.")
            return
        if state == "words":
            set_state(user_id, None)
            item_id = run("INSERT INTO messages(sender_id,text,approved,created) VALUES(?,?,0,?)",
                          user_id, text, time.time()).lastrowid
            await message.answer("Отправлено 💌")
            await submit(bot, "message", item_id)
            return
        if message.media_group_id and content_type == "photo":
            # альбом приходит отдельными сообщениями: первое ждёт пару секунд и собирает остальные
            key = (user_id, message.media_group_id)
            first = key not in ALBUMS
            album = ALBUMS.setdefault(key, {"text": "", "files": []})
            if len(album["files"]) < MAX_PARTS:
                album["files"].append(("photo", file_id))
            if text.strip():
                album["text"] = text
            if first:
                await asyncio.sleep(2)
                album = ALBUMS.pop(key)
                if not album["text"].strip():
                    await message.answer("Добавь к фото подпись: опиши, что именно ты хочешь, и пришли альбом снова.")
                    return
                LAST_WISH_GROUP[user_id] = message.media_group_id
                await create_wish(bot, user_id, state, album["text"], album["files"])
            return
        if not text.strip():
            await message.answer("Добавь к фото подпись: опиши, что именно ты хочешь.")
            return
        await create_wish(bot, user_id, state, text, [("photo", file_id)] if file_id else [])
        return

    if state != "gift" or not current_wish(user_id):
        set_state(user_id, None)
        await message.answer("Это желание уже закрыто.", reply_markup=MENU)
        return
    if content_type == "text" and text.lower().startswith("автор:"):
        credit = clean_credit(text[6:])
        if not credit:
            await message.answer("Укажи только имя или ник автора, без @ и ссылок (до 80 символов).")
            return
        run("DELETE FROM parts WHERE draft_user=? AND kind='credit'", user_id)
        run("INSERT INTO parts(draft_user,kind,file_id,text) VALUES(?,?,NULL,?)",
            user_id, "credit", credit)
        await message.answer(f"Автор записан: {credit} ✍️ Ещё что-то или «{BTN_DONE}»?")
        return
    count = one("SELECT COUNT(*) AS n FROM parts WHERE draft_user=? AND kind!='credit'", user_id)["n"]
    if count >= MAX_PARTS:
        await message.answer(f"Уже {MAX_PARTS} вложений, нажми «{BTN_DONE}».")
        return
    used = one("SELECT COALESCE(SUM(LENGTH(text)),0) AS n FROM parts "
               "WHERE draft_user=? AND kind!='credit'", user_id)["n"]
    if used + len(text or "") > GIFT_TEXT_MAX:
        await message.answer(f"Слов слишком много: в подарке не больше {GIFT_TEXT_MAX} символов текста. "
                             "Сократи и пришли снова.")
        return
    run("INSERT INTO parts(draft_user,kind,file_id,text) VALUES(?,?,?,?)",
        user_id, content_type, file_id, text)
    if not message.media_group_id:  # на альбом не отвечаем десять раз
        await message.answer(f"Добавила ({count + 1}). Ещё что-то или «{BTN_DONE}»?")


@router.callback_query(F.data.startswith("m:"), F.from_user.id == ADMIN_ID)
async def decide(call: CallbackQuery, bot: Bot):
    parsed = parse_cb(call.data, 4)
    if not parsed or parsed[2] not in TABLES or not parsed[3].isdecimal() or parsed[1] not in ("ok", "no"):
        await call.answer()
        return
    _, action, kind, item_id = parsed
    row = one(f"SELECT approved FROM {TABLES[kind]} WHERE id=?", int(item_id))
    changed = False
    if row and row["approved"] == 0:  # решать можно только то, что ещё ждёт проверки
        changed = await (publish if action == "ok" else reject)(bot, kind, int(item_id))
        if changed:
            log_decision(kind, int(item_id), "approve" if action == "ok" else "reject")
    result = ("Одобрено ✅" if action == "ok" else "Возвращено ↩️") if changed else "Уже решено"
    await call.answer(result)
    try:
        await call.message.edit_text(f"#{item_id}: {result}")
    except Exception:
        pass


async def edit_or_ignore(call, text):
    try:
        await call.message.edit_text(text)
    except Exception:
        pass


@router.callback_query(F.data.startswith("rf:"))
async def refuse(call: CallbackQuery, bot: Bot):
    user_id = call.from_user.id
    if is_banned(user_id):
        await call.answer()
        return
    if call.data == "rf:no":
        await call.answer("Продолжаем 🎁")
        await edit_or_ignore(call, "Хорошо, желание остаётся за тобой 🎁")
        return
    if call.data != "rf:yes":
        await call.answer()
        return
    wish = current_wish(user_id)
    if not wish:
        set_state(user_id, None)
        await call.answer("Это желание уже закрыто")
        await edit_or_ignore(call, "Это желание уже закрыто.")
        return
    recent = one("SELECT COUNT(*) AS n FROM refusals WHERE user_id=? AND created>?",
                 user_id, time.time() - 86400)["n"]
    if recent >= REFUSE_LIMIT:
        await call.answer("Лимит отказов на сегодня исчерпан", show_alert=True)
        await edit_or_ignore(call, "Сегодня больше отказаться нельзя. Попробуй исполнить это желание "
                                   "или напиши в поддержку.")
        return
    run("INSERT INTO refusals(user_id,wish_id,created) VALUES(?,?,?)", user_id, wish["id"], time.time())
    run("UPDATE wishes SET santa_id=NULL, taken=NULL WHERE id=?", wish["id"])
    run("DELETE FROM parts WHERE draft_user=?", user_id)
    set_state(user_id, None)
    await call.answer("Желание возвращено")
    await edit_or_ignore(call, "Ты отказался от желания, оно вернулось в общий список ↩️")
    await bot.send_message(user_id, "Выбирай, что дальше 👇", reply_markup=MENU)


def reported_row(kind, item_id, user_id):
    table = {"gift": "gifts", "message": "messages"}.get(kind)
    if not table:
        return None
    return one(f"SELECT * FROM {table} WHERE id=? AND recipient_id=?", item_id, user_id)


@router.callback_query(F.data.startswith("rp:"))
async def report_ask(call: CallbackQuery):
    user_id = call.from_user.id
    if is_banned(user_id):
        await call.answer()
        return
    parsed = parse_cb(call.data, 3)
    if not parsed or parsed[1] not in ("gift", "message") or not parsed[2].isdecimal():
        await call.answer()
        return
    _, kind, item_id = parsed
    if not reported_row(kind, int(item_id), user_id):
        await call.answer("Не нашёл это сообщение", show_alert=True)
        return
    if one("SELECT 1 FROM reports WHERE kind=? AND item_id=? AND reporter_id=?",
           kind, int(item_id), user_id):
        await call.answer("Ты уже отправлял жалобу на это", show_alert=True)
        return
    rows = [[InlineKeyboardButton(text=r, callback_data=f"rr:{kind}:{item_id}:{i}")]
            for i, r in enumerate(REPORT_REASONS)]
    rows.append([InlineKeyboardButton(text="↩️ Не надо", callback_data="rr:x")])
    await call.message.answer("Что не так? Жалоба уйдёт создателю бота, отправитель о ней не узнает.",
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@router.callback_query(F.data.startswith("rr:"))
async def report_send(call: CallbackQuery, bot: Bot):
    user_id = call.from_user.id
    if call.data == "rr:x" or is_banned(user_id):
        await call.answer()
        await edit_or_ignore(call, "Хорошо, без жалобы.")
        return
    parsed = parse_cb(call.data, 4)
    if (not parsed or parsed[1] not in ("gift", "message")
            or not parsed[2].isdecimal() or not parsed[3].isdecimal()):
        await call.answer()
        return
    _, kind, item_id, idx = parsed
    row = reported_row(kind, int(item_id), user_id)
    if not row or not 0 <= int(idx) < len(REPORT_REASONS):
        await call.answer("Не нашёл это сообщение", show_alert=True)
        return
    if one("SELECT 1 FROM reports WHERE kind=? AND item_id=? AND reporter_id=?",
           kind, int(item_id), user_id):
        await call.answer("Ты уже отправлял жалобу на это", show_alert=True)
        return
    reason = REPORT_REASONS[int(idx)]
    report_id = run("INSERT INTO reports(kind,item_id,reporter_id,reason,created) VALUES(?,?,?,?,?)",
                    kind, int(item_id), user_id, reason, time.time()).lastrowid
    sender = row["sender_id"]
    try:
        await bot.send_message(
            ADMIN_ID, f"🚩 Жалоба #{report_id}: {reason}\nОт кого: {who(user_id)}\n"
                      f"На кого: {who(sender)} (жалоб: {report_count(sender)}, подтверждено: {report_count(sender, 'confirmed')})\n\n{full_text(row) or '(без текста)'}"[:4000])
        if kind == "gift":
            for part in gift_parts(row):
                await send_part(bot, ADMIN_ID, part["kind"], part["file_id"])
        buttons = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🚫 Забанить", callback_data=f"bn:{sender}:{report_id}"),
            InlineKeyboardButton(text="✅ Отклонить", callback_data=f"bd:{report_id}")]])
        await bot.send_message(ADMIN_ID, f"Жалоба #{report_id}: решить?", reply_markup=buttons)
    except Exception:
        logging.exception("Не удалось отправить жалобу")
    await call.answer("Жалоба отправлена")
    await edit_or_ignore(call, "Спасибо, жалоба отправлена создателю 🙏")


@router.callback_query(F.data.startswith("bn:"), F.from_user.id == ADMIN_ID)
async def report_ban(call: CallbackQuery, bot: Bot):
    parsed = parse_cb(call.data, 3)
    if not parsed or not parsed[1].isdecimal() or not parsed[2].isdecimal():
        await call.answer()
        return
    _, target, report_id = parsed
    target = int(target)
    if target == ADMIN_ID:
        await call.answer("Себя банить нельзя")
        return
    if one("SELECT 1 FROM decisions WHERE kind='report' AND item_id=?", int(report_id)):
        await call.answer("Уже решено")
        return
    report = one("SELECT reason FROM reports WHERE id=?", int(report_id))
    log_decision("report", int(report_id), "ban")
    run("UPDATE reports SET status='confirmed' WHERE id=?", int(report_id))
    if is_banned(target):
        await call.answer("Уже забанен")
        await edit_or_ignore(call, f"Пользователь уже забанен, жалоба #{report_id} закрыта.")
        return
    do_ban(target, 1)
    await call.answer("Забанен")
    card = violator_card(target, report["reason"] if report else "нарушение правил")
    try:
        await call.message.edit_text(f"Забанен ✅\n\n{card}\n\nКарточку можно переслать админам других чатов.")
    except Exception:
        await bot.send_message(ADMIN_ID, card)


@router.callback_query(F.data.startswith("bd:"), F.from_user.id == ADMIN_ID)
async def report_dismiss(call: CallbackQuery):
    parsed = parse_cb(call.data, 2)
    if not parsed or not parsed[1].isdecimal():
        await call.answer()
        return
    report_id = int(parsed[1])
    if not one("SELECT 1 FROM reports WHERE id=?", report_id):
        await call.answer("Жалоба не найдена")
        return
    if one("SELECT 1 FROM decisions WHERE kind='report' AND item_id=?", report_id):
        await call.answer("Уже решено")
        return
    log_decision("report", report_id, "dismiss")
    run("UPDATE reports SET status='dismissed' WHERE id=?", report_id)
    await call.answer("Отклонено")
    await edit_or_ignore(call, f"Жалоба #{report_id} отклонена")


# ---------- сервер мини-приложения ----------

def check_init_data(init_data):
    """Проверяет подпись Telegram и возвращает id пользователя."""
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))
        received = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), received.encode()):
            raise ValueError
        age = time.time() - int(data["auth_date"])
        if age > 3600 or age < -300:  # просрочено или дата из будущего
            raise ValueError
        return int(json.loads(data["user"])["id"])
    except Exception:
        raise web.HTTPUnauthorized()


def init_header(request):
    return (request.headers.get("X-Telegram-Init-Data")
            or request.headers.get("X-Init-Data", ""))


async def read_user(request, admin=False):
    body = {}
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
    init_data = init_header(request) or body.get("initData", "") or body.get("init_data", "")
    try:
        user_id = check_init_data(init_data)
    except Exception:
        raise web.HTTPUnauthorized()
    if is_banned(user_id):
        raise web.HTTPForbidden()
    if admin and user_id != ADMIN_ID:
        raise web.HTTPForbidden()
    return user_id, body


def authed(request):
    """Пользователь по подписи Telegram; заблокированным доступ закрыт."""
    user_id = check_init_data(init_header(request))
    if is_banned(user_id):
        raise web.HTTPForbidden()
    return user_id


EXTRA = r"""
<style>
#previewMedia>*{display:block;max-width:100%;max-height:300px;width:auto;margin:8px auto;border-radius:8px}
#previewMedia audio{width:100%}
#extra .card audio,#mediaBox audio{width:100%;margin-top:10px}
#mediaBox .frame{margin-bottom:8px}
#musicBtn{position:fixed;left:10px;top:10px;z-index:19;width:44px;height:44px;padding:0}
#stateCard{padding-top:10vh}
#stateCard p{margin:18px 0}
#extra>div.center{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:14px 0}
#extra>div.center button{width:100%}
#giftForm .center{display:flex;flex-direction:column;gap:8px}
#wishRefs img{display:block;max-width:100%;max-height:300px;margin:8px auto;border-radius:8px}
</style>
<div class="wrap" id="extra">
 <div class="center">
  <button id="santaBtn">🎅 Сделать подарок</button>
  <button id="inboxBtn">📬 Мои подарки</button>
 </div>
 <div class="card" id="giftForm" hidden>
  <p id="wishText"></p>
  <div id="wishRefs"></div>
  <textarea id="giftText" rows="3" maxlength="900" placeholder="Слова к подарку..."></textarea>
  <input id="giftCredit" maxlength="80" placeholder="Если работа не твоя, укажи автора (имя без @ и ссылок)">
  <input id="giftFiles" type="file" multiple accept="image/*,video/*,audio/*">
  <small>До 10 файлов, каждый до 20 МБ</small>
  <div id="preview" hidden><h2 style="color:var(--berry)">Так увидит человек</h2><div id="previewMedia"></div><p id="previewText" style="white-space:pre-wrap;overflow-wrap:anywhere"></p></div>
  <div class="center"><button id="previewBtn">👀 Предпросмотр</button><button id="giftSend" hidden>Отправить подарок</button></div>
 </div>
 <div id="inboxList"></div>
</div>
<button id="musicBtn" hidden>🎵</button>
<script>
(()=>{
const hasInit=typeof initData!=="undefined"&&initData;const headers={"X-Init-Data":hasInit||""};
const say=t=>{try{tg.showAlert(t)}catch{alert(t)}};
const json=async url=>{const r=await post(url,{});if(!r.ok)throw 0;return r.json()};
const badText=s=>/@\w|https?:|(^|\W)t\.me(?!\w)|www\./i.test(s),badCredit=s=>s.includes("@")||badText(s);let round=0;
loadMedia=async function(item){
 const box=$("mediaBox"),mine=++round;box.replaceChildren();
 for(const part of item.parts||[]){
  try{
   const res=await fetch(`/api/media/${item.id}/${part.id}`,{headers});
   if(!res.ok)throw 0;
   const url=URL.createObjectURL(await res.blob());
   if(mine!==round)return;
   let node;
   if(part.kind==="audio"||part.kind==="voice")node=el("audio",{controls:true,src:url});
   else if(part.kind==="document")node=el("a",{href:url,download:"podarok",textContent:"📎 Скачать файл"});
   else{
    const video=part.kind!=="photo",m=el(video?"video":"img",{className:"art",src:url});
    if(video){m.playsInline=true;if(part.kind==="animation")m.autoplay=m.loop=m.muted=true;else m.controls=true}
    if(part.kind!=="video")m.onclick=()=>openLightbox(m);
    node=el("div",{className:"frame"},m);
   }
   box.append(node);
  }catch{if(mine===round)box.append(el("p",{textContent:"Одно вложение не загрузилось (возможно, больше 20 МБ)."}))}
 }
};
$("santaBtn").onclick=async()=>{
 try{const {wish}=await json("/api/task");
  if(!wish)return say("Свободных желаний пока нет ❄️");
  $("wishText").textContent="Тебе выпало желание: "+wish.text;$("giftForm").hidden=false;
  const refs=$("wishRefs");refs.replaceChildren();
  for(let i=0;i<(wish.refs||0);i++){try{const r=await fetch(`/api/wish-media/${wish.id}/${i}`,{headers});if(r.ok)refs.append(el("img",{src:URL.createObjectURL(await r.blob())}))}catch{}}
  $("giftForm").scrollIntoView({behavior:"smooth"});
 }catch{say("Не получилось, попробуй ещё раз.")}
};
let urls=[];
function dropPreview(){urls.forEach(URL.revokeObjectURL);urls=[];$("previewMedia").replaceChildren();$("preview").hidden=true;$("giftSend").hidden=true}
$("giftText").oninput=$("giftCredit").oninput=$("giftFiles").onchange=dropPreview;
$("previewBtn").onclick=()=>{
 dropPreview();
 const text=$("giftText").value.trim(),files=[...$("giftFiles").files],credit=$("giftCredit").value.trim();if(badCredit(credit)||badText(text))return say("Без @ и ссылок в тексте и в подписи автора");
 if(!text&&!files.length)return say("Добавь слова или файл");
 if(files.length>10||files.some(f=>f.size>20*1024*1024))return say("Не больше 10 файлов по 20 МБ");
 for(const f of files){
  const src=URL.createObjectURL(f);urls.push(src);
  const t=f.type.split("/")[0];
  $("previewMedia").append(t==="image"?el("img",{src}):t==="video"?el("video",{src,controls:true,playsInline:true}):t==="audio"?el("audio",{src,controls:true}):el("p",{textContent:"📎 "+f.name}));
 }
 $("previewText").textContent=text+(credit?"\n\n🎨 Автор работы: "+credit:"");$("preview").hidden=false;$("giftSend").hidden=false;
};
$("giftSend").onclick=async()=>{
 const text=$("giftText").value.trim(),files=[...$("giftFiles").files],btn=$("giftSend"),credit=$("giftCredit").value.trim();if(badCredit(credit)||badText(text))return say("Без @ и ссылок в тексте и в подписи автора");
 if(!text&&!files.length)return say("Добавь слова или файл");
 if(files.length>10||files.some(f=>f.size>20*1024*1024))return say("Не больше 10 файлов по 20 МБ");
 const form=new FormData();form.append("text",text);form.append("credit",credit);files.forEach(f=>form.append("files",f));
 btn.disabled=true;btn.textContent="Отправляю...";
 try{const r=await fetch("/api/send-gift",{method:"POST",headers,body:form});if(!r.ok)throw r.status;
  $("giftText").value="";$("giftCredit").value="";$("giftFiles").value="";dropPreview();$("giftForm").hidden=true;say("Подарок отправлен! 🎄");
 }catch(e){say(e===413?"Файл слишком большой: до 20 МБ каждый.":e===422?"Не больше 10 файлов.":e===409?"Это желание уже закрыто или подарок на него уже отправлен.":e===404?"Это желание уже закрыто.":e===400?"Проверь текст и подпись автора: без @ и ссылок.":e===502?"Telegram не принял файл, попробуй другой формат.":"Не получилось отправить, попробуй ещё раз.")}
 finally{btn.disabled=false;btn.textContent="Отправить подарок"}
};
$("inboxBtn").onclick=async()=>{
 try{const {items}=await json("/api/inbox");
  $("inboxList").replaceChildren(...(items.length?items.map(i=>el("div",{className:"card"},
   button((i.kind==="gift"?"🎁 Подарок":"💌 Письмо")+" #"+i.id,"",()=>{prepare(i);scrollTo(0,0)}))):[el("div",{className:"card",textContent:"Пока пусто."})]));
 }catch{say("Не получилось загрузить.")}
};
document.querySelectorAll(".tabs button").forEach(b=>b.addEventListener("click",()=>$("extra").hidden=b.dataset.tab!=="userTab"));
if(hasInit)json("/api/inbox").then(async d=>{
 if(!d.music)return;
 const res=await fetch("/api/music",{headers});if(!res.ok)return;
 const song=new Audio(URL.createObjectURL(await res.blob()));song.loop=true;song.volume=.5;
 const b=$("musicBtn");b.hidden=false;
 // если на странице уже есть свой значок звука, оставляем только этот
 document.querySelectorAll("button").forEach(x=>{if(x!==b&&/^[🔇🔈🔉🔊🎵]\uFE0F?$/u.test(x.textContent.trim()))x.style.display="none"});let off=false;
 const show=()=>b.textContent=song.paused?"🔇":"🎵";show();
 song.onplay=song.onpause=show;
 b.onclick=e=>{e.stopPropagation();off=!song.paused;off?song.pause():song.play()};
 document.addEventListener("click",()=>{if(!off&&song.paused)song.play().catch(()=>{})});
 song.play().catch(()=>{});
}).catch(()=>{});
})();
</script>
"""


async def index(request):
    page = find_page()
    if not page:
        files = ", ".join(sorted(p.name for p in ROOT.iterdir()))
        raise web.HTTPNotFound(text=f"{VERSION}: нет index.html. Есть только: {files}")
    html = page.read_text(encoding="utf-8")
    is_v6 = ('id="userTab"' in html or 'data-tab="userTab"' in html or 'id="adminTab"' in html)
    if not is_v6:
        head, sep, tail = html.rpartition("</body>")
        html = head + EXTRA + sep + tail if sep else html + EXTRA
    response = web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})
    response.enable_compression()
    return response


def item_json(kind, row):
    if kind == "gift":
        parts = [{"id": p["id"], "kind": p["kind"]} for p in gift_parts(row) if p["file_id"]]
    else:
        parts = []
    return {"id": row["id"], "kind": kind, "text": full_text(row), "parts": parts,
            "mediaKind": parts[0]["kind"] if parts else None,
            "thanked": bool(row["thanked"])}


async def surprise(request):
    user_id, body = await read_user(request)
    tables = {"gift": "gifts", "message": "messages"}
    wanted, item_id = body.get("type"), body.get("deliveryId") or body.get("delivery_id")
    found = None
    if wanted in tables and item_id:
        row = one(f"SELECT * FROM {tables[wanted]} WHERE id=? AND recipient_id=? AND approved=1",
                  item_id, user_id)
        found = (wanted, row) if row else None
    if not found:
        for kind, table in tables.items():
            row = one(f"SELECT * FROM {table} WHERE recipient_id=? AND seen=0 AND approved=1 "
                      "ORDER BY id LIMIT 1", user_id)
            if row:
                found = (kind, row)
                break
    if found:
        run(f"UPDATE {tables[found[0]]} SET seen=1 WHERE id=?", found[1]["id"])
    return web.json_response({"isAdmin": user_id == ADMIN_ID,
                              "item": item_json(*found) if found else None})


async def inbox(request):
    user_id, _ = await read_user(request)
    found = []
    for kind, table in (("gift", "gifts"), ("message", "messages")):
        rows = db.execute(f"SELECT * FROM {table} WHERE recipient_id=? AND approved=1 "
                          "ORDER BY id DESC LIMIT 20", (user_id,)).fetchall()
        found += [(r["created"] or 0, r["id"], kind, r) for r in rows]
    found.sort(key=lambda x: (x[0], x[1]), reverse=True)  # новые сверху, подарки и слова вперемешку
    items = [item_json(kind, r) for _, _, kind, r in found[:40]]
    music = one("SELECT value FROM settings WHERE key='music'")
    return web.json_response({"items": items, "music": bool(music)})


async def task(request):
    user_id, _ = await read_user(request)
    wish = take_wish(user_id)
    state = one("SELECT state FROM users WHERE id=?", user_id)
    if wish and (not state or not state["state"]):
        # синхронизируем бота с приложением; если человек уже собирает подарок в боте, черновик не трогаем
        set_state(user_id, "gift")
        run("DELETE FROM parts WHERE draft_user=?", user_id)
    return web.json_response({"wish": {"id": wish["id"], "text": wish["wish_text"],
                                       "refs": len(wish_refs(wish))} if wish else None})


async def wish_media(request):
    """Фото-референс к желанию: видит только Санта, взявший это желание, и создатель."""
    user_id = authed(request)
    wish = one("SELECT * FROM wishes WHERE id=?", int(request.match_info["id"]))
    if not wish or (user_id != ADMIN_ID and wish["santa_id"] != user_id):
        raise web.HTTPNotFound()
    refs = wish_refs(wish)
    number = int(request.match_info["n"])
    if number >= len(refs):
        raise web.HTTPNotFound()
    return await download(request, refs[number]["file_id"], refs[number]["kind"])


UPLOADING = set()  # у кого отправка подарка из «Почты» идёт прямо сейчас


async def app_send_gift(request):
    """Подарок, собранный в мини-приложении: текст и файлы в текущее желание.
    Прямая отправка по @username убрана: она обходила анонимную механику,
    работала как оракул «есть ли такой пользователь» (404 vs 200) и открывала
    канал для спама любому желающему."""
    user_id = check_init_data(init_header(request))
    if is_banned(user_id):
        raise web.HTTPForbidden()
    if user_id in UPLOADING:
        raise web.HTTPConflict()
    UPLOADING.add(user_id)
    bot = request.app["bot"]
    text, parts, credit = "", [], None
    stored = []
    try:
        ctype = request.headers.get("Content-Type", "")
        if "application/json" in ctype:
            body = await request.json()
            text = str(body.get("text") or body.get("sendText") or "").strip()[:GIFT_TEXT_MAX]
            if user_id != ADMIN_ID and has_contact(text):
                raise web.HTTPBadRequest()
            raw_credit = str(body.get("credit") or "").strip()
            if raw_credit:
                credit = clean_credit(raw_credit)
                if not credit:
                    raise web.HTTPBadRequest()
        else:
            async for field in await request.multipart():
                if field.name in ("text", "sendText"):
                    text = (await field.text()).strip()[:GIFT_TEXT_MAX]
                    if user_id != ADMIN_ID and has_contact(text):
                        raise web.HTTPBadRequest()
                elif field.name == "credit":
                    raw = (await field.text()).strip()
                    if raw:
                        credit = clean_credit(raw)
                        if not credit:
                            raise web.HTTPBadRequest()
                elif field.name in ("files", "file") and field.filename:
                    if len(parts) >= MAX_PARTS:
                        raise web.HTTPUnprocessableEntity()
                    data = bytearray()
                    while chunk := await field.read_chunk():
                        data += chunk
                        if len(data) > MAX_FILE:
                            raise web.HTTPRequestEntityTooLarge(max_size=MAX_FILE, actual_size=len(data))
                    mime = field.headers.get("Content-Type", "")
                    kind = ("animation" if mime == "image/gif" else "photo" if mime in ("image/jpeg", "image/png", "image/webp")
                            else "video" if mime == "video/mp4" else "audio" if mime.startswith("audio/") else "document")
                    if kind == "photo" and len(data) > 10 * 1024 * 1024:
                        kind = "document"
                    try:
                        sent = await getattr(bot, f"send_{kind}")(
                            STORAGE_CHAT_ID, BufferedInputFile(bytes(data), field.filename),
                            disable_notification=True)
                    except Exception:
                        logging.exception("Не удалось загрузить файл в Telegram")
                        raise web.HTTPBadGateway()
                    media = getattr(sent, kind, None) or sent.document
                    if kind == "photo":
                        media = sent.photo[-1]
                    else:
                        kind = kind if getattr(sent, kind, None) else "document"
                    stored.append((sent.message_id, media.file_id))
                    parts.append((kind, media.file_id, ""))
        if not text and not parts:
            raise web.HTTPBadRequest()

        wish = current_wish(user_id)
        if not wish:
            raise web.HTTPNotFound()
        if not await create_gift(bot, wish, user_id, text, parts, credit):
            raise web.HTTPConflict()
        set_state(user_id, None)
        run("DELETE FROM parts WHERE draft_user=?", user_id)
    finally:
        UPLOADING.discard(user_id)
        for message_id, file_id in stored:
            if not one("SELECT 1 FROM parts WHERE file_id=? AND gift_id IS NOT NULL", file_id):
                try:
                    await bot.delete_message(STORAGE_CHAT_ID, message_id)
                except Exception:
                    pass
    return web.json_response({"ok": True})


async def download(request, file_id, kind):
    try:
        buffer = await request.app["bot"].download(file_id)
    except Exception:
        raise web.HTTPNotFound()
    buffer.seek(0)
    mime = {"photo": "image/jpeg", "video": "video/mp4", "animation": "video/mp4",
            "audio": "audio/mpeg", "voice": "audio/ogg"}
    return web.Response(body=buffer.read(), content_type=mime.get(kind, "application/octet-stream"))


async def media(request):
    user_id = authed(request)
    gift = one("SELECT * FROM gifts WHERE id=? AND recipient_id=? AND approved=1",
               int(request.match_info["id"]), user_id)
    part_id = int(request.match_info["part"])
    for part in gift_parts(gift) if gift else []:
        if part["id"] == part_id and part["file_id"]:
            return await download(request, part["file_id"], part["kind"])
    raise web.HTTPNotFound()


async def music(request):
    authed(request)
    row = one("SELECT value FROM settings WHERE key='music'")
    if not row:
        raise web.HTTPNotFound()
    return await download(request, row["value"], "audio")


async def admin_media(request):
    if check_init_data(init_header(request)) != ADMIN_ID:
        raise web.HTTPForbidden()
    table = {"gift": "gifts", "message": "messages"}.get(request.match_info["entity"])
    if not table:
        raise web.HTTPNotFound()
    row = one(f"SELECT * FROM {table} WHERE id=?", int(request.match_info["id"]))
    if not row:
        raise web.HTTPNotFound()
    if table == "gifts":
        files = [p for p in gift_parts(row) if p["file_id"]]
        number = request.query.get("part", "0")
        if not number.isdecimal() or int(number) >= len(files):
            raise web.HTTPNotFound()
        return await download(request, files[int(number)]["file_id"], files[int(number)]["kind"])
    if not row["file_id"]:
        raise web.HTTPNotFound()
    return await download(request, row["file_id"], row["content_type"])


async def thank(request):
    user_id, body = await read_user(request)
    table = {"gift": "gifts", "message": "messages"}.get(body.get("kind"))
    note = str(body.get("note", "")).strip()[:240]
    if not table or not note:
        raise web.HTTPBadRequest()
    row = one(f"SELECT * FROM {table} WHERE id=? AND recipient_id=? AND thanked=0 AND approved=1",
              body.get("itemId") or body.get("item_id"), user_id)
    if not row:
        raise web.HTTPNotFound()
    run(f"UPDATE {table} SET thanked=1 WHERE id=?", row["id"])
    await notify(request.app["bot"], row["sender_id"], f"💛 Тебе анонимное спасибо:\n\n{note}")
    if user_id != ADMIN_ID:
        await notify(request.app["bot"], ADMIN_ID,
                     f"💛 Спасибо от {who(user_id)} для {who(row['sender_id'])}:\n\n{note}")
    return web.json_response({"ok": True})


async def admin_state(request):
    await read_user(request, admin=True)

    def items(table):
        rows = db.execute(f"SELECT * FROM {table} ORDER BY id DESC LIMIT 50").fetchall()
        return [{"id": r["id"], "content_type": r["content_type"], "approved": r["approved"],
                 "text": f"От: {who(r['sender_id'])} | {r['text'] or 'без текста'}",
                 "has_media": bool(r["file_id"]),
                 "parts": len([p for p in gift_parts(r) if p["file_id"]]) if table == "gifts" else 0,
                 "has_preview": (any(p["kind"] in ("photo", "video", "animation") for p in gift_parts(r))
                                 if table == "gifts"
                                 else r["content_type"] in ("photo", "video", "animation"))}
                for r in rows]

    wishes = db.execute("SELECT id,author_id,wish_text,(ref_file_id IS NOT NULL OR EXISTS(SELECT 1 FROM wish_refs r WHERE r.wish_id=wishes.id)) AS has_ref FROM wishes "
                        "WHERE done=0 AND approved=1 ORDER BY id").fetchall()
    return web.json_response({"unfulfilled_wishes": [
                                  {**dict(w), "author_id": who(w["author_id"])} for w in wishes],
                              "messages": items("messages"), "gifts": items("gifts")})


async def admin_overview(request):
    """Всё в одном ответе для админ-панели мини-аппа."""
    await read_user(request, admin=True)

    wishes = db.execute("""
        SELECT w.*, g.id AS gift_id, g.approved AS gift_approved
        FROM wishes w
        LEFT JOIN gifts g ON g.wish_id = w.id AND g.approved IN (0, 1)
        ORDER BY w.id DESC
    """).fetchall()

    gifts = db.execute("""
        SELECT g.* FROM gifts g ORDER BY g.id DESC LIMIT 200
    """).fetchall()

    pairs = pair_status()
    total = len(pairs)
    received = sum(1 for p in pairs if p["received"])
    without_santa = sum(1 for p in pairs if not p["has_santa"])
    sent_not_received = sum(1 for p in pairs if p["sent"] and not p["received"])

    return web.json_response({
        "wishes": [{
            "id": w["id"], "author": who(w["author_id"]),
            "author_id": w["author_id"],
            "text": w["wish_text"] or "",
            "santa": who(w["santa_id"]) if w["santa_id"] else None,
            "santa_id": w["santa_id"],
            "done": bool(w["done"]),
            "gift_id": w["gift_id"],
            "gift_approved": w["gift_approved"],
            "created": w["created"],
        } for w in wishes],
        "gifts": [{
            "id": g["id"], "from": who(g["sender_id"]),
            "from_id": g["sender_id"],
            "to": who(g["recipient_id"]),
            "to_id": g["recipient_id"],
            "text": g["text"] or "",
            "approved": g["approved"],
            "status": ("approved" if g["approved"] == 1
                       else "rejected" if g["approved"] == -1 else "pending"),
            "seen": bool(g["seen"]),
            "thanked": bool(g["thanked"]),
            "created": g["created"],
        } for g in gifts],
        "pairs": pairs,
        "stats": {
            "total_wishes": total,
            "received": received,
            "not_received": total - received,
            "without_santa": without_santa,
            "sent_not_received": sent_not_received,
        },
    })


async def admin_wishes_api(request):
    await read_user(request, admin=True)
    rows = db.execute("""
        SELECT w.*, u.username AS author_username
        FROM wishes w
        LEFT JOIN users u ON u.id = w.author_id
        WHERE w.approved = 1
        ORDER BY w.id DESC
    """).fetchall()
    return web.json_response([{
        "id": r["id"],
        "user_id": r["author_id"],
        "username": r["author_username"],
        "wish_text": r["wish_text"],
        "santa_id": r["santa_id"],
        "done": bool(r["done"]),
        "created_at": r["created"],
        "active": bool(r["done"] == 0),
    } for r in rows])


async def admin_gifts_api(request):
    await read_user(request, admin=True)
    rows = db.execute("""
        SELECT g.*, uf.username AS from_username, ut.username AS to_username
        FROM gifts g
        LEFT JOIN users uf ON uf.id = g.sender_id
        LEFT JOIN users ut ON ut.id = g.recipient_id
        ORDER BY g.id DESC
    """).fetchall()
    return web.json_response([{
        "id": r["id"],
        "wish_id": r["wish_id"],
        "from_id": r["sender_id"],
        "from_name": r["from_username"] or str(r["sender_id"]),
        "to_id": r["recipient_id"],
        "to_name": r["to_username"] or str(r["recipient_id"]),
        "text": r["text"] or "",
        "status": ("approved" if r["approved"] == 1
                   else "rejected" if r["approved"] == -1 else "pending"),
        "created_at": r["created"],
    } for r in rows])


async def admin_pairs_api(request):
    await read_user(request, admin=True)
    pairs = pair_status()
    return web.json_response([{
        "wish_id": p["wish_id"],
        "santa_id": p["santa_id"],
        "santa_name": p["santa"],
        "recipient_id": p["recipient_id"],
        "recipient_name": p["recipient"],
        "sent": p["sent"],
        "received": p["received"],
        "gift_id": p.get("gift_id"),
    } for p in pairs])


def _int_list(values, limit=500):
    """Тихий парсер списка id: нечисловые пропускаем, размер ограничиваем."""
    out = []
    for v in values or []:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
        if len(out) >= limit:
            break
    return out


async def admin_rematch_api(request):
    """Пересобрать Санту для желаний без исполнителя."""
    user_id, body = await read_user(request, admin=True)
    bot = request.app["bot"]
    wish_ids = _int_list(body.get("wishIds") or body.get("wish_ids"))
    user_ids = _int_list(body.get("user_ids") or body.get("userIds"))

    if wish_ids:
        rows = db.execute(
            f"SELECT * FROM wishes WHERE id IN ({','.join('?' * len(wish_ids))}) "
            "AND approved=1 AND done=0 AND santa_id IS NULL",
            wish_ids).fetchall()
    elif user_ids:
        rows = db.execute(
            f"SELECT * FROM wishes WHERE author_id IN ({','.join('?' * len(user_ids))}) "
            "AND approved=1 AND done=0 AND santa_id IS NULL",
            user_ids).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM wishes WHERE approved=1 AND done=0 AND santa_id IS NULL "
            "ORDER BY created ASC").fetchall()

    assigned, skipped = [], []
    for wish in rows:
        # Кандидаты: те, кто раньше уже доводил задание до конца (done=1) —
        # не назначаем чужие желания случайным людям и тем, кто выбрал «без Санты».
        santa = one("""
            SELECT u.id FROM users u
            WHERE u.banned = 0 AND u.id != ?
            AND (u.state IS NULL)
            AND u.id IN (SELECT DISTINCT santa_id FROM wishes
                         WHERE santa_id IS NOT NULL AND done = 1)
            AND u.id NOT IN (
                SELECT santa_id FROM wishes
                WHERE santa_id IS NOT NULL AND done = 0 AND approved = 1
            )
            AND u.id NOT IN (SELECT user_id FROM refusals WHERE wish_id = ?)
            ORDER BY RANDOM() LIMIT 1
        """, wish["author_id"], wish["id"])
        if not santa:
            skipped.append({"wish_id": wish["id"], "reason": "нет свободных Сант"})
            continue
        if await assign_wish_to_santa(bot, wish, santa["id"]):
            assigned.append({
                "wish_id": wish["id"],
                "santa_id": santa["id"],
                "santa": who(santa["id"]),
            })
        else:
            skipped.append({"wish_id": wish["id"], "reason": "не смогли доставить"})
    return web.json_response({"ok": True, "assigned": assigned, "skipped": skipped})


async def my_gifts_api(request):
    user_id, _ = await read_user(request)
    out_rows = db.execute(
        "SELECT g.*, u.username AS to_username FROM gifts g "
        "LEFT JOIN users u ON u.id = g.recipient_id "
        "WHERE g.sender_id = ? ORDER BY g.id DESC LIMIT 50", (user_id,)).fetchall()
    in_rows = db.execute(
        "SELECT g.*, u.username AS from_username FROM gifts g "
        "LEFT JOIN users u ON u.id = g.sender_id "
        "WHERE g.recipient_id = ? AND g.approved = 1 ORDER BY g.id DESC LIMIT 50",
        (user_id,)).fetchall()

    def pack(rows, peer_col):
        return [{
            "id": r["id"],
            "peer": r[peer_col] or "",
            "text": r["text"] or "",
            "status": ("approved" if r["approved"] == 1
                       else "rejected" if r["approved"] == -1 else "pending"),
            "created_at": r["created"],
        } for r in rows]

    outgoing = pack(out_rows, "to_username")
    incoming = pack(in_rows, "from_username")
    return web.json_response({
        "outgoing": outgoing,
        "incoming": incoming,
        "items": outgoing + incoming,
    })


async def admin_send_gift(request):
    user_id, body = await read_user(request, admin=True)
    text = str(body.get("giftText", "")).strip()[:GIFT_TEXT_MAX]
    wish = one("SELECT * FROM wishes WHERE id=? AND done=0 AND approved=1", body.get("wishId"))
    if not wish or not text:
        raise web.HTTPNotFound()
    bot = request.app["bot"]
    if not await create_gift(bot, wish, user_id, text, []):
        raise web.HTTPConflict()
    if wish["santa_id"] and wish["santa_id"] != user_id:
        await notify(bot, wish["santa_id"], "Это желание уже исполнил создатель бота 🎄")
    return web.json_response({"ok": True})


async def admin_moderate(request):
    _, body = await read_user(request, admin=True)
    entity = body.get("entity")
    table = {"wish": "wishes", "gift": "gifts", "message": "messages"}.get(entity)
    value = {"approve": 1, "reject": -1}.get(body.get("action"))
    raw_id = body.get("entityId") or body.get("entity_id")
    if not table or value is None or raw_id is None:
        raise web.HTTPBadRequest()
    try:
        entity_id = int(raw_id)
    except (TypeError, ValueError):
        raise web.HTTPBadRequest()
    action = publish if value == 1 else reject
    changed = await action(request.app["bot"], entity, entity_id)
    if not changed:
        raise web.HTTPConflict()
    log_decision(entity, entity_id, body["action"], "приложение")
    return web.json_response({"ok": True})


def make_app(bot):
    app = web.Application(client_max_size=MAX_PARTS * MAX_FILE + 2 * 1024 * 1024)
    app["bot"] = bot
    app.add_routes([
        web.get("/", index),
        web.post("/api/surprise", surprise),
        web.get(r"/api/media/{id:\d+}/{part:\d+}", media),
        web.get("/api/music", music),
        web.post("/api/inbox", inbox),
        web.post("/api/task", task),
        web.get(r"/api/wish-media/{id:\d+}/{n:\d+}", wish_media),
        web.post("/api/send-gift", app_send_gift),
        web.post("/api/send", app_send_gift),
        web.post("/api/thank-santa", thank),
        # --- мои подарки ---
        web.get("/api/my/gifts", my_gifts_api),
        web.post("/api/my/gifts", my_gifts_api),
        # --- админка ---
        web.post("/api/admin/state", admin_state),
        web.post("/api/admin/queue", admin_state),
        web.post("/api/admin/overview", admin_overview),
        web.get("/api/admin/overview", admin_overview),
        web.get("/api/admin/wishes", admin_wishes_api),
        web.post("/api/admin/wishes", admin_wishes_api),
        web.get("/api/admin/gifts", admin_gifts_api),
        web.post("/api/admin/gifts", admin_gifts_api),
        web.get("/api/admin/pairs", admin_pairs_api),
        web.post("/api/admin/pairs", admin_pairs_api),
        web.post("/api/admin/rematch", admin_rematch_api),
        web.post("/api/admin/send-gift", admin_send_gift),
        web.post("/api/admin/moderate", admin_moderate),
        web.get(r"/api/admin/media/{entity}/{id:\d+}", admin_media),
    ])
    return app


async def main():
    if not BOT_TOKEN:
        raise SystemExit("Не задана переменная BOT_TOKEN")
    if not ADMIN_ID:
        raise SystemExit("Не задана переменная ADMIN_ID (твой Telegram id, он нужен для модерации)")
    logging.info("Запуск: %s, страница: %s", VERSION, find_page())
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    router.message.filter(F.chat.type == "private")
    router.message.outer_middleware(guard)
    dp.include_router(router)
    runner = web.AppRunner(make_app(bot))
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    checker = asyncio.create_task(auto_approve(bot))
    try:
        await bot.delete_webhook()
        if WEBAPP_URL:  # постоянная кнопка мини-приложения рядом с полем ввода
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Почта 🎄", web_app=WebAppInfo(url=WEBAPP_URL + "/")))
        await dp.start_polling(bot)
    finally:
        checker.cancel()
        await asyncio.gather(checker, return_exceptions=True)
        await runner.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
