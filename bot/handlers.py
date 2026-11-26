import asyncio
import calendar
import html
import os
import logging
import re
from datetime import date, timedelta

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, ChatMemberUpdated,
                           KeyboardButton, Message, ReplyKeyboardMarkup)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from . import db, jobs, prayer_table, sources, statistika, subscribe, texts
from .config import AD_CONTACT, ADMIN_IDS, BRAND, REQUIRED_CHANNEL, PRAYER_KEYS, SEND_AT
from .poster import DEFAULT_THEME, THEMES, default_logo
from .regions import DEFAULT_REGION, REGIONS
from .regions import name as region_name

log = logging.getLogger(__name__)
router = Router()
pm = Router()  # faqat shaxsiy chat
pm.message.filter(F.chat.type == ChatType.PRIVATE)
router.include_router(pm)

B_PRAYER, B_WEATHER, B_RATES = "🕌 Namoz vaqtlari", "🌤 Ob-havo", "💵 Valyuta kursi"
B_REGION, B_NOTIFY, B_CHANNEL = "📍 Hududni o'zgartirish", "🔔 Kunlik xabarlar", "📢 Kanalimga ulash"
B_NOTIFY_OLD = "🔔 Kechki xabar"  # eski klaviaturalar uchun


MULTI = len(REGIONS) > 1  # bitta hudud bo'lsa, hudud tanlash ko'rsatilmaydi


B_ADMIN = "⚙️ Admin panel"
B_YS = "🔊 Kolonka eslatma"  # yandex/kolonka.py dagi B_YS bilan bir xil
B_PN = "🕌 Namoz vaqtida xabar"  # bot/namoz_xabar.py dagi B_PN bilan bir xil


def menu(uid: int | None = None) -> ReplyKeyboardMarkup:
    rows = [
            [KeyboardButton(text=B_PRAYER)],
            [KeyboardButton(text=B_WEATHER), KeyboardButton(text=B_RATES)],
            [KeyboardButton(text=B_REGION), KeyboardButton(text=B_NOTIFY)] if MULTI
            else [KeyboardButton(text=B_NOTIFY)],
            [KeyboardButton(text=B_CHANNEL)],
    ]
    if uid in ADMIN_IDS:
        rows.append([KeyboardButton(text=B_ADMIN)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def region_kb(prefix: str):
    kb = InlineKeyboardBuilder()
    for k, v in REGIONS.items():
        kb.button(text=v[0], callback_data=f"{prefix}:{k}")
    kb.adjust(3)
    return kb.as_markup()


def user_region(uid: int) -> str:
    u = db.get_user(uid)
    return (u["region"] if u and u["region"] in REGIONS else None) or DEFAULT_REGION


def bot_theme() -> str:
    t = db.kv_get("bot_theme")
    return t if t in THEMES else DEFAULT_THEME


async def bot_image(r: str, d: date, data: dict) -> bytes | None:
    """Botning o'z rasmi (foydalanuvchilar uchun) — admin tanlagan rangda."""
    return await asyncio.to_thread(jobs.poster_bytes, r, d, data, BRAND, "",
                                   logo=default_logo(), logo_tint=True, theme=bot_theme())


def today() -> date:
    return jobs.now().date()


def welcome_text(first_name: str) -> str:
    return (
        f"Assalomu alaykum, {first_name}! 👋\n\n"
        "🕌 <b>Namanganliklar.uz — Namoz vaqtlari boti</b>\n\n"
        "Bot nimalar qiladi:\n"
        f"• 🕌 {region_name(DEFAULT_REGION)} namoz vaqtlari — bugun va ertaga, takbir bilan\n"
        "• 🌤 Ob-havo — hozir va keyingi kunlar\n"
        "• 💵 Valyuta kursi — Markaziy bank kursi\n"
        "• 🔔 Har kuni o'zingiz tanlagan soatda yuboradi (standart: kurs 08:00, ob-havo 09:00, namoz 21:00)\n"
        "• 🕌 Har 5 vaqt namoz kirganda xabar (xohlasangiz azon audiosi bilan)\n"
        "• 📢 Kanalingizga admin qilsangiz, har kuni namoz vaqtlari rasmini o'zi joylaydi\n"
        "• 🔊 Yandex Stansiyangiz har namoz vaqtida siz yozgan gapni aytadi\n"
        "  (ikkalasi ham «🕌 Namoz vaqtlari» bo'limi ichida)\n\n"
        "Kerakli bo'limni tanlang 👇"
    )


# =================== /start va hudud ===================
@pm.message(CommandStart())
async def start(m: Message):
    PENDING.pop(m.from_user.id, None)
    TIME_WAIT.pop(m.from_user.id, None)
    db.upsert_user(m.from_user.id, m.from_user.full_name)
    u = db.get_user(m.from_user.id)
    if not u["region"] and not MULTI:
        db.set_user(m.from_user.id, region=DEFAULT_REGION)
        await m.answer(welcome_text(m.from_user.first_name), reply_markup=menu(m.from_user.id))
        return
    if not u["region"]:
        await m.answer(
            f"Assalomu alaykum, {m.from_user.first_name}! 👋\n\n"
            "Men har kuni namoz vaqtlari, ob-havo va valyuta kursini yuboraman. "
            "Vaqtlarini o'zingiz tanlaysiz (standart: kurs 08:00, ob-havo 09:00, namoz 21:00).\n\n"
            "📍 Avval hududingizni tanlang:",
            reply_markup=region_kb("reg"),
        )
        return
    await m.answer(welcome_text(m.from_user.first_name), reply_markup=menu(m.from_user.id))


@router.callback_query(F.data == subscribe.CHECK_CB)
async def sub_check(c: CallbackQuery, bot: Bot):
    if not await subscribe.is_subscribed(bot, c.from_user.id, use_cache=False):
        return await c.answer(f"Siz hali {REQUIRED_CHANNEL} kanaliga obuna bo'lmagansiz", show_alert=True)
    await c.answer("Rahmat! ✅")
    try:
        await c.message.delete()
    except Exception:
        pass
    db.upsert_user(c.from_user.id, c.from_user.full_name)
    u = db.get_user(c.from_user.id)
    if not u["region"]:
        db.set_user(c.from_user.id, region=DEFAULT_REGION)
    await c.message.answer(welcome_text(c.from_user.first_name), reply_markup=menu(c.from_user.id))


@pm.message(F.text == B_REGION)
@pm.message(Command("hudud"))
async def change_region(m: Message):
    await m.answer("📍 Hududni tanlang:", reply_markup=region_kb("reg"))


@router.callback_query(F.data.startswith("reg:"))
async def set_region(c: CallbackQuery):
    key = c.data.split(":", 1)[1]
    if key not in REGIONS:
        return await c.answer()
    db.upsert_user(c.from_user.id, c.from_user.full_name)
    db.set_user(c.from_user.id, region=key)
    await c.message.edit_text(f"✅ Hudud: <b>{region_name(key)}</b>")
    await c.message.answer(
        "Tayyor! Har kuni valyuta kursini 08:00 da, ob-havoni 09:00 da, ertangi namoz vaqtlarini 21:00 da yuboraman. "
        "Soatlarni «🔔 Kunlik xabarlar» tugmasida o'zgartirasiz.",
        reply_markup=menu(c.from_user.id),
    )
    await c.answer()


# =================== Namoz vaqtlari ===================
def prayer_kb(which: str):
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 Bugun" if which != "t" else "• Bugun •", callback_data="pr:t")
    kb.button(text="📅 Ertaga" if which != "n" else "• Ertaga •", callback_data="pr:n")
    kb.button(text="🖼 Rasm ko'rinishida", callback_data=f"pr:img:{which}")
    kb.button(text="🕌 Namoz vaqtida xabar", callback_data="pn:open")
    kb.button(text="🔊 Kolonka eslatma", callback_data="ys:open")
    kb.adjust(2, 1, 2)
    return kb.as_markup()


async def prayer_text(uid: int, which: str) -> str:
    r = user_region(uid)
    d = today() + timedelta(days=1 if which == "n" else 0)
    rec = await sources.get_prayer(r, d)
    return texts.prayer_block(r, d, rec, jobs.now() if which == "t" else None)


@pm.message(F.text == B_PRAYER)
@pm.message(Command("namoz"))
async def prayer(m: Message):
    db.upsert_user(m.from_user.id, m.from_user.full_name)
    await m.answer(await prayer_text(m.from_user.id, "t"), reply_markup=prayer_kb("t"))


@router.callback_query(F.data.in_({"pr:t", "pr:n"}))
async def prayer_switch(c: CallbackQuery):
    which = c.data[-1]
    try:
        await c.message.edit_text(await prayer_text(c.from_user.id, which), reply_markup=prayer_kb(which))
    except Exception:
        pass
    await c.answer()


@router.callback_query(F.data.startswith("pr:img:"))
async def prayer_image(c: CallbackQuery):
    await c.answer("Rasm tayyorlanmoqda…")
    which = c.data.rsplit(":", 1)[1]
    r = user_region(c.from_user.id)
    d = today() + timedelta(days=1 if which == "n" else 0)
    data = await jobs.collect(r, d)
    img = await bot_image(r, d, data)
    if not img:
        return await c.message.answer("⚠️ Bu kun uchun vaqtlar topilmadi.")
    await c.message.answer_photo(BufferedInputFile(img, f"namoz_{d}.jpg"),
                                 caption=f"🕌 {region_name(r)} — {texts.dstr(d)}")


# =================== Ob-havo va kurs ===================
async def _guarded(m: Message, name: str, coro):
    """Tugma xatoga uchrasa — foydalanuvchiga xabar, adminlarga sababi (jim qolmaydi)."""
    try:
        await asyncio.wait_for(coro, timeout=90)
    except Exception as e:
        log.exception("%s tugmasi (%s): %s", name, m.from_user.id, e)
        err = f"{type(e).__name__}: {e}"[:300]
        try:
            await m.answer(f"⚠️ {name} hozircha chiqmadi. Birozdan keyin qayta urinib ko'ring.")
        except Exception:
            pass
        if m.from_user.id not in ADMIN_IDS:
            await jobs.notify_admins(m.bot, f"❌ «{name}» tugmasi xatosi\n"
                                            f"👤 {html.escape(m.from_user.full_name)} (<code>{m.from_user.id}</code>)\n"
                                            f"<code>{html.escape(err)}</code>")


@pm.message(F.text == B_WEATHER)
@pm.message(Command("obhavo"))
async def weather(m: Message):
    await _guarded(m, "Ob-havo", _weather(m))


async def _weather(m: Message):
    r = user_region(m.from_user.id)
    try:
        w = await sources.get_weather(r)
    except Exception:
        w = None
    t = today()
    txt = texts.weather_now(r, w, t) + "\n\n" + texts.weather_day(r, t + timedelta(days=1), w)
    # kechqurun (18:00 dan keyin) — ertangi kun rasmi, aks holda bugungi
    d = t + timedelta(days=1) if jobs.now().hour >= 18 else t
    img = None
    if w:
        img = await asyncio.to_thread(jobs.weather_bytes, r, d, {"w": w}, **jobs.bot_style())
    txt = jobs.with_promo(txt)
    if img and len(txt) <= 1000:
        await m.answer_photo(BufferedInputFile(img, "obhavo.jpg"), caption=txt)
    else:
        if img:
            await m.answer_photo(BufferedInputFile(img, "obhavo.jpg"))
        await m.answer(txt, disable_web_page_preview=True)


@pm.message(F.text == B_RATES)
@pm.message(Command("kurs"))
async def rates(m: Message):
    await _guarded(m, "Valyuta kursi", _rates(m))


async def _rates(m: Message):
    t = today()
    tom = t + timedelta(days=1)
    try:
        now_r, tom_r = await asyncio.wait_for(
            asyncio.gather(sources.get_rates(t), sources.get_rates(tom)), timeout=40)
    except Exception:
        return await m.answer("⚠️ Valyuta kursi hozircha olinmadi (Markaziy bank sayti javob bermayapti). "
                              "Birozdan keyin qayta urinib ko'ring.")
    if not now_r:
        return await m.answer("⚠️ Valyuta kursi hozircha olinmadi (Markaziy bank sayti javob bermayapti). "
                              "Birozdan keyin qayta urinib ko'ring.")
    msg = texts.rates_block(now_r, "Bugungi valyuta kursi")
    if tom_r and tom_r.get("USD", {}).get("date") == tom.strftime("%d.%m.%Y"):
        msg += "\n\n" + texts.rates_block(tom_r, "Ertangi valyuta kursi")
    else:
        msg += "\n\n<i>Ertangi kurs Markaziy bank tomonidan hali e'lon qilinmagan.</i>"
        tom_r = None
    # rasm: ertangi kurs e'lon qilingan bo'lsa — ertangi, aks holda bugungi
    rd, rr_ = (tom, tom_r) if tom_r else (t, now_r)
    img = await asyncio.to_thread(jobs.rates_bytes, DEFAULT_REGION, rd, rr_, **jobs.bot_style())
    msg = jobs.with_promo(msg)
    if img and len(msg) <= 1000:
        await m.answer_photo(BufferedInputFile(img, "kurs.jpg"), caption=msg)
    else:
        if img:
            await m.answer_photo(BufferedInputFile(img, "kurs.jpg"))
        await m.answer(msg, disable_web_page_preview=True)


# =================== Kunlik xabarlar jadvali ===================
ITEM_NAMES = {"namoz": "🕌 Namoz vaqtlari", "obhavo": "🌤 Ob-havo", "kurs": "💵 Valyuta kursi"}
TIME_WAIT: dict[int, tuple[str, str]] = {}  # foydalanuvchi -> (egasi, tur): aniq vaqt yozishini kutyapmiz


def _sched_row(own: str):
    return db.get_user(int(own[1:])) if own.startswith("u") else db.get_chat(int(own))


def sched_text(own: str) -> str:
    row = _sched_row(own)
    sch = db.get_schedule(row, "u" if own.startswith("u") else "c")
    who = "Sizga" if own.startswith("u") else f"<b>{html.escape(row['title'] or '')}</b> kanaliga"
    lines = [f"🔔 <b>Kunlik xabarlar</b>\n{who} har kuni belgilangan soatda yuboriladi:\n"]
    for item in db.ITEMS:
        t = sch[item]
        lines.append(f"{ITEM_NAMES[item]} — <b>{t or '❌ o‘chiq'}</b>"
                     + (f" <i>({jobs.item_hint(item, t)})</i>" if t else ""))
    lines.append("\nO'zgartirish uchun tanlang 👇")
    return "\n".join(lines)


def sched_kb(own: str):
    row = _sched_row(own)
    sch = db.get_schedule(row, "u" if own.startswith("u") else "c")
    kb = InlineKeyboardBuilder()
    for item in db.ITEMS:
        kb.button(text=f"{ITEM_NAMES[item]} · {sch[item] or '❌'}", callback_data=f"sc:{own}:{item}")
    if own.startswith("u"):
        if any(sch.values()):
            kb.button(text="🔕 Hammasini o'chirish", callback_data=f"sco:{own}")
        else:
            kb.button(text="🔔 Standart jadvalni yoqish", callback_data=f"scd:{own}")
    else:
        kb.button(text="◀️ Kanal sozlamalari", callback_data=f"ch:{own}")
    kb.adjust(1)
    return kb.as_markup()


def time_kb(own: str, item: str):
    kb = InlineKeyboardBuilder()
    for h in range(5, 24):
        kb.button(text=f"{h:02d}:00", callback_data=f"sct:{own}:{item}:{h:02d}00")
    kb.button(text="✍️ Boshqa vaqt", callback_data=f"scw:{own}:{item}")
    kb.button(text="❌ O'chirish", callback_data=f"sct:{own}:{item}:off")
    kb.button(text="◀️ Orqaga", callback_data=f"scb:{own}")
    kb.adjust(4, 4, 4, 4, 3, 2, 1)
    return kb.as_markup()


async def _sched_allowed(c: CallbackQuery, bot: Bot, own: str) -> bool:
    if own.startswith("u"):
        return int(own[1:]) == c.from_user.id
    cid = int(own)
    return bool(db.get_chat(cid)) and await is_chat_admin(bot, cid, c.from_user.id)


@pm.message(F.text.in_({B_NOTIFY, B_NOTIFY_OLD}))
@pm.message(Command("jadval"))
async def schedule_menu(m: Message):
    db.upsert_user(m.from_user.id, m.from_user.full_name)
    own = f"u{m.from_user.id}"
    await m.answer(sched_text(own), reply_markup=sched_kb(own))


@router.callback_query(F.data.regexp(r"^(sc|scb|sco|scd|sct|scw|chs):"))
async def schedule_cb(c: CallbackQuery, bot: Bot):
    parts = c.data.split(":")
    act, own = parts[0], parts[1]
    if not await _sched_allowed(c, bot, own):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    kind = "u" if own.startswith("u") else "c"
    owner = int(own[1:]) if kind == "u" else int(own)

    async def show(text=None, kb=None):
        try:
            await c.message.edit_text(text or sched_text(own), reply_markup=kb or sched_kb(own))
        except Exception:
            await c.message.answer(text or sched_text(own), reply_markup=kb or sched_kb(own))

    if act in ("scb", "chs"):
        await show()
    elif act == "sc":
        item = parts[2]
        await show(f"{ITEM_NAMES[item]} — qaysi soatda yuborilsin?\n"
                   "<i>Namoz: 12:00 dan oldin — bugungi, keyin — ertangi kun vaqtlari.\n"
                   "Ob-havo va kurs: 18:00 dan oldin — bugungi, keyin — ertangi.</i>", time_kb(own, item))
    elif act == "sct":
        item, val = parts[2], parts[3]
        t = "" if val == "off" else f"{val[:2]}:{val[2:]}"
        db.set_schedule(kind, owner, item, t)
        await c.answer(f"{ITEM_NAMES[item]}: {t or 'o‘chirildi'}")
        return await show()
    elif act == "scw":
        TIME_WAIT[c.from_user.id] = (own, parts[2])
        await c.message.answer(f"✍️ {ITEM_NAMES[parts[2]]} uchun vaqtni yozing, masalan <code>07:30</code>\n"
                               "Bekor qilish: /start")
    elif act == "sco":
        for item in db.ITEMS:
            db.set_schedule(kind, owner, item, "")
        await c.answer("Barcha kunlik xabarlar o'chirildi")
        return await show()
    elif act == "scd":
        for item in db.ITEMS:
            db.set_schedule(kind, owner, item, (db.USER_DEFAULTS if kind == "u" else db.CHAT_DEFAULTS)[item])
        await c.answer("Standart jadval yoqildi")
        return await show()
    await c.answer()


@pm.message(F.func(lambda m: m.from_user.id in TIME_WAIT and not (m.text or "").startswith("/")))
async def schedule_time_typed(m: Message):
    own, item = TIME_WAIT[m.from_user.id]
    mm = re.fullmatch(r"\s*(\d{1,2})[:.\s](\d{2})\s*", m.text or "")
    if not mm or int(mm.group(1)) > 23 or int(mm.group(2)) > 59:
        return await m.answer("Vaqtni <code>SS:DD</code> ko'rinishida yozing, masalan <code>07:30</code>. "
                              "Bekor qilish: /start")
    TIME_WAIT.pop(m.from_user.id, None)
    t = f"{int(mm.group(1)):02d}:{mm.group(2)}"
    kind = "u" if own.startswith("u") else "c"
    db.set_schedule(kind, int(own[1:]) if kind == "u" else int(own), item, t)
    await m.answer(f"✅ {ITEM_NAMES[item]}: <b>{t}</b>")
    await m.answer(sched_text(own), reply_markup=sched_kb(own))


# =================== Kanalga ulash ===================
@pm.message(F.text == B_CHANNEL)
@pm.message(Command("kanal"))
async def channel_info(m: Message, bot: Bot):
    me = await bot.get_me()
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Kanalga qo'shish",
              url=f"https://t.me/{me.username}?startchannel&admin=post_messages")
    kb.button(text="➕ Guruhga qo'shish",
              url=f"https://t.me/{me.username}?startgroup&admin=post_messages")
    chats = db.active_chats() if m.from_user.id in ADMIN_IDS else db.chats_of(m.from_user.id)
    for c in chats:
        kb.button(text=f"⚙️ {c['title']} — {region_name(c['region'])}", callback_data=f"ch:{c['id']}")
    kb.adjust(1)
    await m.answer(
        "📢 <b>Kanalingizga har kuni avtomatik post</b>\n\n"
        "Botni kanalingizga <b>admin</b> qilib qo'shing (faqat «Xabar joylash» huquqi kifoya). "
        "Shundan keyin har kuni soat 21:00 da kanalingizga ertangi namoz vaqtlari rasmi chiqadi. "
        "Kanal sozlamalarida (⚙️) ob-havo va dollar kursini ham yoqib, har birining soatini tanlashingiz mumkin.\n\n"
        "Rasmda kanalingiz nomi va @username avtomatik yoziladi.",
        reply_markup=kb.as_markup(),
    )


async def is_chat_admin(bot: Bot, chat_id: int, uid: int) -> bool:
    if uid in ADMIN_IDS:
        return True
    try:
        mem = await bot.get_chat_member(chat_id, uid)
        return mem.status in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR)
    except Exception:
        return False


def chat_kb(cid: int):
    kb = InlineKeyboardBuilder()
    if MULTI:
        kb.button(text="📍 Hududni o'zgartirish", callback_data=f"chr:{cid}")
    kb.button(text="🎨 Rasm rangi", callback_data=f"cth:{cid}")
    kb.button(text="👁 Ko'rinishni ko'rish", callback_data=f"cpv:{cid}")
    kb.button(text="📣 Reklama matni", callback_data=f"cad:{cid}")
    kb.button(text="📞 Bog'lanish", callback_data=f"cac:{cid}")
    kb.button(text="🖼 Reklama rasmi", callback_data=f"cai:{cid}")
    kb.button(text="🗑 Reklamani tozalash", callback_data=f"cax:{cid}")
    kb.button(text="🕘 Kunlik xabarlar jadvali", callback_data=f"chs:{cid}")
    kb.button(text="📤 Hozir kanalga sinov post", callback_data=f"cht:{cid}")
    kb.adjust(2, 2, 2, 1, 1, 1)
    return kb.as_markup()


def chat_summary(ch) -> str:
    th = THEMES.get(ch["theme"] or DEFAULT_THEME, THEMES[DEFAULT_THEME])["title"]
    contact = ch["ad_contact"] if ch["ad_contact"] is not None else AD_CONTACT
    ad = "rasm" if ch["ad_file"] else (ch["ad_text"] or "«Reklamangiz uchun joy»")
    sch = db.get_schedule(ch, "c")
    daily = " · ".join(f"{n} {sch[k] or '❌'}" for k, n in (("namoz", "🕌"), ("obhavo", "🌤"), ("kurs", "💵")))
    return (f"⚙️ <b>{ch['title']}</b>\n"
            f"🕘 Har kuni: {daily}\n"
            f"🎨 Rang: {th}\n📣 Reklama: {ad}\n📞 Bog'lanish: {contact or '—'}")


@router.callback_query(F.data.startswith("ch:"))
async def chat_settings(c: CallbackQuery, bot: Bot):
    cid = int(c.data[3:])
    ch = db.get_chat(cid)
    if not ch or not await is_chat_admin(bot, cid, c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await c.message.answer(chat_summary(ch), reply_markup=chat_kb(cid))
    await c.answer()


@router.callback_query(F.data.startswith("chr:"))
async def chat_region_menu(c: CallbackQuery, bot: Bot):
    cid = int(c.data[4:])
    if not await is_chat_admin(bot, cid, c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await c.message.answer("📍 Kanal uchun hududni tanlang:", reply_markup=region_kb(f"creg:{cid}"))
    await c.answer()


@router.callback_query(F.data.startswith("creg:"))
async def chat_region_set(c: CallbackQuery, bot: Bot):
    _, cid, key = c.data.split(":")
    cid = int(cid)
    if key not in REGIONS or not await is_chat_admin(bot, cid, c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    db.set_chat(cid, region=key)
    ch = db.get_chat(cid)
    await c.message.edit_text(f"✅ <b>{ch['title']}</b> uchun hudud: <b>{region_name(key)}</b>",
                              reply_markup=chat_kb(cid))
    await c.answer()


@router.callback_query(F.data.startswith("cht:"))
async def chat_test(c: CallbackQuery, bot: Bot):
    cid = int(c.data[4:])
    if not await is_chat_admin(bot, cid, c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await c.answer("Yuborilmoqda…")
    _, n = await jobs.evening(bot, only_chat=cid)
    await c.message.answer("✅ Kanalga sinov post yuborildi." if n else
                           "⚠️ Yuborib bo'lmadi. Bot kanalda admin ekanini va «Xabar joylash» huquqi borligini tekshiring.")


@router.my_chat_member()
async def on_my_member(ev: ChatMemberUpdated, bot: Bot):
    chat = ev.chat
    if chat.type == ChatType.PRIVATE:
        if ev.new_chat_member.status == ChatMemberStatus.KICKED:
            db.set_user(chat.id, active=0)
        return
    st = ev.new_chat_member.status
    if st == ChatMemberStatus.ADMINISTRATOR:
        existing = db.get_chat(chat.id)
        region = existing["region"] if existing and existing["region"] in REGIONS else user_region(ev.from_user.id)
        db.upsert_chat(chat.id, chat.title or "", chat.username, region, ev.from_user.id)
        try:
            await bot.send_message(
                ev.from_user.id,
                f"✅ Bot <b>{chat.title}</b> ga ulandi.\n"
                "Har kuni soat 21:00 da ertangi namoz vaqtlari rasmi chiqadi "
                "(soatni va boshqa xabarlarni «🕘 Kunlik xabarlar jadvali»da o'zgartirasiz).\n"
                f"📍 Hudud: <b>{region_name(region)}</b>."
                + (" O'zgartirish uchun tanlang:" if MULTI else "\nSinab ko'rish uchun 👇"),
                reply_markup=region_kb(f"creg:{chat.id}") if MULTI else chat_kb(chat.id),
            )
        except Exception:
            pass  # admin botga hali /start bosmagan bo'lishi mumkin
    elif st in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
        db.set_chat(chat.id, active=0)
    elif chat.type == ChatType.CHANNEL:
        # kanalda admin huquqi olib tashlansa, post joylay olmaydi
        db.set_chat(chat.id, active=0)


# =================== Kanal rasmi: rang va reklama ===================
PENDING: dict[int, tuple[str, int]] = {}  # foydalanuvchi -> (nima kutilyapti, kanal id)


async def _guard(c: CallbackQuery, bot: Bot) -> int | None:
    cid = int(c.data.split(":", 2)[1])
    if not db.get_chat(cid) or not await is_chat_admin(bot, cid, c.from_user.id):
        await c.answer("Ruxsat yo'q", show_alert=True)
        return None
    return cid


async def send_preview(bot: Bot, uid: int, cid: int):
    ch = db.get_chat(cid)
    d = today() + timedelta(days=1)
    data = await jobs.collect(ch["region"], d)
    items = await jobs.album(ch["region"], d, data, await jobs.chat_style(bot, ch), **jobs.chat_flags(ch))
    if not items:
        return await bot.send_message(uid, "⚠️ Ertangi namoz vaqtlari topilmadi — rasm yasab bo'lmadi.")
    await jobs.send_items(bot, uid, items, "👁 Kanalga har kuni shunday chiqadi.")
    await bot.send_message(uid, chat_summary(ch), reply_markup=chat_kb(cid))


@router.callback_query(F.data.startswith("cth:"))
async def theme_menu(c: CallbackQuery, bot: Bot):
    cid = await _guard(c, bot)
    if cid is None:
        return
    kb = InlineKeyboardBuilder()
    for k, v in THEMES.items():
        kb.button(text=v["title"], callback_data=f"cst:{cid}:{k}")
    kb.adjust(2)
    await c.message.answer("🎨 Rasm rangini tanlang:", reply_markup=kb.as_markup())
    await c.answer()


@router.callback_query(F.data.startswith("cst:"))
async def theme_set(c: CallbackQuery, bot: Bot):
    cid = await _guard(c, bot)
    if cid is None:
        return
    key = c.data.split(":")[2]
    if key not in THEMES:
        return await c.answer()
    db.set_chat(cid, theme=key)
    await c.answer(f"Rang: {THEMES[key]['title']}")
    await send_preview(bot, c.from_user.id, cid)


@router.callback_query(F.data.startswith("cpv:"))
async def preview(c: CallbackQuery, bot: Bot):
    cid = await _guard(c, bot)
    if cid is None:
        return
    await c.answer("Rasm tayyorlanmoqda…")
    await send_preview(bot, c.from_user.id, cid)


_ASK = {
    "cad": ("ad_text", "📣 Reklama joyiga yoziladigan matnni yuboring (qisqa, 1 qator).\n"
                       "Masalan: <i>GTA Avtomoyka — 20% chegirma</i>"),
    "cac": ("ad_contact", "📞 Bog'lanish uchun yozuvni yuboring.\nMasalan: <i>@NamGroup</i> yoki <i>+998 90 123 45 67</i>\n"
                          "Umuman ko'rsatmaslik uchun <b>-</b> yuboring."),
    "cai": ("ad_file", "🖼 Reklama rasmini yuboring (gorizontal, taxminan 4:1 nisbatda yaxshi chiqadi)."),
    "clg": ("logo_file", "🏷 Logotipingizni yuboring.\nEng yaxshisi — shaffof fonli <b>PNG</b>ni <b>fayl</b> qilib yuboring "
                         "(oddiy rasm qilib yuborilsa, Telegram shaffoflikni yo'qotadi)."),
}


@router.callback_query(F.data.regexp(r"^(cad|cac|cai|clg):"))
async def ask_input(c: CallbackQuery, bot: Bot):
    cid = await _guard(c, bot)
    if cid is None:
        return
    kind = c.data.split(":")[0]
    PENDING[c.from_user.id] = (_ASK[kind][0], cid)
    await c.message.answer(_ASK[kind][1] + "\n\nBekor qilish: /start")
    await c.answer()


@router.callback_query(F.data.startswith("clx:"))
async def logo_clear(c: CallbackQuery, bot: Bot):
    cid = await _guard(c, bot)
    if cid is None:
        return
    db.set_chat(cid, logo_file=None)
    await c.answer("Logotip olib tashlandi")
    await send_preview(bot, c.from_user.id, cid)


@router.callback_query(F.data.regexp(r"^(ctw|ctr):"))
async def toggle_extra(c: CallbackQuery, bot: Bot):
    cid = await _guard(c, bot)
    if cid is None:
        return
    field = "send_weather" if c.data.startswith("ctw") else "send_rates"
    ch = db.get_chat(cid)
    new = 0 if ch[field] else 1
    db.set_chat(cid, **{field: new})
    name = "Ob-havo" if field == "send_weather" else "Dollar kursi"
    await c.answer(f"{name} rasmi {'yoqildi' if new else 'o‘chirildi'}")
    ch = db.get_chat(cid)
    try:
        await c.message.edit_text(chat_summary(ch), reply_markup=chat_kb(cid))
    except Exception:
        await c.message.answer(chat_summary(ch), reply_markup=chat_kb(cid))


@router.callback_query(F.data.startswith("cax:"))
async def ad_clear(c: CallbackQuery, bot: Bot):
    cid = await _guard(c, bot)
    if cid is None:
        return
    db.set_chat(cid, ad_text=None, ad_contact=None, ad_file=None)
    await c.answer("Reklama tozalandi")
    await send_preview(bot, c.from_user.id, cid)


@pm.message(F.func(lambda m: m.from_user.id in PENDING and not (m.text or "").startswith("/")))
async def receive_input(m: Message, bot: Bot):
    field, cid = PENDING[m.from_user.id]
    if field in ("ad_file", "logo_file"):
        if m.photo:
            fid = m.photo[-1].file_id
        elif m.document and (m.document.mime_type or "").startswith("image/"):
            fid = m.document.file_id
        else:
            return await m.answer("Iltimos, rasm yuboring (PNG/JPG). Bekor qilish: /start")
        db.set_chat(cid, **{field: fid})
    else:
        txt = (m.text or "").strip()
        if not txt:
            return await m.answer("Matn yuboring. Bekor qilish: /start")
        if len(txt) > 60:
            return await m.answer(f"Juda uzun ({len(txt)} belgi). 60 belgigacha yozing.")
        db.set_chat(cid, **{field: "" if txt == "-" else txt})
    PENDING.pop(m.from_user.id, None)
    await m.answer("✅ Saqlandi.")
    await send_preview(bot, m.from_user.id, cid)


# =================== Admin buyruqlari ===================
admin = Router()
admin.message.filter(F.from_user.id.in_(ADMIN_IDS), F.chat.type == ChatType.PRIVATE)
router.include_router(admin)


@admin.message(Command("stat", "statistika"))
async def a_stats(m: Message, bot: Bot):
    await m.answer(await statistika.report(bot))


@admin.message(Command("vaqt"))
async def a_set_time(m: Message, command: CommandObject):
    """/vaqt namangan 2026-10-07 04:58 06:16 12:35 16:01 17:50 19:04"""
    parts = (command.args or "").split()
    try:
        region, ds, *ts = parts
        assert region in REGIONS and len(ts) == 6
        d = date.fromisoformat(ds)
        times = {k: sources._norm_time(v) for k, v in zip(PRAYER_KEYS, ts)}
        assert sources.valid_times(times)
    except Exception:
        return await m.answer("Format: <code>/vaqt namangan 2026-10-07 04:58 06:16 12:35 16:01 17:50 19:04</code>\n"
                              "Vaqtlar tartib bilan: bomdod, quyosh, peshin, asr, shom, xufton.\n"
                              f"Hududlar: {', '.join(REGIONS)}")
    old = db.load_prayer(region, d.isoformat()) or {}
    db.save_prayer(region, d.isoformat(), {"times": times, "hijri": old.get("hijri", "")}, "manual")
    await m.answer("✅ Saqlandi (qo'lda kiritilgan vaqt avtomatik vaqtdan ustun turadi).\n\n"
                   + texts.prayer_block(region, d, db.load_prayer(region, d.isoformat())))


@admin.message(Command("tekshir"))
async def a_check(m: Message, command: CommandObject):
    """/tekshir namangan [2026-10-07]"""
    parts = (command.args or "namangan").split()
    region = parts[0] if parts[0] in REGIONS else DEFAULT_REGION
    d = date.fromisoformat(parts[1]) if len(parts) > 1 else today() + timedelta(days=1)
    rec = await sources.get_prayer(region, d)
    src = (rec or {}).get("source", "—")
    await m.answer(texts.prayer_block(region, d, rec) + f"\n\nManba: <code>{src}</code>")


@admin.message(Command("sinov"))
async def a_test(m: Message, bot: Bot):
    """21:00 dagi xabarni (3 ta rasm) faqat adminning o'ziga yuboradi."""
    n, _ = await jobs.evening(bot, only_user=m.from_user.id)
    if not n:
        await m.answer("⚠️ Yuborib bo'lmadi — loglarni tekshiring.")


@admin.message(Command("hozir_yubor"))
async def a_send_now(m: Message, bot: Bot):
    await m.answer("⏳ Hammaga yuborilmoqda…")
    u, c = await jobs.evening(bot)
    db.kv_set("last_sent", today().isoformat())
    await m.answer(f"✅ {u} foydalanuvchi, {c} kanal.")


@admin.message(Command("xabar"))
async def a_broadcast(m: Message, bot: Bot):
    """Biror xabarga javob (reply) qilib /xabar yozing — hammaga nusxa yuboriladi."""
    src = m.reply_to_message
    if not src:
        return await m.answer("Yubormoqchi bo'lgan xabarga <b>javob (reply)</b> qilib /xabar yozing.")
    ok = 0
    for uid in db.all_active_users():
        r = await jobs._safe(lambda uid=uid: bot.copy_message(uid, m.chat.id, src.message_id),
                             on_forbidden=lambda uid=uid: db.set_user(uid, active=0))
        ok += bool(r)
        await asyncio.sleep(0.04)
    await m.answer(f"✅ {ok} kishiga yuborildi.")


@admin.message(Command("oylik"))
async def a_month(m: Message, command: CommandObject):
    """/oylik 2026-11  + keyingi qatorlarda jadval (islom.uz dan nusxa olsa ham bo'ladi)."""
    args = (command.args or "").strip()
    first, _, body = args.partition("\n")
    mt = re.match(r"(\d{4})-(\d{1,2})$", first.strip())
    if not mt or not body.strip():
        return await m.answer(
            "Format (bitta xabarda):\n<code>/oylik 2026-11\n"
            "1 bomdod quyosh peshin asr shom xufton\n2 ...\n...</code>\n\n"
            "Har qatorda: kun, bomdod, quyosh, peshin, asr, shom, xufton.\n"
            "islom.uz jadvalidan to'g'ridan-to'g'ri nusxa olsangiz ham bo'ladi "
            "(ishroq va tahajjud ustunlari o'zi tashlab yuboriladi)."
        )
    y, mo = int(mt.group(1)), int(mt.group(2))
    days, errs = prayer_table.parse_text(body, y, mo)
    if not days:
        return await m.answer("⚠️ Birorta ham to'g'ri qator topilmadi.\n" + "\n".join(errs[:10]))
    n = prayer_table.save_month(DEFAULT_REGION, y, mo, days, "manual")
    total = calendar.monthrange(y, mo)[1]
    missing = [str(d) for d in range(1, total + 1) if d not in days]
    msg = f"✅ {region_name(DEFAULT_REGION)}: {y}-{mo:02d} uchun {n} kun saqlandi."
    if missing:
        msg += f"\n⚠️ Kiritilmagan kunlar: {', '.join(missing)}"
    if errs:
        msg += "\n⚠️ Xatolar:\n" + "\n".join(errs[:10])
    d1 = min(days)
    msg += "\n\nTekshirish uchun birinchi kun:\n" + texts.prayer_block(
        DEFAULT_REGION, date(y, mo, d1), db.apply_fixed({"times": days[d1], "hijri": ""}))
    await m.answer(msg)


def admin_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="🎨 Bot rasmi rangi", callback_data="adm:theme")
    kb.button(text="👁 Bot rasmini ko'rish", callback_data="adm:pv")
    kb.button(text="📢 Barcha kanallar", callback_data="adm:chats")
    kb.button(text="📊 Statistika", callback_data="adm:stat")
    kb.button(text="📣 Bot reklamasi", callback_data="adm:promo")
    kb.button(text="🔊 Yandex kolonka", callback_data="adm:ys")
    kb.adjust(2)
    return kb.as_markup()


@admin.message(F.text == B_ADMIN)
async def a_panel(m: Message):
    await m.answer(
        f"⚙️ <b>Admin panel</b>\n🎨 Bot rasmi rangi: {THEMES[bot_theme()]['title']}\n\n"
        "Bu rang botdagi «🖼 Rasm ko'rinishida» tugmasi va /sinov rasmlariga qo'llanadi. "
        "Kanallar rangini «📢 Barcha kanallar» orqali alohida o'zgartirasiz.\n\n"
        "Buyruqlar ro'yxati: /admin",
        reply_markup=admin_kb(),
    )


@router.callback_query(F.data.startswith("adm:"))
async def a_panel_cb(c: CallbackQuery, bot: Bot):
    if c.from_user.id not in ADMIN_IDS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    act = c.data.split(":")[1]
    if act == "theme":
        kb = InlineKeyboardBuilder()
        for k, v in THEMES.items():
            mark = " ✅" if k == bot_theme() else ""
            kb.button(text=v["title"] + mark, callback_data=f"abt:{k}")
        kb.adjust(2)
        await c.message.answer("🎨 Bot rasmlari uchun rang tanlang:", reply_markup=kb.as_markup())
    elif act == "pv":
        await c.answer("Rasm tayyorlanmoqda…")
        return await _bot_preview(c.from_user.id, bot)
    elif act == "chats":
        chats = db.active_chats()
        if not chats:
            await c.message.answer("Hozircha bot hech qaysi kanalga ulanmagan.")
        else:
            kb = InlineKeyboardBuilder()
            for ch in chats:
                th = THEMES.get(ch["theme"] or DEFAULT_THEME, THEMES[DEFAULT_THEME])["title"]
                kb.button(text=f"⚙️ {ch['title']} · {th}", callback_data=f"ch:{ch['id']}")
            kb.adjust(1)
            await c.message.answer(f"📢 Ulangan kanal/guruhlar: {len(chats)}", reply_markup=kb.as_markup())
    elif act == "promo":
        await c.message.answer(
            "📣 <b>Ob-havo va kurs xabarlari ostidagi reklama</b>\n\nHozir shunday chiqadi:\n\n"
            f"{jobs.promo_block()}\n\n"
            "O'zgartirish: <code>/reklama yangi matn</code>\n"
            "Reklama matnini olib tashlash (faqat bot manzili qoladi): <code>/reklama -</code>\n"
            "Boshlang'ich matnga qaytarish: <code>/reklama standart</code>", disable_web_page_preview=True)
    elif act == "news":  # eski tugma
        await c.message.answer(MOVED)
    elif act == "ys":
        from yandex import kolonka
        await c.answer()
        return await kolonka.show_panel(bot, c.from_user.id)
    elif act == "stat":
        await c.answer("Hisoblanmoqda…")
        return await c.message.answer(await statistika.report(bot))
    await c.answer()


async def _bot_preview(uid: int, bot: Bot):
    r = user_region(uid)
    d = today() + timedelta(days=1)
    data = await jobs.collect(r, d)
    img = await bot_image(r, d, data)
    if not img:
        return await bot.send_message(uid, "⚠️ Ertangi vaqtlar topilmadi — rasm yasab bo'lmadi.")
    await bot.send_photo(uid, BufferedInputFile(img, "bot_rasmi.jpg"),
                         caption=f"👁 Botdagi rasm shunday chiqadi. Rang: {THEMES[bot_theme()]['title']}",
                         reply_markup=admin_kb())


@router.callback_query(F.data.startswith("abt:"))
async def a_set_bot_theme(c: CallbackQuery, bot: Bot):
    if c.from_user.id not in ADMIN_IDS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    key = c.data.split(":")[1]
    if key not in THEMES:
        return await c.answer()
    db.kv_set("bot_theme", key)
    await c.answer(f"Rang: {THEMES[key]['title']}")
    await _bot_preview(c.from_user.id, bot)


# =================== Yangilik rasmi, sayt kuzatuvi, FB/IG — @Hayol_bot'ga ko'chirildi ===================
MOVED = ("📰 Yangilik rasmi, namanganliklar.uz kuzatuvi va Facebook/Instagram'ga joylash endi "
         "<b>@Hayol_bot</b>'da: «📰 Namanganliklar rejimi» ni tanlab, rasm yoki videoni o'sha botga yuboring.")


@admin.message(F.photo | F.video | (F.document & F.document.mime_type.startswith("image/")))
async def moved_media(m: Message):
    await m.answer(MOVED)



@admin.message(Command("reklama"))
async def a_promo(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if not arg:
        return await m.answer(f"Hozirgi reklama:\n\n{jobs.promo_block()}\n\n"
                              "O'zgartirish: <code>/reklama yangi matn</code>", disable_web_page_preview=True)
    if arg.lower() == "standart":
        db.kv_set("promo_text", jobs.PROMO_DEFAULT)
    else:
        if len(arg) > 300:
            return await m.answer(f"Juda uzun ({len(arg)} belgi). 300 belgigacha yozing.")
        db.kv_set("promo_text", "" if arg == "-" else arg)
    await m.answer(f"✅ Saqlandi. Endi shunday chiqadi:\n\n{jobs.promo_block()}", disable_web_page_preview=True)


@admin.message(Command("kurs_tekshir"))
async def a_rates_diag(m: Message):
    await m.answer("⏳ Tekshirilmoqda…")
    await m.answer(await sources.diagnose_rates())


@admin.message(Command("admin"))
async def a_help(m: Message):
    await m.answer(
        "<b>Admin buyruqlari</b>\n"
        "⚙️ Admin panel — menyudagi tugma (rang, kanallar, statistika)\n"
        "📰 Yangilik rasmi, sayt kuzatuvi, FB/IG — endi @Hayol_bot'da\n"
        "/kolonka — 🔊 Yandex Stansiya: namoz vaqtida kolonka aytadi (hamma foydalanuvchilar uchun, QR bilan ulanadi)\n"
        "/kolonka_tekshir — Yandex ulanishini batafsil tekshirish\n"
        "/kolonka_stat — nechta foydalanuvchi kolonka ulagan\n"
        "/kolonka_cookie — QR ishlamasa, cookie bilan ulash (zaxira)\n"
        "/eslatma_stat — namoz vaqtida xabar oluvchilar soni\n"
        "/reklama matn — ob-havo va kurs ostidagi @Aqilli_AI_Bot reklamasini o'zgartirish\n"
        "/kurs_tekshir — kurs manbalari (cbu.uz, nbu.uz) ishlayaptimi\n"
        "/stat yoki /statistika — umumiy statistika (foydalanuvchilar, faollik, xizmatlar, majburiy obuna holati)\n"
        "/tekshir namangan 2026-10-07 — vaqt va manbasini ko'rish\n"
        "/oylik 2026-11 + jadval — yangi oy vaqtlarini kiritish\n"
        "/vaqt namangan 2026-10-07 04:58 06:16 12:35 16:01 17:50 19:04 — vaqtni qo'lda kiritish\n"
        "/sinov — kechki xabar va rasmni o'zingizga yuborish\n"
        "/hozir_yubor — kechki yuborishni hozir hammaga ishga tushirish\n"
        "/xabar — (reply qilib) hammaga reklama/e'lon"
    )
