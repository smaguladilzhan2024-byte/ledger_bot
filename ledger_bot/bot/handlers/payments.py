import uuid

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ...db.models import Order
from ...db.session import session_scope
from ...errors import ServiceError
from ...money import fmt_money, parse_money
from ...services import balance, clients as client_svc, payments as pay_svc
from .. import clientpick
from .. import team
from ..common import show
from ..keyboards import CANCEL, ikb

router = Router()


class PayFlow(StatesGroup):
    search = State()
    amount = State()


async def start_payment(message: Message, state: FSMContext):
    await state.clear()
    with session_scope() as s:
        everyone = client_svc.debtors(s)
        rows = [(c.id, c.name, d) for c, d in everyone[:15]]
    kb = [[(f"{n} — {fmt_money(d)}", f"pc:{i}")] for i, n, d in rows]
    kb.append([("📋 Все клиенты", "pc:all:0"), ("🔍 Найти", "pc:find")])
    kb.append(CANCEL)
    await state.set_state(PayFlow.search)  # можно просто написать имя
    more = f" Показаны 15 самых больших долгов из {len(everyone)}." if len(everyone) > 15 else ""
    await message.answer(("Кто платит? Выберите кнопкой или напишите имя клиента." + more if rows else
                          "Должников нет. Для предоплаты напишите имя клиента."), reply_markup=ikb(kb))


@router.callback_query(F.data == "pc:find")
async def find_prompt(cb: CallbackQuery, state: FSMContext):
    await state.set_state(PayFlow.search)
    await show(cb, "Введите часть имени или телефона:", ikb([CANCEL]))


@router.callback_query(F.data.regexp(r"^pc:all:\d+$"))
async def all_clients(cb: CallbackQuery, state: FSMContext):
    await state.set_state(PayFlow.search)
    with session_scope() as s:
        text, rows = clientpick.page(s, int(cb.data[7:]), pick_prefix="pc:", nav="pc:all:")
    await show(cb, text + "\nИли напишите имя.", ikb(rows + [CANCEL]))


@router.callback_query(F.data.regexp(r"^pc:un:\d+$"))
async def unarchive_and_pay(cb: CallbackQuery, state: FSMContext):
    with session_scope() as s:
        cid = client_svc.set_archived(s, int(cb.data[6:]), False).id
    await _begin(cb, state, cid)


@router.message(PayFlow.search, F.text)
async def find(message: Message, state: FSMContext):
    await state.update_data(typed=message.text.strip())
    with session_scope() as s:
        text, rows = clientpick.build(s, message.text, pick_prefix="pc:", create_cb="pc:mk")
    await message.answer(text, reply_markup=ikb(rows + [CANCEL]))


@router.callback_query(F.data == "pc:mk")
async def create_and_pay(cb: CallbackQuery, state: FSMContext):
    typed = ((await state.get_data()).get("typed") or "").strip()
    if not typed:
        await cb.answer("Напишите имя клиента ещё раз.", show_alert=True)
        return
    with session_scope() as s:
        cid = client_svc.get_or_create(s, typed).id
    await _begin(cb, state, cid)


async def _begin(event, state, cid, preselect=None):
    with session_scope() as s:
        cid = client_svc.get_client(s, cid).id  # кнопка старого дубля → объединённая карточка
    await state.clear()
    await state.update_data(cid=cid, selected=[preselect] if preselect else [], key=uuid.uuid4().hex)
    await _show_orders(event, state)


async def _show_orders(event, state):
    data = await state.get_data()
    with session_scope() as s:
        name = client_svc.get_client(s, data["cid"]).name
        open_ = [(o.id, o.created_at, d) for o, d in balance.open_orders(s, data["cid"])]
        credit = balance.client_credit(s, data["cid"])
    rows = []
    for oid, dt, d in open_:
        mark = "✅ " if oid in data["selected"] else ""
        rows.append([(f"{mark}№{oid} {dt:%d.%m} — долг {fmt_money(d)}", f"po:{oid}")])
    rows.append([("Далее", "po:next")])
    rows.append(CANCEL)
    if open_:
        text = (f"{name}\nОтметьте заказы, которые оплачивает клиент. "
                "Если ничего не отмечать, деньги пойдут на самые старые долги.")
    else:
        text = f"{name}\nОткрытых долгов нет — платёж будет учтён как предоплата."
    if credit > 0:
        text += f"\nПереплата клиента: {fmt_money(credit)}"
    await show(event, text, ikb(rows))


@router.callback_query(F.data.regexp(r"^pc:\d+$"))
async def pick_client(cb: CallbackQuery, state: FSMContext):
    await _begin(cb, state, int(cb.data[3:]))


@router.callback_query(F.data.startswith("pay:"))
async def from_card(cb: CallbackQuery, state: FSMContext):
    _, kind, val = cb.data.split(":")
    if kind == "c":
        await _begin(cb, state, int(val))
    else:
        with session_scope() as s:
            o = s.get(Order, int(val))
            if not o or o.client_id is None:
                raise ServiceError("Заказ не найден.")
            cid = o.client_id
        await _begin(cb, state, cid, int(val))


@router.callback_query(F.data.startswith("po:"))
async def toggle_order(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "cid" not in data:
        await cb.answer("Начните заново: «Приём оплаты»", show_alert=True)
        return
    val = cb.data[3:]
    if val == "next":
        with session_scope() as s:
            debt = sum(balance.order_debt(s, s.get(Order, oid)) for oid in data["selected"]) if data["selected"] \
                else balance.client_debt(s, data["cid"])
        await state.set_state(PayFlow.amount)
        kb = [[(f"Вся сумма: {fmt_money(debt)}", "pa:full")]] if debt > 0 else []
        await show(cb, f"Долг {'по выбранным' if data['selected'] else 'клиента'}: {fmt_money(debt)}.\nВведите сумму оплаты:",
                   ikb(kb + [CANCEL]))
        return
    oid = int(val)
    sel = [x for x in data["selected"] if x != oid] if oid in data["selected"] else data["selected"] + [oid]
    await state.update_data(selected=sel)
    await _show_orders(cb, state)


async def _confirm(event, state, amount):
    data = await state.get_data()
    await state.update_data(amount=amount)
    with session_scope() as s:
        name = client_svc.get_client(s, data["cid"]).name
    target = ("заказы: " + ", ".join(f"№{x}" for x in data["selected"])) if data["selected"] else "самые старые долги"
    await show(event, f"Принять {fmt_money(amount)} от клиента {name}?\nНаправить на: {target}.",
               ikb([[("Подтвердить", "pk:ok")], CANCEL]))


@router.callback_query(F.data == "pa:full")
async def pay_full(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "cid" not in data:
        await cb.answer("Начните заново: «Приём оплаты»", show_alert=True)
        return
    with session_scope() as s:
        debt = sum(balance.order_debt(s, s.get(Order, oid)) for oid in data["selected"]) if data["selected"] \
            else balance.client_debt(s, data["cid"])
    if debt <= 0:
        await cb.answer("Долга нет.", show_alert=True)
        return
    await _confirm(cb, state, debt)


@router.message(PayFlow.amount, F.text)
async def pay_amount(message: Message, state: FSMContext):
    await _confirm(message, state, parse_money(message.text))


@router.callback_query(F.data == "pk:ok")
async def pay_ok(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "amount" not in data:
        await cb.answer("Эта оплата уже проведена или отменена.", show_alert=True)
        return
    with session_scope() as s:
        data["cid"] = client_svc.get_client(s, data["cid"]).id  # карточку могли объединить во время ввода
        res = pay_svc.accept_payment(s, client_id=data["cid"], amount_minor=data["amount"],
                                     key=data["key"], order_ids=data["selected"] or None)
        lines = [f"Заказ №{oid}: {fmt_money(a)}" for oid, a in res.allocations]
        debt = balance.client_debt(s, data["cid"])
        credit = res.credit_after
        dup = res.duplicate
        pid = res.payment.id
        name = client_svc.get_client(s, data["cid"]).name
    await state.clear()
    text = ("Эта оплата уже была записана.\n" if dup else "Оплата принята.\n") + "\n".join(lines)
    text += f"\n\nОстаток долга клиента: {fmt_money(debt)}"
    if credit > 0:
        text += f"\nПереплата: {fmt_money(credit)}"
    await show(cb, text + "\n\nМожно сохранить чек: нажмите кнопку и пришлите скриншот или PDF.",
               ikb([[("Прикрепить чек", f"fl:rc:{pid}")]]))
    if not dup:
        await team.report(cb.bot, cb.from_user, f"принял(а) оплату {fmt_money(data['amount'])} от {name}.\n"
                          f"Остаток долга клиента: {fmt_money(debt)}")
