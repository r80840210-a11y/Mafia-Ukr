
import asyncio
import os
import random
import logging
from collections import Counter

import aiosqlite
from aiohttp import web

from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import Command
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.exceptions import TelegramForbiddenError
from aiogram.fsm.storage.memory import MemoryStorage


# ================= CONFIG =================

BOT_TOKEN = os.getenv("BOT_TOKEN", "9042290855:AAFNhAG73bPPF85b3nU26NTO7gIa-LCRcEg")

OWNER_ID = 6624873620
ADMIN_USERNAME = "v1nk_molik"

DB_PATH = "mafia.db"
PORT = int(os.getenv("PORT", "8080"))

MIN_PLAYERS = 4

WIN_REWARD = 100
LOSE_REWARD = 25

JOIN_TIMEOUT = 60
DISCUSSION_TIMEOUT = 60

SHOP = {
    "armor": {
        "name": "🛡️ Бронежилет",
        "price": 150,
    },
    "documents": {
        "name": "🎭 Фальшиві документи",
        "price": 120,
    },
    "priority": {
        "name": "🎟️ Пріоритет ролі",
        "price": 200,
    },
    "vip": {
        "name": "👑 VIP",
        "price": 300,
    },
}

logging.basicConfig(level=logging.INFO)

router = Router()

# ================= GAME STATE =================

games = {}

# ================= DATABASE =================


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:

        await db.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            balance INTEGER DEFAULT 0,
            games INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0
        )
        """)

        await db.execute("""
        CREATE TABLE IF NOT EXISTS inventory (
            user_id INTEGER,
            item TEXT,
            amount INTEGER DEFAULT 0,
            PRIMARY KEY(user_id,item)
        )
        """)

        await db.execute("""
        CREATE TABLE IF NOT EXISTS admins (
            user_id INTEGER PRIMARY KEY
        )
        """)

        await db.execute("""
        CREATE TABLE IF NOT EXISTS game_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER,
            winner TEXT,
            players INTEGER
        )
        """)

        await db.commit()


async def register_user(user):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        INSERT INTO users(user_id,username)
        VALUES(?,?)
        ON CONFLICT(user_id)
        DO UPDATE SET username=excluded.username
        """, (user.id, user.username))

        await db.commit()


async def get_balance(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT balance FROM users WHERE user_id=?",
            (user_id,)
        )
        row = await cur.fetchone()
        return row[0] if row else 0


async def add_coins(user_id, amount):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET balance=balance+? WHERE user_id=?",
            (amount, user_id)
        )
        await db.commit()


async def get_item(user_id, item):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT amount FROM inventory WHERE user_id=? AND item=?",
            (user_id, item)
        )
        row = await cur.fetchone()
        return row[0] if row else 0


async def add_item(user_id, item, amount=1):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        INSERT INTO inventory(user_id,item,amount)
        VALUES(?,?,?)
        ON CONFLICT(user_id,item)
        DO UPDATE SET amount=amount+excluded.amount
        """, (user_id, item, amount))
        await db.commit()


async def consume_item(user_id, item):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT amount FROM inventory WHERE user_id=? AND item=?",
            (user_id, item)
        )

        row = await cur.fetchone()

        if not row or row[0] <= 0:
            return False

        await db.execute(
            "UPDATE inventory SET amount=amount-1 "
            "WHERE user_id=? AND item=?",
            (user_id, item)
        )

        await db.commit()
        return True


# ================= HELPERS =================


def button(text, data):
    return InlineKeyboardButton(
        text=text,
        callback_data=data
    )


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def is_admin(user_id):
    if user_id == OWNER_ID:
        return True

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT 1 FROM admins WHERE user_id=?",
            (user_id,)
        )
        return await cur.fetchone() is not None


# ================= START =================


@router.message(Command("start"))
async def start(message: Message):
    await register_user(message.from_user)

    await message.answer(
        "🎭 Вітаю у Mafia Bot!\n\n"
        "/profile — профіль\n"
        "/shop — магазин\n"
        "/donate — підтримка\n"
        "У групі використай /game."
    )


# ================= PROFILE =================


@router.message(Command("profile"))
async def profile(message: Message):
    await register_user(message.from_user)

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT balance,games,wins FROM users WHERE user_id=?",
            (message.from_user.id,)
        )
        row = await cur.fetchone()

        cur = await db.execute(
            "SELECT item,amount FROM inventory WHERE user_id=?",
            (message.from_user.id,)
        )
        items = await cur.fetchall()

    inventory_text = "\n".join(
        f"{SHOP.get(item, {}).get('name', item)}: {amount}"
        for item, amount in items if amount > 0
    ) or "Немає предметів"

    await message.answer(
        f"👤 Профіль\n\n"
        f"ID: {message.from_user.id}\n"
        f"Баланс: {row[0]} 🪙\n"
        f"Ігор: {row[1]}\n"
        f"Перемог: {row[2]}\n\n"
        f"🎒 Інвентар:\n{inventory_text}"
    )


# ================= SHOP =================


@router.message(Command("shop"))
async def shop(message: Message):
    rows = []

    for item, info in SHOP.items():
        rows.append([
            button(
                f"{info['name']} — {info['price']} 🪙",
                f"buy:{item}"
            )
        ])

    await message.answer(
        "🛒 Магазин",
        reply_markup=keyboard(rows)
    )


@router.callback_query(F.data.startswith("buy:"))
async def buy_item(callback: CallbackQuery):
    item = callback.data.split(":")[1]

    if item not in SHOP:
        await callback.answer("Невідомий товар")
        return

    price = SHOP[item]["price"]
    balance = await get_balance(callback.from_user.id)

    if balance < price:
        await callback.answer("Недостатньо монет", show_alert=True)
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET balance=balance-? WHERE user_id=?",
            (price, callback.from_user.id)
        )
        await db.commit()

    await add_item(callback.from_user.id, item)

    await callback.answer("Покупка успішна!")

    await callback.message.edit_text(
        f"Куплено: {SHOP[item]['name']}"
    )


# ================= DONATE =================


@router.message(Command("donate"))
async def donate(message: Message):
    rows = [
        [button("100 🪙", "donate:100")],
        [button("500 🪙", "donate:500")],
        [button("1000 🪙", "donate:1000")],
        [button("💳 Написати адміну", "donate:admin")],
    ]

    await message.answer(
        "💰 Поповнення балансу\n\n"
        "Оберіть пакет. Оплата узгоджується з адміністратором.",
        reply_markup=keyboard(rows)
    )


@router.callback_query(F.data.startswith("donate:"))
async def donate_callback(callback: CallbackQuery):
    value = callback.data.split(":")[1]

    if value == "admin":
        await callback.message.answer(
            f"Напишіть адміну @{ADMIN_USERNAME}\n"
            f"Ваш ID: {callback.from_user.id}"
        )
    else:
        await callback.message.answer(
            f"Пакет {value} монет.\n"
            f"Для поповнення зверніться до @{ADMIN_USERNAME}.\n"
            f"Ваш ID: {callback.from_user.id}"
        )

    await callback.answer()


# ================= GAME REGISTRATION =================


@router.message(Command("game"))
async def create_game(message: Message):
    if message.chat.type == "private":
        await message.answer("Команда працює у групі.")
        return

    if message.chat.id in games:
        await message.answer("Гра вже створена.")
        return

    games[message.chat.id] = {
        "players": {},
        "phase": "registration",
        "votes": {},
        "night_actions": {},
        "roles": {},
        "alive": set(),
        "message_id": None,
    }

    kb = keyboard([
        [button("➕ Приєднатися", "join")],
        [button("🎮 Почати гру", "startgame")]
    ])

    sent = await message.answer(
        "🎭 Реєстрація у Mafia!\n"
        "Гравців: 0\n"
        "Мінімум: 4",
        reply_markup=kb
    )

    games[message.chat.id]["message_id"] = sent.message_id


@router.callback_query(F.data == "join")
async def join_game(callback: CallbackQuery):
    chat_id = callback.message.chat.id

    if chat_id not in games:
        await callback.answer("Гру не знайдено")
        return

    game = games[chat_id]

    if game["phase"] != "registration":
        await callback.answer("Реєстрацію завершено")
        return

    user = callback.from_user

    try:
        await callback.bot.send_message(
            user.id,
            "Ви готові до гри! Ваш приватний чат працює."
        )
    except TelegramForbiddenError:
        await callback.answer(
            "Спочатку відкрийте бота в ЛС і натисніть /start",
            show_alert=True
        )
        return

    await register_user(user)

    game["players"][user.id] = {
        "name": user.full_name,
        "username": user.username,
    }

    names = "\n".join(
        f"• {p['name']}"
        for p in game["players"].values()
    )

    await callback.message.edit_text(
        f"🎭 Реєстрація\n"
        f"Гравців: {len(game['players'])}\n\n"
        f"{names}",
        reply_markup=keyboard([
            [button("➕ Приєднатися", "join")],
            [button("🎮 Почати гру", "startgame")]
        ])
    )

    await callback.answer("Ви приєдналися!")


# ================= ROLE DISTRIBUTION =================


def assign_roles(players):
    ids = list(players.keys())
    random.shuffle(ids)

    count = len(ids)

    role_list = [
        "Мафія",
        "Дон Мафії",
        "Комісар",
        "Лікар",
    ]

    if count >= 7:
        role_list.append("Мафія")

    while len(role_list) < count:
        role_list.append("Мирний житель")

    random.shuffle(role_list)

    return dict(zip(ids, role_list))


@router.callback_query(F.data == "startgame")
async def start_game(callback: CallbackQuery):
    chat_id = callback.message.chat.id

    if chat_id not in games:
        await callback.answer("Гру не знайдено")
        return

    game = games[chat_id]

    if len(game["players"]) < MIN_PLAYERS:
        await callback.answer(
            "Потрібно щонайменше 4 гравці",
            show_alert=True
        )
        return

    if game["phase"] != "registration":
        await callback.answer("Гра вже почалась")
        return

    game["roles"] = assign_roles(game["players"])
    game["alive"] = set(game["players"].keys())
    game["phase"] = "night"

    for user_id, role in game["roles"].items():
        try:
            await callback.bot.send_message(
                user_id,
                f"🎭 Ваша роль: {role}\n\n"
                f"Дотримуйтесь інструкцій під час гри."
            )
        except TelegramForbiddenError:
            await callback.message.answer(
                f"Гравець {user_id} не отримав роль у ЛС. "
                "Гру зупинено."
            )
            games.pop(chat_id, None)
            await callback.answer()
            return

    await callback.message.answer("🌙 Настає ніч!")
    await callback.answer()

    await begin_night(callback.bot, chat_id)


# ================= NIGHT =================


async def begin_night(bot, chat_id):
    game = games.get(chat_id)

    if not game:
        return

    game["phase"] = "night"
    game["night_actions"] = {}

    for user_id in game["alive"]:
        role = game["roles"][user_id]

        targets = [
            uid for uid in game["alive"]
            if uid != user_id
        ]

        if role not in ("Мафія", "Дон Мафії", "Комісар", "Лікар"):
            continue

        rows = [
            [button(
                game["players"][target]["name"],
                f"night:{target}"
            )]
            for target in targets
        ]

        try:
            await bot.send_message(
                user_id,
                f"🌙 Нічна дія — {role}",
                reply_markup=keyboard(rows)
            )
        except TelegramForbiddenError:
            logging.warning("Cannot DM player %s", user_id)


@router.callback_query(F.data.startswith("night:"))
async def night_action(callback: CallbackQuery):
    target = int(callback.data.split(":")[1])

    for chat_id, game in games.items():
        if callback.from_user.id not in game["alive"]:
            continue

        if game["phase"] != "night":
            continue

        game["night_actions"][callback.from_user.id] = target

        await callback.answer("Дію записано")
        return

    await callback.answer("Активної гри немає")


# ================= DAY =================


async def begin_day(bot, chat_id):
    game = games.get(chat_id)

    if not game:
        return

    mafia_votes = []
    doctor_target = None

    for user_id, target in game["night_actions"].items():
        role = game["roles"][user_id]

        if role in ("Мафія", "Дон Мафії"):
            mafia_votes.append(target)

        elif role == "Лікар":
            doctor_target = target

    killed = None

    if mafia_votes:
        killed = Counter(mafia_votes).most_common(1)[0][0]

    if killed == doctor_target:
        killed = None

    if killed in game["alive"]:
        game["alive"].remove(killed)

    if killed:
        name = game["players"][killed]["name"]
        report = f"☀️ День! Вночі загинув {name}."
    else:
        report = "☀️ День! Цієї ночі ніхто не загинув."

    await bot.send_message(chat_id, report)

    await check_winner(bot, chat_id)

    if chat_id not in games:
        return

    game["phase"] = "day"
    game["votes"] = {}

    rows = []

    for target in game["alive"]:
        rows.append([
            button(
                game["players"][target]["name"],
                f"vote:{target}"
            )
        ])

    await bot.send_message(
        chat_id,
        "🗳️ Голосування! Оберіть гравця:",
        reply_markup=keyboard(rows)
    )


@router.callback_query(F.data.startswith("vote:"))
async def vote(callback: CallbackQuery):
    target = int(callback.data.split(":")[1])

    for chat_id, game in games.items():
        voter = callback.from_user.id

        if voter not in game["alive"]:
            continue

        if game["phase"] != "day":
            continue

        if target not in game["alive"]:
            await callback.answer("Цей гравець уже вибув")
            return

        game["votes"][voter] = target

        if len(game["votes"]) >= len(game["alive"]):
            counts = Counter(game["votes"].values())

            expelled, count = counts.most_common(1)[0]

            game["alive"].discard(expelled)

            await callback.message.answer(
                f"Голосування завершено.\n"
                f"Вибув: {game['players'][expelled]['name']}"
            )

            await check_winner(callback.bot, chat_id)

            if chat_id in games:
                await begin_night(callback.bot, chat_id)

        await callback.answer("Голос прийнято")
        return

    await callback.answer("Гру не знайдено")


# ================= WIN CONDITION =================


async def check_winner(bot, chat_id):
    game = games.get(chat_id)

    if not game:
        return

    mafia = {
        uid for uid in game["alive"]
        if game["roles"][uid] in ("Мафія", "Дон Мафії")
    }

    civilians = game["alive"] - mafia

    winner = None

    if not mafia:
        winner = "Мирні"

    elif len(mafia) >= len(civilians):
        winner = "Мафія"

    if winner is None:
        return

    players = list(game["players"].keys())

    for user_id in players:
        won = (
            winner == "Мирні"
            and game["roles"][user_id] not in ("Мафія", "Дон Мафії")
        ) or (
            winner == "Мафія"
            and game["roles"][user_id] in ("Мафія", "Дон Мафії")
        )

        reward = WIN_REWARD if won else LOSE_REWARD

        await add_coins(user_id, reward)

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE users SET games=games+1,wins=wins+? "
                "WHERE user_id=?",
                (1 if won else 0, user_id)
            )
            await db.commit()

        try:
            await bot.send_message(
                user_id,
                f"🏆 Гра завершена!\n"
                f"Перемогли: {winner}\n"
                f"Нагорода: {reward} 🪙"
            )
        except TelegramForbiddenError:
            pass

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO game_stats(chat_id,winner,players) "
            "VALUES(?,?,?)",
            (chat_id, winner, len(players))
        )
        await db.commit()

    await bot.send_message(
        chat_id,
        f"🏆 Перемогла команда: {winner}!"
    )

    games.pop(chat_id, None)


# ================= HTTP SERVER =================


async def health(request):
    return web.Response(
        text="OK",
        status=200
    )


async def start_http_server():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        PORT
    )

    await site.start()

    logging.info("HTTP server running on port %s", PORT)


# ================= MAIN =================


async def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN environment variable is missing"
        )

    await init_db()

    bot = Bot(BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())

    dp.include_router(router)

    await asyncio.gather(
        start_http_server(),
        dp.start_polling(bot)
    )


if __name__ == "__main__":
    asyncio.run(main())
