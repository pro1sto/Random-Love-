import asyncio
import logging
import math
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice,
    PreCheckoutQuery
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "random_love.db")
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

# Цены в Telegram Stars (XTR). Изменяй при необходимости.
VIP_PLANS = {
    "7": (7, 100, "VIP на 7 дней"),
    "30": (30, 300, "VIP на 30 дней"),
    "90": (90, 700, "VIP на 90 дней"),
}
FREE_DAILY_LIKES = 20
DEFAULT_RADIUS_KM = 25

logging.basicConfig(level=logging.INFO)
dp = Dispatcher()


class AdminStates(StatesGroup):
    add_subscription = State()


class Registration(StatesGroup):
    age = State()
    gender = State()
    looking_for = State()
    city = State()
    about = State()
    photo = State()
    location = State()


def now_utc():
    return datetime.now(timezone.utc)


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_column(con, table, column, declaration):
    columns = {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def init_db():
    with db() as con:
        con.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            age INTEGER NOT NULL,
            gender TEXT NOT NULL,
            looking_for TEXT NOT NULL,
            city TEXT NOT NULL,
            about TEXT NOT NULL,
            photo_id TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )""")
        # Миграция безопасно добавляет поля в уже существующую БД.
        ensure_column(con, "users", "latitude", "REAL")
        ensure_column(con, "users", "longitude", "REAL")
        ensure_column(con, "users", "location_shared", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(con, "users", "search_radius_km", f"INTEGER NOT NULL DEFAULT {DEFAULT_RADIUS_KM}")
        ensure_column(con, "users", "vip_until", "TEXT")
        ensure_column(con, "users", "last_boost_at", "TEXT")

        con.execute("""
        CREATE TABLE IF NOT EXISTS likes (
            from_id INTEGER NOT NULL,
            to_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (from_id, to_id)
        )""")
        con.execute("""
        CREATE TABLE IF NOT EXISTS blocks (
            blocker_id INTEGER NOT NULL,
            blocked_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (blocker_id, blocked_id)
        )""")
        con.execute("""
        CREATE TABLE IF NOT EXISTS chats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user1_id INTEGER NOT NULL,
            user2_id INTEGER NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            UNIQUE(user1_id, user2_id)
        )""")
        con.execute("""
        CREATE TABLE IF NOT EXISTS chat_sessions (
            user_id INTEGER PRIMARY KEY,
            chat_id INTEGER NOT NULL
        )""")
        con.execute("""
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER NOT NULL,
            reported_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")
        con.execute("""
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            telegram_charge_id TEXT UNIQUE,
            plan_days INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            currency TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")
        con.execute("""
        CREATE TABLE IF NOT EXISTS subscription_resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            invite_url TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")


def is_admin(user_id):
    return user_id in ADMIN_IDS


def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
         InlineKeyboardButton(text="➕ Добавить подписку", callback_data="adm:addsub")],
        [InlineKeyboardButton(text="📋 Список подписок", callback_data="adm:subs")]
    ])


def subscription_keyboard(resources):
    rows = [[InlineKeyboardButton(text=f"📢 {r['title']}", url=r["invite_url"])] for r in resources]
    rows.append([InlineKeyboardButton(text="✅ Проверить подписку", callback_data="sub:check")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def check_required_subscriptions(bot, user_id):
    with db() as con:
        resources = con.execute("SELECT * FROM subscription_resources ORDER BY id").fetchall()
    missing = []
    for resource in resources:
        try:
            member = await bot.get_chat_member(chat_id=resource["chat_id"], user_id=user_id)
            status = getattr(member, "status", None)
            ok = status in {"creator", "administrator", "member"}
            if status == "restricted":
                ok = bool(getattr(member, "is_member", False))
            if not ok:
                missing.append(resource)
        except Exception:
            logging.exception("Subscription check failed for %s", resource["chat_id"])
            missing.append(resource)
    return missing


async def show_subscription_gate(message, bot, user_id):
    missing = await check_required_subscriptions(bot, user_id)
    if not missing:
        return False
    await message.answer(
        "🔒 <b>Для доступа к Random Love подпишись на обязательные каналы:</b>\n\n"
        "После подписки нажми «Проверить подписку».",
        reply_markup=subscription_keyboard(missing)
    )
    return True


def is_vip(user):
    if not user or not user["vip_until"]:
        return False
    try:
        return datetime.fromisoformat(user["vip_until"]) > now_utc()
    except ValueError:
        return False


def vip_keyboard():
    rows = []
    for key, (days, stars, title) in VIP_PLANS.items():
        rows.append([InlineKeyboardButton(
            text=f"👑 {title} — {stars} ⭐",
            callback_data=f"vipbuy:{key}"
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎲 Смотреть анкеты"), KeyboardButton(text="👑 VIP")],
            [KeyboardButton(text="👤 Моя анкета"), KeyboardButton(text="❤️ Мои симпатии")],
            [KeyboardButton(text="📍 Радиус поиска"), KeyboardButton(text="⚙️ Настройки")],
            [KeyboardButton(text="💞 Мои совпадения")],
            [KeyboardButton(text="🆘 Помощь")]
        ],
        resize_keyboard=True
    )


def location_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📍 Отправить геолокацию", request_location=True)],
            [KeyboardButton(text="Пропустить")]
        ],
        resize_keyboard=True,
        one_time_keyboard=True
    )


def gender_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Мужчина", callback_data="gender:Мужчина"),
        InlineKeyboardButton(text="Девушка", callback_data="gender:Девушка")
    ]])


def looking_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Мужчин", callback_data="looking:Мужчина"),
            InlineKeyboardButton(text="Девушек", callback_data="looking:Девушка")
        ],
        [InlineKeyboardButton(text="Всех", callback_data="looking:Все")]
    ])


def radius_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="5 км", callback_data="radius:5"),
            InlineKeyboardButton(text="10 км", callback_data="radius:10"),
            InlineKeyboardButton(text="25 км", callback_data="radius:25")
        ],
        [
            InlineKeyboardButton(text="50 км", callback_data="radius:50"),
            InlineKeyboardButton(text="100 км", callback_data="radius:100"),
            InlineKeyboardButton(text="Без ограничений", callback_data="radius:0")
        ]
    ])


def profile_actions(user_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="❤️ Нравится", callback_data=f"like:{user_id}"),
            InlineKeyboardButton(text="➡️ Дальше", callback_data=f"skip:{user_id}")
        ],
        [
            InlineKeyboardButton(text="🚫 Заблокировать", callback_data=f"block:{user_id}"),
            InlineKeyboardButton(text="⚠️ Пожаловаться", callback_data=f"report:{user_id}")
        ]
    ])


def get_user(user_id):
    with db() as con:
        return con.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def is_blocked_between(a, b):
    with db() as con:
        return con.execute(
            """SELECT 1 FROM blocks
               WHERE (blocker_id=? AND blocked_id=?) OR (blocker_id=? AND blocked_id=?)""",
            (a, b, b, a)
        ).fetchone() is not None


def get_active_chat(user_id):
    with db() as con:
        return con.execute(
            """SELECT c.* FROM chats c
               JOIN chat_sessions s ON s.chat_id=c.id
               WHERE c.is_active=1 AND s.user_id=?
                 AND (c.user1_id=? OR c.user2_id=?)""",
            (user_id, user_id, user_id)
        ).fetchone()


def chat_partner(chat, user_id):
    return chat["user2_id"] if chat["user1_id"] == user_id else chat["user1_id"]


def chat_menu_keyboard(chat_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛑 Завершить общение", callback_data=f"chatclose:{chat_id}")],
        [InlineKeyboardButton(text="⚠️ Пожаловаться", callback_data=f"chatreport:{chat_id}")]
    ])


def chat_list_keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💬 Диалог #{r['id']}", callback_data=f"chatopen:{r['id']}")]
        for r in rows
    ])


def distance_km(lat1, lon1, lat2, lon2):
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def profile_caption(row, viewer=None):
    caption = (
        f"❤️ <b>Анкета</b>\n\n"
        f"Возраст: {row['age']}\n"
        f"Город: {row['city']}\n"
        f"О себе: {row['about']}"
    )
    if viewer and viewer["latitude"] is not None and row["latitude"] is not None:
        km = round(distance_km(
            viewer["latitude"], viewer["longitude"],
            row["latitude"], row["longitude"]
        ))
        caption += f"\n📍 Примерно {km} км от тебя"
    if is_vip(row):
        caption += "\n👑 VIP"
    return caption


async def show_profile(message: Message, row, viewer=None, with_actions=True):
    await message.answer_photo(
        row["photo_id"],
        caption=profile_caption(row, viewer),
        reply_markup=profile_actions(row["user_id"]) if with_actions else None
    )


async def send_next_profile(message: Message, user_id: int):
    if await show_subscription_gate(message, message.bot, user_id):
        return
    me = get_user(user_id)
    if not me:
        await message.answer("Сначала создай анкету: /start")
        return

    with db() as con:
        candidates = con.execute("""
            SELECT * FROM users
            WHERE is_active=1
              AND user_id != ?
              AND (?='Все' OR gender=?)
              AND (looking_for='Все' OR looking_for=?)
              AND user_id NOT IN (SELECT to_id FROM likes WHERE from_id=?)
              AND user_id NOT IN (SELECT blocked_id FROM blocks WHERE blocker_id=?)
              AND user_id NOT IN (SELECT blocker_id FROM blocks WHERE blocked_id=?)
        """, (
            user_id, me["looking_for"], me["looking_for"],
            me["gender"], user_id, user_id, user_id
        )).fetchall()

    candidates = [r for r in candidates if not is_blocked_between(user_id, r["user_id"])]

    # Если у пользователя есть координаты и выбран радиус, показываем анкеты в радиусе.
    # Без координат поиск продолжает работать по городу/предпочтениям.
    if me["latitude"] is not None and me["search_radius_km"] > 0:
        nearby = []
        for candidate in candidates:
            if candidate["latitude"] is None or candidate["longitude"] is None:
                continue
            km = distance_km(
                me["latitude"], me["longitude"],
                candidate["latitude"], candidate["longitude"]
            )
            if km <= me["search_radius_km"]:
                nearby.append((km, candidate))
        candidates = [item[1] for item in sorted(nearby, key=lambda x: x[0])]

    if candidates:
        # VIP-анкеты получают небольшой приоритет, но не исключают обычные анкеты.
        candidates.sort(key=lambda r: (not is_vip(r),))
        await show_profile(message, candidates[0], viewer=me)
    else:
        await message.answer(
            "Пока подходящих анкет не найдено ❤️\n"
            "Попробуй увеличить радиус поиска или загляни позже."
        )


async def finish_registration(message: Message, state: FSMContext, latitude=None, longitude=None):
    data = await state.get_data()
    with db() as con:
        con.execute("""
            INSERT OR REPLACE INTO users
            (user_id, age, gender, looking_for, city, about, photo_id,
             is_active, created_at, latitude, longitude, location_shared, search_radius_km)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
        """, (
            message.from_user.id, data["age"], data["gender"],
            data["looking_for"], data["city"], data["about"], data["photo_id"],
            now_utc().isoformat(), latitude, longitude,
            1 if latitude is not None else 0, DEFAULT_RADIUS_KM
        ))
    await state.clear()
    await message.answer(
        "Готово! Твоя анкета создана ❤️\n\n"
        "Местоположение используется только для подбора анкет поблизости. "
        "Точные координаты другим пользователям не показываются.",
        reply_markup=main_keyboard()
    )


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    if await show_subscription_gate(message, message.bot, message.from_user.id):
        return
    user = get_user(message.from_user.id)
    if user:
        await message.answer(
            "С возвращением в <b>Random Love</b> ❤️\nВыбирай, что будем делать:",
            reply_markup=main_keyboard()
        )
        return
    await message.answer(
        "Добро пожаловать в <b>Random Love</b> ❤️\n\n"
        "Сервис знакомств только для совершеннолетних (18+).\n"
        "Продолжая, ты подтверждаешь, что тебе исполнилось 18 лет, "
        "и соглашаешься с тем, что анкета будет видна другим пользователям.\n\n"
        "Укажи возраст (18–99):"
    )
    await state.set_state(Registration.age)


@dp.message(Registration.age)
async def reg_age(message: Message, state: FSMContext):
    try:
        age = int((message.text or "").strip())
    except ValueError:
        await message.answer("Введи возраст числом от 18 до 99.")
        return
    if not 18 <= age <= 99:
        await message.answer("Random Love доступен только с 18 лет.")
        return
    await state.update_data(age=age)
    await message.answer("Выбери свой пол:", reply_markup=gender_keyboard())


@dp.callback_query(F.data.startswith("gender:"))
async def reg_gender(call: CallbackQuery, state: FSMContext):
    await state.update_data(gender=call.data.split(":", 1)[1])
    await call.message.answer("Кого ты хочешь найти?", reply_markup=looking_keyboard())
    await call.answer()


@dp.callback_query(F.data.startswith("looking:"))
async def reg_looking(call: CallbackQuery, state: FSMContext):
    await state.update_data(looking_for=call.data.split(":", 1)[1])
    await call.message.answer("Из какого ты города? Напиши название.")
    await state.set_state(Registration.city)
    await call.answer()


@dp.message(Registration.city)
async def reg_city(message: Message, state: FSMContext):
    city = (message.text or "").strip()
    if not 2 <= len(city) <= 60:
        await message.answer("Напиши название города (от 2 до 60 символов).")
        return
    await state.update_data(city=city)
    await message.answer("Расскажи немного о себе (от 5 до 500 символов).")
    await state.set_state(Registration.about)


@dp.message(Registration.about)
async def reg_about(message: Message, state: FSMContext):
    about = (message.text or "").strip()
    if not 5 <= len(about) <= 500:
        await message.answer("Напиши о себе от 5 до 500 символов.")
        return
    await state.update_data(about=about)
    await message.answer("Отправь фотографию для анкеты.")
    await state.set_state(Registration.photo)


@dp.message(Registration.photo, F.photo)
async def reg_photo(message: Message, state: FSMContext):
    await state.update_data(photo_id=message.photo[-1].file_id)
    await message.answer(
        "Хочешь находить людей поблизости?\n"
        "Можешь добровольно отправить геолокацию. Точные координаты не будут показаны в анкете.",
        reply_markup=location_keyboard()
    )
    await state.set_state(Registration.location)


@dp.message(Registration.location, F.location)
async def reg_location(message: Message, state: FSMContext):
    loc = message.location
    await finish_registration(message, state, loc.latitude, loc.longitude)


@dp.message(Registration.location, F.text == "Пропустить")
async def reg_location_skip(message: Message, state: FSMContext):
    await finish_registration(message, state)


@dp.message(Registration.location)
async def reg_location_invalid(message: Message):
    await message.answer("Нажми «📍 Отправить геолокацию» или «Пропустить».")


@dp.message(F.text == "🎲 Смотреть анкеты")
async def browse(message: Message):
    await send_next_profile(message, message.from_user.id)


@dp.callback_query(F.data.startswith("skip:"))
async def skip_profile(call: CallbackQuery):
    await call.answer("Анкета пропущена")
    await send_next_profile(call.message, call.from_user.id)


@dp.callback_query(F.data.startswith("like:"))
async def like_profile(call: CallbackQuery):
    target_id = int(call.data.split(":")[1])
    me_id = call.from_user.id
    me = get_user(me_id)
    target = get_user(target_id)
    if target_id == me_id or not target or not me:
        await call.answer("Анкета больше недоступна.", show_alert=True)
        return
    if is_blocked_between(me_id, target_id):
        await call.answer("Эта анкета недоступна.", show_alert=True)
        return

    if not is_vip(me):
        today = now_utc().date().isoformat()
        with db() as con:
            count = con.execute(
                "SELECT COUNT(*) AS n FROM likes WHERE from_id=? AND substr(created_at,1,10)=?",
                (me_id, today)
            ).fetchone()["n"]
        if count >= FREE_DAILY_LIKES:
            await call.answer(
                "Дневной лимит лайков исчерпан. Открой VIP для безлимитных лайков.",
                show_alert=True
            )
            await call.message.answer("👑 VIP открывает безлимитные лайки:", reply_markup=vip_keyboard())
            return

    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO likes(from_id, to_id, created_at) VALUES (?, ?, ?)",
            (me_id, target_id, now_utc().isoformat())
        )
        mutual = con.execute(
            "SELECT 1 FROM likes WHERE from_id=? AND to_id=?",
            (target_id, me_id)
        ).fetchone() is not None

    await call.answer("Лайк отправлен ❤️")
    if mutual:
        first, second = sorted((me_id, target_id))
        with db() as con:
            con.execute(
                """INSERT OR IGNORE INTO chats(user1_id, user2_id, created_at)
                   VALUES (?, ?, ?)""",
                (first, second, now_utc().isoformat())
            )
            chat = con.execute(
                "SELECT id FROM chats WHERE user1_id=? AND user2_id=?",
                (first, second)
            ).fetchone()
        chat_id = chat["id"]
        # Совпадение сохраняется, но чат НЕ выбирается автоматически.
        # Пользователь сам откроет нужный диалог из списка совпадений.
        for recipient in (me_id, target_id):
            try:
                await call.bot.send_message(
                    recipient,
                    "💞 Новая взаимная симпатия! Открой раздел «Мои совпадения», "
                    "чтобы посмотреть анкету и самому начать переписку."
                )
            except Exception:
                logging.exception("Could not notify about a match")
    else:
        try:
            await call.bot.send_message(target_id, "❤️ Кто-то поставил тебе лайк!")
        except Exception:
            pass
    await send_next_profile(call.message, me_id)


@dp.callback_query(F.data.startswith("block:"))
async def block_profile(call: CallbackQuery):
    target_id = int(call.data.split(":")[1])
    if target_id == call.from_user.id:
        await call.answer("Нельзя заблокировать самого себя.", show_alert=True)
        return
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO blocks(blocker_id, blocked_id, created_at) VALUES (?, ?, ?)",
            (call.from_user.id, target_id, now_utc().isoformat())
        )
        # При блокировке удаляем совпадение и закрываем диалог для обеих сторон.
        pair = tuple(sorted((call.from_user.id, target_id)))
        chat = con.execute(
            "SELECT id FROM chats WHERE user1_id=? AND user2_id=?",
            pair
        ).fetchone()
        if chat:
            con.execute("DELETE FROM chat_sessions WHERE chat_id=?", (chat["id"],))
            con.execute("DELETE FROM chats WHERE id=?", (chat["id"],))
        con.execute("DELETE FROM likes WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?)",
                    (call.from_user.id, target_id, target_id, call.from_user.id))
    await call.answer("Пользователь заблокирован. Совпадение и переписка удалены.", show_alert=True)
    await send_next_profile(call.message, call.from_user.id)


@dp.callback_query(F.data.startswith("report:"))
async def report_profile(call: CallbackQuery):
    target_id = int(call.data.split(":")[1])
    with db() as con:
        con.execute(
            "INSERT INTO reports(reporter_id, reported_id, reason, created_at) VALUES (?, ?, ?, ?)",
            (call.from_user.id, target_id, "Жалоба из анкеты", now_utc().isoformat())
        )
    for admin_id in ADMIN_IDS:
        try:
            await call.bot.send_message(admin_id, f"⚠️ Жалоба: {call.from_user.id} на анкету {target_id}.")
        except Exception:
            pass
    await call.answer("Жалоба отправлена модераторам", show_alert=True)
    await send_next_profile(call.message, call.from_user.id)


@dp.message(F.text == "💞 Мои совпадения")
async def my_matches(message: Message):
    user_id = message.from_user.id
    with db() as con:
        rows = con.execute(
            """SELECT c.id AS chat_id, u.user_id, u.age, u.city, u.about, u.photo_id
               FROM chats c
               JOIN users u ON u.user_id = CASE
                   WHEN c.user1_id=? THEN c.user2_id ELSE c.user1_id END
               WHERE c.is_active=1 AND (c.user1_id=? OR c.user2_id=?)
                 AND u.is_active=1
               ORDER BY c.created_at DESC""",
            (user_id, user_id, user_id)
        ).fetchall()
    if not rows:
        await message.answer("💞 Пока совпадений нет. Продолжай смотреть анкеты и ставить ❤️")
        return
    await message.answer(f"💞 У тебя совпадений: {len(rows)}\nВыбери человека, чтобы открыть переписку:")
    for row in rows:
        caption = f"💞 Взаимная симпатия\nВозраст: {row['age']}\nГород: {row['city']}"
        if row["about"]:
            caption += f"\nО себе: {row['about']}"
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 Начать общение", callback_data=f"chatopen:{row['chat_id']}")],
            [InlineKeyboardButton(text="🗑 Удалить совпадение", callback_data=f"matchdelete:{row['chat_id']}")]
        ])
        await message.answer_photo(row["photo_id"], caption=caption, reply_markup=keyboard)


@dp.callback_query(F.data.startswith("matchdelete:"))
async def confirm_delete_match(call: CallbackQuery):
    try:
        chat_id = int(call.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await call.answer("Некорректный запрос.", show_alert=True)
        return
    with db() as con:
        chat = con.execute(
            "SELECT * FROM chats WHERE id=? AND (user1_id=? OR user2_id=?)",
            (chat_id, call.from_user.id, call.from_user.id)
        ).fetchone()
    if not chat:
        await call.answer("Совпадение уже удалено или недоступно.", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"matchdelete_yes:{chat_id}")],
        [InlineKeyboardButton(text="↩️ Отмена", callback_data="matchdelete_no")]
    ])
    await call.answer()
    await call.message.answer(
        "Удалить это совпадение? Переписка будет закрыта, а совпадение исчезнет из списка у обоих пользователей.",
        reply_markup=keyboard
    )


@dp.callback_query(F.data.startswith("matchdelete_yes:"))
async def delete_match(call: CallbackQuery):
    try:
        chat_id = int(call.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await call.answer("Некорректный запрос.", show_alert=True)
        return
    with db() as con:
        chat = con.execute(
            "SELECT * FROM chats WHERE id=? AND (user1_id=? OR user2_id=?)",
            (chat_id, call.from_user.id, call.from_user.id)
        ).fetchone()
        if not chat:
            await call.answer("Совпадение уже удалено.", show_alert=True)
            return
        partner = chat_partner(chat, call.from_user.id)
        con.execute("DELETE FROM chat_sessions WHERE chat_id=?", (chat_id,))
        con.execute("DELETE FROM chats WHERE id=?", (chat_id,))
        con.execute("DELETE FROM likes WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?)",
                    (call.from_user.id, partner, partner, call.from_user.id))
    await call.answer("Совпадение удалено.", show_alert=True)
    try:
        await call.bot.send_message(
            partner,
            "ℹ️ Собеседник удалил ваше совпадение. Переписка закрыта."
        )
    except Exception:
        logging.exception("Could not notify match deletion")
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.message.answer("🗑 Совпадение удалено. Чтобы посмотреть остальные, открой «💞 Мои совпадения».")


@dp.callback_query(F.data == "matchdelete_no")
async def cancel_delete_match(call: CallbackQuery):
    await call.answer("Удаление отменено.")
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@dp.callback_query(F.data.startswith("chatopen:"))
async def open_chat(call: CallbackQuery):
    chat_id = int(call.data.split(":")[1])
    with db() as con:
        chat = con.execute(
            "SELECT * FROM chats WHERE id=? AND is_active=1 AND (user1_id=? OR user2_id=?)",
            (chat_id, call.from_user.id, call.from_user.id)
        ).fetchone()
    if not chat:
        await call.answer("Диалог недоступен.", show_alert=True)
        return
    with db() as con:
        con.execute(
            "INSERT OR REPLACE INTO chat_sessions(user_id, chat_id) VALUES (?, ?)",
            (call.from_user.id, chat_id)
        )
    await call.answer()
    await call.message.answer(
        "💬 Ты начал(а) общение с этим совпадением. Отправляй сообщения, "
        "фото, видео, голосовые или стикеры — я передам их собеседнику. "
        "Чтобы переключиться на другой диалог, открой «💞 Мои совпадения». "
        "Telegram-профили и username не раскрываются."
    )


@dp.callback_query(F.data.startswith("chatclose:"))
async def close_chat(call: CallbackQuery):
    chat_id = int(call.data.split(":")[1])
    with db() as con:
        chat = con.execute(
            "SELECT * FROM chats WHERE id=? AND (user1_id=? OR user2_id=?)",
            (chat_id, call.from_user.id, call.from_user.id)
        ).fetchone()
        if not chat or not chat["is_active"]:
            await call.answer("Диалог уже закрыт.", show_alert=True)
            return
        con.execute("UPDATE chats SET is_active=0 WHERE id=?", (chat_id,))
        con.execute("DELETE FROM chat_sessions WHERE chat_id=?", (chat_id,))
    partner = chat_partner(chat, call.from_user.id)
    await call.answer("Диалог завершён.")
    await call.message.answer("🛑 Ты завершил(а) общение. Переписка остановлена.")
    try:
        await call.bot.send_message(partner, "🛑 Собеседник завершил общение. Этот диалог закрыт.")
    except Exception:
        logging.exception("Could not notify chat partner")


@dp.callback_query(F.data.startswith("chatreport:"))
async def report_chat(call: CallbackQuery):
    chat_id = int(call.data.split(":")[1])
    with db() as con:
        chat = con.execute(
            "SELECT * FROM chats WHERE id=? AND is_active=1 AND (user1_id=? OR user2_id=?)",
            (chat_id, call.from_user.id, call.from_user.id)
        ).fetchone()
        if not chat:
            await call.answer("Диалог недоступен.", show_alert=True)
            return
        partner = chat_partner(chat, call.from_user.id)
        con.execute(
            "INSERT INTO reports(reporter_id, reported_id, reason, created_at) VALUES (?, ?, ?, ?)",
            (call.from_user.id, partner, f"Жалоба из чата #{chat_id}", now_utc().isoformat())
        )
    for admin_id in ADMIN_IDS:
        try:
            await call.bot.send_message(admin_id, f"⚠️ Жалоба из чата #{chat_id}: {call.from_user.id} на {partner}.")
        except Exception:
            pass
    await call.answer("Жалоба отправлена модераторам.", show_alert=True)


@dp.message(F.text == "👤 Моя анкета")
async def my_profile(message: Message):
    row = get_user(message.from_user.id)
    if not row:
        await message.answer("Анкета не найдена. Нажми /start.")
        return
    await show_profile(message, row, viewer=row, with_actions=False)


@dp.message(F.text == "❤️ Мои симпатии")
async def likes_info(message: Message):
    user = get_user(message.from_user.id)
    with db() as con:
        incoming = con.execute("SELECT COUNT(*) AS n FROM likes WHERE to_id=?", (message.from_user.id,)).fetchone()["n"]
        matches = con.execute("""
            SELECT COUNT(*) AS n FROM likes a
            JOIN likes b ON a.from_id=b.to_id AND a.to_id=b.from_id
            WHERE a.from_id=?
        """, (message.from_user.id,)).fetchone()["n"]
    text = f"❤️ Получено лайков: {incoming}\n💞 Взаимных симпатий: {matches}"
    if is_vip(user):
        with db() as con:
            rows = con.execute("""
                SELECT u.user_id, u.age, u.city, u.photo_id
                FROM likes l JOIN users u ON u.user_id=l.from_id
                WHERE l.to_id=? ORDER BY l.created_at DESC LIMIT 20
            """, (message.from_user.id,)).fetchall()
        await message.answer(text + "\n\n👑 Последние лайки:")
        for row in rows:
            await message.answer_photo(
                row["photo_id"],
                caption=f"❤️ {row['age']} лет, {row['city']}\nID: {row['user_id']}"
            )
    else:
        await message.answer(text + "\n\n👑 VIP позволяет посмотреть, кто поставил лайк.", reply_markup=vip_keyboard())


@dp.message(F.text == "👑 VIP")
async def vip_menu(message: Message):
    user = get_user(message.from_user.id)
    status = "Активна до " + user["vip_until"] if is_vip(user) else "Не активна"
    await message.answer(
        f"👑 <b>Random Love VIP</b>\n\n"
        f"Твой статус: {status}\n\n"
        "Преимущества:\n"
        "❤️ Безлимитные лайки\n"
        "👀 Просмотр тех, кто поставил лайк\n"
        "📍 Поиск поблизости и настройка радиуса\n"
        "✨ Приоритет показа анкеты\n\n"
        "Оплата проходит безопасно через Telegram Stars.",
        reply_markup=vip_keyboard()
    )


@dp.callback_query(F.data.startswith("vipbuy:"))
async def vip_buy(call: CallbackQuery):
    key = call.data.split(":", 1)[1]
    if key not in VIP_PLANS:
        await call.answer("Тариф не найден.", show_alert=True)
        return
    days, stars, title = VIP_PLANS[key]
    await call.bot.send_invoice(
        chat_id=call.from_user.id,
        title=title,
        description=f"Доступ к функциям Random Love VIP на {days} дней.",
        payload=f"randomlove_vip:{days}",
        currency="XTR",
        prices=[LabeledPrice(label=title, amount=stars)],
        provider_token=""
    )
    await call.answer()


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    if not query.invoice_payload.startswith("randomlove_vip:"):
        await query.answer(ok=False, error_message="Неизвестный платёж.")
        return
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def successful_payment(message: Message):
    payment = message.successful_payment
    payload = payment.invoice_payload
    try:
        days = int(payload.split(":", 1)[1])
    except (ValueError, IndexError):
        await message.answer("Платёж получен, но тариф не распознан. Напиши в поддержку.")
        return
    if days not in {7, 30, 90}:
        await message.answer("Неизвестный тариф. Обратись в поддержку.")
        return

    user = get_user(message.from_user.id)
    current_expiry = None
    if user and user["vip_until"]:
        try:
            current_expiry = datetime.fromisoformat(user["vip_until"])
        except ValueError:
            pass
    base = max(current_expiry, now_utc()) if current_expiry else now_utc()
    expiry = base + timedelta(days=days)

    with db() as con:
        con.execute("UPDATE users SET vip_until=? WHERE user_id=?", (expiry.isoformat(), message.from_user.id))
        con.execute("""
            INSERT OR IGNORE INTO payments
            (user_id, telegram_charge_id, plan_days, amount, currency, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            message.from_user.id, payment.telegram_payment_charge_id,
            days, payment.total_amount, payment.currency, now_utc().isoformat()
        ))
    await message.answer(
        f"🎉 Оплата прошла успешно!\n\n"
        f"👑 VIP активирован на {days} дней.\n"
        f"Действует до: {expiry.strftime('%d.%m.%Y %H:%M UTC')}",
        reply_markup=main_keyboard()
    )


@dp.message(F.text == "📍 Радиус поиска")
async def radius_menu(message: Message):
    user = get_user(message.from_user.id)
    if not user:
        await message.answer("Сначала создай анкету через /start.")
        return
    if not is_vip(user):
        await message.answer("👑 Настройка радиуса поиска доступна в VIP.", reply_markup=vip_keyboard())
        return
    await message.answer(
        f"Выбери радиус поиска. Сейчас: {user['search_radius_km']} км.\n"
        "Для поиска по всему региону выбери «Без ограничений».",
        reply_markup=radius_keyboard()
    )


@dp.callback_query(F.data.startswith("radius:"))
async def set_radius(call: CallbackQuery):
    user = get_user(call.from_user.id)
    if not is_vip(user):
        await call.answer("Эта функция доступна в VIP.", show_alert=True)
        return
    radius = int(call.data.split(":")[1])
    if radius not in {0, 5, 10, 25, 50, 100}:
        await call.answer("Недопустимый радиус.", show_alert=True)
        return
    with db() as con:
        con.execute("UPDATE users SET search_radius_km=? WHERE user_id=?", (radius, call.from_user.id))
    await call.answer("Радиус обновлён")
    await call.message.answer("📍 Настройка сохранена.")


@dp.message(F.text == "⚙️ Настройки")
async def settings(message: Message):
    await message.answer(
        "⚙️ <b>Настройки</b>\n\n"
        "/hide — скрыть анкету\n"
        "/show — снова показывать анкету\n"
        "/location — обновить геолокацию\n"
        "/delete — удалить анкету и связанные данные"
    )


@dp.message(Command("location"))
async def update_location_prompt(message: Message):
    await message.answer(
        "Отправь геолокацию кнопкой ниже. Она используется только для поиска поблизости.",
        reply_markup=location_keyboard()
    )


@dp.message(F.location)
async def update_location(message: Message):
    with db() as con:
        con.execute(
            "UPDATE users SET latitude=?, longitude=?, location_shared=1 WHERE user_id=?",
            (message.location.latitude, message.location.longitude, message.from_user.id)
        )
    await message.answer(
        "📍 Геолокация обновлена. Точные координаты другим пользователям не показываются.",
        reply_markup=main_keyboard()
    )


@dp.message(Command("hide"))
async def hide_profile(message: Message):
    with db() as con:
        con.execute("UPDATE users SET is_active=0 WHERE user_id=?", (message.from_user.id,))
    await message.answer("Анкета скрыта.")


@dp.message(Command("show"))
async def show_profile_cmd(message: Message):
    with db() as con:
        con.execute("UPDATE users SET is_active=1 WHERE user_id=?", (message.from_user.id,))
    await message.answer("Анкета снова участвует в поиске ❤️")


@dp.message(Command("delete"))
async def delete_profile(message: Message):
    with db() as con:
        for table, column in [
            ("likes", "from_id"), ("likes", "to_id"),
            ("blocks", "blocker_id"), ("blocks", "blocked_id")
        ]:
            con.execute(f"DELETE FROM {table} WHERE {column}=?", (message.from_user.id,))
        con.execute(
            "DELETE FROM reports WHERE reporter_id=? OR reported_id=?",
            (message.from_user.id, message.from_user.id)
        )
        con.execute("DELETE FROM payments WHERE user_id=?", (message.from_user.id,))
        con.execute("DELETE FROM users WHERE user_id=?", (message.from_user.id,))
    await message.answer("Анкета и связанные с ней данные удалены. Для новой регистрации нажми /start.")


@dp.message(F.text == "🆘 Помощь")
async def help_message(message: Message):
    await message.answer(
        "Random Love — сервис знакомств для взрослых.\n\n"
        "Не отправляй деньги незнакомцам и не делись паролями или кодами. "
        "При подозрительном поведении используй «Пожаловаться» или «Заблокировать».\n"
        "Геолокация отправляется добровольно. Точные координаты не публикуются.\n"
        "Команды: /hide, /show, /location, /delete."
    )


@dp.message(Command("admin"))
async def admin(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("🛠 <b>Random Love — панель администратора</b>\n\nВыбери раздел:", reply_markup=admin_keyboard())


@dp.callback_query(F.data == "adm:stats")
async def admin_stats(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    today = now_utc().date().isoformat()
    with db() as con:
        users = con.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        active = con.execute("SELECT COUNT(*) n FROM users WHERE is_active=1").fetchone()["n"]
        new_today = con.execute("SELECT COUNT(*) n FROM users WHERE substr(created_at,1,10)=?", (today,)).fetchone()["n"]
        reports = con.execute("SELECT COUNT(*) n FROM reports").fetchone()["n"]
        likes = con.execute("SELECT COUNT(*) n FROM likes").fetchone()["n"]
        matches = con.execute("""SELECT COUNT(*) n FROM likes a JOIN likes b
            ON a.from_id=b.to_id AND a.to_id=b.from_id WHERE a.from_id<a.to_id""").fetchone()["n"]
        vip = con.execute("SELECT COUNT(*) n FROM users WHERE vip_until>?", (now_utc().isoformat(),)).fetchone()["n"]
        revenue = con.execute("SELECT COALESCE(SUM(amount),0) n FROM payments").fetchone()["n"]
        payments_today = con.execute("SELECT COUNT(*) n FROM payments WHERE substr(created_at,1,10)=?", (today,)).fetchone()["n"]
        resources = con.execute("SELECT COUNT(*) n FROM subscription_resources").fetchone()["n"]
    await call.message.answer(
        "📊 <b>Статистика Random Love</b>\n\n"
        f"👥 Всего анкет: {users}\n🟢 Активных анкет: {active}\n"
        f"🆕 Регистраций сегодня: {new_today}\n❤️ Лайков: {likes}\n"
        f"💞 Взаимных совпадений: {matches}\n👑 Активных VIP: {vip}\n"
        f"💳 Платежей сегодня: {payments_today}\n💰 Доход: {revenue} ⭐\n"
        f"⚠️ Жалоб: {reports}\n📢 Обязательных подписок: {resources}",
        reply_markup=admin_keyboard()
    )
    await call.answer()


@dp.callback_query(F.data == "adm:addsub")
async def admin_add_subscription_start(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(AdminStates.add_subscription)
    await call.message.answer(
        "➕ <b>Добавление обязательного канала</b>\n\n"
        "Публичный канал: пришли <code>@username</code>\n"
        "Приватный канал: пришли <code>-1001234567890|https://t.me/+invite</code>\n\n"
        "Бот должен быть администратором канала. Для приватного канала "
        "ссылка-приглашение обязательна."
    )
    await call.answer()


@dp.message(AdminStates.add_subscription)
async def admin_add_subscription_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    raw = (message.text or "").strip()
    parts = raw.split("|", 1)
    chat_ref = parts[0].strip()
    invite_url = parts[1].strip() if len(parts) > 1 else ""
    if not chat_ref:
        await message.answer("Укажи @username или ID канала.")
        return
    try:
        chat = await message.bot.get_chat(chat_ref)
        bot_me = await message.bot.me()
        bot_member = await message.bot.get_chat_member(chat.id, bot_me.id)
        if getattr(bot_member, "status", None) not in {"administrator", "creator"}:
            await message.answer("Сначала добавь бота администратором канала.")
            return
        if not invite_url:
            if chat.username:
                invite_url = f"https://t.me/{chat.username}"
            else:
                await message.answer("Для приватного канала добавь ссылку: ID|https://t.me/+...")
                return
        if not invite_url.startswith("https://t.me/"):
            await message.answer("Ссылка должна начинаться с https://t.me/.")
            return
    except Exception as exc:
        logging.exception("Failed to register subscription channel")
        await message.answer(
            "Не удалось получить доступ к каналу. Проверь ID/@username и права бота.\n"
            f"<code>{str(exc)[:200]}</code>"
        )
        return

    with db() as con:
        con.execute("""INSERT INTO subscription_resources(chat_id,title,invite_url,created_at)
            VALUES(?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
            title=excluded.title, invite_url=excluded.invite_url""",
            (str(chat.id), chat.title or chat.username or chat_ref, invite_url, now_utc().isoformat()))
    await state.clear()
    await message.answer("✅ Канал добавлен в обязательную подписку.", reply_markup=admin_keyboard())


@dp.callback_query(F.data == "adm:subs")
async def admin_list_subscriptions(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    with db() as con:
        resources = con.execute("SELECT * FROM subscription_resources ORDER BY id").fetchall()
    if not resources:
        await call.message.answer("Список обязательных подписок пуст.", reply_markup=admin_keyboard())
    else:
        rows = [[InlineKeyboardButton(text=f"❌ Удалить: {r['title'][:35]}", callback_data=f"adm:delsub:{r['id']}")] for r in resources]
        rows.append([InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="adm:back")])
        await call.message.answer(
            "📋 <b>Обязательные каналы</b>\n\n" + "\n".join(f"{i+1}. {r['title']}" for i,r in enumerate(resources)),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@dp.callback_query(F.data.startswith("adm:delsub:"))
async def admin_delete_subscription(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    try:
        resource_id = int(call.data.rsplit(":",1)[1])
    except ValueError:
        await call.answer("Некорректный ID.", show_alert=True)
        return
    with db() as con:
        con.execute("DELETE FROM subscription_resources WHERE id=?", (resource_id,))
    await call.answer("Канал удалён")
    await call.message.answer("✅ Канал удалён из обязательной подписки.", reply_markup=admin_keyboard())


@dp.callback_query(F.data == "adm:back")
async def admin_back(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    await call.message.answer("🛠 <b>Панель администратора</b>", reply_markup=admin_keyboard())
    await call.answer()


@dp.callback_query(F.data == "sub:check")
async def required_subscription_check(call: CallbackQuery):
    missing = await check_required_subscriptions(call.bot, call.from_user.id)
    if missing:
        await call.answer("Ты подписался не на все каналы.", show_alert=True)
        await call.message.answer("🔒 Осталось подписаться на каналы:", reply_markup=subscription_keyboard(missing))
        return
    await call.answer("Подписка подтверждена!")
    await call.message.answer("✅ Подписка подтверждена! Нажми /start, чтобы продолжить.")


@dp.message()
async def relay_chat_message(message: Message):
    # Пересылаем копию только внутри активного взаимного чата.
    # Команды и сервисные сообщения не пересылаются.
    if not message.from_user or message.from_user.is_bot:
        return
    if message.text and message.text.startswith("/"):
        return
    chat = get_active_chat(message.from_user.id)
    if not chat:
        return
    partner = chat_partner(chat, message.from_user.id)
    if is_blocked_between(message.from_user.id, partner):
        await message.answer("Этот диалог недоступен.")
        return
    try:
        await message.bot.copy_message(
            chat_id=partner,
            from_chat_id=message.chat.id,
            message_id=message.message_id
        )
    except Exception:
        logging.exception("Chat message delivery failed")
        await message.answer("Не удалось доставить сообщение. Попробуй ещё раз.")


async def main():
    if not TOKEN:
        raise RuntimeError("Укажи токен бота в переменной окружения BOT_TOKEN.")
    init_db()
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
