"""AI-парсинг: свободный текст клиента ('хочу маникюр в субботу в 14') → структура."""
from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta
from typing import Optional

import pytz
from groq import AsyncGroq

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")

_client: Optional[AsyncGroq] = None


def client() -> AsyncGroq:
    global _client
    if _client is None:
        if not GROQ_API_KEY:
            raise RuntimeError("GROQ_API_KEY не задан")
        _client = AsyncGroq(api_key=GROQ_API_KEY)
    return _client


def _strip_json(s: str) -> str:
    s = s.strip()
    m = re.search(r"\{[\s\S]*\}", s)
    return m.group(0) if m else s


async def parse_booking_request(text: str, services: list[dict]) -> dict:
    """Распарсить запрос клиента в (service_name, day, time)."""
    today = date.today()
    services_str = "\n".join(f"- {s['name']} ({s['duration_min']} мин, {s['price']}₽)" for s in services)

    prompt = (
        f"Сегодня {today.isoformat()} ({_weekday_ru(today.weekday())}).\n\n"
        "Услуги мастера:\n"
        f"{services_str}\n\n"
        f"Сообщение клиента: «{text}»\n\n"
        "Распарсь запрос клиента в JSON:\n"
        '{"service": "название услуги (точно как в списке) или null", '
        '"date": "YYYY-MM-DD или null", '
        '"time": "HH:MM или null", '
        '"missing": ["service", "date", "time"] (что отсутствует), '
        '"intent": "book" | "cancel" | "list" | "info" | "other"}\n\n'
        "Правила парсинга:\n"
        "- Если в сообщении нет конкретной услуги — service=null и добавь \"service\" в missing\n"
        "- Если нет даты — date=null и добавь \"date\" в missing\n"
        "- Если нет времени — time=null и добавь \"time\" в missing\n"
        "- «завтра» = следующий день, «послезавтра» = +2 дня\n"
        "- «в субботу» = ближайшая суббота от сегодня\n"
        "- «вечером» — НЕ конкретное время, не парси, добавь в missing\n"
        "- «в 3» / «в 15:00» = 15:00 (по умолчанию в дневное/вечернее время)\n"
        "- intent: book если хочет записаться, cancel если отменить, list если узнать о своих записях, info если спрашивает (цены, услуги), other иначе\n\n"
        "Верни СТРОГО JSON без комментариев."
    )

    resp = await client().chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": "Возвращай только JSON."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.1,
        max_tokens=300,
    )
    raw = resp.choices[0].message.content or "{}"
    try:
        data = json.loads(_strip_json(raw))
    except Exception:
        data = {}

    return {
        "service": data.get("service") or None,
        "date": data.get("date") or None,
        "time": data.get("time") or None,
        "missing": data.get("missing") or [],
        "intent": data.get("intent") or "other",
        "raw": raw,
    }


def _weekday_ru(weekday: int) -> str:
    names = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    return names[weekday]
