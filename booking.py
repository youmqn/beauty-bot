"""Логика расписания: какие слоты свободны, проверки конфликтов, форматирование."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Iterable

import db


def parse_time(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def time_to_str(t: time) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


def add_minutes(t: time, minutes: int) -> time:
    dt = datetime.combine(date.today(), t) + timedelta(minutes=minutes)
    return dt.time()


def time_ge(a: time, b: time) -> bool:
    return a >= b


def time_le(a: time, b: time) -> bool:
    return a <= b


def is_overlap(a_start: time, a_end: time, b_start: time, b_end: time) -> bool:
    return a_start < b_end and b_start < a_end


def parse_date(s: str) -> date:
    """'YYYY-MM-DD' → date"""
    return date.fromisoformat(s)


def weekday_ru(weekday: int) -> str:
    names = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
    return names[weekday]


def weekday_ru_full(weekday: int) -> str:
    names = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    return names[weekday]


def fmt_date_ru(d: date) -> str:
    months = [
        "января", "февраля", "марта", "апреля", "мая", "июня",
        "июля", "августа", "сентября", "октября", "ноября", "декабря",
    ]
    return f"{d.day} {months[d.month - 1]} ({weekday_ru(d.weekday())})"


async def get_free_slots(
    master_chat_id: int,
    day: date,
    service_duration_min: int,
    slot_step_min: int = 30,
) -> list[time]:
    """Все слоты в указанный день, в которые можно записать услугу указанной длительности."""
    iso_day = day.isoformat()
    weekday = day.weekday()

    # выходной?
    if await db.is_day_blocked(master_chat_id, iso_day):
        return []
    sched = await db.get_schedule_for_weekday(master_chat_id, weekday)
    if not sched or not sched["start_time"] or not sched["end_time"]:
        return []

    start = parse_time(sched["start_time"])
    end = parse_time(sched["end_time"])

    # уже существующие записи
    existing = await db.bookings_for_day(master_chat_id, iso_day)
    busy: list[tuple[time, time]] = [
        (parse_time(b["start_time"]), parse_time(b["end_time"])) for b in existing
    ]

    # генерируем слоты с шагом slot_step_min
    slots: list[time] = []
    cur = start
    while True:
        slot_end = add_minutes(cur, service_duration_min)
        if not time_le(slot_end, end):
            break

        # не в прошлом, если день = сегодня
        if day == date.today():
            now = datetime.now().time()
            # минимум через 30 минут от сейчас
            min_start = add_minutes(now, 30)
            if not time_ge(cur, min_start):
                cur = add_minutes(cur, slot_step_min)
                continue

        conflict = any(is_overlap(cur, slot_end, bs, be) for bs, be in busy)
        if not conflict:
            slots.append(cur)
        cur = add_minutes(cur, slot_step_min)

    return slots


def chunk(lst: list, n: int) -> Iterable[list]:
    for i in range(0, len(lst), n):
        yield lst[i : i + n]
