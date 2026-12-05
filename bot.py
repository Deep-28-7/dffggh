import asyncio, os, re, time, shutil, tempfile, secrets, string
from pathlib import Path

import aiosqlite
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, PreCheckoutQuery, LabeledPrice,
    InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, FSInputFile,
)
from aiogram.exceptions import TelegramBadRequest

from telethon import TelegramClient, types
from telethon.sessions import StringSession
from telethon.errors import (
    SessionPasswordNeededError, PhoneCodeInvalidError,
    PasswordHashInvalidError, FloodWaitError,
)

load_dotenv()

BOT_TOKEN  = os.getenv("BOT_TOKEN", "")
API_ID     = int(os.getenv("API_ID", "0") or 0)
API_HASH   = os.getenv("API_HASH", "")
ADMIN_IDS  = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
UPI_ID     = os.getenv("UPI_ID", "")
UPI_NAME   = os.getenv("UPI_NAME", "SRC EXTRACTOR")
DB_PATH    = os.getenv("DB_PATH", "bot.db")
FREE_QUOTA = int(os.getenv("FREE_QUOTA", "5"))
THUMB_DIR  = Path("thumbs"); THUMB_DIR.mkdir(exist_ok=True)

PLANS = {
    "1d":  {"title": "1 Day",   "days": 1,  "inr": 15,  "stars": 20},
    "3d":  {"title": "3 Days",  "days": 3,  "inr": 40,  "stars": 55},
    "5d":  {"title": "5 Days",  "days": 5,  "inr": 60,  "stars": 80},
    "7d":  {"title": "7 Days",  "days": 7,  "inr": 80,  "stars": 110},
    "15d": {"title": "15 Days", "days": 15, "inr": 140, "stars": 190},
    "30d": {"title": "30 Days", "days": 30, "inr": 250, "stars": 340, "best": True},
}

db: aiosqlite.Connection
STOP_FLAGS: dict[int, bool] = {}
router = Router()

# ───────────────────────── helpers ─────────────────────────

def now() -> int:
    return int(time.time())

def fmt_ts(ts: int) -> str:
    return time.strftime("%d %b %Y, %H:%M", time.localtime(ts))

def esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

async def get_user(uid: int):
    async with db.execute("SELECT * FROM users WHERE user_id=?", (uid,)) as cur:
        return await cur.fetchone()

async def ensure_user(uid: int, username: str = "", first_name: str = ""):
    await db.execute(
        "INSERT INTO users(user_id, username, first_name, created_at) VALUES(?,?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
        (uid, username or "", first_name or "", now()))
    await db.commit()

async def get_settings(uid: int):
    await db.execute("INSERT OR IGNORE INTO settings(user_id) VALUES(?)", (uid,))
    await db.commit()
    async with db.execute("SELECT * FROM settings WHERE user_id=?", (uid,)) as cur:
        return await cur.fetchone()

def is_premium(u) -> bool:
    return bool(u) and u["plan_expires_ts"] > now()

async def check_access(uid: int):
    u = await get_user(uid)
    if not u:
        return False, "start"
    if is_premium(u):
        return True, ""
    if u["quota_used"] >= FREE_QUOTA:
        return False, "quota"
    return True, ""

async def get_client(uid: int) -> TelegramClient:
    u = await get_user(uid)
    if not u or not u["session"]:
        raise RuntimeError("SESSION_MISSING")
    client = TelegramClient(StringSession(u["session"]), API_ID, API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("SESSION_MISSING")
    return client

# ───────────────────────── keyboards ─────────────────────────

def kb_main():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Start Forwarding Now", callback_data="go")],
        [InlineKeyboardButton(text="🔐 Login", callback_data="m:login"),
         InlineKeyboardButton(text="📡 Set Channel", callback_data="m:setchannel")],
        [InlineKeyboardButton(text="⚙️ Settings", callback_data="m:setting"),
         InlineKeyboardButton(text="📊 My Plan", callback_data="m:myplan")],
        [InlineKeyboardButton(text="💎 Buy Premium", callback_data="m:buy"),
         InlineKeyboardButton(text="🎁 Transfer Premium", callback_data="m:tp")],
        [InlineKeyboardButton(text="🆔 My ID", callback_data="m:id"),
         InlineKeyboardButton(text="❓ Help", callback_data="m:help")],
        [InlineKeyboardButton(text="🚪 Logout", callback_data="m:logout"),
         InlineKeyboardButton(text="♻️ Reset", callback_data="m:reset")],
    ])

def kb_settings():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Caption Mode", callback_data="s:caption"),
         InlineKeyboardButton(text="Promo", callback_data="s:promo")],
        [InlineKeyboardButton(text="Rename Prefix", callback_data="s:rpre"),
         InlineKeyboardButton(text="Rename Suffix", callback_data="s:rsuf")],
        [InlineKeyboardButton(text="Remove Words", callback_data="s:remove"),
         InlineKeyboardButton(text="Hyperlink", callback_data="s:link")],
        [InlineKeyboardButton(text="Thumbnail", callback_data="s:thumb"),
         InlineKeyboardButton(text="Watermark", callback_data="s:mark")],
        [InlineKeyboardButton(text="Filters", callback_data="s:filters")],
        [InlineKeyboardButton(text="🧹 Clear All", callback_data="s:clear")],
        [InlineKeyboardButton(text="⬅️ Back", callback_data="go")],
    ])

def kb_plans():
    rows = []
    for code, p in PLANS.items():
        tag = " ⭐ BEST VALUE" if p.get("best") else ""
        rows.append([InlineKeyboardButton(
            text=f"{p['title']} — ₹{p['inr']}{tag}", callback_data=f"plan:{code}")])
    rows.append([InlineKeyboardButton(text="⬅️ Back", callback_data="go")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_methods(code: str):
    p = PLANS[code]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"⭐ Telegram Stars — {p['stars']} Stars",
                              callback_data=f"pay:stars:{code}")],
        [InlineKeyboardButton(text=f"📲 UPI / QR — ₹{p['inr']}",
                              callback_data=f"pay:upi:{code}")],
        [InlineKeyboardButton(text="⬅️ Back", callback_data="m:buy")],
    ])

def kb_admin(pid: int):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Approve", callback_data=f"p_ok:{pid}"),
        InlineKeyboardButton(text="❌ Reject", callback_data=f"p_no:{pid}"),
    ]])

# ───────────────────────── states ─────────────────────────

class Login(StatesGroup):
    phone = State(); code = State(); password = State()

class Dest(StatesGroup):
    value = State()

class Setg(StatesGroup):
    promo = State(); rpre = State(); rsuf = State()
    remove = State(); link = State(); mark = State(); thumb = State(); filters = State()

class Transfer(StatesGroup):
    source = State(); rng = State()

class UpiPay(StatesGroup):
    utr = State()

# ───────────────────────── /start ─────────────────────────

@router.message(CommandStart())
async def cmd_start(msg: Message, state: FSMContext):
    await state.clear()
    await ensure_user(msg.from_user.id, msg.from_user.username, msg.from_user.first_name)
    u = await get_user(msg.from_user.id)
    plan = f"💎 Premium till {fmt_ts(u['plan_expires_ts'])}" if is_premium(u) else \
           f"🆓 FREE TIER — {u['quota_used']}/{FREE_QUOTA} Used"
    await msg.answer(
        f"<b>SRC EXTRACTOR 4</b>\n\n"
        f"User: <code>{msg.from_user.id}</code>\n"
        f"Session: {'✅ Active' if u['session'] else '❌ Missing'}\n"
        f"Target: {'✅' if u['destination'] else '❌ Not set'}\n"
        f"Destination: <code>{esc(str(u['destination'] or '—'))}</code>\n"
        f"Plan: {plan}\n\n"
        f"Telegram login → set destination → configure settings → pick source → forward.",
        reply_markup=kb_main())

@router.callback_query(F.data == "go")
async def cb_go(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    u = await get_user(cb.from_user.id)
    await cb.message.edit_text(
        f"<b>Main Menu</b>\n\nSession: {'✅' if u['session'] else '❌ Missing'}\n"
        f"Destination: <code>{esc(str(u['destination'] or '—'))}</code>",
        reply_markup=kb_main())
    await cb.answer()

# ───────────────────────── /login ─────────────────────────

@router.message(Command("login"))
async def cmd_login(msg: Message, state: FSMContext):
    await ensure_user(msg.from_user.id, msg.from_user.username, msg.from_user.first_name)
    await state.set_state(Login.phone)
    await msg.answer("📱 Mobile number with country code bhejo:\nExample: <code>+919876543210</code>")

@router.callback_query(F.data == "m:login")
async def cb_login(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Login.phone)
    await cb.message.edit_text("📱 Mobile number with country code bhejo:\nExample: <code>+919876543210</code>")
    await cb.answer()

@router.message(Login.phone)
async def login_phone(msg: Message, state: FSMContext):
    phone = msg.text.strip().replace(" ", "")
    if not re.fullmatch(r"\+\d{7,15}", phone):
        return await msg.answer("❌ Invalid format. Country code ke saath: <code>+919876543210</code>")
    await msg.answer("⏳ Code request bhej raha hoon...")
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    try:
        sent = await client.send_code_request(phone)
    except FloodWaitError as e:
        await client.disconnect()
        return await msg.answer(f"⏳ Flood wait: {e.seconds}s")
    except Exception as e:
        await client.disconnect()
        return await msg.answer(f"❌ {esc(str(e))}")
    await state.update_data(phone=phone, hash=sent.phone_code_hash,
                            session=client.session.save())
    await client.disconnect()
    await state.set_state(Login.code)
    await msg.answer("📩 Code aa gaya. Code bhejo.\n2FA on hai to code ke baad password maasunga.")

@router.message(Login.code)
async def login_code(msg: Message, state: FSMContext):
    data = await state.get_data()
    client = TelegramClient(StringSession(data["session"]), API_ID, API_HASH)
    await client.connect()
    try:
        await client.sign_in(data["phone"], msg.text.strip(),
                             phone_code_hash=data["hash"])
    except SessionPasswordNeededError:
        await state.set_state(Login.password)
        await state.update_data(session=client.session.save())
        await client.disconnect()
        return await msg.answer("🔑 2FA password bhejo:")
    except PhoneCodeInvalidError:
        await client.disconnect()
        return await msg.answer("❌ Galat code. Dobara bhejo ya /login se restart karo.")
    except Exception as e:
        await client.disconnect()
        return await msg.answer(f"❌ {esc(str(e))}")
    me = await client.get_me()
    await db.execute("UPDATE users SET session=?, phone=? WHERE user_id=?",
                     (client.session.save(), data["phone"], msg.from_user.id))
    await db.commit()
    await client.disconnect()
    await state.clear()
    await msg.answer(f"✅ Login ho gaya: {esc(me.first_name or '')} (<code>{me.id}</code>)",
                     reply_markup=kb_main())

@router.message(Login.password)
async def login_pass(msg: Message, state: FSMContext):
    data = await state.get_data()
    client = TelegramClient(StringSession(data["session"]), API_ID, API_HASH)
    await client.connect()
    try:
        await client.sign_in(password=msg.text.strip())
    except PasswordHashInvalidError:
        await client.disconnect()
        return await msg.answer("❌ Galat password.")
    await db.execute("UPDATE users SET session=?, phone=? WHERE user_id=?",
                     (client.session.save(), data["phone"], msg.from_user.id))
    await db.commit()
    await client.disconnect()
    await state.clear()
    await msg.answer("✅ Login complete.", reply_markup=kb_main())

@router.message(Command("logout"))
async def cmd_logout(msg: Message):
    await db.execute("UPDATE users SET session=NULL WHERE user_id=?", (msg.from_user.id,))
    await db.commit()
    await msg.answer("🚪 Session disconnect kar diya.", reply_markup=kb_main())

@router.callback_query(F.data == "m:logout")
async def cb_logout(cb: CallbackQuery):
    await db.execute("UPDATE users SET session=NULL WHERE user_id=?", (cb.from_user.id,))
    await db.commit()
    await cb.message.edit_text("🚪 Session disconnect.", reply_markup=kb_main())
    await cb.answer()

# ───────────────────────── /setchannel ─────────────────────────

@router.message(Command("setchannel"))
async def cmd_setchannel(msg: Message, state: FSMContext):
    await state.set_state(Dest.value)
    await msg.answer("📡 Destination channel/group ID bhejo:\nExample: <code>-1001234567890</code>\n\n"
                     "Ya <code>me</code> bhejo → apne private chat (Saved Messages) me save hoga.",
                     reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                         InlineKeyboardButton(text="💾 Save to My Private Chat", callback_data="dest:me")]]))

@router.callback_query(F.data == "m:setchannel")
async def cb_setchannel(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Dest.value)
    await cb.message.edit_text("📡 Destination ID bhejo (example <code>-1001234567890</code>) ya <code>me</code>:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💾 Save to My Private Chat", callback_data="dest:me")]]))
    await cb.answer()

@router.callback_query(F.data == "dest:me")
async def cb_dest_me(cb: CallbackQuery, state: FSMContext):
    await db.execute("UPDATE users SET destination='me' WHERE user_id=?", (cb.from_user.id,))
    await db.commit()
    await state.clear()
    await cb.message.edit_text("✅ Destination: apna private chat.", reply_markup=kb_main())
    await cb.answer()

@router.message(Dest.value)
async def dest_value(msg: Message, state: FSMContext):
    raw = msg.text.strip()
    if raw != "me" and not re.fullmatch(r"-?\d{5,}", raw):
        return await msg.answer("❌ Invalid ID. Numeric ID chahiye jaise <code>-1001234567890</code>.")
    await db.execute("UPDATE users SET destination=? WHERE user_id=?", (raw, msg.from_user.id))
    await db.commit()
    await state.clear()
    await msg.answer(f"✅ Destination set: <code>{esc(raw)}</code>\n\n"
                     "⚠️ Us channel me post karne ki permission honi chahiye.", reply_markup=kb_main())

# ───────────────────────── /setting ─────────────────────────

async def show_settings(target, uid: int, edit=False):
    s = await get_settings(uid)
    txt = "\n".join([
        "<b>⚙️ Permanent Settings</b>\n",
        f"Caption: <b>{s['caption_mode']}</b>",
        f"Promo: <code>{esc(s['promo'] or '—')}</code>",
        f"Rename: <code>{esc(s['rename_prefix'] or '')}</code>…<code>{esc(s['rename_suffix'] or '')}</code>",
        f"Remove: <code>{esc(s['remove_words'] or '—')}</code>",
        f"Hyperlink: <code>{esc(s['hyperlink'] or '—')}</code>",
        f"Thumbnail: {'✅' if s['thumb_path'] else '❌'}",
        f"Watermark: <code>{esc(s['watermark'] or '—')}</code>",
        f"Filters: {esc(s['filter_mode'])} <code>{esc(s['filters'] or '—')}</code>",
        "\nSaved settings future transfers me auto-apply hongi."])
    if edit:
        await target.edit_text(txt, reply_markup=kb_settings())
    else:
        await target.answer(txt, reply_markup=kb_settings())

@router.message(Command("setting"))
async def cmd_setting(msg: Message):
    await ensure_user(msg.from_user.id)
    await show_settings(msg, msg.from_user.id)

@router.callback_query(F.data == "m:setting")
async def cb_setting(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_settings(cb.message, cb.from_user.id, edit=True)
    await cb.answer()

@router.callback_query(F.data.startswith("s:"))
async def cb_setting_field(cb: CallbackQuery, state: FSMContext):
    field = cb.data.split(":", 1)[1]
    uid = cb.from_user.id
    if field == "clear":
        await db.execute("""UPDATE settings SET caption_mode='original', promo=NULL, rename_prefix=NULL,
                            rename_suffix=NULL, remove_words=NULL, hyperlink=NULL, thumb_path=NULL,
                            watermark=NULL, filters=NULL, filter_mode='off' WHERE user_id=?""", (uid,))
        await db.commit()
        await show_settings(cb.message, uid, edit=True)
        return await cb.answer("Cleared")
    if field == "caption":
        s = await get_settings(uid)
        nxt = {"original": "promo", "promo": "off", "off": "original"}[s["caption_mode"]]
        await db.execute("UPDATE settings SET caption_mode=? WHERE user_id=?", (nxt, uid))
        await db.commit()
        await show_settings(cb.message, uid, edit=True)
        return await cb.answer(f"Caption mode → {nxt}")
    if field == "thumb":
        await state.set_state(Setg.thumb)
        await cb.message.edit_text("🖼 Thumbnail ke liye photo bhejo (ya /setting se wapas).")
        return await cb.answer()
    await state.update_data(field=field)
    await state.set_state(Setg.mark)
    prompts = {
        "promo": "Promo caption text bhejo:",
        "rpre": "Rename prefix bhejo (filename ke aage lagega):",
        "rsuf": "Rename suffix bhejo (extension ke pehle lagega):",
        "remove": "Comma-separated words jo caption se hatane hain:",
        "link": "Hyperlink bhejo (URL):",
        "mark": "Watermark text bhejo:",
        "filters": "Extensions comma-separated bhejo (e.g. <code>mkv,mp4,zip</code>):",
    }
    await cb.message.edit_text("✏️ " + prompts[field])
    await cb.answer()

@router.message(Setg.mark)
async def setting_value(msg: Message, state: FSMContext):
    data = await state.get_data()
    field = data.get("field")
    uid = msg.from_user.id
    val = msg.text.strip()
    col = {"promo": "promo", "rpre": "rename_prefix", "rsuf": "rename_suffix",
           "remove": "remove_words", "link": "hyperlink", "mark": "watermark",
           "filters": "filters"}[field]
    if field == "filters":
        await db.execute("UPDATE settings SET filters=?, filter_mode='include' WHERE user_id=?", (val, uid))
    else:
        await db.execute(f"UPDATE settings SET {col}=? WHERE user_id=?", (val, uid))
    await db.commit()
    await state.clear()
    await show_settings(msg, uid)

@router.message(Setg.thumb)
async def setting_thumb(msg: Message, state: FSMContext):
    if not msg.photo:
        return await msg.answer("🖼 Photo (image) bhejo.")
    path = THUMB_DIR / f"{msg.from_user.id}.jpg"
    await msg.bot.download(msg.photo[-1].file_id, destination=path)
    await db.execute("UPDATE settings SET thumb_path=? WHERE user_id=?",
                     (str(path), msg.from_user.id))
    await db.commit()
    await state.clear()
    await show_settings(msg, msg.from_user.id)

# ───────────────────────── /id /help /reset ─────────────────────────

@router.message(Command("id"))
async def cmd_id(msg: Message):
    await msg.answer(f"Your ID: <code>{msg.from_user.id}</code>\nChat ID: <code>{msg.chat.id}</code>")

@router.callback_query(F.data == "m:id")
async def cb_id(cb: CallbackQuery):
    await cb.message.edit_text(f"Your ID: <code>{cb.from_user.id}</code>\nChat ID: <code>{cb.message.chat.id}</code>",
                               reply_markup=kb_main())
    await cb.answer()

@router.message(Command("help"))
async def cmd_help(msg: Message):
    await msg.answer(
        "<b>Help</b>\n\n"
        "/login — Telegram account connect\n"
        "/setchannel — destination set\n"
        "/setting — permanent caption/rename/thumbnail\n"
        "/forward — private & restricted transfer\n"
        "/publicforward — public high-speed\n"
        "/grouptransfer — group/forum transfer\n"
        "/bottransfer — bot se data\n"
        "/stop — transfer rokna\n"
        "/myplan — plan status\n"
        "/buy — premium kharido\n"
        "/transferpremium — premium gift code\n"
        "/redeem — gift code claim\n"
        "/id — ID nikalna\n"
        "/logout — session disconnect\n"
        "/reset — settings clear\n\n"
        "Quota: free me shared limit, khatam hone par /buy.")

@router.callback_query(F.data == "m:help")
async def cb_help(cb: CallbackQuery):
    await cmd_help(cb.message)
    await cb.answer()

@router.message(Command("reset"))
async def cmd_reset(msg: Message):
    await db.execute("""UPDATE settings SET caption_mode='original', promo=NULL, rename_prefix=NULL,
                        rename_suffix=NULL, remove_words=NULL, hyperlink=NULL, thumb_path=NULL,
                        watermark=NULL, filters=NULL, filter_mode='off' WHERE user_id=?""", (msg.from_user.id,))
    await db.commit()
    await msg.answer("♻️ Saved settings reset ho gaye.", reply_markup=kb_main())

@router.callback_query(F.data == "m:reset")
async def cb_reset(cb: CallbackQuery):
    await cmd_reset(cb.message)
    await cb.answer()

# ───────────────────────── plans ─────────────────────────

async def plan_text(uid: int) -> str:
    u = await get_user(uid)
    if is_premium(u):
        status = f"💎 Premium active till <b>{fmt_ts(u['plan_expires_ts'])}</b>"
    else:
        status = f"🆓 Free tier — <b>{u['quota_used']}/{FREE_QUOTA}</b> used"
    return (f"<b>💎 Premium Plans</b>\n\n{status}\n\n"
            "Premium: unlimited transfers, group-name uploads, max speed.\n"
            "30 Days = best value (~₹8.3/day).\n\n"
            "Payment: Telegram Stars (instant) ya UPI (admin approve).")

@router.message(Command("myplan"))
async def cmd_myplan(msg: Message):
    await ensure_user(msg.from_user.id)
    await msg.answer(await plan_text(msg.from_user.id), reply_markup=kb_main())

@router.callback_query(F.data == "m:myplan")
async def cb_myplan(cb: CallbackQuery):
    await ensure_user(cb.from_user.id)
    await cb.message.edit_text(await plan_text(cb.from_user.id), reply_markup=kb_main())
    await cb.answer()

@router.message(Command("buy"))
async def cmd_buy(msg: Message):
    await ensure_user(msg.from_user.id)
    await msg.answer(await plan_text(msg.from_user.id) + "\n\nPlan chuno:", reply_markup=kb_plans())

@router.callback_query(F.data == "m:buy")
async def cb_buy(cb: CallbackQuery):
    await ensure_user(cb.from_user.id)
    await cb.message.edit_text(await plan_text(cb.from_user.id) + "\n\nPlan chuno:", reply_markup=kb_plans())
    await cb.answer()

@router.callback_query(F.data.startswith("plan:"))
async def cb_plan(cb: CallbackQuery):
    code = cb.data.split(":")[1]
    p = PLANS[code]
    await cb.message.edit_text(
        f"<b>{p['title']}</b>\nAmount: ₹{p['inr']} / {p['stars']} Stars\n\n"
        "Payment method chuno:", reply_markup=kb_methods(code))
    await cb.answer()

# ───────── Telegram Stars ─────────

@router.callback_query(F.data.startswith("pay:stars:"))
async def pay_stars(cb: CallbackQuery):
    code = cb.data.split(":")[2]
    p = PLANS[code]
    await cb.bot.send_invoice(
        chat_id=cb.from_user.id,
        title=f"Premium — {p['title']}",
        description=f"SRC EXTRACTOR 4 premium access, {p['title']}.",
        payload=f"plan:{code}:{cb.from_user.id}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=p["title"], amount=p["stars"])],
    )
    await cb.answer()

@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=True)

async def activate_plan(uid: int, code: str) -> int:
    p = PLANS[code]
    u = await get_user(uid)
    base = max(u["plan_expires_ts"], now()) if u else now()
    new_ts = base + p["days"] * 86400
    await db.execute("UPDATE users SET plan_expires_ts=? WHERE user_id=?", (new_ts, uid))
    await db.commit()
    return new_ts

@router.message(F.successful_payment)
async def stars_paid(msg: Message):
    payload = msg.successful_payment.invoice_payload
    _, code, _uid = payload.split(":")
    p = PLANS[code]
    ts = await activate_plan(msg.from_user.id, code)
    await db.execute(
        "INSERT INTO payments(user_id, plan_code, amount, method, status, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (msg.from_user.id, code, p["inr"], "stars", "approved", now()))
    await db.commit()
    await msg.answer(f"✅ Payment received. Premium {p['title']} active — valid till {fmt_ts(ts)}.",
                     reply_markup=kb_main())

# ───────── UPI manual ─────────

@router.callback_query(F.data.startswith("pay:upi:"))
async def pay_upi(cb: CallbackQuery, state: FSMContext):
    code = cb.data.split(":")[2]
    p = PLANS[code]
    if not UPI_ID:
        return await cb.answer("UPI configure nahi hai", show_alert=True)
    upi_url = f"upi://pay?pa={UPI_ID}&pn={UPI_NAME}&am={p['inr']}&cu=INR&tn=Premium-{code}"
    caption = (f"<b>UPI Payment — ₹{p['inr']}</b>\n\n"
               f"UPI ID: <code>{UPI_ID}</code>\nName: {UPI_NAME}\nAmount: <b>₹{p['inr']}</b>\n\n"
               "Pay karke 12-digit UTR / reference number bhejo.\n"
               "Approve hone par premium auto-activate ho jayega.")
    try:
        import qrcode
        qr_path = Path(f"qr_{cb.from_user.id}.png")
        qrcode.make(upi_url).save(qr_path)
        await cb.message.answer_photo(FSInputFile(qr_path), caption=caption)
    except Exception:
        await cb.message.answer(caption)
    cur = await db.execute(
        "INSERT INTO payments(user_id, plan_code, amount, method, status, created_at) "
        "VALUES(?,?,?,?,?,?)", (cb.from_user.id, code, p["inr"], "upi", "pending", now()))
    await db.commit()
    await state.set_state(UpiPay.utr)
    await state.update_data(pid=cur.lastrowid)
    await cb.message.answer("🔢 UTR bhejo:")
    await cb.answer()

@router.message(UpiPay.utr)
async def upi_utr(msg: Message, state: FSMContext):
    data = await state.get_data()
    pid = data["pid"]
    utr = msg.text.strip()
    if not re.fullmatch(r"[A-Za-z0-9]{6,24}", utr):
        return await msg.answer("❌ UTR galat lag raha. 6–24 alphanumeric characters bhejo.")
    await db.execute("UPDATE payments SET utr=?, status='review' WHERE id=?", (utr, pid))
    await db.commit()
    await state.clear()
    async with db.execute("SELECT * FROM payments WHERE id=?", (pid,)) as cur:
        pay = await cur.fetchone()
    p = PLANS[pay["plan_code"]]
    await msg.answer("✅ UTR submit. Admin verify karega, phir premium activate.")
    for admin in ADMIN_IDS:
        try:
            await msg.bot.send_message(
                admin,
                f"💰 <b>New UPI payment</b>\nUser: <code>{msg.from_user.id}</code>\n"
                f"Plan: {p['title']} (₹{p['inr']})\nUTR: <code>{esc(utr)}</code>\nPayment #{pid}",
                reply_markup=kb_admin(pid))
        except Exception:
            pass

@router.callback_query(F.data.startswith("p_ok:"))
async def pay_approve(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("Admin only", show_alert=True)
    pid = int(cb.data.split(":")[1])
    async with db.execute("SELECT * FROM payments WHERE id=?", (pid,)) as cur:
        pay = await cur.fetchone()
    if not pay or pay["status"] == "approved":
        return await cb.answer("Already handled", show_alert=True)
    await db.execute("UPDATE payments SET status='approved' WHERE id=?", (pid,))
    await db.commit()
    ts = await activate_plan(pay["user_id"], pay["plan_code"])
    await cb.message.edit_text(cb.message.html_text + "\n\n✅ Approved")
    try:
        await cb.bot.send_message(
            pay["user_id"],
            f"✅ Payment approved. Premium {PLANS[pay['plan_code']]['title']} active till {fmt_ts(ts)}.",
            reply_markup=kb_main())
    except Exception:
        pass
    await cb.answer("Approved")

@router.callback_query(F.data.startswith("p_no:"))
async def pay_reject(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("Admin only", show_alert=True)
    pid = int(cb.data.split(":")[1])
    async with db.execute("SELECT * FROM payments WHERE id=?", (pid,)) as cur:
        pay = await cur.fetchone()
    await db.execute("UPDATE payments SET status='rejected' WHERE id=?", (pid,))
    await db.commit()
    await cb.message.edit_text(cb.message.html_text + "\n\n❌ Rejected")
    if pay:
        try:
            await cb.bot.send_message(pay["user_id"], "❌ Payment reject ho gaya. /buy se retry karo.")
        except Exception:
            pass
    await cb.answer("Rejected")

@router.message(Command("payments"))
async def cmd_payments(msg: Message):
    if msg.from_user.id not in ADMIN_IDS:
        return
    async with db.execute("SELECT * FROM payments WHERE status IN ('pending','review') "
                          "ORDER BY id DESC LIMIT 20") as cur:
        rows = await cur.fetchall()
    if not rows:
        return await msg.answer("No pending payments.")
    for r in rows:
        await msg.answer(
            f"#{r['id']} — user <code>{r['user_id']}</code>\n"
            f"Plan: {r['plan_code']} ₹{r['amount']} | {r['method']} | {r['status']}\n"
            f"UTR: <code>{esc(r['utr'] or '—')}</code>", reply_markup=kb_admin(r["id"]))

# ───────────────────────── premium transfer ─────────────────────────

@router.message(Command("transferpremium"))
async def cmd_tp(msg: Message):
    u = await get_user(msg.from_user.id)
    if not is_premium(u):
        return await msg.answer("Aapke paas active premium nahi hai. /buy")
    code = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(10))
    days = max(1, (u["plan_expires_ts"] - now()) // 86400)
    await db.execute("INSERT INTO redeem_codes(code, days, created_by, created_at) VALUES(?,?,?,?)",
                     (code, int(days), msg.from_user.id, now()))
    await db.execute("UPDATE users SET plan_expires_ts=? WHERE user_id=?", (now(), msg.from_user.id))
    await db.commit()
    await msg.answer(f"🎁 Gift code (remaining {int(days)} days):\n<code>{code}</code>\n\n"
                     f"Dusra user <code>/redeem {code}</code> bhej kar claim kare. Aapka premium abhi hat gaya.")

@router.callback_query(F.data == "m:tp")
async def cb_tp(cb: CallbackQuery):
    await cmd_tp(cb.message)
    await cb.answer()

@router.message(Command("redeem"))
async def cmd_redeem(msg: Message):
    parts = msg.text.split(maxsplit=1)
    if len(parts) < 2:
        return await msg.answer("Usage: <code>/redeem CODE</code>")
    code = parts[1].strip().upper()
    async with db.execute("SELECT * FROM redeem_codes WHERE code=? AND used_by IS NULL", (code,)) as cur:
        row = await cur.fetchone()
    if not row:
        return await msg.answer("❌ Invalid ya already used code.")
    await ensure_user(msg.from_user.id, msg.from_user.username, msg.from_user.first_name)
    u = await get_user(msg.from_user.id)
    new_ts = max(u["plan_expires_ts"], now()) + row["days"] * 86400
    await db.execute("UPDATE users SET plan_expires_ts=? WHERE user_id=?", (new_ts, msg.from_user.id))
    await db.execute("UPDATE redeem_codes SET used_by=?, used_at=? WHERE id=?",
                     (msg.from_user.id, now(), row["id"]))
    await db.commit()
    await msg.answer(f"✅ Claim ho gaya. Premium till {fmt_ts(new_ts)}.")

# ───────────────────────── transfer engine ─────────────────────────

def build_caption(s, original: str) -> str:
    if s["caption_mode"] == "original":
        cap = original or ""
    elif s["caption_mode"] == "promo":
        cap = s["promo"] or ""
    else:
        cap = ""
    if s["remove_words"]:
        for w in [x.strip() for x in s["remove_words"].split(",") if x.strip()]:
            cap = re.sub(re.escape(w), "", cap, flags=re.I)
    if s["hyperlink"]:
        cap = f"{cap}\n{s['hyperlink']}".strip()
    if s["watermark"]:
        cap = f"{cap}\n{s['watermark']}".strip()
    return cap.strip()

def rename(name: str, s) -> str:
    if not name:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    if s["rename_prefix"]:
        stem = f"{s['rename_prefix']}{stem}"
    if s["rename_suffix"]:
        stem = f"{stem}{s['rename_suffix']}"
    return f"{stem}.{ext}" if ext else stem

def allowed(ext: str, s) -> bool:
    if s["filter_mode"] == "off" or not s["filters"]:
        return True
    items = [x.strip().lower().lstrip(".") for x in s["filters"].split(",") if x.strip()]
    return (ext or "").lower().lstrip(".") in items

async def resolve_source(client, raw: str):
    raw = raw.strip()
    m = re.search(r"t\.me/(\+?[A-Za-z0-9_\-]+)(?:/(\d+))?", raw)
    if m:
        ent, start = m.group(1), m.group(2)
        target = f"https://t.me/{ent}" if ent.startswith("+") else ent
    else:
        target, start = raw, None
    if re.fullmatch(r"-?\d+", str(target)):
        target = int(target)
    entity = await client.get_entity(target)
    return entity, (int(start) if start else None)

async def start_transfer_flow(msg_or_cb, uid: int, kind: str, state: FSMContext):
    ok, reason = await check_access(uid)
    if not ok:
        if reason == "quota":
            return await msg_or_cb.answer(f"🚫 Free quota ({FREE_QUOTA}) khatam. /buy se premium lo.")
        return await msg_or_cb.answer("Pehle /start karo.")
    u = await get_user(uid)
    if not u["session"]:
        return await msg_or_cb.answer("❌ <b>Session Missing</b> — pehle /login karo.")
    if not u["destination"]:
        return await msg_or_cb.answer("❌ Destination set nahi hai. /setchannel")
    await state.set_state(Transfer.source)
    await state.update_data(kind=kind)
    hints = {
        "forward": "Private/restricted channel ka link ya ID bhejo (bot+session dono member hone chahiye).",
        "publicforward": "Public channel ka @username ya link bhejo.",
        "grouptransfer": "Group/forum link bhejo (topic ke liye link ke saath message ID).",
        "bottransfer": "Source bot ka link/@username bhejo.",
    }
    await msg_or_cb.answer(f"📥 {hints[kind]}\n\nRange ke liye: <code>link/123</code> ya start ID.")

@router.message(Command("forward", "publicforward", "grouptransfer", "bottransfer"))
async def cmd_transfer(msg: Message, state: FSMContext):
    await ensure_user(msg.from_user.id, msg.from_user.username, msg.from_user.first_name)
    kind = msg.text.split()[0].lstrip("/").split("@")[0]
    await start_transfer_flow(msg, msg.from_user.id, kind, state)

@router.callback_query(F.data.startswith("t:"))
async def cb_transfer(cb: CallbackQuery, state: FSMContext):
    kind = cb.data.split(":")[1]
    if kind == "stop":
        STOP_FLAGS[cb.from_user.id] = True
        return await cb.answer("⛔ Stop signal bheja")
    await cb.answer()
    await start_transfer_flow(cb.message, cb.from_user.id, kind, state)

@router.message(Transfer.source)
async def transfer_source(msg: Message, state: FSMContext):
    raw = msg.text.strip()
    start = None
    m = re.search(r"/(\d+)$", raw)
    if m:
        start = int(m.group(1))
        raw = raw[: m.start()]
    await state.update_data(source=raw, start=start)
    await state.set_state(Transfer.rng)
    await msg.answer("🔢 Kitne messages transfer karne hain? Number bhejo (max 10000) ya <code>all</code>.")

@router.message(Transfer.rng)
async def transfer_run(msg: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    raw_limit = msg.text.strip().lower()
    limit = 10000 if raw_limit == "all" else (int(raw_limit) if raw_limit.isdigit() else 100)
    uid = msg.from_user.id
    STOP_FLAGS[uid] = False

    status = await msg.answer("⏳ Connecting...")
    client = None
    tmpdir = tempfile.mkdtemp()
    try:
        client = await get_client(uid)
        try:
            entity, start_id = await resolve_source(client, data["source"])
        except Exception as e:
            return await status.edit_text(
                f"❌ Source resolve nahi hua: <code>{esc(str(e))}</code>\n"
                "Channel join karo aur dobara try karo.")
        if data.get("start"):
            start_id = data["start"]

        u = await get_user(uid)
        dest = u["destination"]
        if re.fullmatch(r"-?\d+", str(dest)):
            dest = int(dest)
        s = await get_settings(uid)
        copied = skipped = failed = 0
        last_update = now()

        async for m in client.iter_messages(entity, limit=limit, min_id=start_id or 0,
                                            reverse=bool(start_id)):
            if STOP_FLAGS.get(uid):
                break
            try:
                ext = getattr(m.file, "ext", "") if m.file else ""
                if m.media and not allowed(ext, s):
                    skipped += 1
                    continue
                cap = build_caption(s, m.text or "")
                if m.media:
                    path = await client.download_media(m, file=tmpdir)
                    if not path:
                        failed += 1
                        continue
                    attrs = [types.DocumentAttributeFilename(rename(os.path.basename(path), s))]
                    thumb = s["thumb_path"] if s["thumb_path"] and Path(s["thumb_path"]).exists() else None
                    await client.send_file(dest, path, caption=cap or None, attributes=attrs,
                                           thumb=thumb,
                                           force_document=bool(thumb or s["rename_prefix"] or s["rename_suffix"]))
                    os.remove(path)
                elif cap:
                    await client.send_message(dest, cap)
                copied += 1
            except FloodWaitError as e:
                await asyncio.sleep(e.seconds + 1)
            except Exception:
                failed += 1

            if now() - last_update >= 3:
                last_update = now()
                try:
                    await status.edit_text(f"🚀 Transferring...\n✅ {copied} | ⏭ {skipped} | ❌ {failed}")
                except TelegramBadRequest:
                    pass
            await asyncio.sleep(0.35)

        await status.edit_text(
            f"<b>✅ Transfer finished</b>\n\nCopied: {copied}\nSkipped: {skipped}\nFailed: {failed}"
            + ("\n\n⛔ Stopped by user." if STOP_FLAGS.get(uid) else ""), reply_markup=kb_main())

        if not is_premium(await get_user(uid)):
            await db.execute("UPDATE users SET quota_used=quota_used+1 WHERE user_id=?", (uid,))
            await db.commit()
    except RuntimeError as e:
        await status.edit_text(f"❌ {e} — /login karo.")
    except Exception as e:
        await status.edit_text(f"❌ Error: <code>{esc(str(e))}</code>")
    finally:
        STOP_FLAGS.pop(uid, None)
        if client:
            await client.disconnect()
        shutil.rmtree(tmpdir, ignore_errors=True)

@router.message(Command("stop"))
async def cmd_stop(msg: Message):
    STOP_FLAGS[msg.from_user.id] = True
    await msg.answer("⛔ Stop signal bheja.")

# ───────────────────────── boot ─────────────────────────

async def init_db():
    global db
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.executescript("""
    CREATE TABLE IF NOT EXISTS users(
        user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, session TEXT, phone TEXT,
        quota_used INTEGER DEFAULT 0, plan_expires_ts INTEGER DEFAULT 0,
        destination TEXT, created_at INTEGER);
    CREATE TABLE IF NOT EXISTS settings(
        user_id INTEGER PRIMARY KEY, caption_mode TEXT DEFAULT 'original', promo TEXT,
        rename_prefix TEXT, rename_suffix TEXT, remove_words TEXT, hyperlink TEXT,
        thumb_path TEXT, watermark TEXT, filters TEXT, filter_mode TEXT DEFAULT 'off');
    CREATE TABLE IF NOT EXISTS payments(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, plan_code TEXT, amount INTEGER,
        method TEXT, utr TEXT, status TEXT DEFAULT 'pending', created_at INTEGER);
    CREATE TABLE IF NOT EXISTS redeem_codes(
        id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE, days INTEGER,
        created_by INTEGER, used_by INTEGER, created_at INTEGER, used_at INTEGER);
    """)
    await db.commit()

async def main():
    if not BOT_TOKEN or not API_ID or not API_HASH:
        raise SystemExit("BOT_TOKEN / API_ID / API_HASH missing in .env")
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.set_my_commands([
        BotCommand(command="start", description="Main menu"),
        BotCommand(command="login", description="Telegram login"),
        BotCommand(command="setchannel", description="Set destination"),
        BotCommand(command="setting", description="Permanent settings"),
        BotCommand(command="forward", description="Private transfer"),
        BotCommand(command="publicforward", description="Public transfer"),
        BotCommand(command="grouptransfer", description="Group transfer"),
        BotCommand(command="bottransfer", description="Bot transfer"),
        BotCommand(command="stop", description="Stop transfer"),
        BotCommand(command="myplan", description="Plan status"),
        BotCommand(command="buy", description="Buy premium"),
        BotCommand(command="transferpremium", description="Gift premium"),
        BotCommand(command="redeem", description="Redeem gift code"),
        BotCommand(command="id", description="Get IDs"),
        BotCommand(command="help", description="Help"),
        BotCommand(command="logout", description="Disconnect session"),
        BotCommand(command="reset", description="Reset settings"),
    ])
    await bot.delete_webhook(drop_pending_updates=True)
    print("Bot running.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
