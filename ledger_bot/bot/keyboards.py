from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                           ReplyKeyboardMarkup)

HIDE_KEYBOARD = "⌨️ Скрыть кнопки"
MENU_ROWS = [
    ["Создать заказ", "Приём оплаты", "Должники"],
    ["Клиенты", "Калькулятор", "Каталог услуг"],
    ["Доходы и расходы", "Финансовая статистика"],
    ["Экспорт", "Настройки", HIDE_KEYBOARD],
]
MENU_ITEMS = [t for row in MENU_ROWS for t in row if t != HIDE_KEYBOARD]
CANCEL = [("Отмена", "x:cancel")]


HELPER_ROWS = [["Создать заказ", "Приём оплаты"], ["Клиенты", "Должники"],
               ["Калькулятор", HIDE_KEYBOARD]]


def main_menu(role: str = "owner") -> ReplyKeyboardMarkup:
    """Главное меню. Помощнику — только заказы, оплаты, клиенты и калькулятор."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t) for t in row] for row in (HELPER_ROWS if role == "helper" else MENU_ROWS)],
        resize_keyboard=True,
        is_persistent=False,     # клавиатуру можно свернуть значком в поле ввода
        one_time_keyboard=True,  # после нажатия сворачивается сама и не закрывает чат
        input_field_placeholder="Выберите действие или напишите имя клиента")


def ikb(rows) -> InlineKeyboardMarkup:
    """rows: список рядов, ряд — список (текст, callback_data)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])
