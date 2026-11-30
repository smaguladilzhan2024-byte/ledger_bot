from aiogram import BaseMiddleware
from aiogram.types import Update

from ..db.session import session_scope
from ..services import team as team_svc
from . import team


class Access(BaseMiddleware):
    """Кто может пользоваться ботом: владелец — всем, помощник — заказами и оплатами.

    Остальных бот молча игнорирует. Исключение — /start с одноразовой ссылкой-приглашением от владельца.
    """

    def __init__(self, owner_ids):
        self.owner_ids = set(owner_ids)
        team.OWNER_IDS.clear()
        team.OWNER_IDS.update(self.owner_ids)

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user is None:
            return None
        if user.id in self.owner_ids:
            data["role"] = "owner"
            return await handler(event, data)
        msg = event.message if isinstance(event, Update) else None
        cb = event.callback_query if isinstance(event, Update) else None
        name = team.helper_name(user.id)
        if name is None:
            text = (msg.text or "") if msg else ""
            if msg and msg.chat.type == "private" and text.startswith("/start inv_"):
                await self._accept(msg, user, text.split("inv_", 1)[1].strip())
            return None
        data["role"] = "helper"
        if cb and not team.allowed_callback(cb.data):
            await cb.answer(team.DENIED, show_alert=True)
            return None
        if msg and not team.allowed_text(msg.text):
            await msg.answer(team.DENIED)
            return None
        return await handler(event, data)

    async def _accept(self, msg, user, token):
        from .keyboards import main_menu
        full = " ".join(x for x in (user.first_name, user.last_name) if x) or user.username or "Помощник"
        with session_scope() as s:
            h = team_svc.accept_invite(s, token, user.id, full)
            name = h.name if h else None
        if not name:
            return  # чужая или старая ссылка — молчим, как и для всех посторонних
        await team.set_helper_commands(msg.bot, user.id)
        await msg.answer(f"Здравствуйте, {name}! Вы помощник в боте учёта.\n"
                         "Можно: оформлять заказы (пришлите файл — бот сам посчитает страницы и цену), "
                         "принимать оплату, смотреть клиентов и должников, считать в калькуляторе.\n"
                         "Владелец видит каждый ваш заказ и оплату.", reply_markup=main_menu("helper"))
        await team.report(msg.bot, user, "подключился как помощник.")
