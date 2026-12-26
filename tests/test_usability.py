"""Удобство: убираемая клавиатура, клиенты не теряются и не двоятся, сообщения всем должникам."""
import sqlite3
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import ReplyKeyboardRemove
from sqlalchemy import select

from ledger_bot.bot import sendlinks
from ledger_bot.db import session as dbs
from ledger_bot.db.models import Client, Order
from ledger_bot.db.session import init_db, session_scope
from ledger_bot.errors import ServiceError
from ledger_bot.services import attachments, balance, clients as cs, orders, payments
from .conftest import svc
from .test_bot_flow import Harness, run


def _order(s, cid, key, qty=10000):
    sid = svc(s, "Односторонняя печать").id
    return orders.create_order(s, items=[{"sid": sid, "vid": None, "qty": qty}], client_id=cid, key=key)[0]


def _count():
    with session_scope() as s:
        return len(cs.listing(s))


def _html(h):
    return [c for c in h.session.calls if getattr(c, "parse_mode", None) == "HTML"]


def _urls(call):
    return [b.url for row in call.reply_markup.inline_keyboard for b in row if b.url]


# ---------- клавиатура ----------
@pytest.mark.parametrize("how", ["/hide", "⌨️ Скрыть кнопки"])
def test_keyboard_can_be_removed_and_input_is_kept(db, how):
    async def scenario():
        h = Harness()
        await h.say("Создать заказ")
        await h.say(how)
        removed = h.session.calls[-1].reply_markup
        await h.say("Данияр")                                  # заказ не сбросился, имя не принято за команду
        found = h.last_buttons()
        await h.say("/cancel")
        return removed, found, h.session.calls[-1].reply_markup
    removed, found, after_cancel = run(scenario())
    assert isinstance(removed, ReplyKeyboardRemove) and ("oc:mk" in [b[1] for b in found])
    assert after_cancel is None                                 # /cancel не возвращает скрытую клавиатуру


# ---------- клиенты не исчезают ----------
def test_all_clients_reachable_from_order_and_payment(db):
    with session_scope() as s:
        ids = {cs.create_client(s, f"Клиент {i:02d}").id for i in range(35)}

    async def scenario(menu, prefix):
        h = Harness()
        await h.say(menu)
        seen, cb = set(), f"{prefix}all:0"
        assert cb in [b[1] for b in h.last_buttons()]
        while cb:
            await h.tap(cb)
            btns = h.last_buttons()
            seen |= {int(d[3:]) for _, d in btns if d[3:].isdigit()}
            cb = next((d for t, d in btns if t.startswith("Дальше")), None)
        return seen
    assert run(scenario("Создать заказ", "oc:")) == ids
    assert run(scenario("Приём оплаты", "pc:")) == ids


def test_exact_match_is_never_cut_off_by_other_names(db):
    with session_scope() as s:
        for i in range(30):
            cs.create_client(s, f"Аа{i} Яна")
        cid = cs.create_client(s, "Яна").id

    async def scenario():
        h = Harness()
        await h.say("Создать заказ")
        await h.say("яна")
        return h.last_buttons()
    btns = run(scenario())
    assert btns[0][1] == f"oc:{cid}" and "oc:mk" not in [b[1] for b in btns]


@pytest.mark.parametrize("saved,typed", [("Алёна", "алена"), ("Қайрат", "Кайрат"), ("Әсел", "асел"),
                                         ("Иван  Петров", "иван петров")])
def test_search_ignores_letter_variants(db, saved, typed):
    with session_scope() as s:
        cid = cs.create_client(s, saved).id
        assert [c.id for c in cs.search(s, typed)] == [cid]


def test_search_by_phone_with_8_or_plus7(db):
    with session_scope() as s:
        cid = cs.create_client(s, "Ерлан", "+7 701 123-45-67").id
        for q in ("87011234567", "+7 701 123 45 67", "7011234", "4567"):
            assert [c.id for c in cs.search(s, q)] == [cid], q


# ---------- дубли не создаются ----------
def test_new_client_with_existing_name_asks_first(db):
    with session_scope() as s:
        cid = cs.create_client(s, "Азамат").id

    async def scenario():
        h = Harness()
        await h.say("Создать заказ")
        await h.tap("oc:new")
        await h.say("азамат ")
        asked = h.last_text(), h.last_buttons(), _count()
        await h.tap(f"oc:{cid}")
        picked = h.last_text()
        await h.say("Клиенты")
        await h.tap("cl:new")
        await h.say("Азамат")
        return asked, picked, h.last_buttons()
    (text, btns, n), picked, cl_btns = run(scenario())
    assert "уже есть" in text and n == 1 and btns[0][1] == f"oc:{cid}" and "Новый заказ — Азамат" in picked
    assert cl_btns[0][1] == f"cl:c:{cid}" and "cl:force" in [b[1] for b in cl_btns] and _count() == 1


def test_double_tap_does_not_make_second_client_but_namesake_is_possible(db):
    async def scenario():
        h = Harness()
        await h.say("Создать заказ")
        await h.say("Дана")
        await h.tap("oc:mk")
        await h.tap("oc:mk")
        once = _count()
        await h.say("Создать заказ")
        await h.tap("oc:new")
        await h.say("Дана")
        await h.tap("oc:force")
        await h.tap("oc:force")
        return once, _count()
    assert run(scenario()) == (1, 2)


def test_archived_client_is_offered_instead_of_duplicate(db):
    with session_scope() as s:
        cid = cs.create_client(s, "Марат").id
        cs.set_archived(s, cid, True)

    async def scenario(menu, prefix):
        with session_scope() as s:
            cs.set_archived(s, cid, True)
        h = Harness()
        await h.say(menu)
        await h.say("Марат")
        btns = h.last_buttons()
        await h.tap(f"{prefix}un:{cid}")
        return btns, h.last_text()
    for menu, prefix in (("Создать заказ", "oc:"), ("Приём оплаты", "pc:")):
        btns, text = run(scenario(menu, prefix))
        assert btns[0][1] == f"{prefix}un:{cid}" and f"{prefix}mk" not in [b[1] for b in btns] and "Марат" in text
    with session_scope() as s:
        assert not s.get(Client, cid).is_archived


# ---------- объединение ----------
def test_merge_moves_everything_and_old_buttons_still_work(db):
    with session_scope() as s:
        a, b = cs.create_client(s, "Азамат").id, cs.create_client(s, "Азамат", "87011234567").id
        _order(s, a, "k1")                                      # долг 350
        payments.accept_payment(s, client_id=b, amount_minor=50000, key="p1")   # переплата 500 у дубля

    async def scenario():
        h = Harness()
        await h.say("Клиенты")
        assert "cl:dup" in [x[1] for x in h.last_buttons()]
        await h.tap("cl:dup")
        assert h.last_buttons()[0][1] == f"cl:mt:{a}:{b}"
        await h.tap(f"cl:mt:{a}:{b}")
        confirm = h.last_text()
        await h.tap(f"cl:my:{a}:{b}")
        await h.tap(f"cl:my:{a}:{b}")                           # повторное нажатие ничего не ломает
        await h.tap(f"cl:c:{b}")                                # старая кнопка дубля
        card = h.last_text()
        await h.tap(f"pay:c:{b}")
        return confirm, card, h.last_text()
    confirm, card, pay = run(scenario())
    assert "Останется: Азамат" in confirm and "Отменить это кнопкой нельзя" in confirm
    assert "Переплата: 150 ₸" in card and "87011234567" in card and "150 ₸" in pay
    with session_scope() as s:
        assert [c.id for c in cs.search(s, "Азамат")] == [a] and cs.duplicates(s) == []
        assert balance.client_debt(s, a) == 0 and balance.client_credit(s, b) == 0
        assert _order(s, b, "k2").client_id == a                # заказ, начатый на дубль, уходит в основную
        with pytest.raises(ServiceError):
            cs.merge_clients(s, b, a)


def test_helper_cannot_merge_or_unarchive(db):
    from ledger_bot.bot import team
    for data in ("cl:mg:1", "cl:mt:1:2", "cl:my:1:2", "cl:dup", "oc:un:1", "pc:un:1"):
        assert not team.allowed_callback(data)
    for data in ("cl:all:ru:0", "cl:grp:kz", "cl:mk", "oc:all:0", "pc:all:1", "cl:m:1"):
        assert team.allowed_callback(data)


def test_old_database_gets_merge_column(tmp_path):
    path = str(tmp_path / "old.db")
    init_db(path)
    dbs.dispose_engine()
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE clients DROP COLUMN merged_into_id")
    con.execute("INSERT INTO clients (name, is_archived, created_at) VALUES ('Старый', 0, '2026-01-01 10:00:00')")
    con.commit()
    con.close()
    init_db(path)
    with session_scope() as s:
        assert [c.name for c in cs.listing(s)] == ["Старый"]


# ---------- сообщения всем должникам ----------
def test_message_for_every_debtor_with_file_and_send_buttons(db):
    with session_scope() as s:
        for i in range(10):
            cid = cs.create_client(s, f"Клиент {i}", "8 701 123 45 67" if i == 0 else None).id
            o = _order(s, cid, f"k{i}")
            attachments.add(s, order_id=o.id, media="document", file_id="F", unique_id=f"u{i}", file_name=f"реферат {i}.pdf")
        cs.create_client(s, "Без долга")

    async def scenario():
        h = Harness()
        await h.say("Должники")
        assert h.last_buttons()[0][1] == "cl:ask"
        await h.tap("cl:ask")
        assert "cl:all:ru:0" in [b[1] for b in h.last_buttons()]
        await h.tap("cl:all:ru:0")
        nxt = h.last_buttons()[0][1]
        await h.tap(nxt)
        return nxt, _html(h)
    nxt, msgs = run(scenario())
    assert nxt == "cl:all:ru:8" and len(msgs) == 10
    for i, m in enumerate(msgs):
        assert f"Клиент {i}, привет!" in m.text and f"реферат {i}.pdf" in m.text and "350 ₸" in m.text
    tg, wa, by_phone = _urls(msgs[0])
    assert parse_qs(urlparse(tg).query)["url"][0].startswith("Клиент 0, привет!")
    assert wa.startswith("https://wa.me/77011234567?text=") and by_phone.startswith("https://t.me/+77011234567?text=")
    assert _urls(msgs[1])[1].startswith("https://wa.me/?text=")


def test_one_message_for_group(db):
    with session_scope() as s:
        for n in ("Алия", "Марат"):
            _order(s, cs.create_client(s, n).id, n)

    async def scenario():
        h = Harness()
        await h.tap("cl:grp:ru")
        await h.tap("cl:grp:kz")
        return _html(h)
    ru, kz = run(scenario())
    assert "• Алия — 350 ₸" in ru.text and "• Марат — 350 ₸" in ru.text and "Скиньте" in ru.text
    assert "• Алия — 350 тг" in kz.text and _urls(ru)


def test_links_shorten_long_text_and_fallback_when_telegram_refuses(db):
    with session_scope() as s:
        cid = cs.create_client(s, "Азамат").id
        for i in range(40):
            _order(s, cid, f"k{i}")
    h = Harness()
    real, refused = h.session.make_request, []

    async def scenario(refuse):
        async def request(bot, method, timeout=None):
            kb = getattr(method, "reply_markup", None)
            if refuse and kb and any(getattr(b, "url", None) for r in getattr(kb, "inline_keyboard", []) for b in r):
                refused.append(method)
                raise TelegramBadRequest(method=method, message="BUTTON_URL_INVALID")
            return await real(bot, method, timeout)
        h.session.make_request = request
        await h.tap("cl:all:ru:0")
        return _html(h)[-1]
    ok = run(scenario(False))
    assert all(len(u) <= sendlinks.URL_MAX for u in _urls(ok))
    assert "и ещё заказов" in unquote(_urls(ok)[0]) and "Всего 14 000 ₸" in unquote(_urls(ok)[0])
    assert "и ещё заказов" not in ok.text                       # сам текст в сообщении полный
    assert "Азамат" in run(scenario(True)).text and refused     # без ссылок, но сообщение дошло


@pytest.mark.parametrize("raw,want", [("8 701 123 45 67", "77011234567"), ("+7(701)1234567", "77011234567"),
                                      ("7011234567", "77011234567"), ("123", None), (None, None)])
def test_phone_digits(raw, want):
    assert sendlinks.phone_digits(raw) == want


# ---------- прочее ----------
def test_name_can_be_typed_any_time(db):
    with session_scope() as s:
        cid = cs.create_client(s, "Гульнар").id

    async def scenario():
        h = Harness()
        await h.say("гульнар")
        return h.last_buttons()
    assert run(scenario())[0][1] == f"cl:c:{cid}"


def test_file_sent_while_ordering_is_kept_with_the_order(db):
    with session_scope() as s:
        cid, sid = cs.create_client(s, "Ерлан").id, svc(s, "Односторонняя печать").id

    async def scenario():
        h = Harness()
        await h.say("Создать заказ")
        await h.send_file("a.pdf")                              # пока выбирается клиент
        await h.tap(f"oc:{cid}")
        await h.send_file("b.pdf")                              # пока выбирается услуга
        await h.tap(f"oi:s:{sid}")
        await h.say("10")
        await h.tap("od:done")
        await h.tap("od:ok")
    run(scenario())
    with session_scope() as s:
        o = s.scalar(select(Order))
        assert o.client_id == cid and {a.file_name for a in attachments.for_order(s, o.id)} == {"a.pdf", "b.pdf"}
