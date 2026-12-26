from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import BotCommand, CallbackQuery, Message, ReplyKeyboardRemove

from ...db.session import session_scope
from ...money import fmt_money
from ...services import clients as client_svc
from ..common import show
from ..keyboards import HIDE_KEYBOARD, MENU_ITEMS, ikb, main_menu
from ..remind import build_message
from . import catalog, clients, finance, orders, payments, settings

router = Router()

ACTIONS = {
    "Создать заказ": orders.start_order,
    "Клиенты": clients.start_clients,
    "Должники": clients.start_debtors,
    "Приём оплаты": payments.start_payment,
    "Каталог услуг": catalog.start_catalog,
    "Калькулятор": orders.start_calc,
    "Доходы и расходы": finance.start_fin,
    "Финансовая статистика": finance.start_stats,
    "Экспорт": settings.start_export,
    "Настройки": settings.start_settings,
}
assert set(ACTIONS) == set(MENU_ITEMS)

# Команды для кнопки «Меню» слева от поля ввода (как у других ботов): работают и на телефоне, и на компьютере.
# (команда, подпись в списке, кнопка главного меню или своё действие)
COMMANDS = [
    ("menu", "🏠 Главное меню", None),
    ("order", "🧾 Создать заказ", "Создать заказ"),
    ("clients", "👥 Клиенты", "Клиенты"),
    ("debtors", "⏳ Должники", "Должники"),
    ("pay", "💰 Приём оплаты", "Приём оплаты"),
    ("calc", "🧮 Калькулятор", "Калькулятор"),
    ("catalog", "📋 Каталог услуг", "Каталог услуг"),
    ("finance", "💸 Доходы и расходы", "Доходы и расходы"),
    ("stats", "📊 Финансовая статистика", "Финансовая статистика"),
    ("remind", "🔔 Долги: напоминание сейчас", None),
    ("export", "📤 Экспорт в Excel (CSV)", "Экспорт"),
    ("backup", "💾 Резервная копия базы", None),
    ("restore", "♻️ Восстановить из копии", None),
    ("settings", "⚙️ Настройки", "Настройки"),
    ("hide", "⌨️ Скрыть кнопки снизу", None),
    ("cancel", "✖️ Отмена", None),
]
BOT_COMMANDS = [BotCommand(command=c, description=d) for c, d, _ in COMMANDS]
SECTION_COMMANDS = {c: item for c, _, item in COMMANDS if item}
assert set(SECTION_COMMANDS.values()) <= set(ACTIONS)


@router.message(Command("remind"))
async def cmd_remind(message: Message, state: FSMContext):
    """Долги старше N дней: показать прямо сейчас (расписание автоматических напоминаний не меняется)."""
    msg = build_message(settings.CFG.get("remind_days") or 3, force=True)
    if not msg:
        await message.answer("Просроченных долгов нет.")
        return
    text, rows, _ = msg
    await message.answer(text, reply_markup=ikb(rows) if rows else None, parse_mode="HTML")


@router.message(Command("hide"))
@router.message(F.text == HIDE_KEYBOARD)
async def hide_keyboard(message: Message, state: FSMContext):
    """Убирает клавиатуру совсем. Незаконченный ввод не сбрасывается."""
    await message.answer("Кнопки убраны. Все разделы есть в синей кнопке «Меню» слева от поля ввода.\n"
                         "Вернуть кнопки: /menu", reply_markup=ReplyKeyboardRemove())


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.")  # клавиатуру не трогаем: её могли скрыть


@router.message(CommandStart())
@router.message(Command("menu"))
async def cmd_start(message: Message, state: FSMContext, role: str = "owner"):
    await state.clear()
    with session_scope() as s:
        debtors = client_svc.debtors_with_since(s)
    total = sum(d for _, d, _ in debtors)
    debts = (f"{'Клиенты должны' if role == 'helper' else 'Вам должны'}: {fmt_money(total)} (человек: {len(debtors)})" if debtors else "Долгов сейчас нет.")
    hello = ("Здравствуйте! Вы помощник: заказы, оплаты, клиенты и калькулятор."
             if role == "helper" else "Здравствуйте! Это ваш личный бот учёта заказов, денег и долгов.")
    await message.answer(f"{hello}\n{debts}\n\nВыберите действие в меню.", reply_markup=main_menu(role))


@router.message(Command(*SECTION_COMMANDS))
async def cmd_section(message: Message, state: FSMContext, command):
    """/order, /clients, … — то же самое, что кнопка главного меню; прерывают незаконченный ввод."""
    await state.clear()
    await ACTIONS[SECTION_COMMANDS[command.command]](message, state)


@router.message(Command("backup"))
async def cmd_backup(message: Message, state: FSMContext):
    await settings.send_backup(message, state)


@router.message(Command("restore"))
async def cmd_restore(message: Message, state: FSMContext):
    await settings.ask_restore(message, state)


@router.callback_query(F.data == "x:cancel")
async def cancel_cb(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, "Отменено.")


# Кнопки меню работают в любом состоянии и прерывают незаконченный ввод.
@router.message(F.text.in_(set(MENU_ITEMS)))
async def menu_press(message: Message, state: FSMContext):
    await state.clear()
    await ACTIONS[message.text](message, state)
