# BeastX Save Restricted Content Bot + Payments
import os
import time
import asyncio
import datetime
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import motor.motor_asyncio
import qrcode
from pyrogram import Client, filters, enums, types
from pyrogram.errors import (
    FloodWait, InputUserDeactivated, UserIsBlocked, PeerIdInvalid,
    PhoneNumberInvalid, PhoneCodeInvalid, PhoneCodeExpired,
    SessionPasswordNeeded, PasswordHashInvalid, ApiIdInvalid,
    UsernameNotOccupied,
)
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


LOGIN_SYSTEM = str(os.environ.get("LOGIN_SYSTEM", "True")).lower() in ("true", "1", "yes", "on")
STRING_SESSION = os.environ.get("STRING_SESSION", "").strip()
BOT_TOKEN = required_env("BOT_TOKEN")
API_ID = int(required_env("API_ID"))
API_HASH = required_env("API_HASH")
ADMINS = [int(x) for x in required_env("ADMINS").replace(" ", "").split(",") if x]
CHANNEL_ID = os.environ.get("CHANNEL_ID", "").strip()
DB_URI = required_env("DB_URI")
DB_NAME = os.environ.get("DB_NAME", "beastxsavecontentbot").strip() or "beastxsavecontentbot"
WAITING_TIME = int(os.environ.get("WAITING_TIME", "10"))
ERROR_MESSAGE = str(os.environ.get("ERROR_MESSAGE", "True")).lower() in ("true", "1", "yes", "on")
UPI_ID = os.environ.get("UPI_ID", "").strip()
UPI_NAME = os.environ.get("UPI_NAME", "BeastX").strip()
FREE_QUOTA = int(os.environ.get("FREE_QUOTA", "5"))

if not LOGIN_SYSTEM and not STRING_SESSION:
    raise RuntimeError("STRING_SESSION is required when LOGIN_SYSTEM=False")

PLANS = {
    "1d":  {"title": "1 Day",   "days": 1,  "inr": 15,  "stars": 20},
    "3d":  {"title": "3 Days",  "days": 3,  "inr": 40,  "stars": 55},
    "5d":  {"title": "5 Days",  "days": 5,  "inr": 60,  "stars": 80},
    "7d":  {"title": "7 Days",  "days": 7,  "inr": 80,  "stars": 110},
    "15d": {"title": "15 Days", "days": 15, "inr": 140, "stars": 190},
    "30d": {"title": "30 Days", "days": 30, "inr": 250, "stars": 340, "best": True},
}

SETTING_DEFAULTS = {
    "caption_mode": "original", "promo": "", "rename_prefix": "", "rename_suffix": "",
    "remove_words": "", "hyperlink": "", "watermark": "", "thumb": "", "filters": "",
}


# =========================
# Database
# =========================
class Database:
    def __init__(self, uri, name):
        self._client = motor.motor_asyncio.AsyncIOMotorClient(uri)
        self.db = self._client[name]
        self.users = self.db.users
        self.payments = self.db.payments
        self.codes = self.db.codes

    def new_user(self, uid, name):
        doc = {"id": uid, "name": name, "session": None, "api_id": None,
               "api_hash": None, "quota_used": 0, "plan_expires_ts": 0,
               "dest": None, "settings": dict(SETTING_DEFAULTS)}
        return doc

    async def add_user(self, uid, name):
        if not await self.is_user_exist(uid):
            await self.users.insert_one(self.new_user(uid, name))

    async def is_user_exist(self, uid):
        return bool(await self.users.find_one({"id": int(uid)}))

    async def get_user(self, uid):
        return await self.users.find_one({"id": int(uid)})

    async def total_users_count(self):
        return await self.users.count_documents({})

    async def get_all_users(self):
        return self.users.find({})

    async def delete_user(self, uid):
        await self.users.delete_many({"id": int(uid)})

    async def set_field(self, uid, field, value):
        await self.users.update_one({"id": int(uid)}, {"$set": {field: value}})

    async def get_field(self, uid, field, default=None):
        u = await self.get_user(uid)
        return u.get(field, default) if u else default

    async def inc_quota(self, uid):
        await self.users.update_one({"id": int(uid)}, {"$inc": {"quota_used": 1}})

    async def add_plan(self, uid, days):
        u = await self.get_user(uid) or {}
        base = max(u.get("plan_expires_ts") or 0, int(time.time()))
        new_ts = base + days * 86400
        await self.users.update_one({"id": int(uid)}, {"$set": {"plan_expires_ts": new_ts}})
        return new_ts

    async def get_settings(self, uid):
        u = await self.get_user(uid) or {}
        st = dict(SETTING_DEFAULTS)
        st.update(u.get("settings") or {})
        return st

    async def set_setting(self, uid, key, value):
        await self.users.update_one({"id": int(uid)}, {"$set": {f"settings.{key}": value}})

    async def clear_settings(self, uid):
        await self.users.update_one({"id": int(uid)}, {"$set": {"settings": dict(SETTING_DEFAULTS)}})


db = Database(DB_URI, DB_NAME)


# =========================
# helpers
# =========================
def now() -> int:
    return int(time.time())


def fmt_ts(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%d %b %Y, %H:%M")


def is_premium(user) -> bool:
    return bool(user) and (user.get("plan_expires_ts") or 0) > now()


async def access_ok(uid):
    u = await db.get_user(uid)
    if not u:
        return False, "start"
    if is_premium(u):
        return True, ""
    if (u.get("quota_used") or 0) >= FREE_QUOTA:
        return False, "quota"
    return True, ""


def build_caption(st, original):
    if st["caption_mode"] == "original":
        cap = original or ""
    elif st["caption_mode"] == "promo":
        cap = st["promo"] or ""
    else:
        cap = ""
    if st["remove_words"]:
        for w in [x.strip() for x in st["remove_words"].split(",") if x.strip()]:
            cap = cap.replace(w, "")
    if st["hyperlink"]:
        cap = f"{cap}\n{st['hyperlink']}".strip()
    if st["watermark"]:
        cap = f"{cap}\n{st['watermark']}".strip()
    return cap.strip() or None


def rename_file(name, st):
    if not name:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    if st["rename_prefix"]:
        stem = st["rename_prefix"] + stem
    if st["rename_suffix"]:
        stem = stem + st["rename_suffix"]
    return f"{stem}.{ext}" if ext else stem


def ext_allowed(ext, st):
    if not st["filters"]:
        return True
    items = [x.strip().lower().lstrip(".") for x in st["filters"].split(",") if x.strip()]
    return (ext or "").lower().lstrip(".") in items


batch_temp = {"IS_BATCH": {}}


# =========================
# keyboards
# =========================
def kb_main():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💎 Premium", callback_data="menu:buy"),
         InlineKeyboardButton("📊 My Plan", callback_data="menu:myplan")],
        [InlineKeyboardButton("⚙️ Settings", callback_data="menu:setting"),
         InlineKeyboardButton("📡 Set Destination", callback_data="menu:setchannel")],
        [InlineKeyboardButton("🎁 Gift Premium", callback_data="menu:tp"),
         InlineKeyboardButton("🆔 My ID", callback_data="menu:id")],
        [InlineKeyboardButton("❓ Help", callback_data="menu:help"),
         InlineKeyboardButton("🚪 Logout", callback_data="menu:logout")],
    ])


def kb_plans():
    rows = []
    for code, p in PLANS.items():
        tag = " ⭐ BEST VALUE" if p.get("best") else ""
        rows.append([InlineKeyboardButton(f"{p['title']} — ₹{p['inr']}{tag}", callback_data=f"plan:{code}")])
    return InlineKeyboardMarkup(rows)


def kb_methods(code):
    p = PLANS[code]
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"⭐ Telegram Stars — {p['stars']} Stars", callback_data=f"pay:stars:{code}")],
        [InlineKeyboardButton(f"📲 UPI / QR — ₹{p['inr']}", callback_data=f"pay:upi:{code}")],
        [InlineKeyboardButton("⬅️ Back", callback_data="menu:buy")],
    ])


def kb_admin(pid):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"payok:{pid}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"payno:{pid}"),
    ]])


def kb_settings(st):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"Caption: {st['caption_mode']}", callback_data="set:caption")],
        [InlineKeyboardButton("Promo", callback_data="set:promo"),
         InlineKeyboardButton("Watermark", callback_data="set:watermark")],
        [InlineKeyboardButton("Rename Prefix", callback_data="set:rename_prefix"),
         InlineKeyboardButton("Rename Suffix", callback_data="set:rename_suffix")],
        [InlineKeyboardButton("Remove Words", callback_data="set:remove_words"),
         InlineKeyboardButton("Hyperlink", callback_data="set:hyperlink")],
        [InlineKeyboardButton("Thumbnail", callback_data="set:thumb"),
         InlineKeyboardButton("Filters", callback_data="set:filters")],
        [InlineKeyboardButton("🧹 Clear All", callback_data="set:clear")],
    ])


HELP_TXT = """**🌟 Help**

**Private / restricted:** post link bhejo, session already member hona chahiye.

**Bot chats:** `https://t.me/b/botusername/4321`

**Multi post:** `https://t.me/xxxx/1001-1010`

**Commands:** /login /logout /buy /myplan /setting /setchannel /id /cancel /reset

Free quota khatam hone par /buy se premium lo."""


# =========================
# bot
# =========================
BeastXUser = None


class Bot(Client):
    def __init__(self):
        super().__init__("beastx", api_id=API_ID, api_hash=API_HASH,
                         bot_token=BOT_TOKEN, workers=150, sleep_threshold=5)

    async def start(self, *args, **kwargs):
        global BeastXUser
        await super().start(*args, **kwargs)
        if STRING_SESSION:
            BeastXUser = Client("beastx_user", api_id=API_ID, api_hash=API_HASH,
                                session_string=STRING_SESSION)
            try:
                await BeastXUser.start()
            except Exception as e:
                print("User session start failed:", e)
                BeastXUser = None
        print("Bot started")


    async def stop(self, *args):
        if BeastXUser:
            try:
                await BeastXUser.stop()
            except Exception:
                pass
        await super().stop()


app = Bot()


# =========================
# start / help / id
# =========================
@app.on_message(filters.private & filters.command(["start"]))
async def send_start(client, message: Message):
    await db.add_user(message.from_user.id, message.from_user.first_name)
    u = await db.get_user(message.from_user.id)
    if is_premium(u):
        plan = f"💎 Premium till {fmt_ts(u['plan_expires_ts'])}"
    else:
        plan = f"🆓 Free — {u.get('quota_used', 0)}/{FREE_QUOTA} used"
    await message.reply(
        f"<b>👋 Hi {message.from_user.mention}</b>\n\n"
        "Restricted content post link bhej kar download kar sakte ho.\n"
        "Pehle /login karo.\n\n"
        f"Plan: {plan}",
        reply_markup=kb_main())


@app.on_message(filters.private & filters.command(["help"]))
async def send_help(client, message: Message):
    await message.reply(HELP_TXT)


@app.on_message(filters.private & filters.command(["id"]))
async def send_id(client, message: Message):
    await message.reply(f"Your ID: `{message.from_user.id}`\nChat ID: `{message.chat.id}`")


@app.on_message(filters.private & filters.command(["cancel", "stop"]))
async def send_cancel(client, message: Message):
    batch_temp["IS_BATCH"][message.from_user.id] = True
    await message.reply("**Task cancelled.**")


@app.on_message(filters.private & filters.command(["reset"]))
async def send_reset(client, message: Message):
    batch_temp["IS_BATCH"][message.from_user.id] = True
    await db.clear_settings(message.from_user.id)
    await db.set_field(message.from_user.id, "dest", None)
    await message.reply("♻️ Settings aur destination reset ho gaye.")


# =========================
# menu callbacks
# =========================
@app.on_callback_query(filters.regex(r"^menu:"))
async def menu_cb(client, cq):
    action = cq.data.split(":", 1)[1]
    uid = cq.from_user.id
    if action == "help":
        await cq.message.edit(HELP_TXT)
    elif action == "id":
        await cq.message.edit(f"Your ID: `{uid}`\nChat ID: `{cq.message.chat.id}`")
    elif action == "logout":
        await do_logout(client, cq.message, uid)
    elif action == "myplan":
        await cq.message.edit(await plan_text(uid))
    elif action == "buy":
        await cq.message.edit(await plan_text(uid) + "\n\nPlan chuno:", reply_markup=kb_plans())
    elif action == "setting":
        await show_settings(cq.message, uid, edit=True)
    elif action == "setchannel":
        await cq.message.edit("📡 Destination chat ID bhejo (jaise `-1001234567890`)\n\n"
                              "Khali chhodna ho to /reset chalao.")
        await app.ask(uid, "ID bhejo:", filters=filters.text, timeout=180)
    elif action == "tp":
        await do_transfer_premium(cq.message, uid)
    await cq.answer()


# =========================
# plans / payment
# =========================
async def plan_text(uid):
    u = await db.get_user(uid) or {}
    if is_premium(u):
        status = f"💎 Premium active till **{fmt_ts(u['plan_expires_ts'])}**"
    else:
        status = f"🆓 Free — **{u.get('quota_used', 0)}/{FREE_QUOTA}** used"
    return (f"**💎 Premium Plans**\n\n{status}\n\n"
            "Premium: unlimited downloads, max speed.\n"
            "30 Days = best value (~₹8.3/day).\n\n"
            "Payment: Stars (instant) ya UPI (admin approve).")


@app.on_message(filters.private & filters.command(["buy"]))
async def cmd_buy(client, message: Message):
    await db.add_user(message.from_user.id, message.from_user.first_name)
    await message.reply(await plan_text(message.from_user.id) + "\n\nPlan chuno:", reply_markup=kb_plans())


@app.on_message(filters.private & filters.command(["myplan"]))
async def cmd_myplan(client, message: Message):
    await db.add_user(message.from_user.id, message.from_user.first_name)
    await message.reply(await plan_text(message.from_user.id))


@app.on_callback_query(filters.regex(r"^plan:"))
async def plan_cb(client, cq):
    code = cq.data.split(":")[1]
    p = PLANS[code]
    await cq.message.edit(f"**{p['title']}**\n₹{p['inr']} / {p['stars']} Stars\n\nMethod chuno:",
                          reply_markup=kb_methods(code))
    await cq.answer()


@app.on_callback_query(filters.regex(r"^pay:stars:"))
async def pay_stars(client, cq):
    code = cq.data.split(":")[2]
    p = PLANS[code]
    await client.send_invoice(
        chat_id=cq.from_user.id,
        title=f"Premium — {p['title']}",
        description=f"BeastX premium, {p['title']}.",
        payload=f"plan:{code}:{cq.from_user.id}",
        currency="XTR",
        prices=[types.LabeledPrice(label=p["title"], amount=p["stars"])],
        provider_token="")
    await cq.answer()


@app.on_pre_checkout_query()
async def precheckout(client, q):
    await q.answer(ok=True)


@app.on_message(filters.successful_payment)
async def stars_paid(client, message: Message):
    _, code, _uid = message.successful_payment.invoice_payload.split(":")
    p = PLANS[code]
    ts = await db.add_plan(message.from_user.id, p["days"])
    await db.payments.insert_one({"user_id": message.from_user.id, "plan_code": code,
                                  "amount": p["inr"], "method": "stars",
                                  "status": "approved", "created_at": now()})
    await message.reply(f"✅ Payment received. Premium **{p['title']}** active till **{fmt_ts(ts)}**.")


@app.on_callback_query(filters.regex(r"^pay:upi:"))
async def pay_upi(client, cq):
    code = cq.data.split(":")[2]
    p = PLANS[code]
    if not UPI_ID:
        return await cq.answer("UPI set nahi hai", show_alert=True)
    upi_url = f"upi://pay?pa={UPI_ID}&pn={UPI_NAME}&am={p['inr']}&cu=INR&tn=Premium-{code}"
    path = f"qr_{cq.from_user.id}.png"
    qrcode.make(upi_url).save(path)
    caption = (f"**UPI — ₹{p['inr']}**\n\nUPI: `{UPI_ID}`\nName: {UPI_NAME}\n\n"
               "Pay karke UTR bhejo. Approve hone par premium activate hoga.")
    await cq.message.reply_photo(path, caption=caption)
    res = await db.payments.insert_one({"user_id": cq.from_user.id, "plan_code": code,
                                        "amount": p["inr"], "method": "upi",
                                        "utr": None, "status": "pending", "created_at": now()})
    await cq.message.reply("🔢 UTR bhejo:")
    await cq.answer()
    utr_msg = await app.ask(cq.from_user.id, "12-digit UTR:", filters=filters.text, timeout=900)
    utr = utr_msg.text.strip()
    await db.payments.update_one({"_id": res.inserted_id},
                                 {"$set": {"utr": utr, "status": "review"}})
    await utr_msg.reply("✅ UTR submit. Admin verify karega.")
    for admin in ADMINS:
        try:
            await client.send_message(
                admin,
                f"💰 **New UPI payment**\nUser: `{cq.from_user.id}`\n"
                f"Plan: {p['title']} ₹{p['inr']}\nUTR: `{utr}`\nID: `{res.inserted_id}`",
                reply_markup=kb_admin(str(res.inserted_id)))
        except Exception:
            pass


@app.on_callback_query(filters.regex(r"^payok:"))
async def pay_approve(client, cq):
    if cq.from_user.id not in ADMINS:
        return await cq.answer("Admin only", show_alert=True)
    from bson import ObjectId
    pid = cq.data.split(":")[1]
    pay = await db.payments.find_one({"_id": ObjectId(pid)})
    if not pay or pay["status"] == "approved":
        return await cq.answer("Already handled", show_alert=True)
    await db.payments.update_one({"_id": ObjectId(pid)}, {"$set": {"status": "approved"}})
    ts = await db.add_plan(pay["user_id"], PLANS[pay["plan_code"]]["days"])
    await cq.message.edit(cq.message.text + "\n\n✅ Approved")
    try:
        await client.send_message(pay["user_id"],
                                  f"✅ Payment approved. Premium till **{fmt_ts(ts)}**.")
    except Exception:
        pass
    await cq.answer("Approved")


@app.on_callback_query(filters.regex(r"^payno:"))
async def pay_reject(client, cq):
    if cq.from_user.id not in ADMINS:
        return await cq.answer("Admin only", show_alert=True)
    from bson import ObjectId
    pid = cq.data.split(":")[1]
    pay = await db.payments.find_one({"_id": ObjectId(pid)})
    await db.payments.update_one({"_id": ObjectId(pid)}, {"$set": {"status": "rejected"}})
    await cq.message.edit(cq.message.text + "\n\n❌ Rejected")
    if pay:
        try:
            await client.send_message(pay["user_id"], "❌ Payment reject. /buy se retry karo.")
        except Exception:
            pass
    await cq.answer("Rejected")


# =========================
# premium transfer
# =========================
async def do_transfer_premium(target, uid):
    u = await db.get_user(uid)
    if not is_premium(u):
        return await target.reply("Active premium nahi hai. /buy")
    code = os.urandom(5).hex().upper()
    days = max(1, (u["plan_expires_ts"] - now()) // 86400)
    await db.codes.insert_one({"code": code, "days": int(days), "created_by": uid,
                               "used_by": None, "created_at": now()})
    await db.set_field(uid, "plan_expires_ts", now())
    await target.reply(f"🎁 Gift code ({int(days)} din):\n`{code}`\n\n"
                       f"Dusra user `/redeem {code}` bheje. Aapka premium hat gaya.")


@app.on_message(filters.private & filters.command(["transferpremium"]))
async def cmd_tp(client, message: Message):
    await do_transfer_premium(message, message.from_user.id)


@app.on_message(filters.private & filters.command(["redeem"]))
async def cmd_redeem(client, message: Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        return await message.reply("Usage: `/redeem CODE`")
    row = await db.codes.find_one({"code": parts[1].strip().upper(), "used_by": None})
    if not row:
        return await message.reply("❌ Invalid ya used code.")
    await db.add_user(message.from_user.id, message.from_user.first_name)
    ts = await db.add_plan(message.from_user.id, row["days"])
    await db.codes.update_one({"_id": row["_id"]},
                              {"$set": {"used_by": message.from_user.id, "used_at": now()}})
    await message.reply(f"✅ Claimed. Premium till **{fmt_ts(ts)}**.")


# =========================
# setchannel
# =========================
@app.on_message(filters.private & filters.command(["setchannel"]))
async def cmd_setchannel(client, message: Message):
    await message.reply("📡 Destination chat ID bhejo (jaise `-1001234567890`)\n\n"
                        "Private chat me save karna ho to `me` bhejo.")
    m = await app.ask(message.from_user.id, "ID bhejo:", filters=filters.text, timeout=180)
    raw = m.text.strip()
    if raw != "me":
        try:
            int(raw)
        except ValueError:
            return await m.reply("❌ Numeric ID chahiye.")
    await db.set_field(message.from_user.id, "dest", raw)
    await m.reply(f"✅ Destination set: `{raw}`")


# =========================
# settings
# =========================
async def show_settings(target, uid, edit=False):
    st = await db.get_settings(uid)
    txt = ("**⚙️ Permanent Settings**\n\n"
           f"Caption: `{st['caption_mode']}`\nPromo: `{st['promo'] or '—'}`\n"
           f"Rename: `{st['rename_prefix'] or ''}`…`{st['rename_suffix'] or ''}`\n"
           f"Remove: `{st['remove_words'] or '—'}`\nHyperlink: `{st['hyperlink'] or '—'}`\n"
           f"Thumbnail: {'✅' if st['thumb'] else '❌'}\nWatermark: `{st['watermark'] or '—'}`\n"
           f"Filters: `{st['filters'] or '—'}`")
    if edit:
        await target.edit(txt, reply_markup=kb_settings(st))
    else:
        await target.reply(txt, reply_markup=kb_settings(st))


@app.on_message(filters.private & filters.command(["setting"]))
async def cmd_setting(client, message: Message):
    await db.add_user(message.from_user.id, message.from_user.first_name)
    await show_settings(message, message.from_user.id)


@app.on_callback_query(filters.regex(r"^set:"))
async def setting_cb(client, cq):
    key = cq.data.split(":", 1)[1]
    uid = cq.from_user.id
    if key == "clear":
        await db.clear_settings(uid)
        await cq.answer("Cleared")
        return await show_settings(cq.message, uid, edit=True)
    if key == "caption":
        st = await db.get_settings(uid)
        nxt = {"original": "promo", "promo": "off", "off": "original"}[st["caption_mode"]]
        await db.set_setting(uid, "caption_mode", nxt)
        await cq.answer(f"→ {nxt}")
        return await show_settings(cq.message, uid, edit=True)
    if key == "thumb":
        await cq.message.edit("🖼 Thumbnail photo bhejo.")
        await cq.answer()
        m = await app.ask(uid, "Photo bhejo:", filters=filters.photo, timeout=300)
        await db.set_setting(uid, "thumb", m.photo.file_id)
        return await show_settings(m, uid)
    prompts = {
        "promo": "Promo caption:",
        "rename_prefix": "Rename prefix:",
        "rename_suffix": "Rename suffix:",
        "remove_words": "Comma-separated remove words:",
        "hyperlink": "Hyperlink URL:",
        "watermark": "Watermark text:",
        "filters": "Extensions comma-separated (mkv,mp4,zip):",
    }
    await cq.message.edit("✏️ " + prompts[key])
    await cq.answer()
    m = await app.ask(uid, "Value bhejo:", filters=filters.text, timeout=300)
    await db.set_setting(uid, key, m.text.strip())
    await show_settings(m, uid)


# =========================
# login / logout
# =========================
async def do_logout(client, target, uid):
    if not await db.get_field(uid, "session"):
        return await target.reply("**Logged in nahi ho.**")
    await db.set_field(uid, "session", None)
    await db.set_field(uid, "api_id", None)
    await db.set_field(uid, "api_hash", None)
    await target.reply("**Logout ho gaya.**")


@app.on_message(filters.private & filters.command(["logout"]))
async def cmd_logout(client, message: Message):
    await do_logout(client, message, message.from_user.id)


LOGIN_INPUT = filters.text & ~filters.regex(r"^/")


@app.on_message(filters.private & filters.command(["login"]))
async def login_command(client, message: Message):
    if await db.get_field(message.from_user.id, "session"):
        return await message.reply("Already logged in. Pehle /logout karo.")
    uid = message.from_user.id
    api_id = API_ID
    api_hash = API_HASH
    a = await app.ask(uid, "**API ID bhejo** (ya /skip)", filters=LOGIN_INPUT, timeout=300)
    if a.text.strip() == "/skip":
        pass
    else:
        try:
            api_id = int(a.text.strip())
        except ValueError:
            return await a.reply("API ID integer hona chahiye. /login se dobara.")
        b = await app.ask(uid, "**API HASH bhejo**", filters=LOGIN_INPUT, timeout=300)
        api_hash = b.text.strip()

    ph = await app.ask(uid, "**Phone number country code ke saath**", filters=LOGIN_INPUT, timeout=300)
    phone = ph.text.strip()
    c = Client(f"login_{uid}", api_id=api_id, api_hash=api_hash, in_memory=True)
    await c.connect()
    await ph.reply("OTP bhej raha hoon...")
    try:
        code = await c.send_code(phone)
    except PhoneNumberInvalid:
        await c.disconnect()
        return await ph.reply("Invalid phone number.")

    otp = await app.ask(uid, "OTP bhejo (space ke saath: `1 2 3 4 5`)", filters=LOGIN_INPUT, timeout=600)
    try:
        await c.sign_in(phone, code.phone_code_hash, otp.text.replace(" ", ""))
    except PhoneCodeInvalid:
        await c.disconnect()
        return await otp.reply("OTP invalid.")
    except PhoneCodeExpired:
        await c.disconnect()
        return await otp.reply("OTP expired.")
    except SessionPasswordNeeded:
        pw = await app.ask(uid, "2FA password bhejo", filters=LOGIN_INPUT, timeout=300)
        try:
            await c.check_password(pw.text.strip())
        except PasswordHashInvalid:
            await c.disconnect()
            return await pw.reply("Password invalid.")

    s = await c.export_session_string()
    await c.disconnect()
    await db.set_field(uid, "session", s)
    await db.set_field(uid, "api_id", api_id)
    await db.set_field(uid, "api_hash", api_hash)
    await message.reply("✅ Login successful.")


# =========================
# status helpers
# =========================
async def downstatus(client, statusfile, message, chat):
    while not os.path.exists(statusfile):
        await asyncio.sleep(3)
    while os.path.exists(statusfile):
        try:
            with open(statusfile) as f:
                txt = f.read()
            await client.edit_message_text(chat, message.id, f"**Downloaded:** **{txt}**")
        except Exception:
            pass
        await asyncio.sleep(8)


async def upstatus(client, statusfile, message, chat):
    while not os.path.exists(statusfile):
        await asyncio.sleep(3)
    while os.path.exists(statusfile):
        try:
            with open(statusfile) as f:
                txt = f.read()
            await client.edit_message_text(chat, message.id, f"**Uploaded:** **{txt}**")
        except Exception:
            pass
        await asyncio.sleep(8)


def progress(current, total, tag):
    with open(tag, "w") as f:
        f.write(f"{current * 100 / total:.1f}%")


# =========================
# save handler
# =========================
@app.on_message(filters.private & filters.text &
                ~filters.command(["start", "help", "cancel", "stop", "login", "logout",
                                  "broadcast", "buy", "myplan", "redeem", "setting",
                                  "setchannel", "id", "reset", "transferpremium"]))
async def save(client, message: Message):
    if "https://t.me/" not in message.text:
        return

    if batch_temp["IS_BATCH"].get(message.from_user.id) is False:
        return await message.reply("**Ek task already chal raha hai. /cancel se roko.**")

    ok, reason = await access_ok(message.from_user.id)
    if not ok:
        if reason == "quota":
            return await message.reply(f"🚫 Free quota ({FREE_QUOTA}) khatam. /buy se premium lo.",
                                       reply_markup=kb_plans())
        return await message.reply("Pehle /start karo.")

    datas = message.text.split("/")
    temp = datas[-1].replace("?single", "").split("-")
    from_id = int(temp[0].strip())
    try:
        to_id = int(temp[1].strip())
    except (IndexError, ValueError):
        to_id = from_id

    if LOGIN_SYSTEM:
        sess = await db.get_field(message.from_user.id, "session")
        if not sess:
            return await message.reply("**Pehle /login karo.**")
        api_id = await db.get_field(message.from_user.id, "api_id")
        api_hash = await db.get_field(message.from_user.id, "api_hash")
        acc = Client(f"acc_{message.from_user.id}", session_string=sess,
                     api_id=api_id, api_hash=api_hash, in_memory=True)
        try:
            await acc.connect()
        except Exception:
            return await message.reply("**Session expire. /logout karke /login dobara karo.**")
    else:
        if BeastXUser is None:
            return await message.reply("**String session set nahi hai.**")
        acc = BeastXUser

    st = await db.get_settings(message.from_user.id)
    u = await db.get_user(message.from_user.id) or {}
    dest = u.get("dest") or (int(CHANNEL_ID) if CHANNEL_ID.lstrip("-").isdigit() else message.chat.id)

    batch_temp["IS_BATCH"][message.from_user.id] = False
    done = 0
    try:
        for msgid in range(from_id, to_id + 1):
            if batch_temp["IS_BATCH"].get(message.from_user.id):
                break
            if "https://t.me/c/" in message.text:
                chatid = int("-100" + datas[4])
                try:
                    await handle_private(client, acc, message, chatid, msgid, st, dest)
                    done += 1
                except Exception as e:
                    if ERROR_MESSAGE:
                        await message.reply(f"Error: `{e}`")
            elif "https://t.me/b/" in message.text:
                username = datas[4]
                try:
                    await handle_private(client, acc, message, username, msgid, st, dest)
                    done += 1
                except Exception as e:
                    if ERROR_MESSAGE:
                        await message.reply(f"Error: `{e}`")
            else:
                username = datas[3]
                try:
                    msg = await client.get_messages(username, msgid)
                except UsernameNotOccupied:
                    await message.reply("Username kisi ke paas nahi hai.")
                    break
                try:
                    await client.copy_message(dest, msg.chat.id, msg.id)
                    done += 1
                except Exception:
                    try:
                        await handle_private(client, acc, message, username, msgid, st, dest)
                        done += 1
                    except Exception as e:
                        if ERROR_MESSAGE:
                            await message.reply(f"Error: `{e}`")
            await asyncio.sleep(WAITING_TIME)
    finally:
        batch_temp["IS_BATCH"][message.from_user.id] = True
        if LOGIN_SYSTEM:
            try:
                await acc.disconnect()
            except Exception:
                pass

    if done and not is_premium(await db.get_user(message.from_user.id)):
        await db.inc_quota(message.from_user.id)


async def handle_private(client, acc, message, chatid, msgid, st, dest):
    msg = await acc.get_messages(chatid, msgid)
    if msg.empty:
        return
    mtype = get_message_type(msg)
    if not mtype or batch_temp["IS_BATCH"].get(message.from_user.id):
        return

    tag_d = f"{message.chat.id}_{message.id}down.txt"
    tag_u = f"{message.chat.id}_{message.id}up.txt"

    if mtype == "Text":
        return await client.send_message(dest, msg.text, entities=msg.entities)

    if mtype == "Document" and not ext_allowed(msg.document.file_name.rsplit(".", 1)[-1], st):
        return

    smsg = await client.send_message(dest, "**Downloading**")
    asyncio.create_task(downstatus(client, tag_d, smsg, dest))
    try:
        file = await acc.download_media(msg, progress=progress, progress_args=[tag_d])
        if os.path.exists(tag_d):
            os.remove(tag_d)
    except Exception as e:
        if os.path.exists(tag_d):
            os.remove(tag_d)
        if ERROR_MESSAGE:
            await client.send_message(dest, f"Error: `{e}`")
        return await smsg.delete()

    if not file:
        return await smsg.delete()

    asyncio.create_task(upstatus(client, tag_u, smsg, dest))
    caption = build_caption(st, msg.caption)

    def thumb_of(media):
        try:
            return media.thumbs[0].file_id
        except Exception:
            return None

    thumb = st["thumb"] or None
    try:
        if mtype == "Document":
            name = rename_file(msg.document.file_name, st) if msg.document.file_name else None
            await client.send_document(dest, file, thumb=thumb or await _thumb(acc, msg),
                                       caption=caption, file_name=name, parse_mode=None)
        elif mtype == "Video":
            await client.send_video(dest, file, duration=msg.video.duration,
                                    width=msg.video.width, height=msg.video.height,
                                    thumb=thumb or await _thumb(acc, msg),
                                    caption=caption, parse_mode=None)
        elif mtype == "Animation":
            await client.send_animation(dest, file, caption=caption, parse_mode=None)
        elif mtype == "Sticker":
            await client.send_sticker(dest, file)
        elif mtype == "Voice":
            await client.send_voice(dest, file, caption=caption, parse_mode=None)
        elif mtype == "Audio":
            await client.send_audio(dest, file, thumb=thumb or await _thumb(acc, msg),
                                    caption=caption, parse_mode=None)
        elif mtype == "Photo":
            await client.send_photo(dest, file, caption=caption, parse_mode=None)
    except Exception as e:
        if ERROR_MESSAGE:
            await client.send_message(dest, f"Error: `{e}`")
    finally:
        if os.path.exists(tag_u):
            os.remove(tag_u)
        if os.path.exists(file):
            os.remove(file)
        await smsg.delete()


async def _thumb(acc, msg):
    media = msg.document or msg.video or msg.audio
    try:
        if media and media.thumbs:
            return await acc.download_media(media.thumbs[0].file_id)
    except Exception:
        return None
    return None


def get_message_type(msg):
    for attr, name in (("document", "Document"), ("video", "Video"), ("animation", "Animation"),
                       ("sticker", "Sticker"), ("voice", "Voice"), ("audio", "Audio"),
                       ("photo", "Photo")):
        if getattr(msg, attr, None):
            return name
    if msg.text:
        return "Text"
    return None


# =========================
# broadcast
# =========================
async def broadcast_messages(uid, message):
    try:
        await message.copy(uid)
        return True, "Success"
    except FloodWait as e:
        await asyncio.sleep(e.value)
        return await broadcast_messages(uid, message)
    except (InputUserDeactivated, UserIsBlocked, PeerIdInvalid):
        await db.delete_user(uid)
        return False, "Dead"
    except Exception:
        return False, "Error"


@app.on_message(filters.command(["broadcast"]) & filters.user(ADMINS))
async def broadcast(client, message: Message):
    b_msg = message.reply_to_message
    if not b_msg:
        return await message.reply("**Broadcast message pe reply karo.**")
    sts = await message.reply("Broadcasting...")
    total = await db.total_users_count()
    done = ok = 0
    async for user in await db.get_all_users():
        pti, _ = await broadcast_messages(int(user["id"]), b_msg)
        done += 1
        ok += 1 if pti else 0
        if done % 20 == 0:
            await sts.edit(f"Progress: {done}/{total}\nSuccess: {ok}")
    await sts.edit(f"Done: {done}/{total}\nSuccess: {ok}")


# =========================
# health server
# =========================
class _Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, *a):
        pass


def start_health():
    port = int(os.environ.get("PORT", "8000"))
    srv = HTTPServer(("0.0.0.0", port), _Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Health server on {port}")


if __name__ == "__main__":
    start_health()
    app.run()
