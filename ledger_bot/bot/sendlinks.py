"""Кнопки «отправить клиенту»: открывают Telegram или WhatsApp с уже набранным текстом.

Бот не может сам писать людям, которые не нажимали у него /start, поэтому сообщение уходит
от имени владельца: он выбирает чат и нажимает «Отправить».
"""
import asyncio
from urllib.parse import quote

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from ..services import reminders

URL_MAX = 2000  # более длинные ссылки Telegram и телефоны могут не принять


def phone_digits(phone: str | None) -> str | None:
    """Номер в международном виде без «+» (8 701… → 7701…) или None, если это не похоже на номер."""
    d = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(d) == 11 and d[0] == "8":
        return "7" + d[1:]
    if len(d) == 10 and d[0] == "7":
        return "7" + d
    return d if 11 <= len(d) <= 15 else None


def _links(text: str, phone: str | None) -> list[list[tuple[str, str]]]:
    t, d = quote(text, safe=""), phone_digits(phone)
    rows = [[("✈️ Telegram", f"https://t.me/share/url?url={t}"), ("🟢 WhatsApp", f"https://wa.me/{d or ''}?text={t}")]]
    if d:
        rows.append([("✈️ Telegram по номеру", f"https://t.me/+{d}?text={t}")])
    return rows


def keyboard(variants, phone: str | None = None, copy_label: str = "Скопировать",
             copy_text: str | None = None) -> tuple[InlineKeyboardMarkup | None, InlineKeyboardMarkup | None]:
    """(кнопки, запасные кнопки без ссылок).

    variants: тексты от полного к короткому. В ссылку идёт первый, который в неё помещается.
    """
    copy = []
    if copy_text and len(copy_text) <= reminders.COPY_BUTTON_MAX:
        copy = [[InlineKeyboardButton(text=copy_label, copy_text=CopyTextButton(text=copy_text))]]
    links = []
    for text in variants:
        rows = _links(text, phone)
        if all(len(url) <= URL_MAX for row in rows for _, url in row):
            links = [[InlineKeyboardButton(text=t, url=url) for t, url in row] for row in rows]
            break
    return (InlineKeyboardMarkup(inline_keyboard=links + copy) if links or copy else None,
            InlineKeyboardMarkup(inline_keyboard=copy) if copy else None)


async def answer(message, text: str, kb, spare_kb=None):
    """Отправка с HTML. При лимите Telegram ждёт, при отказе от ссылок шлёт без них."""
    try:
        return await message.answer(text, parse_mode="HTML", reply_markup=kb)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
        return await message.answer(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        if kb is None or kb == spare_kb:
            raise
        return await message.answer(text, parse_mode="HTML", reply_markup=spare_kb)
