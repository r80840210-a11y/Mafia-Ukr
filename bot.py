import asyncio
import json
import logging
import os
import random
import re
import time
from collections import Counter
from contextlib import suppress

import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BotCommand
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ======================== НАЛАШТУВАННЯ ========================
BOT_TOKEN = os.getenv("BOT_TOKEN", "PASTE_BOT_TOKEN_HERE")
OWNER_ID = 6624873620
OWNER_USERNAME = "v1nk_molik"
DB_PATH = os.getenv("DB_PATH", "mafia.sqlite3")
PORT = int(os.getenv("PORT", "8080"))
MIN_PLAYERS = 4
REGISTRATION_SECONDS = 90
DISCUSSION_SECONDS = 45
BALLOT_SECONDS = 45
WIN_REWARD = 80
LOSE_REWARD = 0

# Ідентифікатор відео Telegram або пряме посилання на відео задаються у змінних середовища Render.
NIGHT_VIDEO = os.getenv("NIGHT_VIDEO", "").strip()
MORNING_VIDEO = os.getenv("MORNING_VIDEO", "").strip()

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("mafia-bot")
router = Router()
bot: Bot | None = None
dp: Dispatcher | None = None
games: dict[int, dict] = {}
game_tasks: dict[int, asyncio.Task] = {}


async def send_phase_message(chat_id: int, phase: str, caption: str):
    """Надсилає відео з підписом одним повідомленням; без відео — звичайний текст."""
    video = NIGHT_VIDEO if phase == "night" else MORNING_VIDEO
    if video:
        try:
            await bot.send_video(chat_id=chat_id, video=video, caption=caption)
            return
        except Exception as exc:
            log.warning("Не вдалося надіслати відео фази %s: %s", phase, exc)
    await bot.send_message(chat_id, caption)

ITEMS = {
    "armor": ("🛡 Захист", 150, "Одноразово: поглинає одну нічну атаку."),
    "fake": ("📄 Підроблені документи", 120, "Одноразово: перевірка комісара покаже мирного."),
    "priority": ("🎭 Квиток удачі", 200, "Додатковий предмет. Ролі в кожній грі розподіляються випадково."),
    "vip": ("👑 ВІП", 300, "Постійна позначка ВІП у списку гравців."),
}
ROLE_NAMES = {
    "citizen": "Мирний", "commissioner": "Слідчий", "sergeant": "Сержант",
    "doctor": "Лікар", "mistress": "Повія", "vagabond": "Волоцюга",
    "kamikaze": "Камікадзе", "lucky": "Щасливчик", "mafia": "Мафія",
    "don": "Дон", "lawyer": "Адвокат", "trickster": "Баламут",
    "dominika": "Домініка", "suicide": "Самогубець", "maniac": "Маніяк",
    "sorcerer": "Чаклун",
}
ROLE_DESCRIPTIONS = {
    "citizen": "Команда мирних. Уночі спиш. Удень аналізуй розмови, шукай мафію та голосуй.",
    "commissioner": "Команда мирних. Щоночі перевіряєш одного гравця: дізнаєшся, чи він із мафії. Також можеш один раз за гру стріляти навмання. Постріл не показує роль.",
    "sergeant": "Команда мирних. На початку знаєш, хто Слідчий. Якщо Слідчий вибуває, стаєш Слідчим і отримуєш його нічні дії.",
    "doctor": "Команда мирних. Щоночі рятуєш одного гравця від нічного нападу. Себе можеш вилікувати лише один раз за гру.",
    "mistress": "Команда мирних. Щоночі блокуєш нічну дію обраного гравця. Якщо обереш Дона або Маніяка, їхня атака не спрацює. Дон не може вбити Повію.",
    "vagabond": "Команда мирних. Обираєш гравця, за яким стежиш. Уранці дізнаєшся, хто до нього приходив. Це можуть бути як небезпечні, так і мирні відвідувачі; ролі не розкриваються.",
    "kamikaze": "Команда мирних. Якщо тебе виганяють денним голосуванням, можеш перед вибуттям обрати одного гравця, який вибуде разом із тобою.",
    "lucky": "Команда мирних. Один раз за гру маєш 50% шанс пережити нічний напад.",
    "mafia": "Чорна команда. Уночі разом із сім’єю обираєш спільну ціль. Якщо Дон вибуває, один із мафіозі може успадкувати його роль.",
    "don": "Глава мафії. Разом із сім’єю обираєш нічну ціль. Якщо голоси мафії розділилися, вирішальним є твій вибір. Можеш писати союзникам командою /mafia текст.",
    "lawyer": "Чорна команда. Голосуєш разом із мафією за нічну ціль. Поки ти живий, перевірка Слідчого будь-якого мафіозі покаже, що це мирний. Ти не отримуєш список союзників.",
    "trickster": "Чорна команда. Щоночі можеш обрати мирного гравця й підставити його: перевірка Слідчого цієї ночі покаже, що він із мафії.",
    "dominika": "Чорна команда. Дружина Дона (з 12 гравців). Щоночі відволікаєш одного гравця та блокуєш його дію. Якщо Дон вибуває, перебираєш його роль. Якщо зустрінеш Повію, їхні блокування взаємно скасовуються.",
    "suicide": "Нейтрал. Твоя єдина умова перемоги — щоб тебе вигнали денним голосуванням. Можеш поводитися підозріло, але не розкривай роль завчасно.",
    "maniac": "Нейтрал. Щоночі обираєш гравця для атаки. Перемагаєш, якщо залишаєшся останнім живим.",
    "sorcerer": "Нейтрал. Тебе неможливо усунути нічною атакою. Якщо хтось відвідає тебе вночі або спробує атакувати, ти починаєш полювання: один із тих, хто приходив до тебе, вибуває.",
}
TEAM = {
    "citizen": "town", "commissioner": "town", "sergeant": "town", "doctor": "town",
    "mistress": "town", "vagabond": "town", "kamikaze": "town", "lucky": "town",
    "mafia": "mafia", "don": "mafia", "lawyer": "mafia", "trickster": "mafia", "dominika": "mafia",
    "suicide": "solo", "maniac": "solo", "sorcerer": "solo",
}

class AdminStates(StatesGroup):
    grant = State()
    remove = State()
    add_admin = State()
    remove_admin = State()
    broadcast = State()
    create_promo = State()
    ban_user = State()
    unban_user = State()
    activate_promo = State()
    last_words = State()

# ======================== БАЗА ДАНИХ ========================
async def db_init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("""CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT,
            balance INTEGER NOT NULL DEFAULT 0, games INTEGER NOT NULL DEFAULT 0,
            wins INTEGER NOT NULL DEFAULT 0, vip INTEGER NOT NULL DEFAULT 0,
            registered_at INTEGER NOT NULL)""")
        await db.execute("""CREATE TABLE IF NOT EXISTS inventory(
            user_id INTEGER NOT NULL, item TEXT NOT NULL, qty INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id,item))""")
        await db.execute("CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY)")
        await db.execute("""CREATE TABLE IF NOT EXISTS promo_codes(
            code TEXT PRIMARY KEY, reward INTEGER NOT NULL, max_uses INTEGER NOT NULL,
            uses INTEGER NOT NULL DEFAULT 0, created_by INTEGER NOT NULL, created_at INTEGER NOT NULL)""")
        await db.execute("""CREATE TABLE IF NOT EXISTS promo_uses(
            code TEXT NOT NULL, user_id INTEGER NOT NULL, used_at INTEGER NOT NULL,
            PRIMARY KEY(code,user_id))""")
        await db.execute("""CREATE TABLE IF NOT EXISTS bans(
            user_id INTEGER PRIMARY KEY, banned_until INTEGER, reason TEXT,
            banned_by INTEGER NOT NULL, created_at INTEGER NOT NULL)""")
        await db.execute("CREATE TABLE IF NOT EXISTS match_log(id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, winner TEXT, finished_at INTEGER)")
        await db.execute("INSERT OR IGNORE INTO admins(user_id) VALUES(?)", (OWNER_ID,))
        await db.commit()

async def touch_user(user):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""INSERT INTO users(user_id,username,full_name,registered_at)
            VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,full_name=excluded.full_name""",
            (user.id, user.username, user.full_name, int(time.time())))
        await db.commit()

async def user_row(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id,username,full_name,balance,games,wins,vip FROM users WHERE user_id=?", (uid,))
        return await cur.fetchone()

async def ban_status(uid):
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT banned_until FROM bans WHERE user_id=?", (uid,))
        row = await cur.fetchone()
        if not row:
            return False, None
        until = row[0]
        if until is not None and until <= now:
            await db.execute("DELETE FROM bans WHERE user_id=?", (uid,))
            await db.commit()
            return False, None
        return True, until

async def user_is_banned(uid):
    return (await ban_status(uid))[0]

async def is_admin(uid):
    if uid == OWNER_ID:
        return True
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT 1 FROM admins WHERE user_id=?", (uid,))
        return await cur.fetchone() is not None

async def inv_qty(uid, item):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT qty FROM inventory WHERE user_id=? AND item=?", (uid,item))
        row = await cur.fetchone()
        return row[0] if row else 0

async def inventory(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT item,qty FROM inventory WHERE user_id=? AND qty>0", (uid,))
        return dict(await cur.fetchall())

async def add_item(uid, item, qty=1):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""INSERT INTO inventory(user_id,item,qty) VALUES(?,?,?)
            ON CONFLICT(user_id,item) DO UPDATE SET qty=qty+excluded.qty""", (uid,item,qty))
        await db.commit()

async def consume_item(uid, item, db=None):
    own = db is None
    if own:
        db = await aiosqlite.connect(DB_PATH)
    cur = await db.execute("SELECT qty FROM inventory WHERE user_id=? AND item=?", (uid,item))
    row = await cur.fetchone()
    if not row or row[0] <= 0:
        if own: await db.close()
        return False
    await db.execute("UPDATE inventory SET qty=qty-1 WHERE user_id=? AND item=?", (uid,item))
    if own: await db.commit(); await db.close()
    return True

async def change_balance(uid, amount):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO users(user_id,registered_at) VALUES(?,?)", (uid,int(time.time())))
        cur = await db.execute("SELECT balance FROM users WHERE user_id=?", (uid,))
        bal = (await cur.fetchone())[0]
        if amount < 0 and bal < -amount:
            return False
        await db.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (amount,uid))
        await db.commit()
        return True

# ======================== КЛАВІАТУРИ ========================
def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t,d in row] for row in rows
    ])

def main_menu():
    return kb([
        [("👤 Профіль","menu:profile"),("🛍 Магазин","menu:shop")],
        [("🎒 Інвентар","menu:inventory"),("💝 Підтримати автора","menu:donate")],
        [("🛠 Адмін-панель","menu:admin")]
    ])

def shop_kb():
    rows = [[InlineKeyboardButton(text=f"{ITEMS[k][0]} — {ITEMS[k][1]}🪙", callback_data="buy:"+k)] for k in ITEMS]
    rows.append([InlineKeyboardButton(text="💰 Поповнити монети", url=f"https://t.me/{OWNER_USERNAME}")])
    rows.append([InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def admin_kb():
    return kb([
        [("➕ Видати монети","admin:grant"),("➖ Забрати монети","admin:remove")],
        [("🎟 Створити промокод","admin:promo"),("📋 Історія промокодів","admin:promos")],
        [("🔨 Забанити гравця","admin:ban"),("🔓 Розбанити гравця","admin:unban")],
        [("➕ Додати адміна","admin:add"),("➖ Видалити адміна","admin:del")],
        [("📊 Статистика","admin:stats"),("📣 Розсилка","admin:broadcast")],
        [("⬅️ Меню","menu:home")]
    ])

# ======================== КОМАНДИ КОРИСТУВАЧА ========================
@router.message(CommandStart())
async def start(m: Message):
    await touch_user(m.from_user)
    banned, until = await ban_status(m.from_user.id)
    if banned:
        when = "назавжди" if until is None else time.strftime("%d.%m.%Y %H:%M UTC", time.gmtime(until))
        await m.answer(f"⛔ Тобі заборонено користуватися ботом до: {when}.")
        return
    await m.answer("Вітаю! Це бот гри «Мафія». Обери дію:", reply_markup=main_menu())

def lobby_kb(chat_id):
    return kb([
        [("🎮 Приєднатися", f"join:{chat_id}")],
        [("▶️ Розпочати гру", f"startgame:{chat_id}")],
    ])


def lobby_text(g):
    names = [("👑 " if p.get("vip") else "") + p["name"] for p in g["players"].values()]
    roster = "\n".join(f"{i}. {name}" for i, name in enumerate(names, 1)) or "Поки що ніхто не приєднався."
    return (f"🎭 Мафія — реєстрація\n"
            f"👥 Гравців: {len(names)}/{MIN_PLAYERS} мінімум\n\n"
            f"🟢 У лобі:\n{roster}\n\n"
            f"⏳ Реєстрація триває {REGISTRATION_SECONDS} секунд. Натискай «Приєднатися».\n"
            "▶️ Творець кімнати може розпочати гру кнопкою нижче, коли набереться мінімум гравців.")


@router.message(Command("game"))
async def create_game(m: Message):
    if await user_is_banned(m.from_user.id):
        await m.answer("⛔ Тобі заборонено створювати або брати участь у грі.")
        return
    if m.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await m.answer("Гру можна створити лише в групі. Додай бота до групи та введи /game.")
        return
    if m.chat.id in games:
        await m.answer("У цьому чаті вже є активна гра.")
        return
    games[m.chat.id] = {
        "chat_id":m.chat.id, "creator_id":m.from_user.id, "phase":"registration", "players":{}, "day":0,
        "created":time.time(), "night_actions":{}, "votes":{}, "final_votes":{},
        "candidate":None, "deadline":time.time()+REGISTRATION_SECONDS
    }
    g=games[m.chat.id]
    lobby_msg = await m.answer(lobby_text(g), reply_markup=lobby_kb(m.chat.id))
    g["lobby_message_id"] = lobby_msg.message_id
    game_tasks[m.chat.id]=asyncio.create_task(registration_timer(m.chat.id))


@router.callback_query(F.data.startswith("startgame:"))
async def start_game_now(c: CallbackQuery):
    if await user_is_banned(c.from_user.id):
        await c.answer("⛔ Тобі заборонено грати.", show_alert=True)
        return

    chat_id = int(c.data.split(":")[1])
    g = games.get(chat_id)

    if not g or g["phase"] != "registration":
        await c.answer("Ця кімната вже не очікує гравців.", show_alert=True)
        return

    if c.from_user.id != g.get("creator_id"):
        await c.answer("Розпочати гру може лише той, хто створив кімнату.", show_alert=True)
        return

    if len(g["players"]) < MIN_PLAYERS:
        await c.answer(f"Потрібно щонайменше {MIN_PLAYERS} гравці.", show_alert=True)
        return

    task = game_tasks.pop(chat_id, None)
    if task and task is not asyncio.current_task():
        task.cancel()

    await c.answer("Гру розпочато!")
    await begin_match(chat_id)

async def registration_timer(chat_id):
    await asyncio.sleep(REGISTRATION_SECONDS)
    g=games.get(chat_id)
    if not g or g["phase"]!="registration": return
    if len(g["players"])<MIN_PLAYERS:
        await bot.send_message(chat_id,"❌ Недостатньо гравців. Реєстрацію завершено, гру скасовано.")
        games.pop(chat_id,None); return
    await begin_match(chat_id)

async def begin_match(chat_id):
    g=games.get(chat_id)
    if not g: return
    players=list(g["players"].values())
    # Ролі відкриваються поступово зі збільшенням кількості гравців.
    n = len(players)
    mafia_count = 1 if n <= 6 else (2 if n <= 11 else 3)
    roles = ["mafia"] * mafia_count
    if n >= 8:
        roles[0] = "don"
    if n >= 5: roles.append("commissioner")
    if n >= 4: roles.append("doctor")
    if n >= 6: roles.append("mistress")
    if n >= 7: roles.append("sergeant")
    if n >= 8: roles.append("vagabond")
    if n >= 9: roles.append("maniac")
    if n >= 10: roles.append(random.choice(["lawyer", "trickster"]))
    if n >= 11: roles.append("suicide")
    if n >= 12: roles.append("dominika")
    if n >= 13: roles.append("sorcerer")
    if n >= 14: roles.append("kamikaze")
    if n >= 15: roles.append("lucky")
    roles = roles[:n]
    roles += ["citizen"] * (n - len(roles))
    random.shuffle(players)
    random.shuffle(roles)
    for p, role in zip(players, roles):
        p["role"] = role
        p["selected"] = p.get("selected", [])
        p["vip"] = p.get("vip", 0)
    commissioner = next((p for p in players if p["role"] == "commissioner"), None)
    g["commissioner_id"] = commissioner["uid"] if commissioner else None
    g["last_words_done"] = set()
    g["personal_winners"] = []
    async with aiosqlite.connect(DB_PATH) as db:
        for p in players:
            uid=p["uid"]
            for item in p["selected"]:
                if item=="vip": continue
                await consume_item(uid,item,db)
            await db.execute("UPDATE users SET games=games+1 WHERE user_id=?", (uid,))
        await db.commit()
    g["phase"]="night"; g["day"]=1; g["night_actions"]={}; g["deadline"]=time.time()+60
    await send_phase_message(chat_id, "night", "🌙 Гру розпочато! Настала ніч. Нічні дії виконуються в особистому чаті з ботом.")
    for p in players:
        try:
            role=p["role"]
            allies=[q["name"] for q in players if TEAM.get(q["role"]) == "mafia" and q["uid"]!=p["uid"]]
            txt=(f"🎭 ТВОЯ РОЛЬ: {ROLE_NAMES[role]}\n\n{ROLE_DESCRIPTIONS[role]}")
            if TEAM.get(role) == "mafia" and role != "lawyer":
                txt += "\n\n🤝 Твої союзники: "+(", ".join(allies) if allies else "ти єдиний у мафії")
            if role == "sergeant" and commissioner:
                txt += f"\n\n🕵️ Твій Слідчий: {commissioner['name']}. Якщо він вибуде, ти станеш Слідчим."
            if p.get("vip"):
                txt = "👑 ВІП\n" + txt
            await bot.send_message(p["uid"], txt + "\n\nУдачі в грі!")
        except TelegramForbiddenError:
            pass
    await night_prompt(chat_id)

NIGHT_ACTIONS = {
    "mafia": "mafia_kill", "don": "mafia_kill", "lawyer": "mafia_kill", "commissioner": "check",
    "doctor": "heal", "mistress": "block", "dominika": "block",
    "vagabond": "follow", "trickster": "frame", "maniac": "maniac_kill",
}


def effective_role(p, g):
    role = p["role"]
    if role == "sergeant" and g.get("commissioner_id") and not g["players"].get(str(g["commissioner_id"]), {}).get("alive", False):
        return "commissioner"
    don_alive = any(q.get("role") == "don" and q.get("alive") for q in g["players"].values())
    if not don_alive:
        dominika = next((q for q in g["players"].values() if q.get("role") == "dominika" and q.get("alive")), None)
        if dominika:
            if p["uid"] == dominika["uid"]:
                return "don"
            return role
        successor_id = g.get("successor_id")
        successor = g["players"].get(str(successor_id)) if successor_id else None
        if not successor or not successor.get("alive"):
            successor = next((q for q in g["players"].values() if q.get("role") == "mafia" and q.get("alive")), None)
            g["successor_id"] = successor["uid"] if successor else None
        if successor and p["uid"] == successor["uid"]:
            return "don"
    return role


def required_night_players(g):
    return {str(p["uid"]) for p in g["players"].values()
            if p["alive"] and effective_role(p, g) in NIGHT_ACTIONS}


async def night_prompt(chat_id):
    g = games.get(chat_id)
    if not g or g["phase"] != "night": return
    alive = [p for p in g["players"].values() if p["alive"]]
    for p in alive:
        role = effective_role(p, g)
        kind = NIGHT_ACTIONS.get(role)
        if not kind: continue
        targets = [q for q in alive if q["uid"] != p["uid"]]
        if role in ("mafia", "don", "lawyer"):
            targets = [q for q in alive if TEAM[q["role"]] != "mafia"]
        if role == "doctor" and not p.get("self_heal_used"):
            targets = alive[:]
        if not targets:
            g["night_actions"][str(p["uid"])] = {"kind": kind, "target": 0}
            continue
        rows = []
        for q in targets:
            if role == "commissioner" and not p.get("shot_used"):
                rows.append([(f"🔎 Перевірити: {q['name']}", f"night:{chat_id}:check:{q['uid']}")])
                rows.append([(f"🔫 Стріляти: {q['name']}", f"night:{chat_id}:shoot:{q['uid']}")])
            else:
                rows.append([(q["name"], f"night:{chat_id}:{kind}:{q['uid']}")])
        prompts = {
            "mafia": "🌙 Мафія, оберіть спільну ціль для нічної атаки:",
            "don": "🌙 Доне, обери ціль мафії:",
            "lawyer": "🌙 Адвокате, проголосуй за спільну ціль мафії:",
            "commissioner": "🔎 Слідчий, обери перевірку або один постріл за гру:",
            "doctor": "💊 Лікарю, кого врятуєш цієї ночі?",
            "mistress": "💋 Повіє, чию нічну дію заблокуєш?",
            "dominika": "👑 Домініко, кого відволічеш цієї ночі?",
            "vagabond": "🍺 Волоцюго, за ким стежитимеш? Побачиш усіх, хто до нього приходив:",
            "trickster": "🎭 Баламуте, кого підставиш під перевірку Слідчого?",
            "maniac": "🔪 Маніяче, обери ціль:",
        }
        try:
            await bot.send_message(p["uid"], prompts[role], reply_markup=kb(rows))
        except TelegramForbiddenError:
            g["night_actions"][str(p["uid"])] = {"kind": kind, "target": 0}
    await maybe_resolve_night(chat_id)


async def maybe_resolve_night(chat_id):
    g = games.get(chat_id)
    if not g or g["phase"] != "night": return
    if required_night_players(g).issubset(set(g["night_actions"])):
        await resolve_night(chat_id)


@router.callback_query(F.data.startswith("join:"))
async def join_game(c: CallbackQuery):
    if await user_is_banned(c.from_user.id):
        await c.answer("⛔ Тобі заборонено брати участь у грі.", show_alert=True)
        return
    chat_id=int(c.data.split(":")[1])
    g=games.get(chat_id)
    if not g or g["phase"]!="registration":
        await c.answer("Реєстрація вже закрита.",show_alert=True); return
    await touch_user(c.from_user)
    uid=c.from_user.id
    if str(uid) in g["players"]:
        await c.answer("Ти вже в грі."); return
    try:
        await bot.send_message(uid,"Ти приєднався до кімнати очікування. Обери предмети для гри:",reply_markup=prep_kb(chat_id,uid))
    except TelegramForbiddenError:
        await c.answer("Спочатку відкрий особистий чат із ботом і натисни /start.",show_alert=True); return
    g["players"][str(uid)]={"uid":uid,"name":c.from_user.full_name,"username":c.from_user.username,
        "alive":True,"role":"citizen","selected":[],"vip":(await user_row(uid))[6] or 0}
    await c.answer("Ти приєднався до гри!")
    # Оновлюємо список гравців у кімнаті очікування, залишаючи кнопку приєднання доступною для всіх.
    with suppress(TelegramBadRequest):
        await c.message.edit_text(lobby_text(g), reply_markup=lobby_kb(chat_id))

def prep_kb(chat_id,uid):
    return kb([
        [("🛡 Захист","prep:"+str(chat_id)+":"+str(uid)+":armor"),
         ("📄 Документи","prep:"+str(chat_id)+":"+str(uid)+":fake")],
        [("🎭 Пріоритет","prep:"+str(chat_id)+":"+str(uid)+":priority")],
        [("✅ Підтвердити","prepconfirm:"+str(chat_id)+":"+str(uid))]
    ])

@router.callback_query(F.data.startswith("prep:"))
async def prep_toggle(c:CallbackQuery):
    if await user_is_banned(c.from_user.id):
        await c.answer("⛔ Тобі заборонено грати.", show_alert=True)
        return
    _,chat,uid,item=c.data.split(":")
    if c.from_user.id!=int(uid): await c.answer("Це меню іншого гравця.",show_alert=True); return
    g=games.get(int(chat))
    if not g or str(uid) not in g["players"]: await c.answer("Кімнату очікування не знайдено."); return
    p=g["players"][str(uid)]
    if item in p["selected"]: p["selected"].remove(item); msg="Предмет прибрано з вибору."
    elif await inv_qty(int(uid),item)>p["selected"].count(item): p["selected"].append(item); msg="Предмет обрано."
    else: msg="У твоєму сховищі немає цього предмета."
    await c.answer(msg)
    with suppress(Exception): await c.message.edit_reply_markup(reply_markup=prep_kb(int(chat),int(uid)))

@router.callback_query(F.data.startswith("prepconfirm:"))
async def prep_confirm(c:CallbackQuery):
    if await user_is_banned(c.from_user.id):
        await c.answer("⛔ Тобі заборонено грати.", show_alert=True)
        return

    _,chat,uid=c.data.split(":")
    if c.from_user.id!=int(uid): await c.answer("Це меню іншого гравця.",show_alert=True); return
    await c.answer("Вибір збережено.")
    with suppress(Exception): await c.message.edit_text("✅ Предмети вибрано. Дочекайся початку гри.")

# ======================== ПІДСУМКИ НОЧІ ========================
@router.callback_query(F.data.startswith("night:"))
async def night_action(c: CallbackQuery):
    _, chat, kind, target_s = c.data.split(":")
    chat_id, target = int(chat), int(target_s)
    g = games.get(chat_id)
    p = g and g["players"].get(str(c.from_user.id))
    if not g or g["phase"] != "night" or not p or not p["alive"]:
        await c.answer("Нічна дія зараз недоступна.", show_alert=True); return
    role = effective_role(p, g)
    allowed = {"commissioner": {"check", "shoot"}}.get(role, {NIGHT_ACTIONS.get(role)})
    if kind not in allowed:
        await c.answer("Ця дія не відповідає твоїй ролі.", show_alert=True); return
    if kind == "shoot" and p.get("shot_used"):
        await c.answer("Ти вже використав свій постріл.", show_alert=True); return
    if str(c.from_user.id) in g["night_actions"]:
        await c.answer("Ти вже виконав нічну дію.", show_alert=True); return
    target_player = next((q for q in g["players"].values() if q["uid"] == target and q["alive"]), None)
    if not target_player:
        await c.answer("Цей гравець уже вибув.", show_alert=True); return
    if target == p["uid"] and role != "doctor":
        await c.answer("Не можна обирати самого себе.", show_alert=True); return
    if kind == "mafia_kill" and TEAM[target_player["role"]] == "mafia":
        await c.answer("Не можна атакувати свою команду.", show_alert=True); return
    if kind == "frame" and TEAM[target_player["role"]] != "town":
        await c.answer("Баламут може підставити лише мирного гравця.", show_alert=True); return
    g["night_actions"][str(c.from_user.id)] = {"kind": kind, "target": target}
    if role == "doctor" and target == p["uid"]: p["self_heal_used"] = True
    if kind == "shoot": p["shot_used"] = True
    await c.answer("Нічну дію зараховано!")
    with suppress(Exception): await c.message.edit_text("✅ Дію зараховано. Очікуємо на інших.")
    await maybe_resolve_night(chat_id)


async def resolve_night(chat_id):
    g = games.get(chat_id)
    if not g or g["phase"] != "night": return
    if not required_night_players(g).issubset(set(g["night_actions"])): return
    g["phase"] = "resolving"
    players = g["players"]
    alive = {p["uid"]: p for p in players.values() if p["alive"]}
    valid = [(int(uid), a) for uid, a in g["night_actions"].items() if int(uid) in alive and a.get("target")]
    visits = {}
    for uid, action in valid:
        visits.setdefault(action["target"], []).append(uid)
    blocked = set()
    mistress_targets = {a["target"] for uid, a in valid if a["kind"] == "block" and alive.get(uid, {}).get("role") == "mistress"}
    dominika_targets = {a["target"] for uid, a in valid if a["kind"] == "block" and alive.get(uid, {}).get("role") == "dominika"}
    # Повія та Домініка, зустрівшись одна з одною, взаємно скасовують блокування.
    mistress_uid = next((uid for uid, p in alive.items() if p["role"] == "mistress"), None)
    dominika_uid = next((uid for uid, p in alive.items() if p["role"] == "dominika"), None)
    if mistress_uid and dominika_uid and mistress_uid in dominika_targets and dominika_uid in mistress_targets:
        mistress_targets.discard(dominika_uid); dominika_targets.discard(mistress_uid)
    blocked |= mistress_targets | dominika_targets
    valid = [(uid, a) for uid, a in valid if uid not in blocked or a["kind"] == "block"]

    mafia_targets = [a["target"] for _, a in valid if a["kind"] == "mafia_kill"]
    mafia_target = None
    if mafia_targets:
        counts = Counter(mafia_targets); high = max(counts.values())
        leaders = [x for x, n in counts.items() if n == high]
        if len(leaders) == 1: mafia_target = leaders[0]
        else:
            don_votes = [a["target"] for uid, a in valid if a["kind"] == "mafia_kill" and uid in alive and effective_role(alive[uid], g) == "don" and a["target"] in leaders]
            if don_votes: mafia_target = don_votes[-1]
    attacks = []
    if mafia_target: attacks.append((mafia_target, "mafia"))
    for uid, a in valid:
        if a["kind"] in ("maniac_kill", "shoot"):
            attacks.append((a["target"], a["kind"]))
    heals = {a["target"] for _, a in valid if a["kind"] == "heal"}
    killed = []
    sorcerer_hunted = []
    lucky_saved = set()
    for target_id, source in attacks:
        victim = alive.get(target_id)
        if not victim or target_id in heals or target_id in lucky_saved: continue
        if victim["role"] == "sorcerer":
            sorcerer_hunted.extend(visits.get(target_id, []))
            continue
        if source == "mafia" and victim["role"] == "mistress":
            continue
        if victim["role"] == "lucky" and not victim.get("lucky_used"):
            victim["lucky_used"] = True
            if random.random() < 0.5:
                lucky_saved.add(target_id)
                continue
        if "armor" in victim.get("selected", []) and not victim.get("armor_used"):
            victim["armor_used"] = True; continue
        if victim["alive"]:
            victim["alive"] = False
            if victim not in killed: killed.append(victim)
    # Чаклун починає полювання, якщо його відвідали або атакували.
    if sorcerer_hunted:
        visitor_id = random.choice(list(set(sorcerer_hunted)))
        hunter = alive.get(visitor_id)
        if hunter and hunter["alive"] and hunter["role"] != "sorcerer":
            hunter["alive"] = False
            if hunter not in killed: killed.append(hunter)

    for uid, action in valid:
        if action["kind"] == "frame":
            framed_target = players.get(str(action["target"]))
            if framed_target: framed_target["framed"] = g.get("day")

    for uid, action in valid:
        actor = alive.get(uid)
        if not actor: continue
        target = players.get(str(action["target"]))
        if not target: continue
        if action["kind"] == "check":
            if target.get("framed") == g.get("day"):
                result = "Мафія (підставлений Баламутом)"
            elif TEAM[target["role"]] == "mafia" and any(q["alive"] and q["role"] == "lawyer" for q in players.values()):
                result = "Мирний (Адвокат прикрив перевірку)"
            else:
                result = ROLE_NAMES[target["role"]]
            report = f"🔎 Результат Слідчого: {target['name']} — {result}."
            with suppress(TelegramForbiddenError): await bot.send_message(uid, report)
            sergeant = next((q for q in players.values() if q["alive"] and q["role"] == "sergeant"), None)
            if sergeant and sergeant["uid"] != uid:
                with suppress(TelegramForbiddenError): await bot.send_message(sergeant["uid"], "🕵️ Слідчий перевірив гравця. " + report)
        elif action["kind"] == "shoot":
            with suppress(TelegramForbiddenError): await bot.send_message(uid, f"🔫 Твій постріл по гравцю {target['name']} виконано.")
        elif action["kind"] == "frame":
            with suppress(TelegramForbiddenError): await bot.send_message(uid, f"🎭 Ти підставив гравця {target['name']} під перевірку цієї ночі.")
        elif action["kind"] == "follow":
            visitor_ids = visits.get(target["uid"], [])
            names = [players[str(v)]["name"] for v in visitor_ids if str(v) in players]
            report = ", ".join(names) if names else "ніхто не приходив"
            with suppress(TelegramForbiddenError): await bot.send_message(uid, f"🍺 Спостереження за {target['name']}: до нього приходили — {report}. Ролі не розкриваються.")

    if killed:
        await send_phase_message(chat_id, "morning", "☀️ Ранок! Уночі вибули: " + ", ".join(p["name"] for p in killed) + ".")
    else:
        await send_phase_message(chat_id, "morning", "☀️ Ранок! Цієї ночі ніхто не вибув.")
    if killed:
        await start_last_words(chat_id, killed)
    else:
        if await check_win(chat_id): return
        g["day"] += 1
        await open_vote(chat_id)


async def start_last_words(chat_id, killed):
    g = games.get(chat_id)
    if not g: return
    g["phase"] = "last_words"
    g["last_words_pending"] = {str(p["uid"]) for p in killed}
    g["last_words_done"] = set()
    for p in killed:
        try:
            await bot.send_message(
                p["uid"],
                "🕯️ Тебе вибули вночі. Хочеш щось сказати наостанок? Можеш написати останні слова або натиснути «Промовчати».",
                reply_markup=kb([[ ("✍️ Сказати останнє слово", f"lastwords:write:{chat_id}") ], [ ("🤐 Промовчати", f"lastwords:skip:{chat_id}") ]])
            )
        except TelegramForbiddenError:
            g["last_words_pending"].discard(str(p["uid"]))
            g["last_words_done"].add(str(p["uid"]))
    if not g["last_words_pending"]:
        await finish_last_words(chat_id)
    else:
        asyncio.create_task(last_words_timeout(chat_id))


async def last_words_timeout(chat_id):
    await asyncio.sleep(30)
    g = games.get(chat_id)
    if g and g.get("phase") == "last_words":
        await bot.send_message(chat_id, "⏱️ Час на останні слова завершився.")
        await finish_last_words(chat_id)


async def finish_last_words(chat_id):
    g = games.get(chat_id)
    if not g or g.get("phase") != "last_words": return
    if await check_win(chat_id): return
    g["day"] += 1
    await open_vote(chat_id)


@router.callback_query(F.data.startswith("lastwords:"))
async def last_words_callback(c: CallbackQuery, state: FSMContext):
    _, action, chat_s = c.data.split(":")
    chat_id = int(chat_s)
    g = games.get(chat_id)
    uid_s = str(c.from_user.id)
    if not g or g.get("phase") != "last_words" or uid_s not in g.get("last_words_pending", set()):
        await c.answer("Ця можливість уже недоступна.", show_alert=True); return
    if action == "write":
        await state.set_state(AdminStates.last_words)
        await state.update_data(last_words_chat=chat_id)
        await c.message.answer("Напиши одне повідомлення з останніми словами. Після цього воно з'явиться в групі.")
        await c.answer()
        return
    g["last_words_done"].add(uid_s)
    g["last_words_pending"].discard(uid_s)
    await c.answer("Ти вирішив промовчати.")
    with suppress(Exception): await c.message.edit_text("🤐 Ти вирішив промовчати.")
    if not g["last_words_pending"]: await finish_last_words(chat_id)


@router.message(AdminStates.last_words)
async def last_words_message(m: Message, state: FSMContext):
    data = await state.get_data()
    chat_id = data.get("last_words_chat")
    g = games.get(chat_id) if chat_id else None
    uid_s = str(m.from_user.id)
    if not g or g.get("phase") != "last_words" or uid_s not in g.get("last_words_pending", set()):
        await state.clear(); await m.answer("Час для останніх слів уже минув."); return
    text = (m.text or "").strip()
    if not text:
        await m.answer("Надішли текстове повідомлення або натисни «Промовчати»."); return
    if len(text) > 500:
        await m.answer("Останні слова мають бути до 500 символів."); return
    player = g["players"].get(uid_s)
    name = player["name"] if player else m.from_user.full_name
    await bot.send_message(chat_id, f"🕯️ Останні слова {name}:\n{text}")
    g["last_words_pending"].discard(uid_s)
    g["last_words_done"].add(uid_s)
    await state.clear()
    await m.answer("✅ Останні слова передано в групу.")
    if not g["last_words_pending"]: await finish_last_words(chat_id)


@router.message(Command("mafia"))
async def mafia_private_chat(m: Message):
    if m.chat.type != ChatType.PRIVATE:
        await m.answer("Команда /mafia працює лише в особистому чаті з ботом."); return
    text = (m.text or "").partition(" ")[2].strip()
    if not text:
        await m.answer("Напиши повідомлення так: /mafia текст"); return
    sent = False
    for g in games.values():
        p = g.get("players", {}).get(str(m.from_user.id))
        if p and p.get("alive") and TEAM.get(p.get("role")) == "mafia":
            for ally in g["players"].values():
                if ally["uid"] != m.from_user.id and ally["alive"] and TEAM.get(ally["role"]) == "mafia":
                    with suppress(TelegramForbiddenError):
                        await bot.send_message(ally["uid"], f"🤝 Повідомлення від союзника {p['name']}:\n{text}")
                        sent = True
            break
    await m.answer("✅ Повідомлення надіслано союзникам." if sent else "Ти не перебуваєш у живій команді мафії або союзники недоступні.")


# ======================== ДЕННЕ ГОЛОСУВАННЯ ========================
async def open_vote(chat_id):
    g = games.get(chat_id)
    if not g:
        return
    g["phase"] = "vote"
    g["votes"] = {}
    alive = [p for p in g["players"].values() if p["alive"]]

    for p in alive:
        rows = []
        for target in alive:
            if target["uid"] != p["uid"]:
                rows.append([(target["name"], f"vote:{chat_id}:{target['uid']}")])
        rows.append([("⏭️ Утриматися", f"vote:{chat_id}:0")])
        try:
            await bot.send_message(
                p["uid"],
                "🗳️ Висування кандидата. Обери іншого гравця або утримайся:",
                reply_markup=kb(rows),
            )
        except TelegramForbiddenError:
            g["votes"][str(p["uid"])] = 0

    await bot.send_message(
        chat_id,
        "🗳️ Розпочалося висування кандидата. Раунд завершиться, щойно всі живі гравці проголосують.",
    )
    await maybe_finish_day_vote(chat_id)


async def maybe_finish_day_vote(chat_id):
    g = games.get(chat_id)
    if not g or g["phase"] != "vote":
        return
    alive_ids = {str(p["uid"]) for p in g["players"].values() if p["alive"]}
    if alive_ids.issubset(set(g["votes"])):
        await finish_day_vote(chat_id)


async def finish_day_vote(chat_id):
    g = games.get(chat_id)
    if not g or g["phase"] != "vote":
        return
    alive = {p["uid"]: p for p in g["players"].values() if p["alive"]}
    weighted = Counter()
    for uid_s, target in g["votes"].items():
        voter = alive.get(int(uid_s))
        if voter and target in alive and target != voter["uid"]:
            weighted[target] += 1

    if not weighted:
        await bot.send_message(chat_id, "Голосування завершилося: кандидата не обрано.")
        await next_night(chat_id)
        return

    highest = max(weighted.values())
    leaders = [uid for uid, count in weighted.items() if count == highest]
    if len(leaders) != 1:
        await bot.send_message(chat_id, "Нічия під час висування. Цього раунду нікого не висуваємо.")
        await next_night(chat_id)
        return

    candidate_id = leaders[0]
    candidate = alive[candidate_id]
    g["candidate"] = candidate_id
    g["phase"] = "referendum"
    g["final_votes"] = {}
    eligible = [
        p for p in g["players"].values()
        if p["alive"] and p["uid"] != candidate_id
    ]
    g["referendum_eligible"] = {str(p["uid"]) for p in eligible}

    text = (
        f"📣 Кандидат на вигнання: {candidate['name']}\n"
        "🗳️ Чи потрібно вигнати цього гравця?\n"
        "👍 Так: 0   |   👎 Ні: 0\n"
        "⏱️ Голосування триває до 30 секунд або до голосу всіх учасників."
    )
    msg = await bot.send_message(
        chat_id,
        text,
        reply_markup=kb([
            [("👍 Так, вигнати", f"refer:{chat_id}:yes"),
             ("👎 Ні, залишити", f"refer:{chat_id}:no")]
        ]),
    )
    g["referendum_message_id"] = msg.message_id
    asyncio.create_task(referendum_timer(chat_id))


@router.callback_query(F.data.startswith("vote:"))
async def vote(c: CallbackQuery):
    _, chat, target = c.data.split(":")
    chat_id, uid, target_id = int(chat), c.from_user.id, int(target)
    g = games.get(chat_id)
    p = g and g["players"].get(str(uid))
    if not g or g["phase"] != "vote" or not p or not p["alive"]:
        await c.answer("Зараз голосування недоступне.", show_alert=True)
        return
    if str(uid) in g["votes"]:
        await c.answer("Ти вже проголосував.", show_alert=True)
        return
    alive_ids = {q["uid"] for q in g["players"].values() if q["alive"]}
    if target_id != 0 and (target_id not in alive_ids or target_id == uid):
        await c.answer("Не можна голосувати за себе або за недоступного гравця.", show_alert=True)
        return

    g["votes"][str(uid)] = target_id
    await c.answer("Голос зараховано!")
    with suppress(Exception):
        await c.message.edit_text("✅ Твій голос зараховано. Очікуємо на інших.")
    await maybe_finish_day_vote(chat_id)


async def update_referendum_message(chat_id):
    g = games.get(chat_id)
    if not g or not g.get("referendum_message_id"):
        return
    yes = sum(v == "yes" for v in g["final_votes"].values())
    no = sum(v == "no" for v in g["final_votes"].values())
    total = len(g.get("referendum_eligible", set()))
    voted = len(g["final_votes"])
    text = (
        f"📣 Кандидат на вигнання: {g['players'].get(str(g['candidate']), {}).get('name', 'Гравець')}\n"
        "🗳️ Поточні результати:\n"
        f"👍 За вигнання: {yes}\n"
        f"👎 Проти вигнання: {no}\n"
        f"👥 Проголосувало: {voted}/{total}\n"
        "⏱️ Максимальна тривалість — 30 секунд."
    )
    with suppress(TelegramBadRequest):
        await bot.edit_message_text(
            text,
            chat_id=chat_id,
            message_id=g["referendum_message_id"],
            reply_markup=kb([
                [("👍 Так, вигнати", f"refer:{chat_id}:yes"),
                 ("👎 Ні, залишити", f"refer:{chat_id}:no")]
            ]) if g["phase"] == "referendum" else None,
        )


async def maybe_finish_referendum(chat_id):
    g = games.get(chat_id)
    if not g or g["phase"] != "referendum":
        return
    if g.get("referendum_eligible", set()).issubset(set(g["final_votes"])):
        await finish_referendum(chat_id)


async def referendum_timer(chat_id):
    await asyncio.sleep(30)
    await finish_referendum(chat_id)


async def finish_referendum(chat_id):
    g = games.get(chat_id)
    if not g or g["phase"] != "referendum":
        return
    g["phase"] = "resolving_referendum"
    yes = sum(v == "yes" for v in g["final_votes"].values())
    no = sum(v == "no" for v in g["final_votes"].values())
    candidate = g["players"].get(str(g["candidate"]))
    if candidate and candidate["alive"] and yes > no:
        candidate["alive"] = False
        await bot.send_message(
            chat_id,
            f"🚪 {candidate['name']} вигнаний із гри. Його роль: {ROLE_NAMES[candidate['role']]}\n"
            f"Підсумок: 👍 {yes} за, 👎 {no} проти.",
        )
        if candidate["role"] == "suicide":
            g["phase"] = "finished"
            await bot.send_message(chat_id, "💀 Самогубця вигнали вдень — його особиста умова перемоги виконана! Гру завершено.")
            await finish_special_suicide(chat_id, candidate)
            return
        if candidate["role"] == "kamikaze":
            targets = [p for p in g["players"].values() if p["alive"] and p["uid"] != candidate["uid"]]
            if targets:
                rows = [[(p["name"], f"kamikaze:{chat_id}:{p['uid']}")] for p in targets]
                rows.append([("🤐 Нікого не забирати", f"kamikaze_skip:{chat_id}")])
                try:
                    await bot.send_message(candidate["uid"], "💣 Ти вибуваєш, але можеш забрати одного гравця із собою:", reply_markup=kb(rows))
                    g["phase"] = "kamikaze_choice"
                    g["kamikaze_uid"] = candidate["uid"]
                    return
                except TelegramForbiddenError:
                    pass

    else:
        name = candidate["name"] if candidate else "Кандидат"
        await bot.send_message(
            chat_id,
            f"🛡️ {name} залишається у грі.\nПідсумок: 👍 {yes} за, 👎 {no} проти.",
        )

    if await check_win(chat_id):
        return
    await next_night(chat_id)


async def finish_special_suicide(chat_id, candidate):
    g = games.get(chat_id)
    if not g: return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET balance=balance+?,wins=wins+1 WHERE user_id=?", (WIN_REWARD, candidate["uid"]))
        await db.execute("INSERT INTO match_log(chat_id,winner,finished_at) VALUES(?,?,?)", (chat_id, "suicide", int(time.time())))
        await db.commit()
    await bot.send_message(candidate["uid"], f"🏆 Ти виконав свою умову перемоги! Нагорода: +{WIN_REWARD} монет.")
    for p in g["players"].values():
        if p["uid"] != candidate["uid"]:
            with suppress(Exception): await bot.send_message(p["uid"], "Гру завершено: Самогубець переміг.")
    games.pop(chat_id, None)


@router.callback_query(F.data.startswith("kamikaze:"))
async def kamikaze_choice(c: CallbackQuery):
    _, chat_s, target_s = c.data.split(":")
    chat_id, target_id = int(chat_s), int(target_s)
    g = games.get(chat_id)
    if not g or g.get("phase") != "kamikaze_choice" or g.get("kamikaze_uid") != c.from_user.id:
        await c.answer("Цей вибір уже недоступний.", show_alert=True); return
    target = g["players"].get(str(target_id))
    if not target or not target.get("alive"):
        await c.answer("Цей гравець уже вибув.", show_alert=True); return
    target["alive"] = False
    await bot.send_message(chat_id, f"💣 Камікадзе {g['players'][str(c.from_user.id)]['name']} забирає із собою {target['name']}!")
    await c.answer("Ціль обрано.")
    if await check_win(chat_id): return
    await next_night(chat_id)


@router.callback_query(F.data.startswith("kamikaze_skip:"))
async def kamikaze_skip(c: CallbackQuery):
    chat_id = int(c.data.split(":")[1])
    g = games.get(chat_id)
    if not g or g.get("phase") != "kamikaze_choice" or g.get("kamikaze_uid") != c.from_user.id:
        await c.answer("Цей вибір уже недоступний.", show_alert=True); return
    await c.answer("Ти вирішив нікого не забирати.")
    await bot.send_message(chat_id, "💣 Камікадзе вибув, але нікого не забрав із собою.")
    if await check_win(chat_id): return
    await next_night(chat_id)


@router.callback_query(F.data.startswith("refer:"))
async def referendum(c: CallbackQuery):
    _, chat, choice = c.data.split(":")
    chat_id, uid = int(chat), c.from_user.id
    g = games.get(chat_id)
    p = g and g["players"].get(str(uid))
    if not g or g["phase"] != "referendum" or not p or not p["alive"]:
        await c.answer("Зараз це голосування недоступне.", show_alert=True)
        return
    if uid == g.get("candidate"):
        await c.answer("Кандидат не може голосувати щодо власного вигнання.", show_alert=True)
        return
    if str(uid) not in g.get("referendum_eligible", set()):
        await c.answer("Ти не береш участі в цьому голосуванні.", show_alert=True)
        return
    if str(uid) in g["final_votes"]:
        await c.answer("Ти вже проголосував.", show_alert=True)
        return
    if choice not in ("yes", "no"):
        await c.answer("Невідомий варіант голосування.", show_alert=True)
        return

    g["final_votes"][str(uid)] = choice
    await c.answer("Голос зараховано!")
    await update_referendum_message(chat_id)
    await maybe_finish_referendum(chat_id)


async def next_night(chat_id):
    g=games.get(chat_id)
    if not g: return
    g["phase"]="night"; g["night_actions"]={}
    await send_phase_message(
        chat_id, "night",
        "🌙 Настала ніч! Груповий чат залишається відкритим, а нічні дії виконуються через особисті повідомлення бота."
    )
    await night_prompt(chat_id)

# ======================== ПЕРЕМОГА ТА ЕКОНОМІКА ========================
async def check_win(chat_id):
    g = games.get(chat_id)
    if not g:
        return True

    alive = [p for p in g["players"].values() if p["alive"]]
    mafia = sum(TEAM[p["role"]] == "mafia" for p in alive)
    town = sum(TEAM[p["role"]] == "town" for p in alive)
    maniac = sum(p["role"] in ("maniac", "sorcerer") for p in alive)

    winner = None
    if len(alive) == 1 and maniac == 1:
        winner = "solo"
    elif mafia == 0 and maniac == 0:
        winner = "town"
    elif mafia > 0 and mafia >= town + maniac:
        winner = "mafia"
    if not winner:
        return False

    winner_names = {"town": "Мирні жителі", "mafia": "Мафія", "solo": "Маніяк"}
    winner_name = winner_names[winner]
    role_results = "\n".join(f"• {p['name']} — {ROLE_NAMES[p['role']]}" for p in g["players"].values())
    await bot.send_message(
        chat_id,
        f"🏆 Гру завершено! Перемогли: {winner_name}.\n\n"
        f"🎭 Ролі гравців:\n{role_results}\n\n"
        f"🏅 Кожен переможець отримує +{WIN_REWARD} монет. За поразку — 0 монет."
    )

    async with aiosqlite.connect(DB_PATH) as db:
        for p in g["players"].values():
            won = (TEAM[p["role"]] == winner) or (winner == "solo" and p["role"] in ("maniac", "sorcerer"))
            reward = WIN_REWARD if won else LOSE_REWARD
            await db.execute(
                "UPDATE users SET balance=balance+?,wins=wins+? WHERE user_id=?",
                (reward, 1 if won else 0, p["uid"])
            )
        await db.execute(
            "INSERT INTO match_log(chat_id,winner,finished_at) VALUES(?,?,?)",
            (chat_id, winner, int(time.time()))
        )
        await db.commit()

    for p in g["players"].values():
        won = (TEAM[p["role"]] == winner) or (winner == "solo" and p["role"] in ("maniac", "sorcerer"))
        reward = WIN_REWARD if won else LOSE_REWARD
        with suppress(Exception):
            await bot.send_message(
                p["uid"],
                f"🏁 Гру завершено! {'Вітаємо, ти переміг!' if won else 'Цього разу твоя команда програла.'}\n"
                f"Нагорода: +{reward} монет.\nПеревір баланс у профілі."
            )

    games.pop(chat_id, None)
    task = game_tasks.pop(chat_id, None)
    if task and task is not asyncio.current_task():
        task.cancel()
    return True

# ======================== МЕНЮ / КРАМНИЦЯ / ПРОФІЛЬ ========================
@router.callback_query(F.data.startswith("menu:"))
async def menu(c:CallbackQuery):
    if await user_is_banned(c.from_user.id):
        await c.answer("⛔ Тобі заборонено користуватися ботом.", show_alert=True)
        return
    await touch_user(c.from_user)
    action=c.data.split(":")[1]
    if action=="home":
        await c.message.edit_text("Головне меню:",reply_markup=main_menu())
    elif action=="profile":
        r=await user_row(c.from_user.id)
        inv=await inventory(c.from_user.id)
        await c.message.edit_text(
            f"{'👑 ' if r[6] else ''}👤 {r[2]}\nID: `{r[0]}`\nБаланс: 🪙 {r[3]}\nІгор: {r[4]}\nПеремог: {r[5]}\nСтатус ВІП: {'Так' if r[6] else 'Ні'}\n\n🎒 Інвентар: "+(", ".join(f"{k}×{v}" for k,v in inv.items()) or "порожній"),
            parse_mode="Markdown",reply_markup=kb([[("⬅️ Меню","menu:home")]]))
    elif action=="shop":
        await c.message.edit_text(f"🛍 Магазин\nОбирай предмет для покупки або натисни «Поповнити монети», щоб написати власнику @{OWNER_USERNAME} в особисті повідомлення.",reply_markup=shop_kb())
    elif action=="inventory":
        inv=await inventory(c.from_user.id)
        r=await user_row(c.from_user.id)
        await c.message.edit_text("🎒 Інвентар:\n"+("\n".join(f"{ITEMS[k][0]} ×{v}" for k,v in inv.items()) if inv else "Порожньо")+
                                  f"\n\nСтатус ВІП: {'активний' if r[6] else 'немає'}",reply_markup=kb([[("⬅️ Меню","menu:home")]]))
    elif action=="donate":
        await c.message.edit_text(f"💝 Підтримка автора\nТвій ідентифікатор у Telegram: {c.from_user.id}\nЗв'язок: @{OWNER_USERNAME}\nhttps://t.me/{OWNER_USERNAME}",reply_markup=kb([[("⬅️ Меню","menu:home")]]))
    elif action=="admin":
        if not await is_admin(c.from_user.id):
            await c.answer("Доступ заборонено.",show_alert=True); return
        await c.message.edit_text("🛠 Адмін-панель",reply_markup=admin_kb())
    await c.answer()

@router.callback_query(F.data.startswith("buy:"))
async def buy(c:CallbackQuery):
    if await user_is_banned(c.from_user.id):
        await c.answer("⛔ Тобі заборонено користуватися ботом.", show_alert=True)
        return
    item=c.data.split(":")[1]
    if item not in ITEMS: await c.answer("Невідомий товар."); return
    title,price,_=ITEMS[item]
    r=await user_row(c.from_user.id)
    if r[3]<price: await c.answer("Недостатньо монет.",show_alert=True); return
    if item=="vip" and r[6]:
        await c.answer("Позначка ВІП уже активна.",show_alert=True); return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET balance=balance-? WHERE user_id=?",(price,c.from_user.id))
        if item=="vip":
            await db.execute("UPDATE users SET vip=1 WHERE user_id=?",(c.from_user.id,))
        else:
            await db.execute("INSERT INTO inventory(user_id,item,qty) VALUES(?,?,1) ON CONFLICT(user_id,item) DO UPDATE SET qty=qty+1",(c.from_user.id,item))
        await db.commit()
    await c.answer("Покупку успішно здійснено!")
    with suppress(Exception): await c.message.edit_text(f"✅ Куплено: {title}.",reply_markup=kb([[("⬅️ Магазин","menu:shop")],[("⬅️ Меню","menu:home")]]))

# ======================== АДМІНІСТРУВАННЯ ========================
@router.callback_query(F.data.startswith("admin:"))
async def admin_actions(c:CallbackQuery,state:FSMContext):
    if not await is_admin(c.from_user.id):
        await c.answer("Доступ заборонено.",show_alert=True); return
    act=c.data.split(":")[1]
    mapping={"grant":(AdminStates.grant,"Введи числовий ідентифікатор або @імя_користувача та суму, наприклад: 123456 500"),
             "remove":(AdminStates.remove,"Введи числовий ідентифікатор або @імя_користувача та суму, наприклад: 123456 100"),
             "add":(AdminStates.add_admin,"Введи числовий ідентифікатор нового адміністратора."),
             "del":(AdminStates.remove_admin,"Введи числовий ідентифікатор адміністратора, якого потрібно видалити."),
             "broadcast":(AdminStates.broadcast,"Надішли текст оголошення одним повідомленням.")}
    if act=="promos":
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute("SELECT code,reward,max_uses,uses,created_at FROM promo_codes ORDER BY created_at DESC LIMIT 30")
            promos = await cur.fetchall()
        if not promos:
            await c.message.answer("🎟 Промокодів ще немає.", reply_markup=admin_kb())
        else:
            lines = []
            for code,reward,maximum,uses,created in promos:
                lines.append(f"🎟 {code} — {reward} 🪙 | активацій: {uses}/{maximum}")
                async with aiosqlite.connect(DB_PATH) as db:
                    cur = await db.execute("""SELECT u.full_name,u.username,pu.user_id
                        FROM promo_uses pu LEFT JOIN users u ON u.user_id=pu.user_id
                        WHERE pu.code=? ORDER BY pu.used_at DESC LIMIT 20""", (code,))
                    used = await cur.fetchall()
                for name,username,uid in used:
                    label = f"@{username}" if username else (name or str(uid))
                    lines.append(f"   • {label} (ідентифікатор {uid})")
            await c.message.answer("📋 Історія промокодів\\n\\n" + "\\n".join(lines), reply_markup=admin_kb())
        await c.answer()
        return
    if act=="stats":
        async with aiosqlite.connect(DB_PATH) as db:
            users=(await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
            coins=(await (await db.execute("SELECT COALESCE(SUM(balance),0) FROM users")).fetchone())[0]
            matches=(await (await db.execute("SELECT COUNT(*) FROM match_log")).fetchone())[0]
        await c.message.answer(f"📊 Користувачів: {users}\nМонет в обігу: {coins}\nЗавершених ігор: {matches}")
        await c.answer(); return
    st,msg=mapping[act]; await state.set_state(st)
    await c.message.answer(msg); await c.answer()

async def resolve_user(text):
    text=text.strip()
    if text.startswith("@"):
        uname=text[1:].lower()
        async with aiosqlite.connect(DB_PATH) as db:
            cur=await db.execute("SELECT user_id FROM users WHERE lower(username)=?",(uname,))
            row=await cur.fetchone()
            return row[0] if row else None
    with suppress(ValueError): return int(text)
    return None


def parse_duration(value: str):
    value = value.strip().lower()
    if value in {"perm", "permanent", "forever", "назавжди"}:
        return None
    match = re.fullmatch(r"(\d+)([hd])", value)
    if not match or int(match.group(1)) <= 0:
        return "invalid"
    return int(time.time()) + int(match.group(1)) * (86400 if match.group(2) == "d" else 3600)

@router.message(AdminStates.create_promo)
async def admin_create_promo(m: Message, state: FSMContext):
    if not await is_admin(m.from_user.id):
        await state.clear()
        return
    parts = (m.text or "").split()
    if len(parts) != 3:
        await m.answer("Формат: КОД МОНЕТИ КІЛЬКІСТЬ_АКТИВАЦІЙ. Наприклад: START500 500 20")
        return
    code = parts[0].upper()
    try:
        reward, max_uses = int(parts[1]), int(parts[2])
    except ValueError:
        await m.answer("Кількість монет і активацій мають бути числами.")
        return
    if not re.fullmatch(r"[A-Z0-9_-]{3,24}", code) or reward <= 0 or max_uses <= 0:
        await m.answer("Код: 3–24 символи латиницею/цифрами/_/-. Монети й активації мають бути більші за 0.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            await db.execute("INSERT INTO promo_codes(code,reward,max_uses,created_by,created_at) VALUES(?,?,?,?,?)",
                             (code,reward,max_uses,m.from_user.id,int(time.time())))
            await db.commit()
        except aiosqlite.IntegrityError:
            await m.answer("Такий промокод уже існує.")
            return
    await state.clear()
    await m.answer(f"✅ Промокод {code} створено: {reward} монет, {max_uses} активацій.", reply_markup=admin_kb())

@router.message(AdminStates.ban_user)
async def admin_ban_user(m: Message, state: FSMContext):
    if not await is_admin(m.from_user.id):
        await state.clear()
        return
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await m.answer("Формат: ID або @username та час: 12h, 3d чи perm.")
        return
    uid = await resolve_user(parts[0])
    until = parse_duration(parts[1])
    if not uid or until == "invalid":
        await m.answer("Користувача не знайдено або невірний формат часу.")
        return
    if uid == OWNER_ID:
        await m.answer("Власника бота не можна забанити.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""INSERT INTO bans(user_id,banned_until,reason,banned_by,created_at)
            VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
            banned_until=excluded.banned_until,banned_by=excluded.banned_by,created_at=excluded.created_at""",
            (uid,until,"Адміністративне блокування",m.from_user.id,int(time.time())))
        await db.commit()
    for game in games.values():
        player = game.get("players", {}).get(str(uid))
        if player:
            player["alive"] = False
    await state.clear()
    label = "назавжди" if until is None else f"до {time.strftime('%d.%m.%Y %H:%M UTC', time.gmtime(until))}"
    await m.answer(f"🔨 Гравця {uid} заблоковано {label}.", reply_markup=admin_kb())
    with suppress(Exception):
        await bot.send_message(uid, f"⛔ Тебе заблоковано {label}. Ти не зможеш користуватися ботом або брати участь у грі.")

@router.message(AdminStates.unban_user)
async def admin_unban_user(m: Message, state: FSMContext):
    if not await is_admin(m.from_user.id):
        await state.clear()
        return
    uid = await resolve_user((m.text or "").strip())
    if not uid:
        await m.answer("Введи правильний ID або @username.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM bans WHERE user_id=?", (uid,))
        removed = cur.rowcount
        await db.commit()
    await state.clear()
    await m.answer("🔓 Бан знято." if removed else "Активного бану немає.", reply_markup=admin_kb())
    with suppress(Exception):
        await bot.send_message(uid, "🔓 Тебе розбанили. Тепер ти знову можеш користуватися ботом.")

@router.callback_query(F.data == "promo:activate")
async def promo_activate_start(c: CallbackQuery, state: FSMContext):
    if await user_is_banned(c.from_user.id):
        await c.answer("⛔ Тобі заборонено користуватися ботом.", show_alert=True)
        return
    await state.set_state(AdminStates.activate_promo)
    await c.message.answer("🎟 Введи промокод для активації:")
    await c.answer()

@router.message(AdminStates.activate_promo)
async def promo_activate(m: Message, state: FSMContext):
    if await user_is_banned(m.from_user.id):
        await state.clear()
        await m.answer("⛔ Тобі заборонено користуватися ботом.")
        return
    code = (m.text or "").strip().upper()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT reward,max_uses,uses FROM promo_codes WHERE code=?", (code,))
        promo = await cur.fetchone()
        if not promo:
            await db.rollback()
            await m.answer("❌ Такого промокоду не існує.")
            return
        reward,max_uses,uses = promo
        cur = await db.execute("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code,m.from_user.id))
        if await cur.fetchone():
            await db.rollback()
            await m.answer("❌ Ти вже активував цей промокод.")
            return
        if uses >= max_uses:
            await db.rollback()
            await m.answer("❌ Ліміт активацій вичерпано.")
            return
        await db.execute("INSERT INTO promo_uses(code,user_id,used_at) VALUES(?,?,?)", (code,m.from_user.id,int(time.time())))
        await db.execute("UPDATE promo_codes SET uses=uses+1 WHERE code=?", (code,))
        await db.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (reward,m.from_user.id))
        await db.commit()
    await state.clear()
    await m.answer(f"✅ Промокод активовано! +{reward} 🪙.", reply_markup=main_menu())

@router.message(AdminStates.grant)
async def admin_grant(m:Message,state:FSMContext):
    if not await is_admin(m.from_user.id): await state.clear(); return
    parts=m.text.split()
    if len(parts)!=2: await m.answer("Формат: числовий ідентифікатор або @імя_користувача, потім сума"); return
    uid=await resolve_user(parts[0])
    with suppress(ValueError): amount=int(parts[1])
    if not uid or 'amount' not in locals() or amount<=0: await m.answer("Неправильні дані."); return
    await change_balance(uid,amount); await state.clear(); await m.answer("Монети нараховано.",reply_markup=admin_kb())
    with suppress(Exception): await bot.send_message(uid,f"Адміністратор нарахував тобі {amount} монет.")

@router.message(AdminStates.remove)
async def admin_remove(m:Message,state:FSMContext):
    if not await is_admin(m.from_user.id): await state.clear(); return
    parts=m.text.split()
    if len(parts)!=2: await m.answer("Формат: числовий ідентифікатор або @імя_користувача, потім сума"); return
    uid=await resolve_user(parts[0])
    try: amount=int(parts[1])
    except ValueError: amount=0
    if not uid or amount<=0 or not await change_balance(uid,-amount): await m.answer("Користувача не знайдено або на його рахунку недостатньо монет."); return
    await state.clear(); await m.answer("Монети списано.",reply_markup=admin_kb())
    with suppress(Exception): await bot.send_message(uid,f"Адміністратор списав з твого рахунку {amount} монет.")

@router.message(AdminStates.add_admin)
async def admin_add(m:Message,state:FSMContext):
    if not await is_admin(m.from_user.id): await state.clear(); return
    try: uid=int(m.text.strip())
    except ValueError: await m.answer("Потрібен числовий ідентифікатор користувача Telegram."); return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO admins(user_id) VALUES(?)",(uid,)); await db.commit()
    await state.clear(); await m.answer("Адміністратора додано.",reply_markup=admin_kb())

@router.message(AdminStates.remove_admin)
async def admin_del(m:Message,state:FSMContext):
    if not await is_admin(m.from_user.id): await state.clear(); return
    try: uid=int(m.text.strip())
    except ValueError: await m.answer("Потрібен числовий ідентифікатор користувача Telegram."); return
    if uid==OWNER_ID: await m.answer("Власника бота не можна видалити з адміністраторів."); return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM admins WHERE user_id=?",(uid,)); await db.commit()
    await state.clear(); await m.answer("Адміністратора видалено.",reply_markup=admin_kb())

@router.message(AdminStates.broadcast)
async def admin_broadcast(m:Message,state:FSMContext):
    if not await is_admin(m.from_user.id): await state.clear(); return
    async with aiosqlite.connect(DB_PATH) as db:
        cur=await db.execute("SELECT user_id FROM users"); ids=[r[0] for r in await cur.fetchall()]
    sent=0
    for uid in ids:
        try: await bot.send_message(uid,m.text); sent+=1
        except (TelegramForbiddenError,TelegramBadRequest): pass
        await asyncio.sleep(0.04)
    await state.clear(); await m.answer(f"Розсилання завершено. Повідомлення надіслано: {sent}/{len(ids)}",reply_markup=admin_kb())

# Під час активної гри можуть писати лише живі учасники.
@router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def moderate_game_chat(m: Message):
    game = games.get(m.chat.id)
    if not game or not m.from_user:
        return
    player = game.get("players", {}).get(str(m.from_user.id))
    if not player or not player.get("alive", False) or await user_is_banned(m.from_user.id):
        with suppress(TelegramBadRequest, TelegramForbiddenError):
            await m.delete()

# ======================== СТАН ВЕБСЕРВЕРА ========================
async def health(request):
    return web.Response(text="Бот гри «Мафія» працює",status=200)

async def run_web():
    app=web.Application()
    app.router.add_get("/",health)
    app.router.add_get("/health",health)
    runner=web.AppRunner(app)
    await runner.setup()
    site=web.TCPSite(runner,"0.0.0.0",PORT)
    await site.start()
    log.info("Сервер перевірки стану працює на порту %s",PORT)
    await asyncio.Event().wait()

async def main():
    global bot,dp
    if not BOT_TOKEN or BOT_TOKEN=="PASTE_BOT_TOKEN_HERE":
        raise RuntimeError("Задай змінну середовища BOT_TOKEN зі своїм токеном бота Telegram.")
    await db_init()
    bot=Bot(BOT_TOKEN)
    dp=Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.set_my_commands([BotCommand(command="start",description="Відкрити головне меню"),
                              BotCommand(command="game",description="Створити гру в груповому чаті")])
    await asyncio.gather(run_web(),dp.start_polling(bot,allowed_updates=dp.resolve_used_update_types()))

if __name__=="__main__":
    asyncio.run(main())
