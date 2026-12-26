"""Права помощника и уведомления владельцу о том, что помощник сделал."""
import logging

from ..db.session import session_scope
from ..services import team as team_svc
from .keyboards import MENU_ITEMS

log = logging.getLogger("ledger_bot")

OWNER_IDS: set[int] = set()  # заполняется при сборке диспетчера

# Что доступно помощнику в главном меню. Остальное (каталог, финансы, экспорт, настройки) — только владельцу.
HELPER_MENU = ["Создать заказ", "Клиенты", "Должники", "Приём оплаты", "Калькулятор"]
OWNER_ONLY_MENU = set(MENU_ITEMS) - set(HELPER_MENU)
OWNER_ONLY_COMMANDS = {"catalog", "finance", "stats", "export", "backup", "restore", "settings"}
# Кнопки, которые помощник нажать не может: цены, финансы, копии базы, отмена заказа,
# списание долга, возврат денег, архив и объединение клиентов, управление помощниками
OWNER_ONLY_CALLBACKS = ("cg:", "fi:", "fd:", "fc:", "fs:", "fo:", "fov:", "st:", "bk:", "tm:",
                        "cl:rf:", "cl:ar:", "cl:un:", "cl:cx:", "cl:cxy:", "cl:wo:",
                        "cl:mg:", "cl:mt:", "cl:my:", "cl:dup", "oc:un:", "pc:un:")
DENIED = "Это может только владелец."


def helper_name(user_id: int) -> str | None:
    """Имя активного помощника или None."""
    with session_scope() as s:
        h = team_svc.active_helper(s, user_id)
        return h.name if h else None


def allowed_callback(data: str | None) -> bool:
    return not (data or "").startswith(OWNER_ONLY_CALLBACKS)


def allowed_text(text: str | None) -> bool:
    t = (text or "").strip()
    if t in OWNER_ONLY_MENU:
        return False
    if t.startswith("/"):
        cmd = t[1:].split()[0].split("@")[0].lower() if len(t) > 1 else ""
        return cmd not in OWNER_ONLY_COMMANDS
    return True


async def set_helper_commands(bot, user_id: int, active: bool = True) -> None:
    """В «Меню» помощника — только его команды (без каталога, финансов и настроек)."""
    from aiogram.types import BotCommandScopeChat
    from .handlers.menu import BOT_COMMANDS
    scope = BotCommandScopeChat(chat_id=user_id)
    try:
        if active:
            await bot.set_my_commands([c for c in BOT_COMMANDS if c.command not in OWNER_ONLY_COMMANDS],
                                      scope=scope)
        else:
            await bot.delete_my_commands(scope=scope)
    except Exception:
        log.warning("Не удалось обновить команды помощника %s", user_id)


async def report(bot, user, text: str) -> None:
    """Если действие сделал помощник — коротко сообщаем владельцу."""
    if user is None or user.id in OWNER_IDS:
        return
    name = helper_name(user.id)
    if not name:
        return
    for oid in OWNER_IDS:
        try:
            await bot.send_message(oid, f"👤 {name}: {text}")
        except Exception:
            log.warning("Не удалось уведомить владельца %s", oid)
