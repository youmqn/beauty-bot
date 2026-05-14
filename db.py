"""SQLite-обёртка для бота бьюти-мастера.

Таблицы:
  masters       — мастер (один на бот в демо-режиме; в продакшене — несколько)
  services      — услуги мастера (название, длительность, цена)
  schedule      — рабочее расписание (по дню недели + слот)
  blocked_days  — выходные/отпуск
  clients       — клиенты бота (Telegram users)
  bookings      — записи (клиент × услуга × дата × время)
"""
from __future__ import annotations

import os
from datetime import datetime, date, time
from typing import Any, Optional

import aiosqlite

DB_PATH = os.environ.get("DB_PATH", "beauty.db")


SCHEMA = """
CREATE TABLE IF NOT EXISTS masters (
    chat_id INTEGER PRIMARY KEY,
    name TEXT,
    business_name TEXT,
    address TEXT,
    phone TEXT,
    timezone TEXT DEFAULT 'Europe/Moscow',
    slot_minutes INTEGER DEFAULT 30,
    onboarded INTEGER DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS services (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    master_chat_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    duration_min INTEGER NOT NULL,
    price INTEGER NOT NULL,
    active INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_services_master ON services(master_chat_id);

-- Рабочее расписание: для каждого дня недели задаём [start, end]
-- weekday: 0=пн, 6=вс. NULL для start/end = выходной
CREATE TABLE IF NOT EXISTS schedule (
    master_chat_id INTEGER NOT NULL,
    weekday INTEGER NOT NULL,   -- 0-6
    start_time TEXT,            -- 'HH:MM'
    end_time TEXT,              -- 'HH:MM'
    PRIMARY KEY (master_chat_id, weekday)
);

CREATE TABLE IF NOT EXISTS blocked_days (
    master_chat_id INTEGER NOT NULL,
    day TEXT NOT NULL,          -- 'YYYY-MM-DD'
    reason TEXT DEFAULT '',
    PRIMARY KEY (master_chat_id, day)
);

CREATE TABLE IF NOT EXISTS clients (
    chat_id INTEGER PRIMARY KEY,
    master_chat_id INTEGER,
    name TEXT,
    username TEXT,
    phone TEXT,
    notes TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_clients_master ON clients(master_chat_id);

CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    master_chat_id INTEGER NOT NULL,
    client_chat_id INTEGER NOT NULL,
    service_id INTEGER NOT NULL,
    day TEXT NOT NULL,           -- 'YYYY-MM-DD'
    start_time TEXT NOT NULL,    -- 'HH:MM'
    end_time TEXT NOT NULL,
    status TEXT DEFAULT 'confirmed',  -- confirmed | cancelled | done | no_show
    created_at TEXT,
    notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_bookings_master_day ON bookings(master_chat_id, day);
CREATE INDEX IF NOT EXISTS idx_bookings_client ON bookings(client_chat_id);
"""


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        await db.commit()


# ──────────────────────── masters ────────────────────────


async def get_master(chat_id: int) -> Optional[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM masters WHERE chat_id=?", (chat_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_master_for_demo() -> Optional[dict[str, Any]]:
    """Возвращает 'единственного' мастера в демо-режиме (для клиентов)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM masters WHERE onboarded=1 ORDER BY created_at LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def upsert_master(chat_id: int, **fields) -> None:
    fields["updated_at"] = datetime.utcnow().isoformat()
    existing = await get_master(chat_id)
    async with aiosqlite.connect(DB_PATH) as db:
        if not existing:
            fields.setdefault("created_at", datetime.utcnow().isoformat())
            cols = ["chat_id"] + list(fields.keys())
            placeholders = ",".join(["?"] * len(cols))
            values = [chat_id] + list(fields.values())
            await db.execute(
                f"INSERT INTO masters ({','.join(cols)}) VALUES ({placeholders})", values
            )
        else:
            sets = ",".join(f"{k}=?" for k in fields.keys())
            values = list(fields.values()) + [chat_id]
            await db.execute(f"UPDATE masters SET {sets} WHERE chat_id=?", values)
        await db.commit()


# ──────────────────────── services ────────────────────────


async def add_service(master_chat_id: int, name: str, duration_min: int, price: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO services (master_chat_id, name, duration_min, price) VALUES (?,?,?,?)",
            (master_chat_id, name, duration_min, price),
        )
        await db.commit()
        return cur.lastrowid


async def get_services(master_chat_id: int, only_active: bool = True) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        q = "SELECT * FROM services WHERE master_chat_id=?"
        params: list[Any] = [master_chat_id]
        if only_active:
            q += " AND active=1"
        q += " ORDER BY name"
        async with db.execute(q, params) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_service(service_id: int) -> Optional[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM services WHERE id=?", (service_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def delete_service(service_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE services SET active=0 WHERE id=?", (service_id,))
        await db.commit()


# ──────────────────────── schedule ────────────────────────


async def set_schedule(
    master_chat_id: int, weekday: int, start_time: str | None, end_time: str | None
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO schedule (master_chat_id, weekday, start_time, end_time) "
            "VALUES (?,?,?,?) "
            "ON CONFLICT(master_chat_id, weekday) DO UPDATE SET "
            "start_time=excluded.start_time, end_time=excluded.end_time",
            (master_chat_id, weekday, start_time, end_time),
        )
        await db.commit()


async def get_schedule(master_chat_id: int) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM schedule WHERE master_chat_id=? ORDER BY weekday",
            (master_chat_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_schedule_for_weekday(master_chat_id: int, weekday: int) -> Optional[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM schedule WHERE master_chat_id=? AND weekday=?",
            (master_chat_id, weekday),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def block_day(master_chat_id: int, day: str, reason: str = "") -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO blocked_days (master_chat_id, day, reason) VALUES (?,?,?) "
            "ON CONFLICT(master_chat_id, day) DO UPDATE SET reason=excluded.reason",
            (master_chat_id, day, reason),
        )
        await db.commit()


async def unblock_day(master_chat_id: int, day: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM blocked_days WHERE master_chat_id=? AND day=?",
            (master_chat_id, day),
        )
        await db.commit()


async def is_day_blocked(master_chat_id: int, day: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM blocked_days WHERE master_chat_id=? AND day=?",
            (master_chat_id, day),
        ) as cur:
            return (await cur.fetchone()) is not None


# ──────────────────────── clients ────────────────────────


async def upsert_client(
    chat_id: int,
    master_chat_id: int | None = None,
    name: str | None = None,
    username: str | None = None,
    phone: str | None = None,
    notes: str | None = None,
) -> None:
    existing = None
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM clients WHERE chat_id=?", (chat_id,)) as cur:
            row = await cur.fetchone()
            if row:
                existing = dict(row)
        if not existing:
            await db.execute(
                "INSERT INTO clients (chat_id, master_chat_id, name, username, phone, notes, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    chat_id,
                    master_chat_id,
                    name,
                    username,
                    phone,
                    notes,
                    datetime.utcnow().isoformat(),
                ),
            )
        else:
            fields = {}
            if master_chat_id is not None and not existing.get("master_chat_id"):
                fields["master_chat_id"] = master_chat_id
            if name is not None:
                fields["name"] = name
            if username is not None:
                fields["username"] = username
            if phone is not None:
                fields["phone"] = phone
            if notes is not None:
                fields["notes"] = notes
            if fields:
                sets = ",".join(f"{k}=?" for k in fields)
                values = list(fields.values()) + [chat_id]
                await db.execute(f"UPDATE clients SET {sets} WHERE chat_id=?", values)
        await db.commit()


async def get_client(chat_id: int) -> Optional[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM clients WHERE chat_id=?", (chat_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_clients_of_master(master_chat_id: int) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM clients WHERE master_chat_id=? ORDER BY created_at DESC",
            (master_chat_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


# ──────────────────────── bookings ────────────────────────


async def add_booking(
    master_chat_id: int,
    client_chat_id: int,
    service_id: int,
    day: str,
    start_time: str,
    end_time: str,
    notes: str = "",
) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO bookings (master_chat_id, client_chat_id, service_id, day, start_time, end_time, notes, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                master_chat_id,
                client_chat_id,
                service_id,
                day,
                start_time,
                end_time,
                notes,
                datetime.utcnow().isoformat(),
            ),
        )
        await db.commit()
        return cur.lastrowid


async def get_booking(booking_id: int) -> Optional[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def cancel_booking(booking_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE bookings SET status='cancelled' WHERE id=?", (booking_id,)
        )
        await db.commit()


async def bookings_for_day(master_chat_id: int, day: str) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT b.*, s.name AS service_name, s.duration_min, s.price, "
            "c.name AS client_name, c.username AS client_username, c.phone AS client_phone "
            "FROM bookings b "
            "JOIN services s ON s.id=b.service_id "
            "LEFT JOIN clients c ON c.chat_id=b.client_chat_id "
            "WHERE b.master_chat_id=? AND b.day=? AND b.status!='cancelled' "
            "ORDER BY b.start_time",
            (master_chat_id, day),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def bookings_for_client(client_chat_id: int, only_future: bool = True) -> list[dict[str, Any]]:
    today = date.today().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        q = (
            "SELECT b.*, s.name AS service_name, s.price FROM bookings b "
            "JOIN services s ON s.id=b.service_id "
            "WHERE b.client_chat_id=? AND b.status!='cancelled' "
        )
        params: list[Any] = [client_chat_id]
        if only_future:
            q += "AND b.day>=? "
            params.append(today)
        q += "ORDER BY b.day, b.start_time"
        async with db.execute(q, params) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def all_active_bookings_for_reminders() -> list[dict[str, Any]]:
    today = date.today().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT b.*, s.name AS service_name FROM bookings b "
            "JOIN services s ON s.id=b.service_id "
            "WHERE b.status='confirmed' AND b.day>=? "
            "ORDER BY b.day, b.start_time",
            (today,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]
