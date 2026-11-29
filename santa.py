import asyncio
import html
import os
import random
import sqlite3

from pathlib import Path
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton
)
from aiogram.exceptions import TelegramAPIError


# =====================================================
# 1. НАСТРОЙКИ
# =====================================================

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

if not TOKEN or not ADMIN_ID:
    raise RuntimeError(
        "Ошибка! Проверь BOT_TOKEN и ADMIN_ID в файле .env"
    )

bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# База данных создаётся рядом с bot.py
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "santa.db"

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute("PRAGMA foreign_keys = ON")

# Блокировка операций жеребьёвки
draw_lock = asyncio.Lock()


# =====================================================
# 2. СОЗДАНИЕ БАЗЫ ДАННЫХ
# =====================================================

db.executescript("""
CREATE TABLE IF NOT EXISTS allowed (
    username TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    name TEXT,
    joined INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS wishes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    wish TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fixed_pairs (
    giver INTEGER PRIMARY KEY,
    receiver INTEGER UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS assignments (
    giver INTEGER PRIMARY KEY,
    receiver INTEGER UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS last_messages (
    chat_id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL
);
""")

db.commit()


# =====================================================
# 3. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# =====================================================

def is_admin(user_id):
    return user_id == ADMIN_ID


def is_allowed(username):
    if not username:
        return False

    username = username.lower().lstrip("@")

    result = db.execute(
        "SELECT 1 FROM allowed WHERE username=?",
        (username,)
    ).fetchone()

    return result is not None


def get_user(user_id):
    return db.execute(
        "SELECT * FROM users WHERE user_id=?",
        (user_id,)
    ).fetchone()


def has_assignments():
    return db.execute(
        "SELECT COUNT(*) FROM assignments"
    ).fetchone()[0] > 0


def clean_username(username):
    return username.strip().lstrip("@").lower()


async def check_access(callback):
    if is_admin(callback.from_user.id):
        return True

    if not is_allowed(callback.from_user.username):
        await callback.answer(
            "⛔ У тебя нет доступа к мероприятию.",
            show_alert=True
        )
        return False

    return True


# =====================================================
# 4. УДАЛЕНИЕ ПРЕДЫДУЩИХ СООБЩЕНИЙ БОТА
# =====================================================

async def send_clean(chat_id, text, keyboard=None):
    """
    Удаляет предыдущее служебное сообщение бота
    и отправляет новое.

    Результаты жеребьёвки отправляются отдельно,
    поэтому эта функция их не удаляет.
    """

    old = db.execute(
        "SELECT message_id FROM last_messages WHERE chat_id=?",
        (chat_id,)
    ).fetchone()

    if old:
        try:
            await bot.delete_message(
                chat_id=chat_id,
                message_id=old["message_id"]
            )
        except TelegramAPIError:
            pass

    msg = await bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML
    )

    db.execute("""
        INSERT OR REPLACE INTO last_messages(chat_id, message_id)
        VALUES (?, ?)
    """, (chat_id, msg.message_id))

    db.commit()

    return msg


# =====================================================
# 5. КЛАВИАТУРЫ
# =====================================================

def main_menu():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎁 Добавить подарок",
                    callback_data="add_wish"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📋 Мой вишлист",
                    callback_data="my_wishes"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎄 Участвовать",
                    callback_data="join"
                )
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Изменить имя",
                    callback_data="change_name"
                )
            ]
        ]
    )


def admin_menu():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="👥 Все участники",
                    callback_data="participants"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎁 Все вишлисты",
                    callback_data="all_wishes"
                )
            ],
            [
                InlineKeyboardButton(
                    text="➕ Добавить доступ",
                    callback_data="admin_allow"
                )
            ],
            [
                InlineKeyboardButton(
                    text="➖ Удалить доступ",
                    callback_data="admin_remove"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔗 Закрепить пару вручную",
                    callback_data="admin_pair"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎲 Распределить участников",
                    callback_data="admin_draw"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📊 Посмотреть результаты",
                    callback_data="admin_results"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📨 Повторить рассылку",
                    callback_data="admin_notify"
                )
            ]
        ]
    )


def confirm_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Да, распределить",
                    callback_data="confirm_draw"
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data="cancel_draw"
                )
            ]
        ]
    )


def back_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⬅️ Главное меню",
                    callback_data="back_menu"
                )
            ]
        ]
    )


# =====================================================
# 6. СОСТОЯНИЯ
# =====================================================

class UserStates(StatesGroup):
    name = State()
    wish = State()


class AdminStates(StatesGroup):
    allow = State()
    remove = State()
    pair = State()


# =====================================================
# 7. ОТМЕНА ВВОДА
# =====================================================

@dp.message(Command("cancel"))
async def cancel_command(message: Message, state: FSMContext):

    await state.clear()

    if is_admin(message.from_user.id):
        await send_clean(
            message.chat.id,
            "Действие отменено.",
            admin_menu()
        )
    elif is_allowed(message.from_user.username):
        await send_clean(
            message.chat.id,
            "Действие отменено.",
            main_menu()
        )


# =====================================================
# 8. СТАРТ БОТА
# =====================================================

@dp.message(Command("start"))
async def start(message: Message, state: FSMContext):

    await state.clear()

    uid = message.from_user.id

    # Администратор
    if is_admin(uid):
        await send_clean(
            message.chat.id,
            "🎅 <b>Панель администратора</b>",
            admin_menu()
        )
        return

    username = message.from_user.username

    if not is_allowed(username):
        await send_clean(
            message.chat.id,
            "⛔ <b>Доступ запрещён.</b>\n\n"
            "Твоего Telegram username нет "
            "в списке разрешённых пользователей."
        )
        return

    db.execute("""
        INSERT INTO users(user_id, username)
        VALUES (?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET username=excluded.username
    """, (uid, username.lower()))

    db.commit()

    user = get_user(uid)

    if user["name"]:
        await send_clean(
            message.chat.id,
            f"🎄 Привет, <b>{html.escape(user['name'])}</b>!\n\n"
            "Добро пожаловать в Тайного Санту!",
            main_menu()
        )
    else:
        await send_clean(
            message.chat.id,
            "🎅 Добро пожаловать в Тайного Санту!\n\n"
            "Напиши своё имя и фамилию одним сообщением:"
        )

        await state.set_state(UserStates.name)


# =====================================================
# 9. СОХРАНЕНИЕ ИМЕНИ
# =====================================================

@dp.message(UserStates.name)
async def save_name(message: Message, state: FSMContext):

    if not is_admin(message.from_user.id):
        if not is_allowed(message.from_user.username):
            await state.clear()
            return

    if not message.text:
        await send_clean(
            message.chat.id,
            "Пожалуйста, напиши имя текстом."
        )
        return

    name = message.text.strip()

    if not name or len(name) > 60:
        await send_clean(
            message.chat.id,
            "Имя должно содержать от 1 до 60 символов."
        )
        return

    db.execute("""
        UPDATE users
        SET name=?, username=?
        WHERE user_id=?
    """, (
        name,
        message.from_user.username,
        message.from_user.id
    ))

    db.commit()

    await state.clear()

    await send_clean(
        message.chat.id,
        f"✅ Приятно познакомиться, "
        f"<b>{html.escape(name)}</b>!\n\n"
        "Теперь можешь заполнить свой вишлист.",
        main_menu()
    )


# =====================================================
# 10. ИЗМЕНЕНИЕ ИМЕНИ
# =====================================================

@dp.callback_query(F.data == "change_name")
async def change_name(callback: CallbackQuery, state: FSMContext):

    if not await check_access(callback):
        return

    await callback.answer()

    if has_assignments():
        await callback.answer(
            "Изменение данных после жеребьёвки закрыто.",
            show_alert=True
        )
        return

    await state.set_state(UserStates.name)

    await send_clean(
        callback.message.chat.id,
        "✏️ Напиши своё новое имя:"
    )


# =====================================================
# 11. ДОБАВЛЕНИЕ ПОДАРКА
# =====================================================

@dp.callback_query(F.data == "add_wish")
async def add_wish(callback: CallbackQuery, state: FSMContext):

    if not await check_access(callback):
        return

    await callback.answer()

    if has_assignments():
        await callback.answer(
            "Вишлисты после жеребьёвки изменять нельзя.",
            show_alert=True
        )
        return

    await state.set_state(UserStates.wish)

    await send_clean(
        callback.message.chat.id,
        "🎁 Напиши подарок, который хочешь получить.\n\n"
        "Можно добавить любое количество подарков.\n\n"
        "Для отмены напиши /cancel."
    )


@dp.message(UserStates.wish)
async def save_wish(message: Message, state: FSMContext):

    if not is_allowed(message.from_user.username):
        await state.clear()
        return

    if has_assignments():
        await state.clear()
        await send_clean(
            message.chat.id,
            "Добавление подарков уже закрыто."
        )
        return

    if not message.text:
        await send_clean(
            message.chat.id,
            "Напиши подарок текстом."
        )
        return

    wish = message.text.strip()

    if not wish or len(wish) > 500:
        await send_clean(
            message.chat.id,
            "Описание должно содержать от 1 до 500 символов."
        )
        return

    db.execute(
        "INSERT INTO wishes(user_id, wish) VALUES (?, ?)",
        (message.from_user.id, wish)
    )

    db.commit()

    await state.clear()

    await send_clean(
        message.chat.id,
        "✅ <b>Подарок добавлен!</b>\n\n"
        "Можешь добавить ещё подарки.",
        main_menu()
    )


# =====================================================
# 12. ПРОСМОТР ВИШЛИСТА
# =====================================================

@dp.callback_query(F.data == "my_wishes")
async def my_wishes(callback: CallbackQuery):

    if not await check_access(callback):
        return

    await callback.answer()

    rows = db.execute(
        "SELECT id, wish FROM wishes WHERE user_id=?",
        (callback.from_user.id,)
    ).fetchall()

    if not rows:
        await send_clean(
            callback.message.chat.id,
            "🎁 Твой вишлист пока пуст.",
            main_menu()
        )
        return

    text = "🎁 <b>ТВОЙ ВИШЛИСТ:</b>\n\n"

    buttons = []

    for index, row in enumerate(rows, 1):

        text += (
            f"{index}. {html.escape(row['wish'])}\n"
        )

        buttons.append([
            InlineKeyboardButton(
                text=f"🗑 Удалить подарок №{index}",
                callback_data=f"delete_wish:{row['id']}"
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            text="⬅️ Главное меню",
            callback_data="back_menu"
        )
    ])

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=buttons
    )

    await send_clean(
        callback.message.chat.id,
        text,
        keyboard
    )


# =====================================================
# 13. УДАЛЕНИЕ ПОДАРКА
# =====================================================

@dp.callback_query(F.data.startswith("delete_wish:"))
async def delete_wish(callback: CallbackQuery):

    if not await check_access(callback):
        return

    if has_assignments():
        await callback.answer(
            "Изменение вишлиста закрыто.",
            show_alert=True
        )
        return

    wish_id = int(callback.data.split(":")[1])

    db.execute(
        "DELETE FROM wishes WHERE id=? AND user_id=?",
        (wish_id, callback.from_user.id)
    )

    db.commit()

    await callback.answer("Подарок удалён!")

    rows = db.execute(
        "SELECT id, wish FROM wishes WHERE user_id=?",
        (callback.from_user.id,)
    ).fetchall()

    if not rows:
        await send_clean(
            callback.message.chat.id,
            "🎁 Твой вишлист теперь пуст.",
            main_menu()
        )
        return

    text = "🎁 <b>ТВОЙ ВИШЛИСТ:</b>\n\n"
    buttons = []

    for index, row in enumerate(rows, 1):

        text += (
            f"{index}. {html.escape(row['wish'])}\n"
        )

        buttons.append([
            InlineKeyboardButton(
                text=f"🗑 Удалить подарок №{index}",
                callback_data=f"delete_wish:{row['id']}"
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            text="⬅️ Главное меню",
            callback_data="back_menu"
        )
    ])

    await send_clean(
        callback.message.chat.id,
        text,
        InlineKeyboardMarkup(inline_keyboard=buttons)
    )


# =====================================================
# 14. РЕГИСТРАЦИЯ НА МЕРОПРИЯТИЕ
# =====================================================

@dp.callback_query(F.data == "join")
async def join_event(callback: CallbackQuery):

    if not await check_access(callback):
        return

    await callback.answer()

    uid = callback.from_user.id

    user = get_user(uid)

    if not user or not user["name"]:
        await send_clean(
            callback.message.chat.id,
            "Сначала укажи своё имя.",
            main_menu()
        )
        return

    if has_assignments():
        await send_clean(
            callback.message.chat.id,
            "Регистрация уже закрыта."
        )
        return

    db.execute(
        "UPDATE users SET joined=1 WHERE user_id=?",
        (uid,)
    )

    db.commit()

    await send_clean(
        callback.message.chat.id,
        "🎄 <b>Ты зарегистрирован!</b>\n\n"
        "Теперь ожидай результаты жеребьёвки.",
        main_menu()
    )


# =====================================================
# 15. АДМИН-ПАНЕЛЬ
# =====================================================

@dp.message(Command("admin"))
async def admin_command(message: Message, state: FSMContext):

    if not is_admin(message.from_user.id):
        return

    await state.clear()

    await send_clean(
        message.chat.id,
        "🎅 <b>ПАНЕЛЬ АДМИНИСТРАТОРА</b>",
        admin_menu()
    )


# =====================================================
# 16. ВСЕ УЧАСТНИКИ
# =====================================================

@dp.callback_query(F.data == "participants")
async def participants(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        return

    await callback.answer()

    rows = db.execute("""
        SELECT name, username, joined
        FROM users
        ORDER BY name
    """).fetchall()

    if not rows:
        text = "Участников пока нет."
    else:
        text = "👥 <b>СПИСОК УЧАСТНИКОВ:</b>\n\n"

        for row in rows:

            name = html.escape(row["name"] or "Без имени")
            username = html.escape(row["username"] or "нет")

            status = (
                "✅ Участвует"
                if row["joined"]
                else "⏳ Не записался"
            )

            text += (
                f"👤 {name}\n"
                f"Username: @{username}\n"
                f"{status}\n\n"
            )

            if len(text) > 3500:
                text += "⚠️ Список обрезан."
                break

    await send_clean(
        callback.message.chat.id,
        text,
        admin_menu()
    )


# =====================================================
# 17. ВСЕ ВИШЛИСТЫ
# =====================================================

@dp.callback_query(F.data == "all_wishes")
async def all_wishes(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        return

    await callback.answer()

    rows = db.execute("""
        SELECT users.name, users.username, wishes.wish
        FROM users
        JOIN wishes ON users.user_id=wishes.user_id
        ORDER BY users.name
    """).fetchall()

    if not rows:
        await send_clean(
            callback.message.chat.id,
            "🎁 Вишлистов пока нет.",
            admin_menu()
        )
        return

    text = "🎁 <b>ВСЕ ВИШЛИСТЫ:</b>\n\n"

    for row in rows:

        name = html.escape(row["name"] or "Без имени")
        username = html.escape(row["username"] or "нет")
        wish = html.escape(row["wish"])

        line = (
            f"👤 <b>{name}</b> (@{username})\n"
            f"🎁 {wish}\n\n"
        )

        if len(text) + len(line) > 3800:
            text += "⚠️ Остальная часть списка не поместилась."
            break

        text += line

    await send_clean(
        callback.message.chat.id,
        text,
        admin_menu()
    )


# =====================================================
# 18. ДОБАВЛЕНИЕ РАЗРЕШЁННОГО ПОЛЬЗОВАТЕЛЯ
# =====================================================

@dp.callback_query(F.data == "admin_allow")
async def admin_allow(callback: CallbackQuery, state: FSMContext):

    if not is_admin(callback.from_user.id):
        return

    await callback.answer()

    await state.set_state(AdminStates.allow)

    await send_clean(
        callback.message.chat.id,
        "➕ <b>ДОБАВЛЕНИЕ ПОЛЬЗОВАТЕЛЯ</b>\n\n"
        "Напиши Telegram username.\n\n"
        "Например: <code>@username</code>\n\n"
        "Для отмены напиши /cancel."
    )


@dp.message(AdminStates.allow)
async def save_allowed(message: Message, state: FSMContext):

    if not is_admin(message.from_user.id):
        await state.clear()
        return

    if not message.text:
        await send_clean(
            message.chat.id,
            "Отправь username текстом."
        )
        return

    username = clean_username(message.text)

    if (
        not username
        or len(username) > 32
        or not username.replace("_", "").isalnum()
    ):
        await send_clean(
            message.chat.id,
            "❌ Некорректный username. Попробуй ещё раз."
        )
        return

    db.execute(
        "INSERT OR IGNORE INTO allowed(username) VALUES (?)",
        (username,)
    )

    db.commit()

    await state.clear()

    await send_clean(
        message.chat.id,
        f"✅ @{html.escape(username)} добавлен в список доступа.",
        admin_menu()
    )


# =====================================================
# 19. УДАЛЕНИЕ РАЗРЕШЁННОГО ПОЛЬЗОВАТЕЛЯ
# =====================================================

@dp.callback_query(F.data == "admin_remove")
async def admin_remove(callback: CallbackQuery, state: FSMContext):

    if not is_admin(callback.from_user.id):
        return

    await callback.answer()

    await state.set_state(AdminStates.remove)

    await send_clean(
        callback.message.chat.id,
        "➖ Напиши username пользователя, которого нужно удалить.\n\n"
        "Например: <code>@username</code>"
    )


@dp.message(AdminStates.remove)
async def remove_allowed(message: Message, state: FSMContext):

    if not is_admin(message.from_user.id):
        await state.clear()
        return

    if not message.text:
        await send_clean(
            message.chat.id,
            "Отправь username текстом."
        )
        return

    username = clean_username(message.text)

    db.execute(
        "DELETE FROM allowed WHERE username=?",
        (username,)
    )

    db.commit()

    await state.clear()

    await send_clean(
        message.chat.id,
        f"✅ @{html.escape(username)} удалён из списка доступа.",
        admin_menu()
    )


# =====================================================
# 20. РУЧНОЕ ЗАКРЕПЛЕНИЕ ПАР
# =====================================================

@dp.callback_query(F.data == "admin_pair")
async def admin_pair(callback: CallbackQuery, state: FSMContext):

    if not is_admin(callback.from_user.id):
        return

    await callback.answer()

    if has_assignments():
        await send_clean(
            callback.message.chat.id,
            "Распределение уже проведено. Изменять пары нельзя.",
            admin_menu()
        )
        return

    await state.set_state(AdminStates.pair)

    await send_clean(
        callback.message.chat.id,
        "🔗 <b>ЗАКРЕПЛЕНИЕ ПАРЫ</b>\n\n"
        "Напиши два Telegram username:\n\n"
        "<code>@daritel @poluchatel</code>\n\n"
        "Например:\n"
        "<code>@anna @max</code>\n\n"
        "Анна будет дарить Максиму.\n\n"
        "Оба пользователя должны быть зарегистрированы на мероприятие.\n\n"
        "Для отмены напиши /cancel."
    )


@dp.message(AdminStates.pair)
async def save_pair(message: Message, state: FSMContext):

    if not is_admin(message.from_user.id):
        await state.clear()
        return

    if has_assignments():
        await state.clear()
        await send_clean(
            message.chat.id,
            "Жеребьёвка уже проведена."
        )
        return

    if not message.text:
        await send_clean(
            message.chat.id,
            "Напиши два username."
        )
        return

    parts = message.text.split()

    if len(parts) != 2:
        await send_clean(
            message.chat.id,
            "Неверный формат.\nПример: @anna @max"
        )
        return

    giver_name = clean_username(parts[0])
    receiver_name = clean_username(parts[1])

    giver = db.execute(
        "SELECT user_id FROM users WHERE lower(username)=?",
        (giver_name,)
    ).fetchone()

    receiver = db.execute(
        "SELECT user_id FROM users WHERE lower(username)=?",
        (receiver_name,)
    ).fetchone()

    if not giver or not receiver:
        await send_clean(
            message.chat.id,
            "❌ Один или оба пользователя ещё не запустили бота."
        )
        return

    giver_id = giver["user_id"]
    receiver_id = receiver["user_id"]

    if giver_id == receiver_id:
        await send_clean(
            message.chat.id,
            "Нельзя назначить человека самому себе."
        )
        return

    giver_user = get_user(giver_id)
    receiver_user = get_user(receiver_id)

    if not giver_user["joined"] or not receiver_user["joined"]:
        await send_clean(
            message.chat.id,
            "Оба человека должны нажать «Участвовать»."
        )
        return

    used = db.execute(
        """
        SELECT giver FROM fixed_pairs
        WHERE receiver=? AND giver!=?
        """,
        (receiver_id, giver_id)
    ).fetchone()

    if used:
        await state.clear()
        await send_clean(
            message.chat.id,
            "❌ Этот получатель уже закреплён за другим дарителем.",
            admin_menu()
        )
        return

    db.execute(
        """
        INSERT OR REPLACE INTO fixed_pairs(giver, receiver)
        VALUES (?, ?)
        """,
        (giver_id, receiver_id)
    )

    db.commit()

    await state.clear()

    await send_clean(
        message.chat.id,
        "✅ <b>Пара закреплена!</b>\n\n"
        f"@{html.escape(giver_name)} → "
        f"@{html.escape(receiver_name)}",
        admin_menu()
    )


# =====================================================
# 21. СЛУЧАЙНОЕ РАСПРЕДЕЛЕНИЕ
# =====================================================

def make_assignments():

    users = db.execute(
        "SELECT user_id FROM users WHERE joined=1"
    ).fetchall()

    ids = [row["user_id"] for row in users]

    if len(ids) < 2:
        raise ValueError(
            "Для жеребьёвки нужно минимум два участника."
        )

    fixed_rows = db.execute(
        "SELECT giver, receiver FROM fixed_pairs"
    ).fetchall()

    fixed = {
        row["giver"]: row["receiver"]
        for row in fixed_rows
    }

    # Проверяем ручные пары.
    for giver, receiver in fixed.items():

        if giver not in ids or receiver not in ids:
            raise ValueError(
                "В ручных парах есть неучаствующий человек."
            )

        if giver == receiver:
            raise ValueError(
                "Нельзя назначить человека самому себе."
            )

    if len(set(fixed.values())) != len(fixed):
        raise ValueError(
            "Один получатель закреплён за несколькими дарителями."
        )

    remaining_givers = [
        uid for uid in ids if uid not in fixed
    ]

    used_receivers = set(fixed.values())

    remaining_receivers = [
        uid for uid in ids if uid not in used_receivers
    ]

    random.shuffle(remaining_givers)

    # Строим граф допустимых назначений.
    graph = {}

    for giver in remaining_givers:

        choices = [
            receiver
            for receiver in remaining_receivers
            if receiver != giver
        ]

        random.shuffle(choices)
        graph[giver] = choices

    # Алгоритм поиска максимального паросочетания.
    matched = {}

    def find_match(giver, visited):

        for receiver in graph[giver]:

            if receiver in visited:
                continue

            visited.add(receiver)

            if (
                receiver not in matched
                or find_match(matched[receiver], visited)
            ):
                matched[receiver] = giver
                return True

        return False

    for giver in remaining_givers:

        if not find_match(giver, set()):
            raise ValueError(
                "Невозможно распределить оставшихся участников.\n"
                "Измени закреплённые пары."
            )

    result = dict(fixed)

    for receiver, giver in matched.items():
        result[giver] = receiver

    if len(result) != len(ids):
        raise ValueError("Не удалось распределить всех участников.")

    # Сохраняем распределение.
    db.execute("DELETE FROM assignments")

    for giver, receiver in result.items():

        db.execute(
            """
            INSERT INTO assignments(giver, receiver)
            VALUES (?, ?)
            """,
            (giver, receiver)
        )

    db.commit()

    return result


# =====================================================
# 22. КНОПКА РАСПРЕДЕЛЕНИЯ
# =====================================================

@dp.callback_query(F.data == "admin_draw")
async def admin_draw(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        return

    await callback.answer()

    if has_assignments():
        await send_clean(
            callback.message.chat.id,
            "⚠️ Жеребьёвка уже была проведена.\n\n"
            "Повторное распределение заблокировано.",
            admin_menu()
        )
        return

    await send_clean(
        callback.message.chat.id,
        "🎲 <b>ПОДТВЕРЖДЕНИЕ ЖЕРЕБЬЁВКИ</b>\n\n"
        "После подтверждения:\n\n"
        "• Ручные пары останутся закреплёнными.\n"
        "• Остальные участники распределятся случайно.\n"
        "• Каждый получит одного получателя.\n"
        "• Никто не получит самого себя.\n"
        "• Результаты сохранятся в базе данных.\n\n"
        "Начинаем распределение?",
        confirm_keyboard()
    )


@dp.callback_query(F.data == "cancel_draw")
async def cancel_draw(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        return

    await callback.answer("Отменено.")

    await send_clean(
        callback.message.chat.id,
        "❌ Жеребьёвка отменена.",
        admin_menu()
    )


# =====================================================
# 23. ОТПРАВКА РЕЗУЛЬТАТОВ
# =====================================================

async def send_results():

    rows = db.execute("""
        SELECT
            a.giver,
            a.receiver,
            receiver.name AS receiver_name
        FROM assignments a
        JOIN users receiver
        ON receiver.user_id=a.receiver
    """).fetchall()

    sent = 0
    failed = []

    for row in rows:

        giver = row["giver"]
        receiver = row["receiver"]

        receiver_name = (
            row["receiver_name"] or "Без имени"
        )

        wishes = db.execute(
            "SELECT wish FROM wishes WHERE user_id=?",
            (receiver,)
        ).fetchall()

        if wishes:

            wishlist = "\n".join(
                f"• {html.escape(w['wish'])}"
                for w in wishes
            )

        else:
            wishlist = (
                "Получатель пока не добавил подарки."
            )

        text = (
            "🎅 <b>ТЫ — ТАЙНЫЙ САНТА!</b>\n\n"
            f"Тебе выпал человек: "
            f"<b>{html.escape(receiver_name)}</b>\n\n"
            f"🎁 <b>Его вишлист:</b>\n"
            f"{wishlist}\n\n"
            "🤫 Сохраняй секрет!\n"
            "Готовь подарок и не раскрывай свою личность!"
        )

        try:
            # ВАЖНО: результат не записывается в last_messages.
            # Поэтому обычное меню не удалит его.
            await bot.send_message(
                chat_id=giver,
                text=text,
                parse_mode=ParseMode.HTML
            )

            sent += 1

        except TelegramAPIError:
            failed.append(giver)

        await asyncio.sleep(0.05)

    return sent, failed, len(rows)


# =====================================================
# 24. ПОДТВЕРЖДЕНИЕ ЖЕРЕБЬЁВКИ
# =====================================================

@dp.callback_query(F.data == "confirm_draw")
async def confirm_draw(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        return

    await callback.answer()

    async with draw_lock:

        if has_assignments():
            await send_clean(
                callback.message.chat.id,
                "Жеребьёвка уже была проведена.",
                admin_menu()
            )
            return

        try:
            result = make_assignments()

        except ValueError as error:

            await send_clean(
                callback.message.chat.id,
                f"❌ {html.escape(str(error))}",
                admin_menu()
            )
            return

        await send_clean(
            callback.message.chat.id,
            "🎲 <b>РАСПРЕДЕЛЕНИЕ ГОТОВО!</b>\n\n"
            f"Количество участников: {len(result)}\n\n"
            "Начинаю отправлять результаты...",
            admin_menu()
        )

        sent, failed, total = await send_results()

        report = (
            "🎄 <b>ЖЕРЕБЬЁВКА ЗАВЕРШЕНА!</b>\n\n"
            f"Всего участников: {total}\n"
            f"Уведомлений отправлено: {sent}\n"
            f"Не удалось отправить: {len(failed)}"
        )

        if failed:
            report += (
                "\n\n⚠️ Не доставлено пользователям с ID:\n"
                + ", ".join(map(str, failed))
            )

        await send_clean(
            callback.message.chat.id,
            report,
            admin_menu()
        )


# =====================================================
# 25. ПРОСМОТР РЕЗУЛЬТАТОВ
# =====================================================

@dp.callback_query(F.data == "admin_results")
async def admin_results(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        return

    await callback.answer()

    rows = db.execute("""
        SELECT
            giver.name AS giver_name,
            giver.username AS giver_username,
            receiver.name AS receiver_name,
            receiver.username AS receiver_username
        FROM assignments a
        JOIN users giver
        ON giver.user_id=a.giver
        JOIN users receiver
        ON receiver.user_id=a.receiver
        ORDER BY giver.name
    """).fetchall()

    if not rows:
        await send_clean(
            callback.message.chat.id,
            "Распределение ещё не проводилось.",
            admin_menu()
        )
        return

    text = "📊 <b>РЕЗУЛЬТАТЫ ЖЕРЕБЬЁВКИ</b>\n\n"

    for row in rows:

        giver = html.escape(row["giver_name"] or "Без имени")
        receiver = html.escape(row["receiver_name"] or "Без имени")

        giver_username = html.escape(
            row["giver_username"] or "нет"
        )

        receiver_username = html.escape(
            row["receiver_username"] or "нет"
        )

        line = (
            f"🎁 <b>{giver}</b> (@{giver_username})\n"
            f"⬇️ дарит\n"
            f"👤 <b>{receiver}</b> (@{receiver_username})\n\n"
        )

        if len(text) + len(line) > 3800:
            text += "⚠️ Остальные результаты не поместились."
            break

        text += line

    await send_clean(
        callback.message.chat.id,
        text,
        admin_menu()
    )


# =====================================================
# 26. ПОВТОРНАЯ РАССЫЛКА
# =====================================================

@dp.callback_query(F.data == "admin_notify")
async def admin_notify(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        return

    await callback.answer()

    if not has_assignments():
        await send_clean(
            callback.message.chat.id,
            "Сначала проведи жеребьёвку.",
            admin_menu()
        )
        return

    sent, failed, total = await send_results()

    text = (
        "📨 <b>ПОВТОРНАЯ РАССЫЛКА ЗАВЕРШЕНА!</b>\n\n"
        f"Всего участников: {total}\n"
        f"Отправлено: {sent}\n"
        f"Не доставлено: {len(failed)}"
    )

    if failed:
        text += (
            "\n\nПроблемные ID:\n"
            + ", ".join(map(str, failed))
        )

    await send_clean(
        callback.message.chat.id,
        text,
        admin_menu()
    )


# =====================================================
# 27. ВОЗВРАТ В ГЛАВНОЕ МЕНЮ
# =====================================================

@dp.callback_query(F.data == "back_menu")
async def back_menu(callback: CallbackQuery):

    if not await check_access(callback):
        return

    await callback.answer()

    await send_clean(
        callback.message.chat.id,
        "🎄 <b>ГЛАВНОЕ МЕНЮ</b>",
        main_menu()
    )


# =====================================================
# 28. ЗАПУСК
# =====================================================

async def main():

    print("================================")
    print("🎅 SECRET SANTA BOT")
    print("Бот успешно запущен!")
    print(f"База данных: {DB_PATH}")
    print("================================")

    try:
        await dp.start_polling(bot)

    finally:
        await bot.session.close()
        db.close()


if __name__ == "__main__":
    asyncio.run(main())