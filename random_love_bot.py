import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "random_love.db")
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

logging.basicConfig(level=logging.INFO)
dp = Dispatcher()


class Registration(StatesGroup):
    age = State()
    gender = State()
    looking_for = State()
    city = State()
    about = State()
    photo = State()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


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
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER NOT NULL,
            reported_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")


def main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎲 Смотреть анкеты")],
            [KeyboardButton(text="👤 Моя анкета"), KeyboardButton(text="❤️ Мои симпатии")],
            [KeyboardButton(text="⚙️ Настройки"), KeyboardButton(text="🆘 Помощь")]
        ],
        resize_keyboard=True
    )


def gender_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Мужчина", callback_data="gender:Мужчина"),
        InlineKeyboardButton(text="Девушка", callback_data="gender:Девушка")
    ]])


def looking_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Мужчин", callback_data="looking:Мужчина"),
        InlineKeyboardButton(text="Девушек", callback_data="looking:Девушка")
    ], [
        InlineKeyboardButton(text="Всех", callback_data="looking:Все")
    ]])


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
        row = con.execute(
            "SELECT 1 FROM blocks WHERE (blocker_id=? AND blocked_id=?) OR (blocker_id=? AND blocked_id=?)",
            (a, b, b, a)
        ).fetchone()
        return row is not None


async def show_profile(message_or_call, row, with_actions=True):
    caption = (
        f"❤️ <b>Анкета</b>\n\n"
        f"Возраст: {row['age']}\n"
        f"Город: {row['city']}\n"
        f"О себе: {row['about']}"
    )
    markup = profile_actions(row["user_id"]) if with_actions else None
    if isinstance(message_or_call, Message):
        await message_or_call.answer_photo(row["photo_id"], caption=caption, reply_markup=markup)
    else:
        await message_or_call.message.answer_photo(row["photo_id"], caption=caption, reply_markup=markup)


async def send_next_profile(message: Message, user_id: int):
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
            ORDER BY RANDOM()
            LIMIT 30
        """, (
            user_id, me["looking_for"], me["looking_for"],
            me["gender"], user_id, user_id, user_id
        )).fetchall()

    for candidate in candidates:
        if not is_blocked_between(user_id, candidate["user_id"]):
            await show_profile(message, candidate)
            return
    await message.answer("Пока подходящих анкет нет. Загляни чуть позже ❤️")


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    user = get_user(message.from_user.id)
    if user:
        await message.answer(
            "С возвращением в <b>Random Love</b> ❤️\nВыбирай, что будем делать:",
            reply_markup=main_keyboard()
        )
        return
    await message.answer(
        "Добро пожаловать в <b>Random Love</b> ❤️\n\n"
        "Здесь совершеннолетние люди могут знакомиться и находить новые отношения.\n\n"
        "Продолжая, ты подтверждаешь, что тебе исполнилось 18 лет, "
        "соглашаешься с правилами сервиса и понимаешь, что анкета будет видна другим пользователям.\n\n"
        "Для начала укажи свой возраст (18–99):"
    )
    await state.set_state(Registration.age)


@dp.message(Registration.age)
async def reg_age(message: Message, state: FSMContext):
    try:
        age = int(message.text.strip())
    except (ValueError, AttributeError):
        await message.answer("Введи возраст числом от 18 до 99.")
        return
    if not 18 <= age <= 99:
        await message.answer("Random Love доступен только с 18 лет. Укажи возраст от 18 до 99.")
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
    await message.answer("Расскажи немного о себе (до 500 символов).")
    await state.set_state(Registration.about)


@dp.message(Registration.about)
async def reg_about(message: Message, state: FSMContext):
    about = (message.text or "").strip()
    if not 5 <= len(about) <= 500:
        await message.answer("Напиши о себе от 5 до 500 символов.")
        return
    await state.update_data(about=about)
    await message.answer("Теперь отправь одну фотографию для анкеты.")
    await state.set_state(Registration.photo)


@dp.message(Registration.photo, F.photo)
async def reg_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    photo_id = message.photo[-1].file_id
    with db() as con:
        con.execute("""
            INSERT OR REPLACE INTO users
            (user_id, age, gender, looking_for, city, about, photo_id, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
        """, (
            message.from_user.id, data["age"], data["gender"],
            data["looking_for"], data["city"], data["about"],
            photo_id, datetime.now(timezone.utc).isoformat()
        ))
    await state.clear()
    await message.answer(
        "Готово! Твоя анкета создана ❤️\n\n"
        "Теперь можно смотреть анкеты и ставить лайки.",
        reply_markup=main_keyboard()
    )


@dp.message(Registration.photo)
async def reg_photo_invalid(message: Message):
    await message.answer("Пожалуйста, отправь именно фотографию.")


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
    if target_id == me_id or not get_user(target_id):
        await call.answer("Анкета больше недоступна.", show_alert=True)
        return
    if is_blocked_between(me_id, target_id):
        await call.answer("Эта анкета недоступна.", show_alert=True)
        return

    now = datetime.now(timezone.utc).isoformat()
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO likes(from_id, to_id, created_at) VALUES (?, ?, ?)",
            (me_id, target_id, now)
        )
        mutual = con.execute(
            "SELECT 1 FROM likes WHERE from_id=? AND to_id=?",
            (target_id, me_id)
        ).fetchone() is not None

    await call.answer("Лайк отправлен ❤️")
    if mutual:
        await call.message.answer("💞 У вас взаимная симпатия! Можно написать друг другу:")
        try:
            await call.bot.send_message(
                target_id,
                f"💞 У тебя взаимная симпатия с пользователем: "
                f"<a href='tg://user?id={me_id}'>открыть профиль в Telegram</a>"
            )
            await call.bot.send_message(
                me_id,
                f"💞 У тебя взаимная симпатия с пользователем: "
                f"<a href='tg://user?id={target_id}'>открыть профиль в Telegram</a>"
            )
        except Exception:
            logging.exception("Could not notify about a match")
    else:
        try:
            await call.bot.send_message(target_id, "❤️ Кто-то поставил тебе лайк! Взаимная симпатия откроет знакомство.")
        except Exception:
            pass
    await send_next_profile(call.message, me_id)


@dp.callback_query(F.data.startswith("block:"))
async def block_profile(call: CallbackQuery):
    target_id = int(call.data.split(":")[1])
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO blocks(blocker_id, blocked_id, created_at) VALUES (?, ?, ?)",
            (call.from_user.id, target_id, datetime.now(timezone.utc).isoformat())
        )
    await call.answer("Пользователь заблокирован", show_alert=True)
    await send_next_profile(call.message, call.from_user.id)


@dp.callback_query(F.data.startswith("report:"))
async def report_profile(call: CallbackQuery):
    target_id = int(call.data.split(":")[1])
    with db() as con:
        con.execute(
            "INSERT INTO reports(reporter_id, reported_id, reason, created_at) VALUES (?, ?, ?, ?)",
            (call.from_user.id, target_id, "Жалоба из анкеты", datetime.now(timezone.utc).isoformat())
        )
    for admin_id in ADMIN_IDS:
        try:
            await call.bot.send_message(
                admin_id,
                f"⚠️ Жалоба: пользователь {call.from_user.id} пожаловался на анкету {target_id}."
            )
        except Exception:
            pass
    await call.answer("Жалоба отправлена модераторам", show_alert=True)
    await send_next_profile(call.message, call.from_user.id)


@dp.message(F.text == "👤 Моя анкета")
async def my_profile(message: Message):
    row = get_user(message.from_user.id)
    if not row:
        await message.answer("Анкета не найдена. Нажми /start.")
        return
    await show_profile(message, row, with_actions=False)


@dp.message(F.text == "❤️ Мои симпатии")
async def likes_info(message: Message):
    with db() as con:
        incoming = con.execute(
            "SELECT COUNT(*) AS n FROM likes WHERE to_id=?", (message.from_user.id,)
        ).fetchone()["n"]
        matches = con.execute("""
            SELECT COUNT(*) AS n FROM likes a
            JOIN likes b ON a.from_id=b.to_id AND a.to_id=b.from_id
            WHERE a.from_id=?
        """, (message.from_user.id,)).fetchone()["n"]
    await message.answer(
        f"❤️ Получено лайков: {incoming}\n"
        f"💞 Взаимных симпатий: {matches}\n\n"
        "Просмотревшие тебя пользователи будут доступны в VIP-версии."
    )


@dp.message(F.text == "⚙️ Настройки")
async def settings(message: Message):
    await message.answer(
        "⚙️ <b>Настройки</b>\n\n"
        "Чтобы временно скрыть анкету, напиши /hide.\n"
        "Чтобы снова показывать анкету, напиши /show.\n"
        "Чтобы удалить анкету и связанные данные, напиши /delete."
    )


@dp.message(Command("hide"))
async def hide_profile(message: Message):
    with db() as con:
        con.execute("UPDATE users SET is_active=0 WHERE user_id=?", (message.from_user.id,))
    await message.answer("Анкета скрыта. Другие пользователи не будут её видеть.")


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
        con.execute("DELETE FROM reports WHERE reporter_id=? OR reported_id=?", (message.from_user.id, message.from_user.id))
        con.execute("DELETE FROM users WHERE user_id=?", (message.from_user.id,))
    await message.answer("Анкета и связанные с ней данные удалены. Для новой регистрации нажми /start.")


@dp.message(F.text == "🆘 Помощь")
async def help_message(message: Message):
    await message.answer(
        "Random Love — сервис знакомств для взрослых.\n\n"
        "Не отправляй деньги незнакомцам и не делись паролями или кодами.\n"
        "При подозрительном поведении используй «Пожаловаться» или «Заблокировать».\n"
        "Команды: /hide, /show, /delete."
    )


@dp.message(Command("admin"))
async def admin(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    with db() as con:
        users = con.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        active = con.execute("SELECT COUNT(*) AS n FROM users WHERE is_active=1").fetchone()["n"]
        reports = con.execute("SELECT COUNT(*) AS n FROM reports").fetchone()["n"]
        likes = con.execute("SELECT COUNT(*) AS n FROM likes").fetchone()["n"]
    await message.answer(
        "🛠 <b>Random Love — статистика</b>\n\n"
        f"Всего анкет: {users}\nАктивных анкет: {active}\n"
        f"Лайков: {likes}\nЖалоб: {reports}"
    )


async def main():
    if not TOKEN:
        raise RuntimeError("Укажи токен бота в переменной окружения BOT_TOKEN.")
    init_db()
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
