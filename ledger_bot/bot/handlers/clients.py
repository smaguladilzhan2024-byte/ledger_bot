import uuid

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from ...db.models import Order
from ...db.session import session_scope
from ...errors import ServiceError
from ...money import fmt_money, parse_money
from ...timeutil import today
from ...services import balance, clients as client_svc, orders as order_svc, payments as pay_svc, reminders
from .. import clientpick, sendlinks
from ..common import show
from ..format import client_text, fmt_dt, order_text
from ..keyboards import CANCEL, ikb

router = Router()


def _order(s, oid: int) -> Order:
    o = s.get(Order, oid)
    if not o:
        raise ServiceError("Заказ не найден.")
    return o


class ClientFlow(StatesGroup):
    search = State()
    new_name = State()
    new_phone = State()
    edit = State()
    writeoff = State()
    refund = State()
    merge = State()


async def start_clients(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(ClientFlow.search)  # можно просто написать имя
    with session_scope() as s:
        dup, archived = len(client_svc.duplicates(s)), len(client_svc.listing(s, archived=True))
    rows = [[("📋 Все клиенты", "cl:list:0")], [("Новый клиент", "cl:new")]]
    if archived:
        rows.append([(f"Архив: {archived}", "cl:arch:0")])
    if dup:
        rows.append([(f"⚠️ Одинаковые имена: {dup}", "cl:dup")])
    await message.answer("Клиенты. Напишите имя или телефон, чтобы найти, или выберите кнопку.",
                         reply_markup=ikb(rows))


DEBTORS_PAGE = 15


def _debtors_view(n: int):
    with session_scope() as s:
        rows = [(c.id, c.name, d, since) for c, d, since in client_svc.debtors_with_since(s)]
    if not rows:
        return "Должников нет.", None
    total = sum(r[2] for r in rows)
    pages = (len(rows) + DEBTORS_PAGE - 1) // DEBTORS_PAGE
    n = max(0, min(n, pages - 1))
    kb = [[(f"{name} — {fmt_money(d)} (с {since:%d.%m}, {(today() - since).days} дн.)", f"cl:c:{i}")]
          for i, name, d, since in rows[n * DEBTORS_PAGE:(n + 1) * DEBTORS_PAGE]]
    kb = [[("📨 Написать всем должникам", "cl:ask")]] + kb + clientpick.pager(n, pages, "cl:debt:")
    return (f"Должники: {len(rows)}, общий долг {fmt_money(total)}\n"
            "Сверху те, кто должен дольше всех. Это ещё не полученные деньги."
            + (f"\nСтраница {n + 1} из {pages}." if pages > 1 else "")), ikb(kb)


async def start_debtors(message: Message, state: FSMContext):
    text, kb = _debtors_view(0)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.regexp(r"^cl:debt:\d+$"))
async def debtors_page(cb: CallbackQuery, state: FSMContext):
    await show(cb, *_debtors_view(int(cb.data.split(":")[2])))


# ---------- сообщения всем должникам ----------
SEND_PAGE = 8  # сообщений за одно нажатие, чтобы не упереться в лимит Telegram


@router.callback_query(F.data == "cl:ask")
async def ask_send_all(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await cb.message.answer(
        "Как написать должникам?\n\n"
        "Каждому — отдельное сообщение на человека: сумма, дата и файл. Под ним кнопки Telegram и WhatsApp, "
        "текст уже набран, вам остаётся выбрать чат и отправить.\n\n"
        "Одним сообщением — общий список для группы. Его увидят все участники, вместе с суммами.",
        reply_markup=ikb([[("Каждому, по-русски", "cl:all:ru:0"), ("Каждому, қазақша", "cl:all:kz:0")],
                          [("Одним, по-русски", "cl:grp:ru"), ("Одним, қазақша", "cl:grp:kz")]]))


def _personal(e: dict, lang: str):
    """(текст для показа, кнопки, запасные кнопки) для одного должника."""
    full = reminders.personal_text(e, lang)
    shorter = [reminders.personal_text(e, lang, n) for n in range(len(e["orders"]) - 1, 0, -1)]
    kb, spare = sendlinks.keyboard([full, *shorter], e["phone"], copy_text=full)
    return full, kb, spare


@router.callback_query(F.data.regexp(r"^cl:all:(ru|kz):\d+$"))
async def send_all(cb: CallbackQuery, state: FSMContext):
    _, _, lang, start = cb.data.split(":")
    start = int(start)
    with session_scope() as s:
        entries = reminders.all_entries(s, today())
    await cb.answer()
    if not entries[start:]:
        await cb.message.answer("Должников нет." if not entries else "Это были все должники.")
        return
    for i, e in enumerate(entries[start:start + SEND_PAGE], start + 1):
        text, kb, spare = _personal(e, lang)
        parts = reminders.split_for_telegram(text, reminders.TELEGRAM_SAFE_LEN)
        for k, part in enumerate(parts):
            last = k == len(parts) - 1
            head = f"{i} из {len(entries)}. {reminders.esc(e['name'])} — {fmt_money(e['debt'])}\n" if k == 0 else ""
            await sendlinks.answer(cb.message, f"{head}<code>{reminders.esc(part)}</code>",
                                   kb if last else None, spare if last else None)
    left = len(entries) - start - SEND_PAGE
    if left > 0:
        await cb.message.answer(f"Осталось должников: {left}.", reply_markup=ikb(
            [[("Показать следующих", f"cl:all:{lang}:{start + SEND_PAGE}")]]))


@router.callback_query(F.data.regexp(r"^cl:grp:(ru|kz)$"))
async def send_group(cb: CallbackQuery, state: FSMContext):
    with session_scope() as s:
        entries = reminders.all_entries(s, today())
    await cb.answer()
    if not entries:
        await cb.message.answer("Должников нет.")
        return
    parts = reminders.split_for_telegram(reminders.group_text(entries, cb.data.split(":")[2]),
                                         reminders.TELEGRAM_SAFE_LEN)
    for part in parts:
        kb, spare = sendlinks.keyboard([part], copy_text=part)
        note = "" if kb and kb != spare else "Текст длинный: нажмите на него, чтобы скопировать.\n"
        await sendlinks.answer(cb.message, f"{note}<code>{reminders.esc(part)}</code>", kb, spare)


# ---------- список, архив ----------
@router.callback_query(F.data.regexp(r"^cl:(list|arch)(:\d+)?$"))
async def list_clients(cb: CallbackQuery, state: FSMContext):
    _, kind, *n = cb.data.split(":")
    with session_scope() as s:
        text, rows = clientpick.page(s, int(n[0]) if n else 0, pick_prefix="cl:c:", nav=f"cl:{kind}:",
                                     archived=kind == "arch")
    await show(cb, text, ikb(rows) if rows else None)


# ---------- объединение дублей ----------
@router.callback_query(F.data == "cl:dup")
async def list_duplicates(cb: CallbackQuery, state: FSMContext):
    with session_scope() as s:
        rows = []
        for group in client_svc.duplicates(s):
            keep = max(group, key=lambda c: (not c.is_archived, client_svc.orders_count(s, c.id), -c.id))
            rows += [[(f"{c.name}: №{c.id} → №{keep.id}", f"cl:mt:{keep.id}:{c.id}")] for c in group if c is not keep]
    await show(cb, "Карточки с одинаковыми именами. Нажмите, чтобы сравнить и объединить. "
                   "Если это разные люди, ничего не делайте." if rows else "Одинаковых имён нет.",
               ikb(rows[:50]) if rows else None)


@router.callback_query(F.data.regexp(r"^cl:mg:\d+$"))
async def merge_pick(cb: CallbackQuery, state: FSMContext):
    with session_scope() as s:
        c = client_svc.get_client(s, int(cb.data.split(":")[2]))
        text, rows = clientpick.build(s, c.name, pick_prefix=f"cl:mt:{c.id}:", create_cb=None,
                                      archived_ok=True, exclude=c.id)
        name, cid = c.name, c.id
    await state.clear()
    await state.set_state(ClientFlow.merge)
    await state.update_data(cid=cid)
    await show(cb, f"С какой карточкой объединить «{name}»? "
               + ("Выберите или напишите другое имя." if rows else "Напишите имя второй карточки."),
               ikb(rows + [[("Назад", f"cl:c:{cid}")]]))


@router.message(ClientFlow.merge, F.text)
async def merge_find(message: Message, state: FSMContext):
    cid = (await state.get_data())["cid"]
    with session_scope() as s:
        text, rows = clientpick.build(s, message.text, pick_prefix=f"cl:mt:{cid}:", create_cb=None,
                                      archived_ok=True, exclude=cid)
    await message.answer(text, reply_markup=ikb(rows + [[("Назад", f"cl:c:{cid}")]]))


@router.callback_query(F.data.regexp(r"^cl:mt:\d+:\d+$"))
async def merge_confirm(cb: CallbackQuery, state: FSMContext):
    keep, other = map(int, cb.data.split(":")[2:])
    with session_scope() as s:
        a, b = client_svc.get_client(s, keep), client_svc.get_client(s, other)
        if a.id == b.id:
            raise ServiceError("Эти карточки уже объединены.")
        text = (f"Останется: {clientpick.describe(s, a)}\nИсчезнет из списка: {clientpick.describe(s, b)}\n\n"
                "Все заказы, оплаты и долги второй карточки перейдут в первую. Отменить это кнопкой нельзя.")
        keep, other = a.id, b.id
    await show(cb, text, ikb([[("Объединить", f"cl:my:{keep}:{other}")],
                              [("Оставить другую карточку", f"cl:mt:{other}:{keep}")],
                              [("Не объединять", f"cl:c:{keep}")]]))


@router.callback_query(F.data.regexp(r"^cl:my:\d+:\d+$"))
async def merge_do(cb: CallbackQuery, state: FSMContext):
    keep, other = map(int, cb.data.split(":")[2:])
    with session_scope() as s:
        cid = client_svc.merge_clients(s, other, keep).id
    await state.clear()
    await show_client(cb, cid, "Карточки объединены.\n\n")


@router.callback_query(F.data == "cl:find")
async def find_prompt(cb: CallbackQuery, state: FSMContext):
    await state.set_state(ClientFlow.search)
    await show(cb, "Введите часть имени или телефона:", ikb([CANCEL]))


@router.message(ClientFlow.search, F.text)
async def find(message: Message, state: FSMContext):
    await state.update_data(typed=message.text.strip())
    with session_scope() as s:
        text, rows = clientpick.build(
            s, message.text, pick_prefix="cl:c:", create_cb="cl:mk", archived_ok=True)
    await message.answer(text, reply_markup=ikb(rows))


@router.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def find_anytime(message: Message, state: FSMContext):
    """Имя можно написать в любой момент, если не идёт оформление заказа или другой ввод."""
    if await state.get_data():
        return
    await state.set_state(ClientFlow.search)
    await find(message, state)


@router.callback_query(F.data.in_({"cl:mk", "cl:force"}), ClientFlow.search)
async def create_from_search(cb: CallbackQuery, state: FSMContext):
    typed = ((await state.get_data()).get("typed") or "").strip()
    if not typed:
        await cb.answer("Напишите имя клиента ещё раз.", show_alert=True)
        return
    await state.update_data(name=typed)
    await state.set_state(ClientFlow.new_phone)
    await show(cb, f"Создаю клиента «{typed}». Телефон (или нажмите «Пропустить»):",
               ikb([[("Пропустить", "cl:skip")], CANCEL]))


@router.callback_query(F.data == "cl:new")
async def new_prompt(cb: CallbackQuery, state: FSMContext):
    await state.set_state(ClientFlow.new_name)
    await show(cb, "Имя клиента:", ikb([CANCEL]))


@router.message(ClientFlow.new_name, F.text)
async def new_name(message: Message, state: FSMContext):
    if not message.text.strip() or len(message.text.strip()) > 80:
        await message.answer("Имя: от 1 до 80 символов.")
        return
    with session_scope() as s:
        same = clientpick.same_name(s, message.text, pick_prefix="cl:c:", force_cb="cl:force", archived_ok=True)
    if same:
        await state.update_data(typed=message.text.strip())
        await state.set_state(ClientFlow.search)
        await message.answer(same[0], reply_markup=ikb(same[1] + [CANCEL]))
        return
    await state.update_data(name=message.text.strip())
    await state.set_state(ClientFlow.new_phone)
    await message.answer("Телефон (или нажмите «Пропустить»):", reply_markup=ikb([[("Пропустить", "cl:skip")], CANCEL]))


async def _create(event, state, phone):
    data = await state.get_data()
    with session_scope() as s:
        c = client_svc.create_client(s, data["name"], phone)
        cid = c.id
        text = client_text(s, cid)
    await state.clear()
    await show(event, "Клиент создан.\n" + text, _card_kb(cid, 0, 0, False))


@router.callback_query(F.data == "cl:skip", ClientFlow.new_phone)
async def skip_phone(cb: CallbackQuery, state: FSMContext):
    await _create(cb, state, None)


@router.message(ClientFlow.new_phone, F.text)
async def got_phone(message: Message, state: FSMContext):
    await _create(message, state, message.text)


def _card_kb(cid, debt, credit, archived):
    rows = [[("Принять оплату", f"pay:c:{cid}"), ("Заказы", f"cl:o:{cid}")],
            [("История", f"cl:h:{cid}")]]
    if debt > 0:
        rows.append([("Сообщение клиенту о долге", f"cl:m:{cid}")])
    if credit > 0:
        rows.append([("Вернуть переплату", f"cl:rf:{cid}")])
    rows.append([("Имя", f"cl:e:name:{cid}"), ("Телефон", f"cl:e:phone:{cid}"), ("Заметка", f"cl:e:note:{cid}")])
    rows.append([("Объединить с дублем", f"cl:mg:{cid}")])
    rows.append([("Вернуть из архива", f"cl:un:{cid}")] if archived else [("В архив", f"cl:ar:{cid}")])
    return ikb(rows)


async def show_client(event, cid, head=""):
    with session_scope() as s:
        c = client_svc.get_client(s, cid)
        cid = c.id  # кнопка старого дубля открывает объединённую карточку
        text = head + client_text(s, cid)
        debt, credit, arch = balance.client_debt(s, cid), balance.client_credit(s, cid), c.is_archived
    await show(event, text, _card_kb(cid, debt, credit, arch))


@router.callback_query(F.data.startswith("cl:c:"))
async def client_card(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_client(cb, int(cb.data.split(":")[2]))


@router.callback_query(F.data.regexp(r"^cl:m:\d+$"))
async def client_message(cb: CallbackQuery, state: FSMContext):
    """Готовое сообщение клиенту со всеми долгами, по-русски и по-казахски.

    Каждый текст приходит отдельным сообщением в блоке кода: в Telegram на компьютере у блока есть
    кнопка «Копировать», на телефоне достаточно нажать на текст. Короткий текст дополнительно
    копируется кнопкой под сообщением.
    """
    cid = int(cb.data.split(":")[2])
    with session_scope() as s:
        entry = reminders.client_entry(s, client_svc.get_client(s, cid).id, today())
    await cb.answer()
    if not entry:
        await cb.message.answer("У этого клиента сейчас нет долга.")
        return
    await cb.message.answer(
        f"Сообщение клиенту: все неоплаченные заказы ({len(entry['orders'])}), "
        f"долг {fmt_money(entry['debt'])}.\n"
        "Кнопки «Telegram» и «WhatsApp» открывают чат с набранным текстом. "
        "Или скопируйте: на телефоне нажмите на текст, на компьютере — «Копировать» в углу блока.")
    for lang, title, btn in (("ru", "По-русски:", "Скопировать по-русски"), ("kz", "Қазақша:", "Қазақша көшіру")):
        text = reminders.personal_text(entry, lang)
        shorter = [reminders.personal_text(entry, lang, n) for n in range(len(entry["orders"]) - 1, 0, -1)]
        links, spare = sendlinks.keyboard([text, *shorter], entry["phone"], btn, text)
        parts = reminders.split_for_telegram(text)
        for i, part in enumerate(parts):
            head = title if len(parts) == 1 else f"{title} (часть {i + 1} из {len(parts)})"
            last = i == len(parts) - 1
            await sendlinks.answer(cb.message, f"{head}\n<pre>{reminders.esc(part)}</pre>",
                                   links if last else None, spare if last else None)


@router.callback_query(F.data.startswith("cl:h:"))
async def client_history(cb: CallbackQuery, state: FSMContext):
    with session_scope() as s:
        cid = client_svc.get_client(s, int(cb.data.split(":")[2])).id
        ev = client_svc.history(s, cid)[:25]
    lines = [f"{fmt_dt(e['dt'])}  {e['text']}: {'+' if e['amount'] > 0 else ''}{fmt_money(e['amount'])}" for e in ev]
    await show(cb, "История (последние 25):\n\n" + ("\n".join(lines) or "Пока пусто."),
               ikb([[("Назад", f"cl:c:{cid}")]]))


@router.callback_query(F.data.startswith("cl:o:"))
async def client_orders(cb: CallbackQuery, state: FSMContext):
    with session_scope() as s:
        cid = client_svc.get_client(s, int(cb.data.split(":")[2])).id
        rows = []
        for o in s.scalars(select(Order).where(Order.client_id == cid).order_by(Order.id.desc()).limit(20)):
            if o.status == "cancelled":
                label = f"№{o.id} {o.created_at:%d.%m} — отменён"
            else:
                d = balance.order_debt(s, o)
                label = f"№{o.id} {o.created_at:%d.%m} — {fmt_money(o.total_minor)}" + (f", долг {fmt_money(d)}" if d else ", оплачен")
            rows.append([(label, f"cl:od:{o.id}")])
    await show(cb, "Заказы (последние 20):" if rows else "Заказов нет.", ikb(rows + [[("Назад", f"cl:c:{cid}")]]))


@router.callback_query(F.data.startswith("cl:od:"))
async def order_card(cb: CallbackQuery, state: FSMContext):
    oid = int(cb.data.split(":")[2])
    with session_scope() as s:
        o = _order(s, oid)
        text, cid, active = order_text(s, o), o.client_id, o.status == "active"
        debt = balance.order_debt(s, o)
    rows = []
    if active and debt > 0:
        rows.append([("Принять оплату", f"pay:o:{oid}"), ("Списать долг", f"cl:wo:{oid}")])
    rows.append([("Прикрепить файл", f"fl:ao:{oid}"), ("Показать файлы и чеки", f"fl:show:{oid}")])
    if active:
        rows.append([("Отменить заказ", f"cl:cx:{oid}")])
    rows.append([("Назад", f"cl:o:{cid}" if cid else "x:cancel")])
    await show(cb, text, ikb(rows))


@router.callback_query(F.data.startswith("cl:cx:"))
async def cancel_ask(cb: CallbackQuery, state: FSMContext):
    oid = cb.data.split(":")[2]
    await show(cb, f"Отменить заказ №{oid}? Оплаченное станет переплатой клиента. Заказ останется в истории.",
               ikb([[("Да, отменить", f"cl:cxy:{oid}")], [("Нет", f"cl:od:{oid}")]]))


@router.callback_query(F.data.startswith("cl:cxy:"))
async def cancel_do(cb: CallbackQuery, state: FSMContext):
    oid = int(cb.data.split(":")[2])
    with session_scope() as s:
        order_svc.cancel_order(s, oid, "Отмена владельцем")
        o = s.get(Order, oid)
        text, cid = order_text(s, o), o.client_id
    await show(cb, "Заказ отменён.\n\n" + text, ikb([[("К клиенту", f"cl:c:{cid}")]] if cid else []) if cid else None)


@router.callback_query(F.data.startswith("cl:wo:"))
async def writeoff_ask(cb: CallbackQuery, state: FSMContext):
    oid = int(cb.data.split(":")[2])
    with session_scope() as s:
        o = _order(s, oid)
        if o.status != "active":
            raise ServiceError("Заказ отменён, списывать нечего.")
        debt = balance.order_debt(s, o)
    await state.set_state(ClientFlow.writeoff)
    await state.update_data(oid=oid, key=uuid.uuid4().hex)
    await show(cb, f"Долг по заказу №{oid}: {fmt_money(debt)}.\nСумма списания (не считается полученными деньгами):",
               ikb([CANCEL]))


@router.message(ClientFlow.writeoff, F.text)
async def writeoff_do(message: Message, state: FSMContext):
    data = await state.get_data()
    amount = parse_money(message.text)
    with session_scope() as s:
        pay_svc.write_off(s, order_id=data["oid"], amount_minor=amount, reason="Списание владельцем", key=data["key"])
        text = order_text(s, s.get(Order, data["oid"]))
    await state.clear()
    await message.answer("Списано.\n\n" + text)


@router.callback_query(F.data.startswith("cl:rf:"))
async def refund_ask(cb: CallbackQuery, state: FSMContext):
    with session_scope() as s:
        cid = client_svc.get_client(s, int(cb.data.split(":")[2])).id
        credit = balance.client_credit(s, cid)
    await state.set_state(ClientFlow.refund)
    await state.update_data(cid=cid, key=uuid.uuid4().hex)
    await show(cb, f"Переплата: {fmt_money(credit)}. Сколько вернуть клиенту?", ikb([CANCEL]))


@router.message(ClientFlow.refund, F.text)
async def refund_do(message: Message, state: FSMContext):
    data = await state.get_data()
    amount = parse_money(message.text)
    with session_scope() as s:
        pay_svc.refund_credit(s, client_id=data["cid"], amount_minor=amount, key=data["key"])
    await state.clear()
    await message.answer(f"Возврат {fmt_money(amount)} записан.")
    await show_client(message, data["cid"])


@router.callback_query(F.data.startswith("cl:e:"))
async def edit_ask(cb: CallbackQuery, state: FSMContext):
    _, _, field, cid = cb.data.split(":")
    await state.set_state(ClientFlow.edit)
    await state.update_data(field=field, cid=int(cid))
    hint = " (для очистки отправьте «-»)" if field != "name" else ""
    await show(cb, f"Новое значение{hint}:", ikb([CANCEL]))


@router.message(ClientFlow.edit, F.text)
async def edit_do(message: Message, state: FSMContext):
    data = await state.get_data()
    with session_scope() as s:
        client_svc.update_client(s, data["cid"], data["field"], message.text)
    await state.clear()
    await show_client(message, data["cid"])


@router.callback_query(F.data.regexp(r"^cl:(ar|un):\d+$"))
async def archive_toggle(cb: CallbackQuery, state: FSMContext):
    _, act, cid = cb.data.split(":")
    with session_scope() as s:
        client_svc.set_archived(s, int(cid), act == "ar")
    await show_client(cb, int(cid))
