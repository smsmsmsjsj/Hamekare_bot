import asyncio
import html
import logging
import os
import re

import asyncpg
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message,
                           ReplyKeyboardMarkup)
from aiohttp import web

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
ADMINS = [int(x) for x in re.split(r"[,\s]+", os.environ.get("ADMIN_IDS", "").strip()) if x]
CARD_NUMBER = os.environ.get("CARD_NUMBER", "")
CARD_OWNER = os.environ.get("CARD_OWNER", "")
PORT = int(os.environ.get("PORT", "10000"))
MIN_TOPUP = 10_000
MAX_TOPUP = 50_000_000

pool: asyncpg.Pool = None  # type: ignore

# ───────────────────────── متن‌ها و دکمه‌ها ─────────────────────────
BTN_BUY = "🛍 خرید خدمات مجازی"
BTN_TOPUP = "💰 افزایش موجودی"
BTN_ACC = "👤 حساب کاربری"
BTN_ORD = "📮 وضعیت سفارش"
BTN_RULES = "⛔ قوانین"
BTN_PRICE = "📊 استعلام قیمت"
BTN_SUP = "☎️ پشتیبانی"
BTN_FAQ = "💡 سوالات متداول"
BTN_GIFT = "🎁 پنل دریافت هدیه"

MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_BUY)],
        [KeyboardButton(text=BTN_ACC), KeyboardButton(text=BTN_TOPUP)],
        [KeyboardButton(text=BTN_ORD)],
        [KeyboardButton(text=BTN_RULES), KeyboardButton(text=BTN_PRICE), KeyboardButton(text=BTN_SUP)],
        [KeyboardButton(text=BTN_FAQ), KeyboardButton(text=BTN_GIFT)],
    ],
    resize_keyboard=True,
)

DEFAULTS = {
    "welcome": "🎯 به ربات خدمات مجازی خوش آمدید!\n\n📌 یکی از گزینه‌های منو را انتخاب کنید.",
    "rules": (
        "⛔ <b>قوانین</b>\n\n"
        "• سفارش پس از شروع انجام قابل لغو نیست.\n"
        "• مقصد سفارش (لینک یا یوزرنیم) را با دقت وارد کنید؛ ثبت اشتباه بر عهده کاربر است.\n"
        "• کانال/گروه/پیج مقصد باید عمومی باشد.\n"
        "• در صورت عدم امکان انجام سفارش، مبلغ به موجودی شما برگردانده می‌شود.\n"
        "• مبلغ شارژ شده به حساب بانکی بازگردانده نمی‌شود و فقط در ربات قابل استفاده است."
    ),
    "faq": (
        "💡 <b>سوالات متداول</b>\n\n"
        "❓ چطور موجودی شارژ کنم؟\nاز منوی «افزایش موجودی» مبلغ را وارد و فیش کارت‌به‌کارت را ارسال کنید.\n\n"
        "❓ سفارش من کی انجام می‌شود؟\nپس از ثبت، سفارش توسط ادمین بررسی و انجام می‌شود. وضعیت را در «وضعیت سفارش» ببینید.\n\n"
        "❓ اگر سفارش انجام نشد؟\nمبلغ به موجودی شما برمی‌گردد."
    ),
    "support": "☎️ پیام خود را همین‌جا بنویسید و ارسال کنید تا به پشتیبانی برسد.",
}

STATUS = {
    "pending": "⏳ در انتظار بررسی",
    "processing": "🔄 در حال انجام",
    "done": "✅ انجام شد",
    "rejected": "❌ لغو شد (وجه برگشت داده شد)",
}

_DIG = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def to_int(t, maxlen=10):
    if not t:
        return None
    t = t.translate(_DIG).replace(",", "").replace("٬", "").strip()
    return int(t) if re.fullmatch(r"\d{1,%d}" % maxlen, t) else None


def money(n):
    return f"{int(n):,}"


def calc(p, qty):
    return -(-p["price"] * qty // p["unit_qty"])


def esc(s):
    return html.escape(str(s or ""))


# ───────────────────────── دیتابیس ─────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id BIGINT PRIMARY KEY, username TEXT,
  balance BIGINT NOT NULL DEFAULT 0 CHECK (balance >= 0),
  spent BIGINT NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ DEFAULT now());
CREATE TABLE IF NOT EXISTS categories(
  id SERIAL PRIMARY KEY, name TEXT NOT NULL, sort INT DEFAULT 0, active BOOLEAN DEFAULT TRUE);
CREATE TABLE IF NOT EXISTS products(
  id SERIAL PRIMARY KEY, category_id INT REFERENCES categories(id) ON DELETE CASCADE,
  name TEXT NOT NULL, price BIGINT NOT NULL, unit_qty INT NOT NULL DEFAULT 1,
  min_qty INT NOT NULL DEFAULT 1, max_qty INT NOT NULL DEFAULT 1000,
  description TEXT DEFAULT '', target_hint TEXT DEFAULT 'لینک یا یوزرنیم مقصد',
  active BOOLEAN DEFAULT TRUE);
CREATE TABLE IF NOT EXISTS orders(
  id SERIAL PRIMARY KEY, user_id BIGINT, product_id INT, product_name TEXT,
  qty INT, target TEXT, total BIGINT, status TEXT DEFAULT 'pending',
  created_at TIMESTAMPTZ DEFAULT now());
CREATE TABLE IF NOT EXISTS topups(
  id SERIAL PRIMARY KEY, user_id BIGINT, amount BIGINT, status TEXT DEFAULT 'pending',
  created_at TIMESTAMPTZ DEFAULT now());
CREATE TABLE IF NOT EXISTS codes(
  code TEXT PRIMARY KEY, kind TEXT NOT NULL, value BIGINT NOT NULL,
  max_uses INT DEFAULT 0, used INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS code_uses(
  code TEXT, user_id BIGINT, PRIMARY KEY(code, user_id));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


async def init_db():
    async with pool.acquire() as c:
        await c.execute(SCHEMA)
        if await c.fetchval("SELECT count(*) FROM products") == 0:
            await seed(c)


async def seed(c):
    async def cat(name, sort):
        return await c.fetchval("INSERT INTO categories(name,sort) VALUES($1,$2) RETURNING id", name, sort)

    async def prod(cid, name, price, unit, mn, mx, hint, active=True):
        await c.execute(
            "INSERT INTO products(category_id,name,price,unit_qty,min_qty,max_qty,target_hint,active) "
            "VALUES($1,$2,$3,$4,$5,$6,$7,$8)", cid, name, price, unit, mn, mx, hint, active)

    stars = await cat("🌟 استارز تلگرام", 1)
    boost = await cat("🔑 بوست کانال و گروه", 2)
    insta = await cat("📸 خدمات اینستاگرام", 3)
    prem = await cat("🤩 پرمیوم اکانت تلگرام", 4)
    await prod(stars, "استارز تلگرام", 5500, 1, 50, 2000, "یوزرنیم تلگرام مقصد (با @) یا لینک پروفایل")
    await prod(boost, "بوست 30 روز", 39000, 1, 10, 15000, "لینک عمومی کانال یا گروه")
    await prod(insta, "فالوور پاپ آپ (محصول ویژه)", 799000, 48, 48, 144, "لینک پروفایل اینستاگرام (پیج باید عمومی باشد)")
    # قیمت ندارند؛ ادمین با /setprice قیمت بدهد و با /toggle فعال کند
    for m in (3, 6, 12):
        await prod(prem, f"پرمیوم {m} ماهه (بدون لاگین)", 0, 1, 1, 1, "یوزرنیم تلگرام مقصد (با @)", False)


async def get_setting(key, default=None):
    v = await pool.fetchval("SELECT value FROM settings WHERE key=$1", key)
    return v if v is not None else (default if default is not None else DEFAULTS.get(key, ""))


# ───────────────────────── FSM ─────────────────────────
class OrderS(StatesGroup):
    qty = State()
    target = State()
    code = State()


class TopS(StatesGroup):
    amount = State()
    receipt = State()


class GiftS(StatesGroup):
    code = State()


class SupS(StatesGroup):
    msg = State()


class Fail(Exception):
    def __init__(self, reason, extra=0):
        self.reason = reason
        self.extra = extra


class UserMW(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = data.get("event_from_user")
        if u and not u.is_bot:
            await pool.execute(
                "INSERT INTO users(id,username) VALUES($1,$2) "
                "ON CONFLICT(id) DO UPDATE SET username=EXCLUDED.username", u.id, u.username)
        return await handler(event, data)


user_r = Router()
admin_r = Router()
state_r = Router()  # هندلرهای مرحله‌ای؛ بعد از منوها ثبت می‌شود تا دکمه‌های منو همیشه کار کنند
user_r.message.middleware(UserMW())
user_r.callback_query.middleware(UserMW())
state_r.message.middleware(UserMW())
admin_r.message.filter(F.from_user.id.in_(ADMINS))
admin_r.callback_query.filter(F.from_user.id.in_(ADMINS))


async def show(cb: CallbackQuery, text, kb=None):
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        await cb.message.answer(text, reply_markup=kb)


async def notify_admins(bot: Bot, text, kb=None, photo=None):
    for a in ADMINS:
        try:
            if photo:
                await bot.send_photo(a, photo, caption=text, reply_markup=kb)
            else:
                await bot.send_message(a, text, reply_markup=kb)
        except Exception as e:  # noqa
            log.warning("notify admin %s failed: %s", a, e)


def ikb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in r] for r in rows])


# ───────────────────────── شروع و منوها ─────────────────────────
@user_r.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(await get_setting("welcome"), reply_markup=MENU)


@user_r.message(F.text == BTN_ACC)
async def account(m: Message, state: FSMContext):
    await state.clear()
    u = await pool.fetchrow("SELECT * FROM users WHERE id=$1", m.from_user.id)
    n = await pool.fetchval("SELECT count(*) FROM orders WHERE user_id=$1", m.from_user.id)
    await m.answer(
        "👤 <b>حساب کاربری</b>\n\n"
        f"🆔 شناسه: <code>{u['id']}</code>\n"
        f"💰 موجودی: {money(u['balance'])} تومان\n"
        f"🛒 تعداد سفارش‌ها: {n}\n"
        f"💳 مجموع خرید: {money(u['spent'])} تومان")


@user_r.message(F.text == BTN_RULES)
async def rules(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(await get_setting("rules"))


@user_r.message(F.text == BTN_FAQ)
async def faq(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(await get_setting("faq"))


@user_r.message(F.text == BTN_PRICE)
async def price_list(m: Message, state: FSMContext):
    await state.clear()
    rows = await pool.fetch(
        "SELECT c.name AS cat, p.* FROM products p JOIN categories c ON c.id=p.category_id "
        "WHERE p.active AND c.active ORDER BY c.sort, c.id, p.id")
    if not rows:
        return await m.answer("فعلاً محصولی موجود نیست.")
    out, last = ["📊 <b>لیست قیمت‌ها</b>"], None
    for p in rows:
        if p["cat"] != last:
            out.append(f"\n{esc(p['cat'])}")
            last = p["cat"]
        unit = "" if p["unit_qty"] == 1 else f" (هر {p['unit_qty']} عدد)"
        out.append(f"• {esc(p['name'])}: {money(p['price'])} تومان{unit} | {p['min_qty']} تا {money(p['max_qty'])}")
    await m.answer("\n".join(out))


@user_r.message(F.text == BTN_ORD)
async def my_orders(m: Message, state: FSMContext):
    await state.clear()
    rows = await pool.fetch("SELECT * FROM orders WHERE user_id=$1 ORDER BY id DESC LIMIT 10", m.from_user.id)
    if not rows:
        return await m.answer("📮 هنوز سفارشی ثبت نکرده‌اید.")
    out = ["📮 <b>۱۰ سفارش آخر شما</b>\n"]
    for o in rows:
        out.append(
            f"🔹 سفارش #{o['id']} | {esc(o['product_name'])}\n"
            f"   تعداد: {o['qty']} | مبلغ: {money(o['total'])} تومان\n"
            f"   وضعیت: {STATUS.get(o['status'], o['status'])}\n")
    await m.answer("\n".join(out))


# ───────────────────────── خرید ─────────────────────────
async def cats_kb():
    rows = await pool.fetch(
        "SELECT c.* FROM categories c WHERE c.active AND EXISTS("
        "SELECT 1 FROM products p WHERE p.category_id=c.id AND p.active) ORDER BY c.sort, c.id")
    return ikb([[(c["name"], f"cat:{c['id']}")] for c in rows]) if rows else None


@user_r.message(F.text == BTN_BUY)
async def buy_menu(m: Message, state: FSMContext):
    await state.clear()
    kb = await cats_kb()
    if not kb:
        return await m.answer("فعلاً محصولی موجود نیست.")
    await m.answer("🛍 <b>به بخش خدمات مجازی خوش آمدید!</b>\n\n👈 بخش مورد نظر را انتخاب کنید:", reply_markup=kb)


@user_r.callback_query(F.data == "cats")
async def cb_cats(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.clear()
    kb = await cats_kb()
    await show(cb, "🛍 بخش مورد نظر را انتخاب کنید:", kb)


@user_r.callback_query(F.data.startswith("cat:"))
async def cb_cat(cb: CallbackQuery):
    await cb.answer()
    cid = int(cb.data.split(":")[1])
    rows = await pool.fetch("SELECT * FROM products WHERE category_id=$1 AND active ORDER BY id", cid)
    if not rows:
        return await show(cb, "این بخش فعلاً محصولی ندارد.", ikb([[("↩️ بازگشت", "cats")]]))
    kb = ikb([[(p["name"], f"prod:{p['id']}")] for p in rows] + [[("↩️ بازگشت", "cats")]])
    await show(cb, "👈 محصول مورد نظر را انتخاب کنید:", kb)


async def product_text(p, balance):
    unit = "" if p["unit_qty"] == 1 else f" (برای هر {p['unit_qty']} عدد)"
    return (
        "👇 <b>اطلاعات محصول</b>\n\n"
        f"📦 نام محصول: {esc(p['name'])}\n"
        f"💵 قیمت واحد: {money(p['price'])} تومان{unit}\n"
        f"🔻 کمترین مقدار: {money(p['min_qty'])} عدد\n"
        f"🔺 بیشترین مقدار: {money(p['max_qty'])} عدد\n"
        + (f"\n{esc(p['description'])}\n" if p["description"] else "")
        + f"\n💰 موجودی شما: {money(balance)} تومان")


@user_r.callback_query(F.data.startswith("prod:"))
async def cb_prod(cb: CallbackQuery):
    await cb.answer()
    p = await pool.fetchrow("SELECT * FROM products WHERE id=$1 AND active", int(cb.data.split(":")[1]))
    if not p:
        return await show(cb, "این محصول در دسترس نیست.", ikb([[("↩️ بازگشت", "cats")]]))
    bal = await pool.fetchval("SELECT balance FROM users WHERE id=$1", cb.from_user.id)
    kb = ikb([[("🛒 ثبت سفارش", f"buy:{p['id']}")], [("↩️ بازگشت", f"cat:{p['category_id']}")]])
    await show(cb, await product_text(p, bal), kb)


@user_r.callback_query(F.data.startswith("buy:"))
async def cb_buy(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    p = await pool.fetchrow("SELECT * FROM products WHERE id=$1 AND active", int(cb.data.split(":")[1]))
    if not p:
        return await show(cb, "این محصول در دسترس نیست.")
    await state.clear()
    await state.set_state(OrderS.qty)
    await state.update_data(pid=p["id"])
    await cb.message.answer(
        "📮 <b>تعداد سفارش را مشخص کنید!</b>\n\n"
        f"📌 محدوده مجاز:\n• حداقل: {money(p['min_qty'])}\n• حداکثر: {money(p['max_qty'])}\n\n"
        "👈 فقط عدد تعداد را ارسال کنید:")


@state_r.message(OrderS.qty)
async def got_qty(m: Message, state: FSMContext):
    d = await state.get_data()
    p = await pool.fetchrow("SELECT * FROM products WHERE id=$1 AND active", d.get("pid", 0))
    if not p:
        await state.clear()
        return await m.answer("این محصول در دسترس نیست.", reply_markup=MENU)
    n = to_int(m.text)
    if n is None or n < p["min_qty"] or n > p["max_qty"]:
        return await m.answer(f"❌ عدد نامعتبر است. عددی بین {money(p['min_qty'])} و {money(p['max_qty'])} بفرستید.")
    await state.update_data(qty=n)
    await state.set_state(OrderS.target)
    await m.answer(
        "📪 <b>مقصد سفارش را ارسال کنید!</b>\n\n"
        f"📌 {esc(p['target_hint'])}\n\n👈 مقصد را بفرستید:")


async def summary(state: FSMContext):
    d = await state.get_data()
    p = await pool.fetchrow("SELECT * FROM products WHERE id=$1", d["pid"])
    total = calc(p, d["qty"])
    pct = d.get("pct", 0)
    final = total - total * pct // 100
    bal = await pool.fetchval("SELECT balance FROM users WHERE id=$1", d["uid"])
    txt = (
        "📮 <b>فیش پرداخت سفارش آماده شد!</b>\n\n"
        f"🎯 مقصد: {esc(d['target'])}\n"
        f"📦 محصول: {esc(p['name'])}\n"
        f"🔢 تعداد: {money(d['qty'])} عدد\n"
        + (f"🏷 تخفیف ({esc(d['code'])}): {pct}٪\n" if pct else "")
        + f"💵 مبلغ قابل پرداخت: {money(final)} تومان\n"
        f"💰 موجودی شما: {money(bal)} تومان\n\n"
        "👈 برای ادامه دکمه تایید و پرداخت را بزنید:")
    kb = ikb([[("✅ تایید و پرداخت هزینه", "ord:ok")],
              [("🏷 ثبت کد تخفیف", "ord:code")],
              [("❌ انصراف", "ord:cancel")]])
    return txt, kb


@state_r.message(OrderS.target)
async def got_target(m: Message, state: FSMContext):
    t = (m.text or "").strip()
    if not 3 <= len(t) <= 300:
        return await m.answer("❌ مقصد نامعتبر است. لینک یا یوزرنیم را درست ارسال کنید.")
    await state.update_data(target=t, uid=m.from_user.id)
    txt, kb = await summary(state)
    await m.answer(txt, reply_markup=kb)


@user_r.callback_query(F.data == "ord:cancel")
async def ord_cancel(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.clear()
    await show(cb, "❌ سفارش لغو شد.")


@user_r.callback_query(F.data == "ord:code")
async def ord_code(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    if "target" not in await state.get_data():
        return await show(cb, "این سفارش منقضی شده است. دوباره از منو شروع کنید.")
    await state.set_state(OrderS.code)
    await cb.message.answer("🏷 کد تخفیف را ارسال کنید:")


@state_r.message(OrderS.code)
async def got_code(m: Message, state: FSMContext):
    code = (m.text or "").strip().upper()
    cd = await pool.fetchrow("SELECT * FROM codes WHERE code=$1 AND kind='discount'", code)
    used = await pool.fetchval("SELECT 1 FROM code_uses WHERE code=$1 AND user_id=$2", code, m.from_user.id)
    if not cd or used or (cd["max_uses"] and cd["used"] >= cd["max_uses"]):
        await state.set_state(OrderS.target)
        await state.update_data(code=None, pct=0)
        await m.answer("❌ کد تخفیف نامعتبر، استفاده‌شده یا تمام‌شده است.")
    else:
        await state.set_state(OrderS.target)
        await state.update_data(code=code, pct=min(int(cd["value"]), 100))
    txt, kb = await summary(state)
    await m.answer(txt, reply_markup=kb)


async def place_order(uid, d):
    try:
        async with pool.acquire() as c:
            async with c.transaction():
                p = await c.fetchrow("SELECT * FROM products WHERE id=$1 AND active", d["pid"])
                if not p:
                    raise Fail("gone")
                qty = d["qty"]
                if not p["min_qty"] <= qty <= p["max_qty"]:
                    raise Fail("gone")
                total = calc(p, qty)
                if d.get("code"):
                    cd = await c.fetchrow("SELECT * FROM codes WHERE code=$1 AND kind='discount' FOR UPDATE", d["code"])
                    ok = bool(cd) and (cd["max_uses"] == 0 or cd["used"] < cd["max_uses"])
                    if ok:
                        ok = bool(await c.fetchval(
                            "INSERT INTO code_uses(code,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING 1",
                            d["code"], uid))
                    if not ok:
                        raise Fail("badcode")
                    await c.execute("UPDATE codes SET used=used+1 WHERE code=$1", d["code"])
                    total -= total * min(int(cd["value"]), 100) // 100
                row = await c.fetchrow(
                    "UPDATE users SET balance=balance-$1, spent=spent+$1 WHERE id=$2 AND balance>=$1 RETURNING balance",
                    total, uid)
                if not row:
                    bal = await c.fetchval("SELECT balance FROM users WHERE id=$1", uid)
                    raise Fail("nofunds", total - bal)
                oid = await c.fetchval(
                    "INSERT INTO orders(user_id,product_id,product_name,qty,target,total) "
                    "VALUES($1,$2,$3,$4,$5,$6) RETURNING id", uid, p["id"], p["name"], qty, d["target"], total)
                return oid, total, p["name"], row["balance"]
    except Fail:
        raise


@user_r.callback_query(F.data == "ord:ok")
async def ord_ok(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    d = await state.get_data()
    if "target" not in d or "qty" not in d:
        return await show(cb, "این سفارش منقضی شده است. دوباره از منو شروع کنید.")
    await state.clear()
    try:
        oid, total, name, bal = await place_order(cb.from_user.id, d)
    except Fail as f:
        if f.reason == "nofunds":
            return await show(cb, f"❌ موجودی کافی نیست. {money(f.extra)} تومان کم دارید.\n\n"
                                  "از «💰 افزایش موجودی» حساب را شارژ کنید و دوباره سفارش دهید.")
        if f.reason == "badcode":
            return await show(cb, "❌ کد تخفیف دیگر معتبر نیست. سفارش را دوباره ثبت کنید.")
        return await show(cb, "❌ این محصول دیگر در دسترس نیست.")
    await show(cb, f"✅ سفارش #{oid} ثبت شد.\n\n💵 مبلغ کسر شده: {money(total)} تومان\n"
                   f"💰 موجودی جدید: {money(bal)} تومان\n\nوضعیت را در «وضعیت سفارش» ببینید.")
    u = cb.from_user
    await notify_admins(
        cb.bot,
        f"🆕 <b>سفارش جدید #{oid}</b>\n\n👤 کاربر: <code>{u.id}</code> @{esc(u.username)}\n"
        f"📦 محصول: {esc(name)}\n🔢 تعداد: {money(d['qty'])}\n🎯 مقصد: {esc(d['target'])}\n"
        f"💵 مبلغ: {money(total)} تومان",
        ikb([[("🔄 در حال انجام", f"od:proc:{oid}"), ("✅ انجام شد", f"od:done:{oid}")],
             [("❌ رد و بازگشت وجه", f"od:no:{oid}")]]))


# ───────────────────────── افزایش موجودی ─────────────────────────
@user_r.message(F.text == BTN_TOPUP)
async def topup(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(TopS.amount)
    await m.answer(f"💰 <b>افزایش موجودی</b>\n\n📌 حداقل: {money(MIN_TOPUP)} تومان\n"
                   f"📌 حداکثر: {money(MAX_TOPUP)} تومان\n\n👈 مبلغ را به تومان (فقط عدد) ارسال کنید:")


@state_r.message(TopS.amount)
async def top_amount(m: Message, state: FSMContext):
    n = to_int(m.text, 9)
    if n is None or not MIN_TOPUP <= n <= MAX_TOPUP:
        return await m.answer(f"❌ مبلغ نامعتبر است. عددی بین {money(MIN_TOPUP)} و {money(MAX_TOPUP)} بفرستید.")
    pend = await pool.fetchval("SELECT count(*) FROM topups WHERE user_id=$1 AND status='pending'", m.from_user.id)
    if pend >= 5:
        await state.clear()
        return await m.answer("⏳ چند درخواست شارژ در انتظار بررسی دارید. لطفاً منتظر بمانید.", reply_markup=MENU)
    await state.update_data(amount=n)
    await state.set_state(TopS.receipt)
    card = await get_setting("card", CARD_NUMBER)
    owner = await get_setting("card_owner", CARD_OWNER)
    await m.answer(
        f"💳 مبلغ <b>{money(n)}</b> تومان را به کارت زیر واریز کنید:\n\n"
        f"<code>{esc(card)}</code>\nبه نام: {esc(owner)}\n\n"
        "📸 سپس <b>عکس فیش واریزی</b> را همین‌جا ارسال کنید.")


@state_r.message(TopS.receipt, F.photo)
async def top_receipt(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    tid = await pool.fetchval("INSERT INTO topups(user_id,amount) VALUES($1,$2) RETURNING id",
                              m.from_user.id, d["amount"])
    await m.answer(f"✅ فیش شما ثبت شد (کد پیگیری {tid}). پس از تایید ادمین، موجودی شارژ می‌شود.", reply_markup=MENU)
    u = m.from_user
    await notify_admins(
        m.bot,
        f"💰 <b>درخواست شارژ #{tid}</b>\n👤 <code>{u.id}</code> @{esc(u.username)}\n💵 مبلغ: {money(d['amount'])} تومان",
        ikb([[("✅ تایید", f"tp:ok:{tid}"), ("❌ رد", f"tp:no:{tid}")]]),
        photo=m.photo[-1].file_id)


@state_r.message(TopS.receipt)
async def top_receipt_bad(m: Message):
    await m.answer("📸 لطفاً فقط عکس فیش واریزی را ارسال کنید.")


# ───────────────────────── هدیه ─────────────────────────
@user_r.message(F.text == BTN_GIFT)
async def gift(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(GiftS.code)
    await m.answer("🎁 <b>پنل دریافت هدیه</b>\n\n👈 کد هدیه را ارسال کنید:")


@state_r.message(GiftS.code)
async def gift_code(m: Message, state: FSMContext):
    code = (m.text or "").strip().upper()
    await state.clear()
    async with pool.acquire() as c:
        async with c.transaction():
            cd = await c.fetchrow("SELECT * FROM codes WHERE code=$1 AND kind='gift' FOR UPDATE", code)
            if not cd:
                return await m.answer("❌ کد هدیه نامعتبر است.", reply_markup=MENU)
            if cd["max_uses"] and cd["used"] >= cd["max_uses"]:
                return await m.answer("❌ ظرفیت این کد تمام شده است.", reply_markup=MENU)
            ins = await c.fetchval("INSERT INTO code_uses(code,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING 1",
                                   code, m.from_user.id)
            if not ins:
                return await m.answer("❌ قبلاً از این کد استفاده کرده‌اید.", reply_markup=MENU)
            await c.execute("UPDATE codes SET used=used+1 WHERE code=$1", code)
            await c.execute("UPDATE users SET balance=balance+$1 WHERE id=$2", cd["value"], m.from_user.id)
    await m.answer(f"🎉 {money(cd['value'])} تومان به موجودی شما اضافه شد.", reply_markup=MENU)


# ───────────────────────── پشتیبانی ─────────────────────────
@user_r.message(F.text == BTN_SUP)
async def support(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(SupS.msg)
    await m.answer(await get_setting("support"))


@state_r.message(SupS.msg)
async def support_msg(m: Message, state: FSMContext):
    if not m.text:
        return await m.answer("لطفاً پیام را به صورت متن بفرستید.")
    await state.clear()
    u = m.from_user
    await notify_admins(m.bot, f"☎️ <b>پیام پشتیبانی</b>\n👤 <code>{u.id}</code> @{esc(u.username)}\n\n{esc(m.text)}\n\n"
                               f"پاسخ: <code>/reply {u.id} متن پاسخ</code>")
    await m.answer("✅ پیام شما برای پشتیبانی ارسال شد.", reply_markup=MENU)


# ───────────────────────── پنل ادمین ─────────────────────────
@admin_r.callback_query(F.data.startswith("tp:"))
async def tp_cb(cb: CallbackQuery):
    _, act, tid = cb.data.split(":")
    tid = int(tid)
    if act == "ok":
        async with pool.acquire() as c:
            async with c.transaction():
                t = await c.fetchrow("UPDATE topups SET status='approved' WHERE id=$1 AND status='pending' RETURNING *", tid)
                if t:
                    await c.execute("UPDATE users SET balance=balance+$1 WHERE id=$2", t["amount"], t["user_id"])
        label = "✅ تایید شد"
        msg = lambda t: f"✅ شارژ {money(t['amount'])} تومان تایید و به موجودی شما اضافه شد."  # noqa
    else:
        t = await pool.fetchrow("UPDATE topups SET status='rejected' WHERE id=$1 AND status='pending' RETURNING *", tid)
        label = "❌ رد شد"
        msg = lambda t: "❌ درخواست شارژ شما تایید نشد. در صورت اشتباه با پشتیبانی تماس بگیرید."  # noqa
    if not t:
        return await cb.answer("قبلاً بررسی شده.", show_alert=True)
    await cb.answer(label)
    try:
        await cb.message.edit_caption(caption=(cb.message.caption or "") + f"\n\n{label}", reply_markup=None)
    except TelegramBadRequest:
        pass
    try:
        await cb.bot.send_message(t["user_id"], msg(t))
    except Exception:  # noqa
        pass


@admin_r.callback_query(F.data.startswith("od:"))
async def od_cb(cb: CallbackQuery):
    _, act, oid = cb.data.split(":")
    oid = int(oid)
    kb = None
    if act == "proc":
        o = await pool.fetchrow("UPDATE orders SET status='processing' WHERE id=$1 AND status='pending' RETURNING *", oid)
        label, kb = "🔄 در حال انجام", ikb([[("✅ انجام شد", f"od:done:{oid}"), ("❌ رد و بازگشت وجه", f"od:no:{oid}")]])
        umsg = f"🔄 سفارش #{oid} در حال انجام است."
    elif act == "done":
        o = await pool.fetchrow("UPDATE orders SET status='done' WHERE id=$1 AND status IN ('pending','processing') RETURNING *", oid)
        label = "✅ انجام شد"
        umsg = f"✅ سفارش #{oid} با موفقیت انجام شد."
    else:
        async with pool.acquire() as c:
            async with c.transaction():
                o = await c.fetchrow(
                    "UPDATE orders SET status='rejected' WHERE id=$1 AND status IN ('pending','processing') RETURNING *", oid)
                if o:
                    await c.execute("UPDATE users SET balance=balance+$1, spent=GREATEST(spent-$1,0) WHERE id=$2",
                                    o["total"], o["user_id"])
        label = "❌ رد شد و وجه برگشت"
        umsg = f"❌ سفارش #{oid} انجام نشد و {money(o['total']) if o else 0} تومان به موجودی شما برگشت."
    if not o:
        return await cb.answer("وضعیت قبلاً تغییر کرده.", show_alert=True)
    await cb.answer(label)
    try:
        await cb.message.edit_text(cb.message.html_text + f"\n\n{label}", reply_markup=kb)
    except TelegramBadRequest:
        pass
    try:
        await cb.bot.send_message(o["user_id"], umsg)
    except Exception:  # noqa
        pass


def args(m: Message, n):
    parts = (m.text or "").split(maxsplit=n)
    return parts[1:] if len(parts) > 1 else []


@admin_r.message(Command("admin", "help"))
async def admin_help(m: Message):
    await m.answer(
        "🛠 <b>دستورات ادمین</b>\n\n"
        "/stats — آمار\n/pending — سفارش‌های در انتظار\n/cats — دسته‌ها\n/prods — محصولات\n"
        "/addcat <code>نام</code>\n"
        "/addprod <code>cat_id | نام | قیمت | واحد | حداقل | حداکثر | توضیح | راهنمای مقصد</code>\n"
        "/setprice <code>id قیمت</code>\n/setlimits <code>id حداقل حداکثر</code>\n"
        "/toggle <code>id</code> — فعال/غیرفعال محصول\n/delprod <code>id</code>\n"
        "/addbalance <code>user_id مبلغ</code>\n"
        "/discount <code>کد درصد حداکثر_استفاده</code> (۰ = نامحدود)\n"
        "/gift <code>کد مبلغ حداکثر_استفاده</code>\n"
        "/user <code>user_id</code>\n/reply <code>user_id متن</code>\n/broadcast <code>متن</code>\n"
        "/settext <code>welcome|rules|faq|support|card|card_owner متن</code>")


@admin_r.message(Command("stats"))
async def stats(m: Message):
    u = await pool.fetchval("SELECT count(*) FROM users")
    o = await pool.fetchrow("SELECT count(*) n, coalesce(sum(total) FILTER (WHERE status<>'rejected'),0) s FROM orders")
    po = await pool.fetchval("SELECT count(*) FROM orders WHERE status IN ('pending','processing')")
    pt = await pool.fetchval("SELECT count(*) FROM topups WHERE status='pending'")
    bal = await pool.fetchval("SELECT coalesce(sum(balance),0) FROM users")
    await m.answer(f"📈 کاربران: {u}\n🛒 سفارش‌ها: {o['n']} | فروش: {money(o['s'])} تومان\n"
                   f"⏳ سفارش باز: {po}\n💰 شارژ در انتظار: {pt}\n💼 مجموع موجودی کاربران: {money(bal)}")


@admin_r.message(Command("pending"))
async def pending(m: Message):
    rows = await pool.fetch("SELECT * FROM orders WHERE status IN ('pending','processing') ORDER BY id LIMIT 30")
    if not rows:
        return await m.answer("سفارش بازی نیست.")
    for o in rows:
        await m.answer(
            f"#{o['id']} | {esc(o['product_name'])} × {o['qty']}\n🎯 {esc(o['target'])}\n💵 {money(o['total'])} | {STATUS[o['status']]}",
            reply_markup=ikb([[("🔄 در حال انجام", f"od:proc:{o['id']}"), ("✅ انجام شد", f"od:done:{o['id']}")],
                              [("❌ رد و بازگشت وجه", f"od:no:{o['id']}")]]))


@admin_r.message(Command("cats"))
async def cats(m: Message):
    rows = await pool.fetch("SELECT * FROM categories ORDER BY sort, id")
    await m.answer("\n".join(f"{c['id']}: {esc(c['name'])}" for c in rows) or "دسته‌ای نیست.")


@admin_r.message(Command("prods"))
async def prods(m: Message):
    rows = await pool.fetch("SELECT * FROM products ORDER BY category_id, id")
    await m.answer("\n".join(
        f"{'🟢' if p['active'] else '🔴'} {p['id']} (دسته {p['category_id']}): {esc(p['name'])} | {money(p['price'])} "
        f"هر {p['unit_qty']} | {p['min_qty']}–{p['max_qty']}" for p in rows) or "محصولی نیست.")


@admin_r.message(Command("addcat"))
async def addcat(m: Message):
    a = args(m, 1)
    if not a:
        return await m.answer("/addcat نام")
    cid = await pool.fetchval(
        "INSERT INTO categories(name, sort) VALUES($1, (SELECT coalesce(max(sort),0)+1 FROM categories)) RETURNING id", a[0].strip())
    await m.answer(f"✅ دسته {cid} ساخته شد.")


@admin_r.message(Command("addprod"))
async def addprod(m: Message):
    a = args(m, 1)
    f = [x.strip() for x in a[0].split("|")] if a else []
    try:
        cid, name, price, unit, mn, mx = f[0], f[1], int(f[2]), int(f[3]), int(f[4]), int(f[5])
        desc = f[6] if len(f) > 6 else ""
        hint = f[7] if len(f) > 7 else "لینک یا یوزرنیم مقصد"
        assert price >= 0 and unit >= 1 and 1 <= mn <= mx
        pid = await pool.fetchval(
            "INSERT INTO products(category_id,name,price,unit_qty,min_qty,max_qty,description,target_hint) "
            "VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id", int(cid), name, price, unit, mn, mx, desc, hint)
    except Exception:  # noqa
        return await m.answer("فرمت: /addprod cat_id | نام | قیمت | واحد | حداقل | حداکثر | توضیح | راهنمای مقصد")
    await m.answer(f"✅ محصول {pid} ساخته شد.")


@admin_r.message(Command("setprice"))
async def setprice(m: Message):
    a = args(m, 2)
    try:
        r = await pool.execute("UPDATE products SET price=$1 WHERE id=$2", int(a[1]), int(a[0]))
        assert r.endswith("1")
    except Exception:  # noqa
        return await m.answer("/setprice id قیمت")
    await m.answer("✅ انجام شد.")


@admin_r.message(Command("setlimits"))
async def setlimits(m: Message):
    a = args(m, 3)
    try:
        assert 1 <= int(a[1]) <= int(a[2])
        r = await pool.execute("UPDATE products SET min_qty=$1, max_qty=$2 WHERE id=$3", int(a[1]), int(a[2]), int(a[0]))
        assert r.endswith("1")
    except Exception:  # noqa
        return await m.answer("/setlimits id حداقل حداکثر")
    await m.answer("✅ انجام شد.")


@admin_r.message(Command("toggle"))
async def toggle(m: Message):
    a = args(m, 1)
    try:
        r = await pool.fetchval("UPDATE products SET active=NOT active WHERE id=$1 RETURNING active", int(a[0]))
        assert r is not None
    except Exception:  # noqa
        return await m.answer("/toggle id")
    await m.answer("🟢 فعال شد" if r else "🔴 غیرفعال شد")


@admin_r.message(Command("delprod"))
async def delprod(m: Message):
    a = args(m, 1)
    try:
        r = await pool.execute("DELETE FROM products WHERE id=$1", int(a[0]))
        assert r.endswith("1")
    except Exception:  # noqa
        return await m.answer("/delprod id")
    await m.answer("🗑 حذف شد.")


@admin_r.message(Command("addbalance"))
async def addbalance(m: Message):
    a = args(m, 2)
    try:
        uid, amt = int(a[0]), int(a[1])
        bal = await pool.fetchval("UPDATE users SET balance=balance+$1 WHERE id=$2 RETURNING balance", amt, uid)
        assert bal is not None
    except Exception:  # noqa
        return await m.answer("/addbalance user_id مبلغ (کاربر باید قبلاً ربات را استارت کرده باشد؛ مقدار منفی برای کسر)")
    await m.answer(f"✅ موجودی جدید: {money(bal)}")
    try:
        await m.bot.send_message(uid, f"💰 موجودی شما توسط ادمین تغییر کرد. موجودی فعلی: {money(bal)} تومان")
    except Exception:  # noqa
        pass


async def make_code(m: Message, kind):
    a = args(m, 3)
    try:
        code, val = a[0].upper(), int(a[1])
        mx = int(a[2]) if len(a) > 2 else 0
        assert 0 < val and (kind == "gift" or val <= 100) and mx >= 0
        await pool.execute(
            "INSERT INTO codes(code,kind,value,max_uses) VALUES($1,$2,$3,$4) "
            "ON CONFLICT(code) DO UPDATE SET kind=$2, value=$3, max_uses=$4", code, kind, val, mx)
    except Exception:  # noqa
        return await m.answer(f"/{'discount کد درصد' if kind == 'discount' else 'gift کد مبلغ'} حداکثر_استفاده(۰=نامحدود)")
    await m.answer(f"✅ کد <code>{esc(code)}</code> ساخته شد.")


@admin_r.message(Command("discount"))
async def discount(m: Message):
    await make_code(m, "discount")


@admin_r.message(Command("gift"))
async def gift_cmd(m: Message):
    await make_code(m, "gift")


@admin_r.message(Command("user"))
async def user_info(m: Message):
    a = args(m, 1)
    try:
        u = await pool.fetchrow("SELECT * FROM users WHERE id=$1", int(a[0]))
        assert u
    except Exception:  # noqa
        return await m.answer("/user user_id")
    n = await pool.fetchval("SELECT count(*) FROM orders WHERE user_id=$1", u["id"])
    await m.answer(f"🆔 {u['id']} @{esc(u['username'])}\n💰 {money(u['balance'])}\n💳 خرید: {money(u['spent'])}\n🛒 سفارش: {n}")


@admin_r.message(Command("reply"))
async def reply_cmd(m: Message):
    a = args(m, 2)
    try:
        await m.bot.send_message(int(a[0]), f"☎️ <b>پاسخ پشتیبانی:</b>\n\n{esc(a[1])}")
    except Exception:  # noqa
        return await m.answer("ارسال نشد. فرمت: /reply user_id متن")
    await m.answer("✅ ارسال شد.")


@admin_r.message(Command("settext"))
async def settext(m: Message):
    a = args(m, 2)
    if len(a) < 2 or a[0] not in ("welcome", "rules", "faq", "support", "card", "card_owner"):
        return await m.answer("/settext welcome|rules|faq|support|card|card_owner متن")
    await pool.execute("INSERT INTO settings(key,value) VALUES($1,$2) ON CONFLICT(key) DO UPDATE SET value=$2", a[0], a[1])
    await m.answer("✅ ذخیره شد.")


@admin_r.message(Command("broadcast"))
async def broadcast(m: Message):
    a = args(m, 1)
    if not a:
        return await m.answer("/broadcast متن")
    ids = [r["id"] for r in await pool.fetch("SELECT id FROM users")]
    ok = 0
    await m.answer(f"⏳ ارسال به {len(ids)} کاربر...")
    for i in ids:
        try:
            await m.bot.send_message(i, a[0])
            ok += 1
        except Exception:  # noqa
            pass
        await asyncio.sleep(0.05)
    await m.answer(f"✅ ارسال شد به {ok} از {len(ids)} کاربر.")


# ───────────────────────── پیش‌فرض ─────────────────────────
@state_r.message()
async def fallback(m: Message):
    await m.answer("📌 از منوی زیر استفاده کنید.", reply_markup=MENU)


async def health(_):
    return web.Response(text="ok")


async def main():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin_r)
    dp.include_router(user_r)
    dp.include_router(state_r)
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await bot.delete_webhook(drop_pending_updates=True)
    log.info("bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
