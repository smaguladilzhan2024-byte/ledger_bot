"""Бесплатные хостинги стирают файлы при перезапуске, поэтому копия базы уходит владельцу в Telegram."""
import asyncio
import logging

from aiogram import Bot
from aiogram.types import FSInputFile
from sqlalchemy import func, select

from .db import changes
from .db.models import Client, Order, Payment
from .db.session import session_scope
from .services import backup
from .timeutil import now

log = logging.getLogger("ledger_bot")

AUTO_PREFIX = "auto"   # автокопии лежат отдельно от ежедневных и не вытесняют их
AUTO_KEEP = 10
RETRY_FIRST = 30       # пауза после неудачной отправки, секунд; дальше удваивается
RETRY_MAX = 1800


def _caption() -> str:
    with session_scope() as s:
        c = s.scalar(select(func.count(Client.id)).where(Client.merged_into_id.is_(None)))
        o = s.scalar(select(func.count(Order.id)))
        p = s.scalar(select(func.count(Payment.id)))
    return (f"Копия базы {now():%d.%m.%Y %H:%M}\nКлиентов: {c}, заказов: {o}, платежей: {p}\n"
            "Для восстановления берите файл, где данных больше всего: Настройки → Восстановить из копии.")


async def send_backup_once(bot: Bot, owner_ids, db_path, backup_dir) -> int:
    """Отправляет копию каждому владельцу отдельно. Возвращает, скольким дошло.

    Если не дошло никому (нет сети, Telegram недоступен) — исключение: копию нужно повторить.
    Если не дошло только некоторым (не нажали /start, заблокировали бота) — остальным копия
    повторно не отправляется, в лог пишется предупреждение.
    """
    path = await asyncio.to_thread(backup.create_backup, db_path, backup_dir, AUTO_KEEP, AUTO_PREFIX)
    caption = await asyncio.to_thread(_caption)
    sent, last_error = 0, None
    for oid in owner_ids:
        try:
            await bot.send_document(oid, FSInputFile(path), caption=caption, disable_notification=True)
            sent += 1
        except Exception as e:
            last_error = e
            log.warning("Не удалось отправить копию владельцу %s: %s", oid, e)
    if not sent and last_error is not None:
        raise last_error
    return sent


async def autosend_loop(bot: Bot, owner_ids, db_path, backup_dir) -> None:
    retry = RETRY_FIRST
    while True:
        await asyncio.sleep(5)
        if changes.take_if_due():
            try:
                await send_backup_once(bot, owner_ids, db_path, backup_dir)
                retry = RETRY_FIRST
            except Exception:
                log.exception("Не удалось отправить копию, попробую через %s с", retry)
                changes.mark_dirty()
                await asyncio.sleep(retry)
                retry = min(retry * 2, RETRY_MAX)
