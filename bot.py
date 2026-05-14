"""Beauty Master Bot — универсальный бот-секретарь для бьюти-мастера.

Демо-режим: первый мастер, прошедший /admin onboarding, становится «единственным».
Все остальные пользователи бота — клиенты, которые могут записываться.

ENV:
  TELEGRAM_TOKEN  — токен от @BotFather
  GROQ_API_KEY    — Groq для AI-парсинга свободного текста
  GROQ_MODEL      — llama-3.3-70b-versatile (default)
  ADMIN_PASSWORD  — пароль для входа в админку (default 'demo2026')
  MODE            — 'webhook' (Railway) или 'polling' (default)
  WEBHOOK_URL     — публичный URL Railway
  PORT            — Railway задаёт автоматически
  DB_PATH         — путь к SQLite (default 'beauty.db')
"""
from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any


def _load_env_file() -> None:
    path = Path(__file__).parent / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip().strip("'\"")
        if k and k not in os.environ:
            os.environ[k] = v


_load_env_file()

import pytz
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import db
from ai import parse_booking_request
from booking import (
    add_minutes,
    chunk,
    fmt_date_ru,
    get_free_slots,
    parse_date,
    parse_time,
    time_to_str,
    weekday_ru,
    weekday_ru_full,
)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", level=logging.INFO
)
logger = logging.getLogger("beauty-bot")

MSK = pytz.timezone("Europe/Moscow")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "demo2026")

# ConversationHandler states
(
    ADMIN_PW,
    ADMIN_NAME,
    ADMIN_BUSINESS,
    ADMIN_DONE,
) = range(4)

# Add service flow
SVC_NAME, SVC_DURATION, SVC_PRICE = 100, 101, 102

# Schedule flow
SCH_DAY, SCH_TIME = 200, 201

# Booking flow (state per user-data)
BOOK_PICK_SERVICE = 300
BOOK_PICK_DAY = 301
BOOK_PICK_TIME = 302
BOOK_CONFIRM = 303
BOOK_FREE = 304  # свободный текст

# ──────────────────────── helpers ────────────────────────


def is_admin(chat_id: int, master: dict | None) -> bool:
    return master is not None and master.get("chat_id") == chat_id


def fmt_money(rub: int) -> str:
    s = f"{rub:,}".replace(",", " ")
    return f"{s}₽"


async def show_main_menu_client(update: Update, master: dict) -> None:
    biz = master.get("business_name") or master.get("name") or "мастер"
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📅 Записаться", callback_data="m_book")],
            [InlineKeyboardButton("📋 Мои записи", callback_data="m_my")],
            [InlineKeyboardButton("💅 Услуги и цены", callback_data="m_services")],
            [InlineKeyboardButton("📍 Контакты", callback_data="m_info")],
        ]
    )
    msg = (
        f"Привет! 👋\n\n"
        f"Это бот-секретарь у мастера <b>{biz}</b>.\n"
        f"Можешь записаться, посмотреть свои записи или цены.\n\n"
        f"💡 Можно писать свободно: «<i>хочу маникюр в субботу в 14</i>» — пойму."
    )
    target = update.effective_message
    await target.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=kb)


async def show_admin_menu(update: Update, master: dict) -> None:
    today_iso = date.today().isoformat()
    bookings_today = await db.bookings_for_day(master["chat_id"], today_iso)
    cnt_today = len([b for b in bookings_today if b["status"] != "cancelled"])
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📅 Сегодня", callback_data="a_today"),
                InlineKeyboardButton("🗓 Завтра", callback_data="a_tomorrow"),
            ],
            [
                InlineKeyboardButton("💅 Услуги", callback_data="a_services"),
                InlineKeyboardButton("⏰ Расписание", callback_data="a_schedule"),
            ],
            [
                InlineKeyboardButton("🏖 Выходной", callback_data="a_blockday"),
                InlineKeyboardButton("👥 Клиенты", callback_data="a_clients"),
            ],
            [InlineKeyboardButton("📢 Рассылка", callback_data="a_broadcast")],
        ]
    )
    await update.effective_message.reply_text(
        f"🛠 <b>Админ-панель</b>\n\n"
        f"На сегодня: <b>{cnt_today}</b> записей\n\n"
        f"Выбери действие:",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


# ──────────────────────── /start ────────────────────────


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    user = update.effective_user
    master = await db.get_master_for_demo()

    if not master:
        # ещё нет мастера — это первый запуск или ожидаем onboarding
        if await db.get_master(chat_id):
            await update.message.reply_text(
                "Привет! Похоже, ты ещё не закончил настройку.\n"
                "Введи /admin и пароль, чтобы продолжить."
            )
        else:
            await update.message.reply_text(
                "👋 Привет! Этот бот пока не настроен.\n\n"
                "Если ты мастер и хочешь настроить бота — введи /admin"
            )
        return

    if is_admin(chat_id, master):
        await show_admin_menu(update, master)
        return

    # клиент
    await db.upsert_client(
        chat_id,
        master_chat_id=master["chat_id"],
        name=(user.full_name or "").strip() or None,
        username=user.username,
    )
    await show_main_menu_client(update, master)


# ──────────────────────── /admin onboarding ────────────────────────


async def cmd_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id
    master = await db.get_master(chat_id)
    if master and master.get("onboarded"):
        await show_admin_menu(update, master)
        return ConversationHandler.END

    # вход в админку
    await update.message.reply_text(
        "🔐 Введи админ-пароль (по умолчанию `demo2026`):", parse_mode=ParseMode.MARKDOWN
    )
    return ADMIN_PW


async def on_admin_pw(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if (update.message.text or "").strip() != ADMIN_PASSWORD:
        await update.message.reply_text("Неверный пароль. Попробуй ещё раз или /cancel:")
        return ADMIN_PW
    await update.message.reply_text(
        "✅ Привет, мастер!\n\n"
        "Давай настроим бота за 2 минуты.\n\n"
        "Как тебя зовут? (имя, как клиенты будут видеть)"
    )
    return ADMIN_NAME


async def on_admin_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    name = (update.message.text or "").strip()
    if not name:
        return ADMIN_NAME
    ctx.user_data["m_name"] = name
    await update.message.reply_text(
        f"Приятно, <b>{name}</b>!\n\n"
        "Как называется твой кабинет/студия? (например «Студия Анны» или «Маникюр у Кати»)",
        parse_mode=ParseMode.HTML,
    )
    return ADMIN_BUSINESS


async def on_admin_business(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    biz = (update.message.text or "").strip()
    if not biz:
        return ADMIN_BUSINESS
    chat_id = update.effective_chat.id
    await db.upsert_master(
        chat_id,
        name=ctx.user_data["m_name"],
        business_name=biz,
        onboarded=1,
    )
    # дефолтное расписание: пн-сб 10:00-20:00
    for wd in range(0, 6):
        await db.set_schedule(chat_id, wd, "10:00", "20:00")
    await db.set_schedule(chat_id, 6, None, None)  # вс — выходной

    # для красивого демо: если услуг нет — предложим добавить шаблонные
    existing_services = await db.get_services(chat_id)
    if not existing_services:
        # добавим базовые услуги (можно потом редактировать)
        await db.add_service(chat_id, "Маникюр", 60, 1500)
        await db.add_service(chat_id, "Маникюр + покрытие", 90, 2500)
        await db.add_service(chat_id, "Педикюр", 90, 2500)

    master = await db.get_master(chat_id)
    await update.message.reply_text(
        f"🎉 Готово! Бот настроен.\n\n"
        f"<b>{biz}</b>\n"
        f"Расписание: пн-сб 10:00-20:00 (можешь поменять)\n"
        f"Добавил 3 шаблонные услуги — отредактируй в «Услуги».\n\n"
        f"Поделись ссылкой бота клиентам: t.me/{(await ctx.bot.get_me()).username}",
        parse_mode=ParseMode.HTML,
    )
    await show_admin_menu(update, master)
    ctx.user_data.clear()
    return ConversationHandler.END


# ──────────────────────── админ: кнопки ────────────────────────


async def admin_callbacks(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    chat_id = update.effective_chat.id
    master = await db.get_master(chat_id)
    if not is_admin(chat_id, master):
        await q.message.reply_text("Только для мастера.")
        return

    data = q.data
    if data == "a_today" or data == "a_tomorrow":
        d = date.today() if data == "a_today" else date.today() + timedelta(days=1)
        await _show_day_bookings(q, master, d)
    elif data == "a_services":
        await _show_services_admin(q, master)
    elif data == "a_schedule":
        await _show_schedule_admin(q, master)
    elif data == "a_blockday":
        await q.message.reply_text(
            "Чтобы заблокировать день — введи /выходной YYYY-MM-DD\n"
            "Чтобы разблокировать — /разблокировать YYYY-MM-DD"
        )
    elif data == "a_clients":
        await _show_clients_admin(q, master)
    elif data == "a_broadcast":
        await q.message.reply_text(
            "Напиши сообщение через команду /рассылка <текст>\n"
            "Например: /рассылка Привет! У меня появилось окно завтра в 15:00, кто хочет?"
        )


async def _show_day_bookings(q, master: dict, d: date) -> None:
    iso = d.isoformat()
    bookings = await db.bookings_for_day(master["chat_id"], iso)
    if not bookings:
        await q.message.reply_text(
            f"📅 <b>{fmt_date_ru(d)}</b>\n\nЗаписей нет.", parse_mode=ParseMode.HTML
        )
        return
    lines = [f"📅 <b>{fmt_date_ru(d)}</b>\n"]
    total_money = 0
    for b in bookings:
        client_name = b.get("client_name") or "—"
        username = f"@{b['client_username']}" if b.get("client_username") else ""
        phone = b.get("client_phone") or ""
        lines.append(
            f"⏰ <b>{b['start_time']}-{b['end_time']}</b> · {b['service_name']}\n"
            f"   👤 {client_name} {username} {phone}\n"
            f"   💰 {fmt_money(b['price'])}"
        )
        total_money += b["price"]
    lines.append(f"\n<b>Итого:</b> {len(bookings)} записей · {fmt_money(total_money)}")
    await q.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def _show_services_admin(q, master: dict) -> None:
    services = await db.get_services(master["chat_id"])
    if not services:
        lines = ["Услуг пока нет. Добавь через /услуга_добавить"]
    else:
        lines = ["💅 <b>Услуги</b>\n"]
        for s in services:
            lines.append(f"• <b>{s['name']}</b> — {s['duration_min']} мин · {fmt_money(s['price'])}")
        lines.append("")
    lines.append("Команды:")
    lines.append("/услуга_добавить — добавить новую")
    lines.append("/услуга_удалить — удалить по ID")
    await q.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def _show_schedule_admin(q, master: dict) -> None:
    sched = await db.get_schedule(master["chat_id"])
    sched_by_wd = {s["weekday"]: s for s in sched}
    lines = ["⏰ <b>Расписание</b>\n"]
    for wd in range(7):
        s = sched_by_wd.get(wd)
        if s and s["start_time"]:
            lines.append(f"{weekday_ru_full(wd).capitalize()}: {s['start_time']}-{s['end_time']}")
        else:
            lines.append(f"{weekday_ru_full(wd).capitalize()}: выходной")
    lines.append("\nИзменить: /расписание <день> <начало> <конец>")
    lines.append("Например: /расписание пн 09:00 21:00")
    lines.append("Или: /расписание вс выходной")
    await q.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def _show_clients_admin(q, master: dict) -> None:
    clients = await db.get_clients_of_master(master["chat_id"])
    if not clients:
        await q.message.reply_text("Клиентов пока нет.")
        return
    lines = [f"👥 <b>Клиенты</b> ({len(clients)})\n"]
    for c in clients[:50]:
        name = c.get("name") or "—"
        username = f"@{c['username']}" if c.get("username") else ""
        lines.append(f"• {name} {username}")
    if len(clients) > 50:
        lines.append(f"\n…и ещё {len(clients) - 50}")
    await q.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# ──────────────────────── админ: команды ────────────────────────


async def cmd_add_service(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id
    master = await db.get_master(chat_id)
    if not is_admin(chat_id, master):
        return ConversationHandler.END
    await update.message.reply_text("Название услуги? (например «Маникюр»)")
    return SVC_NAME


async def on_svc_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    n = (update.message.text or "").strip()
    if not n:
        return SVC_NAME
    ctx.user_data["svc_name"] = n
    await update.message.reply_text("Длительность в минутах? (например 60)")
    return SVC_DURATION


async def on_svc_duration(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        d = int(re.sub(r"\D", "", update.message.text or "0"))
        if not (10 <= d <= 480):
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введи число от 10 до 480:")
        return SVC_DURATION
    ctx.user_data["svc_duration"] = d
    await update.message.reply_text("Цена в рублях? (например 1500)")
    return SVC_PRICE


async def on_svc_price(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        p = int(re.sub(r"\D", "", update.message.text or "0"))
        if not (0 <= p <= 1_000_000):
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введи число:")
        return SVC_PRICE
    chat_id = update.effective_chat.id
    sid = await db.add_service(
        chat_id, ctx.user_data["svc_name"], ctx.user_data["svc_duration"], p
    )
    await update.message.reply_text(
        f"✅ Добавлено: <b>{ctx.user_data['svc_name']}</b> — "
        f"{ctx.user_data['svc_duration']} мин · {fmt_money(p)}",
        parse_mode=ParseMode.HTML,
    )
    ctx.user_data.clear()
    return ConversationHandler.END


async def cmd_delete_service(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    master = await db.get_master(chat_id)
    if not is_admin(chat_id, master):
        return
    services = await db.get_services(chat_id)
    if not ctx.args:
        lines = ["Какую услугу удалить? Введи: /услуга_удалить <id>\n"]
        for s in services:
            lines.append(f"id={s['id']} · {s['name']} ({fmt_money(s['price'])})")
        await update.message.reply_text("\n".join(lines))
        return
    try:
        sid = int(ctx.args[0])
    except ValueError:
        await update.message.reply_text("ID — это число.")
        return
    s = await db.get_service(sid)
    if not s or s["master_chat_id"] != chat_id:
        await update.message.reply_text("Не найдено.")
        return
    await db.delete_service(sid)
    await update.message.reply_text(f"❌ Удалено: {s['name']}")


WEEKDAYS_RU = {
    "пн": 0, "понедельник": 0,
    "вт": 1, "вторник": 1,
    "ср": 2, "среда": 2,
    "чт": 3, "четверг": 3,
    "пт": 4, "пятница": 4,
    "сб": 5, "суббота": 5,
    "вс": 6, "воскресенье": 6,
}


async def cmd_schedule(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    master = await db.get_master(chat_id)
    if not is_admin(chat_id, master):
        return
    if len(ctx.args) < 2:
        await update.message.reply_text(
            "Использование:\n"
            "/расписание <день> <начало> <конец>\n"
            "/расписание <день> выходной\n\n"
            "Примеры:\n"
            "/расписание пн 10:00 20:00\n"
            "/расписание вс выходной"
        )
        return
    wd_str = ctx.args[0].lower()
    wd = WEEKDAYS_RU.get(wd_str)
    if wd is None:
        await update.message.reply_text("Не понял день. Используй: пн/вт/ср/чт/пт/сб/вс")
        return
    if ctx.args[1].lower() in ("выходной", "отдых", "выходной."):
        await db.set_schedule(chat_id, wd, None, None)
        await update.message.reply_text(f"✅ {weekday_ru_full(wd).capitalize()} — выходной")
        return
    if len(ctx.args) < 3:
        await update.message.reply_text("Нужно начало и конец. Пример: /расписание пн 10:00 20:00")
        return
    try:
        parse_time(ctx.args[1])
        parse_time(ctx.args[2])
    except Exception:
        await update.message.reply_text("Время в формате ЧЧ:ММ")
        return
    await db.set_schedule(chat_id, wd, ctx.args[1], ctx.args[2])
    await update.message.reply_text(
        f"✅ {weekday_ru_full(wd).capitalize()}: {ctx.args[1]}-{ctx.args[2]}"
    )


async def cmd_block_day(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    master = await db.get_master(chat_id)
    if not is_admin(chat_id, master):
        return
    if not ctx.args:
        await update.message.reply_text("Использование: /выходной YYYY-MM-DD")
        return
    try:
        parse_date(ctx.args[0])
    except Exception:
        await update.message.reply_text("Дата в формате YYYY-MM-DD")
        return
    await db.block_day(chat_id, ctx.args[0])
    await update.message.reply_text(f"✅ {ctx.args[0]} — выходной")


async def cmd_unblock_day(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    master = await db.get_master(chat_id)
    if not is_admin(chat_id, master):
        return
    if not ctx.args:
        return
    await db.unblock_day(chat_id, ctx.args[0])
    await update.message.reply_text(f"✅ {ctx.args[0]} — рабочий день")


async def cmd_broadcast(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    master = await db.get_master(chat_id)
    if not is_admin(chat_id, master):
        return
    text = " ".join(ctx.args) if ctx.args else ""
    if not text:
        await update.message.reply_text(
            "Использование: /рассылка <текст>\n"
            "Пример: /рассылка Привет! Завтра в 15:00 появилось окно — кто хочет?"
        )
        return
    clients = await db.get_clients_of_master(chat_id)
    sent = 0
    failed = 0
    for c in clients:
        try:
            await ctx.bot.send_message(c["chat_id"], text)
            sent += 1
        except Exception:
            failed += 1
    await update.message.reply_text(
        f"📢 Рассылка завершена.\nОтправлено: {sent}\nОшибок: {failed}"
    )


# ──────────────────────── клиент: запись через кнопки ────────────────────────


async def client_callbacks(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    chat_id = update.effective_chat.id
    master = await db.get_master_for_demo()
    if not master:
        await q.message.reply_text("Бот ещё не настроен. Зайди позже.")
        return
    if is_admin(chat_id, master):
        # перенаправим в админ-меню
        return

    data = q.data

    if data == "m_book":
        await _client_pick_service(q, master)
    elif data == "m_my":
        await _client_show_my_bookings(q, chat_id)
    elif data == "m_services":
        await _client_show_services(q, master)
    elif data == "m_info":
        await _client_show_info(q, master)
    elif data.startswith("svc_"):
        sid = int(data.replace("svc_", ""))
        ctx.user_data["book_service_id"] = sid
        await _client_pick_day(q, master, sid)
    elif data.startswith("day_"):
        iso = data.replace("day_", "")
        ctx.user_data["book_day"] = iso
        sid = ctx.user_data.get("book_service_id")
        if sid:
            await _client_pick_time(q, master, sid, parse_date(iso))
    elif data.startswith("time_"):
        t = data.replace("time_", "")
        ctx.user_data["book_time"] = t
        await _client_confirm(q, master, ctx)
    elif data == "book_confirm":
        await _client_save_booking(q, master, ctx)
    elif data == "book_cancel":
        await q.message.reply_text("Отменено.")
        ctx.user_data.clear()
    elif data.startswith("cancel_"):
        bid = int(data.replace("cancel_", ""))
        await _client_cancel_booking(q, bid)


async def _client_pick_service(q, master: dict) -> None:
    services = await db.get_services(master["chat_id"])
    if not services:
        await q.message.reply_text("Услуг пока нет.")
        return
    kb = []
    for s in services:
        kb.append(
            [
                InlineKeyboardButton(
                    f"{s['name']} · {fmt_money(s['price'])} · {s['duration_min']} мин",
                    callback_data=f"svc_{s['id']}",
                )
            ]
        )
    await q.message.reply_text(
        "💅 <b>Выбери услугу:</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(kb),
    )


async def _client_pick_day(q, master: dict, service_id: int) -> None:
    s = await db.get_service(service_id)
    if not s:
        return
    today = date.today()
    days_available = []
    for i in range(0, 14):
        d = today + timedelta(days=i)
        slots = await get_free_slots(master["chat_id"], d, s["duration_min"])
        if slots:
            days_available.append(d)
    if not days_available:
        await q.message.reply_text(
            "😔 На ближайшие 2 недели нет свободных слотов.\nНапиши в личку мастеру — может, найдём время."
        )
        return
    kb = []
    for d in days_available[:14]:
        kb.append([InlineKeyboardButton(fmt_date_ru(d), callback_data=f"day_{d.isoformat()}")])
    await q.message.reply_text(
        f"📅 <b>{s['name']}</b> — выбери день:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(kb),
    )


async def _client_pick_time(q, master: dict, service_id: int, d: date) -> None:
    s = await db.get_service(service_id)
    if not s:
        return
    slots = await get_free_slots(master["chat_id"], d, s["duration_min"])
    if not slots:
        await q.message.reply_text("На этот день уже всё расписано.")
        return
    kb = []
    for row in chunk([time_to_str(t) for t in slots], 4):
        kb.append([InlineKeyboardButton(t, callback_data=f"time_{t}") for t in row])
    await q.message.reply_text(
        f"⏰ <b>{fmt_date_ru(d)}</b> — выбери время:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(kb),
    )


async def _client_confirm(q, master: dict, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    sid = ctx.user_data.get("book_service_id")
    day = ctx.user_data.get("book_day")
    t = ctx.user_data.get("book_time")
    if not (sid and day and t):
        return
    s = await db.get_service(sid)
    if not s:
        return
    d = parse_date(day)
    start = parse_time(t)
    end = add_minutes(start, s["duration_min"])
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Записаться", callback_data="book_confirm")],
            [InlineKeyboardButton("❌ Отменить", callback_data="book_cancel")],
        ]
    )
    await q.message.reply_text(
        f"📝 <b>Подтверди запись:</b>\n\n"
        f"💅 {s['name']}\n"
        f"📅 {fmt_date_ru(d)}\n"
        f"⏰ {t}-{time_to_str(end)}\n"
        f"💰 {fmt_money(s['price'])}",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def _client_save_booking(q, master: dict, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    sid = ctx.user_data.get("book_service_id")
    day = ctx.user_data.get("book_day")
    t = ctx.user_data.get("book_time")
    if not (sid and day and t):
        return
    s = await db.get_service(sid)
    if not s:
        return
    d = parse_date(day)
    start = parse_time(t)
    end_t = add_minutes(start, s["duration_min"])

    # ещё раз убедимся, что слот свободен (на случай гонок)
    slots = await get_free_slots(master["chat_id"], d, s["duration_min"])
    if start not in slots:
        await q.message.reply_text(
            "😔 Кажется, кто-то занял этот слот первым. Попробуй другое время."
        )
        return

    chat_id = q.from_user.id
    bid = await db.add_booking(
        master["chat_id"], chat_id, sid, day, t, time_to_str(end_t)
    )

    # Запланировать напоминания
    app = ctx.application
    _schedule_reminders(app, master["chat_id"], chat_id, bid, d, start, s["name"])

    await q.message.reply_text(
        f"✅ <b>Записал!</b>\n\n"
        f"💅 {s['name']}\n"
        f"📅 {fmt_date_ru(d)}\n"
        f"⏰ {t}-{time_to_str(end_t)}\n"
        f"💰 {fmt_money(s['price'])}\n\n"
        f"Я напомню за день и за 2 часа. Если планы изменятся — отмени в «📋 Мои записи».",
        parse_mode=ParseMode.HTML,
    )

    # уведомить мастера
    try:
        await ctx.bot.send_message(
            master["chat_id"],
            f"🔔 <b>Новая запись!</b>\n\n"
            f"👤 {q.from_user.full_name} {('@' + q.from_user.username) if q.from_user.username else ''}\n"
            f"💅 {s['name']}\n"
            f"📅 {fmt_date_ru(d)} в {t}\n"
            f"💰 {fmt_money(s['price'])}",
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logger.warning("could not notify master: %s", e)

    ctx.user_data.clear()


async def _client_show_my_bookings(q, chat_id: int) -> None:
    bookings = await db.bookings_for_client(chat_id)
    if not bookings:
        await q.message.reply_text(
            "У тебя нет активных записей. Запишись через «📅 Записаться»."
        )
        return
    lines = ["📋 <b>Твои записи:</b>\n"]
    kb = []
    for b in bookings:
        d = parse_date(b["day"])
        lines.append(
            f"• <b>{b['service_name']}</b>\n"
            f"  📅 {fmt_date_ru(d)} ⏰ {b['start_time']}\n"
            f"  💰 {fmt_money(b['price'])}"
        )
        kb.append(
            [InlineKeyboardButton(
                f"❌ Отменить {b['service_name']} {b['day']} {b['start_time']}",
                callback_data=f"cancel_{b['id']}",
            )]
        )
    await q.message.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(kb),
    )


async def _client_cancel_booking(q, booking_id: int) -> None:
    b = await db.get_booking(booking_id)
    if not b or b["client_chat_id"] != q.from_user.id:
        await q.message.reply_text("Не нашёл такую запись.")
        return
    if b["status"] == "cancelled":
        await q.message.reply_text("Уже отменено.")
        return
    await db.cancel_booking(booking_id)
    await q.message.reply_text("✅ Запись отменена.")


async def _client_show_services(q, master: dict) -> None:
    services = await db.get_services(master["chat_id"])
    if not services:
        await q.message.reply_text("Услуг пока нет.")
        return
    lines = ["💅 <b>Услуги и цены:</b>\n"]
    for s in services:
        lines.append(f"• {s['name']} — <b>{fmt_money(s['price'])}</b> ({s['duration_min']} мин)")
    await q.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def _client_show_info(q, master: dict) -> None:
    biz = master.get("business_name") or "—"
    name = master.get("name") or "—"
    addr = master.get("address") or "уточняй в личке"
    phone = master.get("phone") or "—"
    await q.message.reply_text(
        f"📍 <b>{biz}</b>\n"
        f"Мастер: {name}\n"
        f"Адрес: {addr}\n"
        f"Телефон: {phone}",
        parse_mode=ParseMode.HTML,
    )


# ──────────────────────── клиент: свободный текст ────────────────────────


async def free_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    master = await db.get_master_for_demo()
    if not master:
        await update.message.reply_text("Бот ещё не настроен.")
        return
    if is_admin(chat_id, master):
        return  # для админа свободный текст ничего не делает

    text = (update.message.text or "").strip()
    if not text:
        return

    services = await db.get_services(master["chat_id"])
    if not services:
        await update.message.reply_text("У мастера пока нет услуг.")
        return

    await update.message.chat.send_action("typing")
    try:
        parsed = await parse_booking_request(text, services)
    except Exception as e:
        logger.exception("parse_booking_request failed")
        await update.message.reply_text(f"⚠️ Не понял запрос. Попробуй через меню /start")
        return

    intent = parsed.get("intent")

    if intent == "list":
        # покажем записи
        bookings = await db.bookings_for_client(chat_id)
        if not bookings:
            await update.message.reply_text("У тебя нет активных записей.")
        else:
            lines = ["📋 Твои записи:"]
            for b in bookings:
                d = parse_date(b["day"])
                lines.append(f"• {b['service_name']} — {fmt_date_ru(d)} в {b['start_time']}")
            await update.message.reply_text("\n".join(lines))
        return

    if intent == "info":
        await _client_show_services_raw(update, master)
        return

    if intent in ("book", "other"):
        # пытаемся записать
        await _try_book_from_text(update, ctx, master, services, parsed, text)
        return


async def _client_show_services_raw(update: Update, master: dict) -> None:
    services = await db.get_services(master["chat_id"])
    lines = ["💅 <b>Услуги и цены:</b>\n"]
    for s in services:
        lines.append(f"• {s['name']} — <b>{fmt_money(s['price'])}</b> ({s['duration_min']} мин)")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def _try_book_from_text(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    master: dict,
    services: list[dict],
    parsed: dict,
    original_text: str,
) -> None:
    service_name = parsed.get("service")
    day_iso = parsed.get("date")
    time_str = parsed.get("time")
    missing = parsed.get("missing") or []

    # сопоставляем услугу по имени
    service = None
    if service_name:
        sname_lower = service_name.lower()
        for s in services:
            if s["name"].lower() == sname_lower:
                service = s
                break
        # fuzzy
        if not service:
            for s in services:
                if sname_lower in s["name"].lower() or s["name"].lower() in sname_lower:
                    service = s
                    break

    # если что-то отсутствует — открываем меню выбора
    if not service:
        await update.message.reply_text(
            "💅 Какую услугу хочешь? Выбери:",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(
                        f"{s['name']} · {fmt_money(s['price'])}",
                        callback_data=f"svc_{s['id']}",
                    )]
                    for s in services
                ]
            ),
        )
        return

    ctx.user_data["book_service_id"] = service["id"]

    if not day_iso:
        # покажем дни
        await _client_pick_day_from_msg(update, master, service["id"])
        return

    try:
        d = parse_date(day_iso)
    except Exception:
        await _client_pick_day_from_msg(update, master, service["id"])
        return
    ctx.user_data["book_day"] = day_iso

    slots = await get_free_slots(master["chat_id"], d, service["duration_min"])
    if not slots:
        await update.message.reply_text(
            f"😔 На {fmt_date_ru(d)} нет свободных слотов под «{service['name']}». "
            "Попробуй другой день — /start"
        )
        return

    if not time_str:
        kb = [
            [InlineKeyboardButton(t, callback_data=f"time_{t}") for t in row]
            for row in chunk([time_to_str(s) for s in slots], 4)
        ]
        await update.message.reply_text(
            f"⏰ {service['name']} · {fmt_date_ru(d)} — выбери время:",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return

    # есть время — проверим что в слотах
    try:
        wanted = parse_time(time_str)
    except Exception:
        await update.message.reply_text("Не понял время. Выбери из доступных:")
        return
    if wanted not in slots:
        # предложим ближайшие
        kb = [
            [InlineKeyboardButton(t, callback_data=f"time_{t}") for t in row]
            for row in chunk([time_to_str(s) for s in slots], 4)
        ]
        await update.message.reply_text(
            f"⏰ В {time_str} занято. Свободные времена:",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return

    ctx.user_data["book_time"] = time_to_str(wanted)
    end_t = add_minutes(wanted, service["duration_min"])
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Записаться", callback_data="book_confirm")],
            [InlineKeyboardButton("❌ Отменить", callback_data="book_cancel")],
        ]
    )
    await update.message.reply_text(
        f"📝 <b>Подтверди запись:</b>\n\n"
        f"💅 {service['name']}\n"
        f"📅 {fmt_date_ru(d)}\n"
        f"⏰ {time_to_str(wanted)}-{time_to_str(end_t)}\n"
        f"💰 {fmt_money(service['price'])}",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def _client_pick_day_from_msg(update: Update, master: dict, service_id: int) -> None:
    s = await db.get_service(service_id)
    if not s:
        return
    today = date.today()
    days_available = []
    for i in range(0, 14):
        d = today + timedelta(days=i)
        slots = await get_free_slots(master["chat_id"], d, s["duration_min"])
        if slots:
            days_available.append(d)
    if not days_available:
        await update.message.reply_text("😔 На ближайшие 2 недели всё занято.")
        return
    kb = [
        [InlineKeyboardButton(fmt_date_ru(d), callback_data=f"day_{d.isoformat()}")]
        for d in days_available[:14]
    ]
    await update.message.reply_text(
        f"📅 {s['name']} — выбери день:", reply_markup=InlineKeyboardMarkup(kb)
    )


# ──────────────────────── напоминания ────────────────────────


async def reminder_callback(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    job = ctx.job
    chat_id = job.chat_id
    data = job.data or {}
    text = data.get("text") or "🔔 Напоминание"
    try:
        await ctx.bot.send_message(chat_id, text)
    except Exception as e:
        logger.warning("reminder failed: %s", e)


def _schedule_reminders(
    app: Application,
    master_chat_id: int,
    client_chat_id: int,
    booking_id: int,
    d: date,
    start: dtime,
    service_name: str,
) -> None:
    dt = datetime.combine(d, start)
    dt = MSK.localize(dt)
    now = datetime.now(MSK)

    # за 24 часа
    reminder_24 = dt - timedelta(hours=24)
    if reminder_24 > now + timedelta(minutes=1):
        app.job_queue.run_once(
            reminder_callback,
            when=reminder_24,
            chat_id=client_chat_id,
            name=f"r24_{booking_id}",
            data={"text": f"🔔 Напоминаю: завтра в {start.strftime('%H:%M')} у тебя запись на «{service_name}»"},
        )

    # за 2 часа
    reminder_2 = dt - timedelta(hours=2)
    if reminder_2 > now + timedelta(minutes=1):
        app.job_queue.run_once(
            reminder_callback,
            when=reminder_2,
            chat_id=client_chat_id,
            name=f"r2_{booking_id}",
            data={"text": f"⏰ Через 2 часа у тебя запись на «{service_name}» в {start.strftime('%H:%M')}"},
        )


async def restore_reminders(app: Application) -> None:
    bookings = await db.all_active_bookings_for_reminders()
    for b in bookings:
        d = parse_date(b["day"])
        start = parse_time(b["start_time"])
        _schedule_reminders(
            app, b["master_chat_id"], b["client_chat_id"], b["id"], d, start, b["service_name"]
        )


# ──────────────────────── post_init ────────────────────────


async def post_init(application: Application) -> None:
    await db.init_db()
    await restore_reminders(application)
    logger.info("Beauty-bot ready.")


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    master = await db.get_master(chat_id)
    if is_admin(chat_id, master):
        await update.message.reply_text(
            "<b>Команды мастера:</b>\n"
            "/start — главное меню\n"
            "/admin — админ-панель\n"
            "/услуга_добавить — добавить услугу\n"
            "/услуга_удалить ID — удалить услугу\n"
            "/расписание день начало конец — задать расписание (пн 10:00 20:00)\n"
            "/выходной YYYY-MM-DD — заблокировать день\n"
            "/разблокировать YYYY-MM-DD\n"
            "/рассылка текст — рассылка по клиентам",
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text(
            "Команды клиента:\n"
            "/start — главное меню\n\n"
            "Также можешь писать свободно: «хочу маникюр в субботу в 14»"
        )


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Отменено.")
    ctx.user_data.clear()
    return ConversationHandler.END


# ──────────────────────── main ────────────────────────


def build_app() -> Application:
    token = os.environ["TELEGRAM_TOKEN"]
    app = Application.builder().token(token).post_init(post_init).build()

    # admin onboarding
    admin_conv = ConversationHandler(
        entry_points=[CommandHandler("admin", cmd_admin)],
        states={
            ADMIN_PW: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_admin_pw)],
            ADMIN_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_admin_name)],
            ADMIN_BUSINESS: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_admin_business)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )

    # add service
    svc_conv = ConversationHandler(
        entry_points=[CommandHandler("services_add", cmd_add_service)],
        states={
            SVC_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_svc_name)],
            SVC_DURATION: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_svc_duration)],
            SVC_PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_svc_price)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )

    app.add_handler(admin_conv)
    app.add_handler(svc_conv)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("services_del", cmd_delete_service))
    app.add_handler(CommandHandler("schedule", cmd_schedule))
    app.add_handler(CommandHandler("blockday", cmd_block_day))
    app.add_handler(CommandHandler("unblockday", cmd_unblock_day))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))

    # admin button callbacks
    app.add_handler(CallbackQueryHandler(admin_callbacks, pattern=r"^a_"))
    # client button callbacks (others)
    app.add_handler(
        CallbackQueryHandler(
            client_callbacks, pattern=r"^(m_|svc_|day_|time_|book_|cancel_)"
        )
    )

    # свободный текст
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, free_text))

    return app


def main() -> None:
    app = build_app()
    mode = os.environ.get("MODE", "polling").lower()
    if mode == "webhook":
        url = os.environ["WEBHOOK_URL"].rstrip("/")
        port = int(os.environ.get("PORT", "8080"))
        token = os.environ["TELEGRAM_TOKEN"]
        secret = token.split(":")[0]
        full_url = f"{url}/{secret}"
        logger.info("Starting webhook on port %d, URL=%s", port, full_url)
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path=secret,
            webhook_url=full_url,
            drop_pending_updates=True,
        )
    else:
        logger.info("Starting polling…")
        app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
