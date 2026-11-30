"""Помощник (брат, сотрудник): приглашение по ссылке, ограниченные права, уведомления владельцу."""
import re
from datetime import timedelta

from aiogram.methods import SendMessage, SetMyCommands
from aiogram.types import User
from sqlalchemy import select

from ledger_bot.db.models import HelperInvite, Order, Payment
from ledger_bot.db.session import session_scope
from ledger_bot.services import clients as client_svc, team as team_svc
from ledger_bot.timeutil import now
from .conftest import svc
from .test_bot_flow import OWNER, Harness, run

BROTHER = 222
STRANGER = 333


def _harness():
    h = Harness()
    h.bot._me = User(id=1, is_bot=True, first_name="bot", username="adasan_bot")
    return h


def _user(uid, name):
    return {"id": uid, "is_bot": False, "first_name": name}


async def _invite(h) -> str:
    await h.tap("tm:inv")
    link = re.search(r"https://t\.me/adasan_bot\?start=(inv_\S+)", h.last_text())
    assert link
    return link.group(1)


async def _start_as(h, uid, name, payload):
    h.n += 1
    await h._feed({"message": {**h._msg(uid, text=f"/start {payload}"), "from": _user(uid, name)}})


def _sent_to(h, chat_id, since=0):
    return [c.text for c in h.session.calls[since:] if isinstance(c, SendMessage) and c.chat_id == chat_id]


def test_invite_link_makes_helper_once_and_owner_is_told(db):
    async def scenario():
        h = _harness()
        await h.tap("tm:list")
        assert "Пока никого" in h.last_text()
        payload = await _invite(h)
        await h.say("/menu", uid=STRANGER)                     # посторонний — тишина
        before = len(h.session.calls)
        await h.say("/start inv_wrong", uid=STRANGER)
        assert len(h.session.calls) == before
        await _start_as(h, BROTHER, "Ерлан", payload)
        welcome = _sent_to(h, BROTHER, before)
        to_owner = _sent_to(h, OWNER, before)
        cmds = [c for c in h.session.calls[before:] if isinstance(c, SetMyCommands)]
        before = len(h.session.calls)
        await _start_as(h, STRANGER, "Чужой", payload)       # ссылка одноразовая
        reused = len(h.session.calls) - before
        await h.tap("tm:list")
        return welcome, to_owner, cmds, reused, h.last_text()
    welcome, to_owner, cmds, reused, listing = run(scenario())
    assert welcome and "Вы помощник" in welcome[0]
    assert to_owner == ["👤 Ерлан: подключился как помощник."]
    names = {c.command for c in cmds[0].commands}
    assert "order" in names and "pay" in names and not names & {"finance", "stats", "catalog", "backup", "settings"}
    assert reused == 0 and "• Ерлан" in listing


def test_old_invite_does_not_work(db):
    with session_scope() as s:
        token = team_svc.create_invite(s)
    with session_scope() as s:
        s.get(HelperInvite, token).created_at = now() - timedelta(hours=25)
    with session_scope() as s:
        assert team_svc.accept_invite(s, token, BROTHER, "Ерлан") is None


def test_helper_can_order_and_take_payment_owner_gets_notified(db):
    with session_scope() as s:
        cid = client_svc.create_client(s, "Азамат").id
        single = svc(s, "Односторонняя печать").id
        team_svc.accept_invite(s, team_svc.create_invite(s), BROTHER, "Ерлан")

    async def scenario():
        h = _harness()
        await h.say("/start", uid=BROTHER)
        menu = h.session.calls[-1].reply_markup
        before = len(h.session.calls)
        await h.say("Создать заказ", uid=BROTHER)
        await h.tap(f"oc:{cid}", uid=BROTHER)
        await h.tap("oi:c:1", uid=BROTHER)
        await h.tap(f"oi:s:{single}", uid=BROTHER)
        await h.say("10", uid=BROTHER)
        await h.tap("od:done", uid=BROTHER)
        await h.tap("od:ok", uid=BROTHER)
        order_note = _sent_to(h, OWNER, before)
        with session_scope() as s:
            oid = s.scalar(select(Order)).id
        before = len(h.session.calls)
        await h.tap(f"pay:o:{oid}", uid=BROTHER)
        await h.tap("pa:full", uid=BROTHER)
        await h.tap("pk:ok", uid=BROTHER)
        pay_note = _sent_to(h, OWNER, before)
        return menu, order_note, pay_note
    menu, order_note, pay_note = run(scenario())
    buttons = [b.text for row in menu.keyboard for b in row]
    assert "Создать заказ" in buttons and "Приём оплаты" in buttons
    assert "Финансовая статистика" not in buttons and "Настройки" not in buttons and "Каталог услуг" not in buttons
    assert len(order_note) == 1 and order_note[0].startswith("👤 Ерлан: оформил(а) заказ.") and "Азамат" in order_note[0]
    assert len(pay_note) == 1 and "принял(а) оплату 350 ₸ от Азамат" in pay_note[0]
    with session_scope() as s:
        assert s.scalar(select(Payment)).amount_minor == 35000


def test_helper_cannot_open_owner_sections_and_owner_actions_are_not_reported(db):
    with session_scope() as s:
        team_svc.accept_invite(s, team_svc.create_invite(s), BROTHER, "Ерлан")

    async def scenario():
        h = _harness()
        denied = []
        for text in ("Финансовая статистика", "Настройки", "Каталог услуг", "Экспорт", "/stats", "/backup"):
            before = len(h.session.calls)
            await h.say(text, uid=BROTHER)
            denied.append(_sent_to(h, BROTHER, before))
        alerts = []
        for data in ("st:month", "cg:home", "bk:new", "tm:inv", "cl:wo:1", "cl:cx:1", "cl:rf:1"):
            before = len(h.session.calls)
            await h.tap(data, uid=BROTHER)
            alerts.append([getattr(c, "text", None) for c in h.session.calls[before:]])
        before = len(h.session.calls)
        await h.say("/start")                                   # владелец — ничего не пишется «о себе»
        owner_calls = h.session.calls[before:]
        return denied, alerts, owner_calls
    denied, alerts, owner_calls = run(scenario())
    assert all(d == ["Это может только владелец."] for d in denied)
    assert all(a == ["Это может только владелец."] for a in alerts)
    assert len(owner_calls) == 1


def test_removed_helper_loses_access(db):
    with session_scope() as s:
        h_id = team_svc.accept_invite(s, team_svc.create_invite(s), BROTHER, "Ерлан").id

    async def scenario():
        h = _harness()
        await h.tap(f"tm:rm:{h_id}")
        await h.tap(f"tm:rmy:{h_id}")
        done = h.last_text()
        before = len(h.session.calls)
        await h.say("/start", uid=BROTHER)
        return done, len(h.session.calls) - before
    done, after = run(scenario())
    assert "Ерлан отключён" in done and after == 0
