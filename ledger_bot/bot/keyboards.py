from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                           ReplyKeyboardMarkup)

MENU_ROWS = [
    ["Создать заказ", "Клиенты"],
    ["Должники", "Приём оплаты"],
    ["Каталог услуг", "Калькулятор"],
    ["Доходы и расходы", "Финансовая статистика"],
    ["Экспорт", "Настройки"],
]
MENU_ITEMS = [t for row in MENU_ROWS for t in row]
CANCEL = [("Отмена", "x:cancel")]


HELPER_ROWS = [["Создать заказ", "Приём оплаты"], ["Клиенты", "Должники"], ["Калькулятор"]]


def main_menu(role: str = "owner") -> ReplyKeyboardMarkup:
    """Главное меню. Помощнику — только заказы, оплаты, клиенты и калькулятор."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t) for t in row] for row in (HELPER_ROWS if role == "helper" else MENU_ROWS)],
        resize_keyboard=True,
        is_persistent=True,  # на компьютере кнопки остаются на экране, не прячутся за значком клавиатуры
        input_field_placeholder="Выберите действие или напишите имя клиента")


def ikb(rows) -> InlineKeyboardMarkup:
    """rows: список рядов, ряд — список (текст, callback_data)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])
