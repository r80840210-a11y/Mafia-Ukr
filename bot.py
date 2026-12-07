import asyncio
import json
import logging
import os
import random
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
    BotCommand, FSInputFile
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ======================== CONFIG ========================
BOT_TOKEN = os.getenv("BOT_TOKEN", "PASTE_BOT_TOKEN_HERE")
OWNER_ID = 6624873620
OWNER_USERNAME = "v1nk_molik"
DB_PATH = os.getenv("DB_PATH", "mafia.sqlite3")
PORT = int(os.getenv("PORT", "8080"))
MIN_PLAYERS = 4
REGISTRATION_SECONDS = 90
DISCUSSION_SECONDS = 45
BALLOT_SECONDS = 45
WIN_REWARD = 100
LOSE_REWARD = 25

# GIF-анімації лежать поруч із цим файлом, тому окремо додавати file_id не потрібно.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
NIGHT_GIF = os.path.join(BASE_DIR, "night_transition.gif")
MORNING_GIF = os.path.join(BASE_DIR, "morning_transition.gif")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("mafia-bot")
router = Router()
bot: Bot | None = None
dp: Dispatcher | None = None
games: dict[int, dict] = {}
game_tasks: dict[int, asyncio.Task] = {}


async def send_phase_message(chat_id: int, phase: str, caption: str):
    """Надсилає GIF-анімацію з підписом одним повідомленням."""
    animation_path = NIGHT_GIF if phase == "night" else MORNING_GIF
    try:
        if os.path.isfile(animation_path):
            await bot.send_animation(
                chat_id=chat_id,
                animation=FSInputFile(animation_path),
                caption=caption,
            )
            return
        log.warning("Файл анімації не знайдено: %s", animation_path)
    except Exception as exc:
        log.warning("Не вдалося надіслати анімацію фази %s: %s", phase, exc)
    await bot.send_message(chat_id, caption)

ITEMS = {
    "armor": ("🛡 Захист", 150, "Одноразово: поглинає одну нічну атаку."),
    "fake": ("📄 Підроблені документи", 120, "Одноразово: перевірка комісара покаже мирного."),
    "priority": ("🎭 Квиток удачі", 200, "Додатковий предмет. Ролі в кожній грі розподіляються випадково."),
    "vip": ("👑 ВІП", 300, "Постійна позначка ВІП у списку гравців."),
}
ROLE_NAMES = {
    "citizen": "Мирний",
    "mafia": "Мафія",
    "don": "Дон",
    "commissioner": "Комісар",
    "doctor": "Лікар",
    "blocker": "Блокувальник",
    "bodyguard": "Охоронець",
    "maniac": "Маніяк",
    "mayor": "Міський голова",
}
TEAM = {
    "citizen": "town", "commissioner": "town", "doctor": "town",
    "blocker": "town", "bodyguard": "town", "mayor": "town",
    "mafia": "mafia", "don": "mafia", "maniac": "maniac",
}

class AdminStates(StatesGroup):
    grant = State()
    remove = State()
    add_admin = State()
    remove_admin = State()
    broadcast = State()

# ======================== DATABASE ========================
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

# ======================== KEYBOARDS ========================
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
    return kb([[ (f"{ITEMS[k][0]} — {ITEMS[k][1]}🪙","buy:"+k) ] for k in ITEMS])

def admin_kb():
    return kb([
        [("➕ Видати монети","admin:grant"),("➖ Забрати монети","admin:remove")],
        [("➕ Додати адміна","admin:add"),("➖ Видалити адміна","admin:del")],
        [("📊 Статистика","admin:stats"),("📣 Розсилка","admin:broadcast")],
        [("⬅️ Меню","menu:home")]
    ])

# ======================== USER COMMANDS ========================
@router.message(CommandStart())
async def start(m: Message):
    await touch_user(m.from_user)
    await m.answer("Вітаю! Це бот гри «Мафія». Обери дію:", reply_markup=main_menu())

def lobby_kb(chat_id):
    return kb([
        [("🎮 Приєднатися", f"join:{chat_id}")],
        [("▶️ Розпочати гру", f"startgame:{chat_id}")],
    ])


def lobby_text(g):
    names = [p["name"] for p in g["players"].values()]
    roster = "\n".join(f"{i}. {name}" for i, name in enumerate(names, 1)) or "Поки що ніхто не приєднався."
    return (f"🎭 Мафія — реєстрація\n"
            f"👥 Гравців: {len(names)}/{MIN_PLAYERS} мінімум\n\n"
            f"🟢 У лобі:\n{roster}\n\n"
            f"⏳ Реєстрація триває {REGISTRATION_SECONDS} секунд. Натискай «Приєднатися».\n"
            "▶️ Творець кімнати може розпочати гру кнопкою нижче, коли набереться мінімум гравців.")


@router.message(Command("game"))
async def create_game(m: Message):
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
    # Role composition scales with lobby; avoid overwhelming small games.
    n=len(players)
    roles=["mafia"]
    if n>=7: roles[0]="don"; roles.append("mafia")
    if n>=10: roles.append("mafia")
    if n>=10: roles.append("maniac")
    specials=["commissioner","doctor","blocker","bodyguard","mayor"]
    slots=max(0,n-len(roles)-1)  # reserve at least one citizen
    random.shuffle(specials)
    roles += specials[:min(slots, len(specials))]
    roles += ["citizen"]*(n-len(roles))
    random.shuffle(roles)
    # Ролі щоразу випадково розподіляються між усіма учасниками.
    random.shuffle(players)
    random.shuffle(roles)
    for p, role in zip(players, roles):
        p["role"] = role
        p["selected"] = p.get("selected", [])
    # Consume chosen consumables only after game has successfully passed minimum.
    async with aiosqlite.connect(DB_PATH) as db:
        for p in players:
            uid=p["uid"]
            for item in p["selected"]:
                if item=="vip":
                    continue
                await consume_item(uid,item,db)
            await db.execute("UPDATE users SET games=games+1 WHERE user_id=?", (uid,))
        await db.commit()
    g["phase"]="night"; g["day"]=1; g["night_actions"]={}; g["deadline"]=time.time()+60
    await send_phase_message(
        chat_id, "night",
        "🌙 Гру розпочато! Настала ніч. Для нічних дій перевір ролі в особистому чаті з ботом. Груповий чат залишається відкритим."
    )
    for p in players:
        try:
            role=p["role"]
            allies=[q["name"] for q in players if q["role"] in ("mafia","don") and q["uid"]!=p["uid"]]
            txt=f"Твоя роль: **{ROLE_NAMES[role]}**."
            if role in ("mafia","don"):
                txt += "\nТвоя команда: "+(", ".join(allies) if allies else "ти єдиний у мафії")
            await bot.send_message(p["uid"],txt,parse_mode="Markdown")
        except TelegramForbiddenError:
            pass
    await night_prompt(chat_id)

NIGHT_ACTIONS = {
    "mafia": "mafia_kill",
    "don": "mafia_kill",
    "commissioner": "check",
    "doctor": "heal",
    "blocker": "block",
    "bodyguard": "guard",
    "maniac": "maniac",
}


def required_night_players(g):
    return {
        str(p["uid"])
        for p in g["players"].values()
        if p["alive"] and p["role"] in NIGHT_ACTIONS
    }


async def night_prompt(chat_id):
    g = games.get(chat_id)
    if not g or g["phase"] != "night":
        return

    alive = [p for p in g["players"].values() if p["alive"]]
    for p in alive:
        kind = NIGHT_ACTIONS.get(p["role"])
        if not kind:
            continue

        if p["role"] in ("mafia", "don"):
            targets = [q for q in alive if q["role"] not in ("mafia", "don")]
        else:
            targets = [q for q in alive if q["uid"] != p["uid"]]
            if p["role"] == "doctor" and not p.get("self_heal_used"):
                targets = alive[:]

        if not targets:
            # Якщо законної цілі немає, роль автоматично пропускає дію.
            g["night_actions"][str(p["uid"])] = {"kind": kind, "target": 0}
            continue

        rows = [[(q["name"], f"night:{chat_id}:{kind}:{q['uid']}")] for q in targets]
        try:
            await bot.send_message(
                p["uid"],
                f"🌙 Нічна дія — {ROLE_NAMES[p['role']]}. Обери гравця:",
                reply_markup=kb(rows),
            )
        except TelegramForbiddenError:
            # Учасник уже відкривав бота під час приєднання, але якщо приватні
            # повідомлення стали недоступними, не зупиняємо всю гру.
            g["night_actions"][str(p["uid"])] = {"kind": kind, "target": 0}

    await maybe_resolve_night(chat_id)


async def maybe_resolve_night(chat_id):
    g = games.get(chat_id)
    if not g or g["phase"] != "night":
        return
    required = required_night_players(g)
    if required.issubset(set(g["night_actions"])):
        await resolve_night(chat_id)


@router.callback_query(F.data.startswith("join:"))
async def join_game(c: CallbackQuery):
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
    # Update the lobby roster but keep the Join button available to everyone.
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
    _,chat,uid=c.data.split(":")
    if c.from_user.id!=int(uid): await c.answer("Це меню іншого гравця.",show_alert=True); return
    await c.answer("Вибір збережено.")
    with suppress(Exception): await c.message.edit_text("✅ Предмети вибрано. Дочекайся початку гри.")

# ======================== NIGHT RESOLUTION ========================
@router.callback_query(F.data.startswith("night:"))
async def night_action(c: CallbackQuery):
    parts = c.data.split(":")
    chat_id, kind, target = int(parts[1]), parts[2], int(parts[3])
    g = games.get(chat_id)
    p = g and g["players"].get(str(c.from_user.id))

    if not g or g["phase"] != "night" or not p or not p["alive"]:
        await c.answer("Зараз нічна дія недоступна.", show_alert=True)
        return
    expected_kind = NIGHT_ACTIONS.get(p["role"])
    if expected_kind != kind:
        await c.answer("Ця дія не відповідає твоїй ролі.", show_alert=True)
        return
    if str(c.from_user.id) in g["night_actions"]:
        await c.answer("Ти вже виконав нічну дію.", show_alert=True)
        return

    alive_by_id = {q["uid"]: q for q in g["players"].values() if q["alive"]}
    target_player = alive_by_id.get(target)
    if target and not target_player:
        await c.answer("Цей гравець більше не бере участі в раунді.", show_alert=True)
        return
    if target == p["uid"] and p["role"] != "doctor":
        await c.answer("Не можна обирати самого себе.", show_alert=True)
        return
    if p["role"] in ("mafia", "don") and target_player and target_player["role"] in ("mafia", "don"):
        await c.answer("Мафія не може обирати гравця зі своєї команди.", show_alert=True)
        return

    g["night_actions"][str(c.from_user.id)] = {"kind": kind, "target": target}
    if p["role"] == "doctor" and target == p["uid"]:
        p["self_heal_used"] = True

    await c.answer("Нічну дію зараховано!")
    with suppress(Exception):
        await c.message.edit_text("✅ Твій вибір зараховано. Очікуємо на інших активних гравців.")
    await maybe_resolve_night(chat_id)


async def resolve_night(chat_id):
    g = games.get(chat_id)
    if not g or g["phase"] != "night":
        return
    required = required_night_players(g)
    if not required.issubset(set(g["night_actions"])):
        return

    g["phase"] = "resolving"
    players = g["players"]
    alive = {p["uid"]: p for p in players.values() if p["alive"]}
    actions = list(g["night_actions"].items())

    # Блокувальник скасовує нічну дію обраного гравця.
    blocked = {
        action["target"]
        for uid_s, action in actions
        if uid_s in players
        and players[uid_s]["alive"]
        and players[uid_s]["role"] == "blocker"
        and action["target"]
    }
    valid = [
        (int(uid), action)
        for uid, action in actions
        if int(uid) in alive and int(uid) not in blocked and action["target"]
    ]

    # Мафія голосує спільно. За нічиєї між цілями атака не відбувається.
    mafia_targets = [a["target"] for _, a in valid if a["kind"] == "mafia_kill"]
    mafia_target = None
    if mafia_targets:
        counts = Counter(mafia_targets)
        best = max(counts.values())
        leaders = [uid for uid, count in counts.items() if count == best]
        if len(leaders) == 1:
            mafia_target = leaders[0]

    maniac_targets = [a["target"] for _, a in valid if a["kind"] == "maniac"]
    heal_targets = {a["target"] for _, a in valid if a["kind"] == "heal"}
    guard_map = {
        a["target"]: uid for uid, a in valid
        if a["kind"] == "guard"
    }

    attacks = []
    if mafia_target:
        attacks.append(mafia_target)
    attacks.extend(maniac_targets)

    killed = []
    for target_id in attacks:
        victim = alive.get(target_id)
        if not victim or not victim["alive"]:
            continue

        # Лікар рятує обрану людину.
        if target_id in heal_targets:
            continue

        # Охоронець приймає атаку на себе, захищаючи підопічного.
        guard_id = guard_map.get(target_id)
        if guard_id and guard_id in alive and alive[guard_id]["alive"]:
            guard = alive[guard_id]
            if "armor" in guard.get("selected", []) and not guard.get("armor_used"):
                guard["armor_used"] = True
            else:
                guard["alive"] = False
                killed.append(guard)
            continue

        # Одноразовий захист від предмета.
        if "armor" in victim.get("selected", []) and not victim.get("armor_used"):
            victim["armor_used"] = True
            continue

        victim["alive"] = False
        killed.append(victim)

    # Комісар отримує результат перевірки лише в особистому чаті.
    for uid, action in valid:
        actor = alive.get(uid)
        if actor and actor["role"] == "commissioner" and action["kind"] == "check":
            target = players.get(str(action["target"]))
            if target:
                result = ROLE_NAMES[target["role"]]
                if "fake" in target.get("selected", []) and not target.get("fake_used"):
                    target["fake_used"] = True
                    result = "Мирний мешканець"
                with suppress(TelegramForbiddenError):
                    await bot.send_message(uid, f"🔎 Перевірка: {target['name']} — {result}.")

    if killed:
        names = ", ".join(p["name"] for p in killed)
        verb = "був убитий" if len(killed) == 1 else "були вбиті"
        await send_phase_message(
            chat_id, "morning",
            f"☀️ Ранок! Сьогодні вночі {verb}: {names}."
        )
    else:
        await send_phase_message(
            chat_id, "morning",
            "☀️ Ранок! Цієї ночі ніхто не загинув."
        )

    if await check_win(chat_id):
        return

    g["day"] += 1
    await open_vote(chat_id)


# ======================== DAY VOTING ========================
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
            weighted[target] += 2 if voter["role"] == "mayor" else 1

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
            f"🚪 {candidate['name']} вигнаний із гри. Його роль: {ROLE_NAMES[candidate['role']]}.\n"
            f"Підсумок: 👍 {yes} за, 👎 {no} проти.",
        )
    else:
        name = candidate["name"] if candidate else "Кандидат"
        await bot.send_message(
            chat_id,
            f"🛡️ {name} залишається у грі.\nПідсумок: 👍 {yes} за, 👎 {no} проти.",
        )

    if await check_win(chat_id):
        return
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

# ======================== WIN / ECONOMY ========================
async def check_win(chat_id):
    g=games.get(chat_id)
    if not g: return True
    alive=[p for p in g["players"].values() if p["alive"]]
    mafia=sum(p["role"] in ("mafia","don") for p in alive)
    town=sum(TEAM[p["role"]]=="town" for p in alive)
    maniac=sum(p["role"]=="maniac" for p in alive)
    winner=None
    if not mafia and not maniac: winner="town"
    elif mafia and mafia>=town+maniac: winner="mafia"
    elif maniac and len(alive)==1: winner="maniac"
    if not winner: return False
    await bot.send_message(chat_id, f"🏆 Гру завершено! Перемогла команда: {'Мирні мешканці' if winner == 'town' else 'Мафія' if winner == 'mafia' else 'Маніяк'}.")
    async with aiosqlite.connect(DB_PATH) as db:
        for p in g["players"].values():
            won=TEAM[p["role"]]==winner or (winner=="maniac" and p["role"]=="maniac")
            reward=WIN_REWARD if won else LOSE_REWARD
            await db.execute("UPDATE users SET balance=balance+?,wins=wins+? WHERE user_id=?",
                             (reward,1 if won else 0,p["uid"]))
        await db.execute("INSERT INTO match_log(chat_id,winner,finished_at) VALUES(?,?,?)",(chat_id,winner,int(time.time())))
        await db.commit()
    games.pop(chat_id,None)
    task=game_tasks.pop(chat_id,None)
    if task and task is not asyncio.current_task(): task.cancel()
    return True

# ======================== MENU / SHOP / PROFILE ========================
@router.callback_query(F.data.startswith("menu:"))
async def menu(c:CallbackQuery):
    await touch_user(c.from_user)
    action=c.data.split(":")[1]
    if action=="home":
        await c.message.edit_text("Головне меню:",reply_markup=main_menu())
    elif action=="profile":
        r=await user_row(c.from_user.id)
        inv=await inventory(c.from_user.id)
        await c.message.edit_text(
            f"👤 {r[2]}\nID: `{r[0]}`\nБаланс: 🪙 {r[3]}\nІгор: {r[4]}\nПеремог: {r[5]}\nVIP: {'Так' if r[6] else 'Ні'}\n\n🎒 Інвентар: "+(", ".join(f"{k}×{v}" for k,v in inv.items()) or "порожній"),
            parse_mode="Markdown",reply_markup=kb([[("⬅️ Меню","menu:home")]]))
    elif action=="shop":
        await c.message.edit_text("🛍 Магазин. Натисни предмет, щоб купити:",reply_markup=shop_kb())
    elif action=="inventory":
        inv=await inventory(c.from_user.id)
        r=await user_row(c.from_user.id)
        await c.message.edit_text("🎒 Інвентар:\n"+("\n".join(f"{ITEMS[k][0]} ×{v}" for k,v in inv.items()) if inv else "Порожньо")+
                                  f"\n\nVIP: {'активний' if r[6] else 'немає'}",reply_markup=kb([[("⬅️ Меню","menu:home")]]))
    elif action=="donate":
        await c.message.edit_text(f"💝 Підтримка автора\nТвій Telegram ID: {c.from_user.id}\nЗв'язок: @{OWNER_USERNAME}\nhttps://t.me/{OWNER_USERNAME}",reply_markup=kb([[("⬅️ Меню","menu:home")]]))
    elif action=="admin":
        if not await is_admin(c.from_user.id):
            await c.answer("Доступ заборонено.",show_alert=True); return
        await c.message.edit_text("🛠 Адмін-панель",reply_markup=admin_kb())
    await c.answer()

@router.callback_query(F.data.startswith("buy:"))
async def buy(c:CallbackQuery):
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

# ======================== ADMIN ========================
@router.callback_query(F.data.startswith("admin:"))
async def admin_actions(c:CallbackQuery,state:FSMContext):
    if not await is_admin(c.from_user.id):
        await c.answer("Доступ заборонено.",show_alert=True); return
    act=c.data.split(":")[1]
    mapping={"grant":(AdminStates.grant,"Введи числовий ID або @імя_користувача та суму, наприклад: 123456 500"),
             "remove":(AdminStates.remove,"Введи числовий ID або @імя_користувача та суму, наприклад: 123456 100"),
             "add":(AdminStates.add_admin,"Введи числовий ID нового адміністратора."),
             "del":(AdminStates.remove_admin,"Введи числовий ID адміністратора, якого потрібно видалити."),
             "broadcast":(AdminStates.broadcast,"Надішли текст оголошення одним повідомленням.")}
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

@router.message(AdminStates.grant)
async def admin_grant(m:Message,state:FSMContext):
    if not await is_admin(m.from_user.id): await state.clear(); return
    parts=m.text.split()
    if len(parts)!=2: await m.answer("Формат: числовий ID або @імя_користувача, потім сума"); return
    uid=await resolve_user(parts[0])
    with suppress(ValueError): amount=int(parts[1])
    if not uid or 'amount' not in locals() or amount<=0: await m.answer("Неправильні дані."); return
    await change_balance(uid,amount); await state.clear(); await m.answer("Монети нараховано.",reply_markup=admin_kb())
    with suppress(Exception): await bot.send_message(uid,f"Адміністратор нарахував тобі {amount} монет.")

@router.message(AdminStates.remove)
async def admin_remove(m:Message,state:FSMContext):
    if not await is_admin(m.from_user.id): await state.clear(); return
    parts=m.text.split()
    if len(parts)!=2: await m.answer("Формат: числовий ID або @імя_користувача, потім сума"); return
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
    except ValueError: await m.answer("Потрібен числовий ID користувача Telegram."); return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO admins(user_id) VALUES(?)",(uid,)); await db.commit()
    await state.clear(); await m.answer("Адміністратора додано.",reply_markup=admin_kb())

@router.message(AdminStates.remove_admin)
async def admin_del(m:Message,state:FSMContext):
    if not await is_admin(m.from_user.id): await state.clear(); return
    try: uid=int(m.text.strip())
    except ValueError: await m.answer("Потрібен числовий ID користувача Telegram."); return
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

# ======================== GROUP CHAT: OPEN FOR EVERYONE ========================\n\n# ======================== WEB HEALTH ========================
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
    log.info("Health server listening on %s",PORT)
    await asyncio.Event().wait()

async def main():
    global bot,dp
    if not BOT_TOKEN or BOT_TOKEN=="PASTE_BOT_TOKEN_HERE":
        raise RuntimeError("Set BOT_TOKEN environment variable to your Telegram bot token.")
    await db_init()
    bot=Bot(BOT_TOKEN)
    dp=Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.set_my_commands([BotCommand(command="start",description="Відкрити головне меню"),
                              BotCommand(command="game",description="Створити гру в груповому чаті")])
    await asyncio.gather(run_web(),dp.start_polling(bot,allowed_updates=dp.resolve_used_update_types()))

if __name__=="__main__":
    asyncio.run(main())
