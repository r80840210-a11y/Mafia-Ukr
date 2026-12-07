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
    BotCommand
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

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("mafia-bot")
router = Router()
bot: Bot | None = None
dp: Dispatcher | None = None
games: dict[int, dict] = {}
game_tasks: dict[int, asyncio.Task] = {}

ITEMS = {
    "armor": ("🛡 Захист", 150, "Одноразово: поглинає одну нічну атаку."),
    "fake": ("📄 Підроблені документи", 120, "Одноразово: перевірка комісара покаже мирного."),
    "priority": ("🎭 Перевага ролі", 200, "Підвищує шанс отримати активну роль у цій грі."),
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
    return kb([[ ("🎮 Приєднатися", f"join:{chat_id}") ]])


def lobby_text(g):
    names = [p["name"] for p in g["players"].values()]
    roster = "\n".join(f"{i}. {name}" for i, name in enumerate(names, 1)) or "Поки що ніхто не приєднався."
    return (f"🎭 Мафія — реєстрація\n"
            f"👥 Гравців: {len(names)}/{MIN_PLAYERS} мінімум\n\n"
            f"🟢 У лобі:\n{roster}\n\n"
            f"⏳ Реєстрація триває {REGISTRATION_SECONDS} секунд. Натискай «Приєднатись».")


@router.message(Command("game"))
async def create_game(m: Message):
    if m.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await m.answer("Гру можна створити лише в групі. Додай бота до групи та введи /game.")
        return
    if m.chat.id in games:
        await m.answer("У цьому чаті вже є активна гра.")
        return
    games[m.chat.id] = {
        "chat_id":m.chat.id, "phase":"registration", "players":{}, "day":0,
        "created":time.time(), "night_actions":{}, "votes":{}, "final_votes":{},
        "candidate":None, "deadline":time.time()+REGISTRATION_SECONDS
    }
    g=games[m.chat.id]
    lobby_msg = await m.answer(lobby_text(g), reply_markup=lobby_kb(m.chat.id))
    g["lobby_message_id"] = lobby_msg.message_id
    game_tasks[m.chat.id]=asyncio.create_task(registration_timer(m.chat.id))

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
    # Priority consumable slightly improves chance of an active town role if possible.
    for p in players:
        p["role"]="citizen"
        p["selected"] = p.get("selected",[])
    # assign role slots to priority users first, then shuffle remaining
    priority_users=[p for p in players if "priority" in p["selected"]]
    random.shuffle(priority_users)
    remaining=[p for p in players if p not in priority_users]
    random.shuffle(remaining)
    order=priority_users+remaining
    for p,role in zip(order,roles):
        p["role"]=role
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
    await bot.send_message(chat_id,"🌙 Гру розпочато! Настала ніч. Усі гравці мовчать у групі.")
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

async def night_prompt(chat_id):
    g=games.get(chat_id)
    if not g: return
    alive=[p for p in g["players"].values() if p["alive"]]
    for p in alive:
        role=p["role"]
        action_roles={
            "mafia":"mafia_kill","don":"mafia_kill","commissioner":"check",
            "doctor":"heal","blocker":"block","bodyguard":"guard","maniac":"maniac"
        }
        if role not in action_roles: continue
        targets=[q for q in alive if q["uid"]!=p["uid"]]
        if role=="doctor" and not p.get("self_heal_used"):
            targets=alive[:]
        if role=="mafia" or role=="don":
            # Mafia members select a shared target; Don/mafia votes are tallied.
            targets=[q for q in alive if q["role"] not in ("mafia","don")]
        if not targets: continue
        rows=[]
        for q in targets:
            rows.append([(q["name"],f"night:{chat_id}:{action_roles[role]}:{q['uid']}")])
        try:
            await bot.send_message(p["uid"],f"🌙 Нічна дія — {ROLE_NAMES[role]}. Обери ціль:",reply_markup=kb(rows))
        except TelegramForbiddenError:
            pass
    asyncio.create_task(night_timer(chat_id))

async def night_timer(chat_id):
    await asyncio.sleep(60)
    g=games.get(chat_id)
    if g and g["phase"]=="night":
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
async def night_action(c:CallbackQuery):
    parts=c.data.split(":"); chat_id=int(parts[1]); kind=parts[2]; target=int(parts[3])
    g=games.get(chat_id)
    p=g and g["players"].get(str(c.from_user.id))
    if not g or g["phase"]!="night" or not p or not p["alive"]:
        await c.answer("Зараз ця дія недоступна.",show_alert=True); return
    if str(c.from_user.id) in g["night_actions"]:
        await c.answer("Ти вже зробив нічну дію.",show_alert=True); return
    if target not in [q["uid"] for q in g["players"].values() if q["alive"]]:
        await c.answer("Ця ціль більше недоступна.",show_alert=True); return
    g["night_actions"][str(c.from_user.id)]={"kind":kind,"target":target}
    if p["role"]=="doctor" and target==p["uid"]: p["self_heal_used"]=True
    await c.answer("Дію прийнято. Повторно обрати ціль не можна.")
    with suppress(Exception): await c.message.edit_text("✅ Нічну дію прийнято.")

async def resolve_night(chat_id):
    g=games.get(chat_id)
    if not g or g["phase"]!="night": return
    g["phase"]="resolving"
    players=g["players"]; alive={p["uid"]:p for p in players.values() if p["alive"]}
    actions=list(g["night_actions"].items())
    blocked=set()
    for uid_s,a in actions:
        actor=players.get(uid_s)
        if actor and actor["alive"] and actor["role"]=="blocker":
            blocked.add(a["target"])
    valid=[(int(uid),a) for uid,a in actions if int(uid) in alive and int(uid) not in blocked]
    mafia_targets=[a["target"] for uid,a in valid if a["kind"]=="mafia_kill"]
    mafia_target=Counter(mafia_targets).most_common(1)[0][0] if mafia_targets else None
    maniac_targets=[a["target"] for uid,a in valid if a["kind"]=="maniac"]
    heal_targets={a["target"] for uid,a in valid if a["kind"]=="heal"}
    guard_targets={a["target"] for uid,a in valid if a["kind"]=="guard"}
    protected=set(heal_targets)|set(guard_targets)
    killed=[]
    for target in ([mafia_target] if mafia_target else [])+maniac_targets:
        if target in protected: continue
        victim=alive.get(target)
        if not victim or not victim["alive"]: continue
        if "armor" in victim.get("selected",[]) and not victim.get("armor_used"):
            victim["armor_used"]=True; continue
        if target in guard_targets:
            continue
        victim["alive"]=False; killed.append(victim)
    # Commissioner checks (results sent privately)
    for uid,a in valid:
        actor=alive.get(uid)
        if actor and actor["role"]=="commissioner" and a["kind"]=="check":
            target=players.get(str(a["target"]))
            if target:
                result=ROLE_NAMES[target["role"]]
                if "fake" in target.get("selected",[]) and not target.get("fake_used"):
                    target["fake_used"]=True; result="Мирний"
                with suppress(TelegramForbiddenError):
                    await bot.send_message(uid,f"🔎 Результат перевірки: {target['name']} — {result}.")
    if killed:
        names = ", ".join(x["name"] for x in killed)
        verb = "був убитий" if len(killed) == 1 else "були вбиті"
        await bot.send_message(chat_id, f"☀️ Ранок! Сьогодні вночі {verb}: {names}.")
    else:
        await bot.send_message(chat_id, "☀️ Ранок! Цієї ночі ніхто не загинув.")
    if await check_win(chat_id): return
    g["phase"]="discussion"; g["day"]+=1
    await bot.send_message(chat_id,f"💬 Обговорення триватиме {DISCUSSION_SECONDS} секунд. Живі гравці можуть спілкуватися.")
    await asyncio.sleep(DISCUSSION_SECONDS)
    g=games.get(chat_id)
    if g and g["phase"]=="discussion":
        await open_vote(chat_id)

# ======================== DAY VOTING ========================
async def open_vote(chat_id):
    g=games.get(chat_id)
    if not g: return
    g["phase"]="vote"; g["votes"]={}
    alive=[p for p in g["players"].values() if p["alive"]]
    for p in alive:
        rows=[]
        for q in alive:
            if q["uid"]==p["uid"]: continue
            rows.append([(q["name"],f"vote:{chat_id}:{q['uid']}")])
        rows.append([("Утриматися","vote:"+str(chat_id)+":0")])
        with suppress(TelegramForbiddenError):
            await bot.send_message(p["uid"],"🗳️ Голосування: кого висунути?",reply_markup=kb(rows))
    await bot.send_message(chat_id,"🗳️ Розпочалося голосування. Обери кандидата в особистому чаті з ботом.")
    asyncio.create_task(vote_timer(chat_id))

async def vote_timer(chat_id):
    await asyncio.sleep(BALLOT_SECONDS)
    g=games.get(chat_id)
    if not g or g["phase"]!="vote": return
    counts=Counter(g["votes"].values())
    counts.pop(0,None)
    if not counts:
        await bot.send_message(chat_id,"Голосування завершилося. Кандидата не обрано.")
        await next_night(chat_id); return
    top=counts.most_common()
    maxv=top[0][1]
    leaders=[uid for uid,v in top if v==maxv]
    if len(leaders)!=1:
        await bot.send_message(chat_id,"Нічия під час висування — нікого не висуваємо.")
        await next_night(chat_id); return
    g["candidate"]=int(leaders[0]); g["phase"]="referendum"; g["final_votes"]={}
    cand=g["players"].get(str(g["candidate"]))
    candidate_name = cand["name"] if cand else "гравця"
    await bot.send_message(
        chat_id,
        f"📣 Кандидат на вигнання: {candidate_name}.\\n"
        "🗳️ Голосування відбувається тут, у групі. Оберіть варіант:",
        reply_markup=kb([
            [("👍 Так, вигнати", f"refer:{chat_id}:yes"),
             ("👎 Ні, залишити", f"refer:{chat_id}:no")]
        ])
    )
    asyncio.create_task(referendum_timer(chat_id))

@router.callback_query(F.data.startswith("vote:"))
async def vote(c:CallbackQuery):
    _,chat,target=c.data.split(":"); chat_id=int(chat); uid=c.from_user.id
    g=games.get(chat_id); p=g and g["players"].get(str(uid))
    if not g or g["phase"]!="vote" or not p or not p["alive"]:
        await c.answer("Голосування недоступне.",show_alert=True); return
    if str(uid) in g["votes"]: await c.answer("Ти вже проголосував.",show_alert=True); return
    g["votes"][str(uid)]=int(target)
    await c.answer("Голос прийнято.")
    with suppress(Exception): await c.message.edit_text("✅ Голос зафіксовано.")

async def referendum_timer(chat_id):
    await asyncio.sleep(BALLOT_SECONDS)
    g=games.get(chat_id)
    if not g or g["phase"]!="referendum": return
    yes=sum(v=="yes" for v in g["final_votes"].values())
    no=sum(v=="no" for v in g["final_votes"].values())
    cand=g["players"].get(str(g["candidate"]))
    if cand and yes>no:
        cand["alive"]=False
        await bot.send_message(chat_id,f"🚪 {cand['name']} вигнаний. Його роль: {ROLE_NAMES[cand['role']]}.")
    else:
        await bot.send_message(chat_id,"🗳️ Кандидат залишається у грі: голоси розділилися порівну або більшість проти вигнання.")
    if await check_win(chat_id): return
    await next_night(chat_id)

@router.callback_query(F.data.startswith("refer:"))
async def referendum(c:CallbackQuery):
    _,chat,choice=c.data.split(":"); chat_id=int(chat); uid=c.from_user.id
    g=games.get(chat_id); p=g and g["players"].get(str(uid))
    if not g or g["phase"]!="referendum" or not p or not p["alive"]:
        await c.answer("Голосування недоступне.",show_alert=True); return
    if str(uid) in g["final_votes"]: await c.answer("Ти вже проголосував.",show_alert=True); return
    g["final_votes"][str(uid)]=choice
    await c.answer("Твій голос зараховано.")

async def next_night(chat_id):
    g=games.get(chat_id)
    if not g: return
    g["phase"]="night"; g["night_actions"]={}
    await bot.send_message(chat_id,"🌙 Настала ніч. У групі потрібно дотримуватися тиші.")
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

# ======================== GROUP SILENCE ========================
@router.message(F.chat.type.in_({ChatType.GROUP,ChatType.SUPERGROUP}))
async def group_moderation(m:Message):
    g=games.get(m.chat.id)
    if not g: return
    uid=m.from_user.id if m.from_user else None
    p=g["players"].get(str(uid)) if uid else None
    # У групі пишуть лише учасники поточної гри:
    # під час реєстрації та обговорення — живі гравці;
    # вночі й під час голосувань чат залишається тихим.
    allowed = (
        p is not None and p["alive"]
        and g["phase"] in ("registration", "discussion")
    )
    if not allowed:
        try:
            await m.delete()
        except (TelegramForbiddenError,TelegramBadRequest):
            pass

# ======================== WEB HEALTH ========================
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
