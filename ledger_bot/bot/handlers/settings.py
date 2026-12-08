from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, Message

from ...db import changes
from ...db.session import init_db, session_scope
from ...errors import ServiceError
from ...services import backup, export, team as team_svc
from ...timeutil import now
from .. import team
from ..common import show
from ..keyboards import CANCEL, ikb

router = Router()
CFG: dict = {}  # заполняется в main: {"db": путь, "backups": папка}
MAX_FILE = 20 * 1024 * 1024  # Telegram отдаёт ботам файлы только до 20 МБ
UPLOAD_NAME = "_restore_upload.db"  # присланный файл копии; перезаписывается и удаляется после восстановления


def _upload_path() -> Path:
    d = Path(CFG["backups"])
    d.mkdir(parents=True, exist_ok=True)
    return d / UPLOAD_NAME


class SettingsFlow(StatesGroup):
    wait_file = State()
    confirm = State()


async def start_settings(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Настройки и данные", reply_markup=ikb([
        [("Помощники (семья, сотрудники)", "tm:list")],
        [("Создать резервную копию", "bk:new")], [("Восстановить из копии", "bk:restore")]]))


async def start_export(message: Message, state: FSMContext):
    await state.clear()
    with session_scope() as s:
        data = export.export_zip(s)
    await message.answer_document(BufferedInputFile(data, f"export_{now():%Y%m%d_%H%M}.zip"),
                                  caption="Экспорт: CSV-файлы (открываются в Excel). Суммы *_minor — в тиынах.")


async def send_backup(message: Message, state: FSMContext):
    """Создаёт резервную копию и присылает её (кнопка в настройках и команда /backup)."""
    await state.clear()
    path = backup.create_backup(CFG["db"], CFG["backups"])
    await message.answer_document(FSInputFile(path), caption=f"Резервная копия {now():%d.%m.%Y %H:%M}. Храните её отдельно.")


async def ask_restore(message: Message, state: FSMContext):
    """Ждём файл копии (кнопка в настройках и команда /restore)."""
    await state.clear()
    await state.set_state(SettingsFlow.wait_file)
    await message.answer(RESTORE_ASK, reply_markup=ikb([CANCEL]))


RESTORE_ASK = "Пришлите файл копии (.db) документом. Перед заменой я сохраню текущую базу отдельной копией."


@router.callback_query(F.data == "bk:new")
async def make_backup(cb: CallbackQuery, state: FSMContext):
    await send_backup(cb.message, state)
    await cb.answer("Готово")


@router.callback_query(F.data == "bk:restore")
async def restore_ask(cb: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsFlow.wait_file)
    await show(cb, RESTORE_ASK, ikb([CANCEL]))


@router.message(SettingsFlow.wait_file, F.document)
async def got_file(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    if doc.file_size and doc.file_size > MAX_FILE:
        raise ServiceError("Файл слишком большой: Telegram отдаёт ботам файлы только до 20 МБ.")
    tmp = _upload_path()
    await bot.download(doc, destination=tmp)
    try:
        backup.validate_db_file(tmp)  # понятная ошибка, пока ничего не тронуто
    except ServiceError:
        tmp.unlink(missing_ok=True)
        raise
    await state.set_state(SettingsFlow.confirm)
    await state.update_data(path=str(tmp))
    await message.answer("Файл проверен. Заменить текущие данные данными из этой копии?",
                         reply_markup=ikb([[("Да, восстановить", "bk:yes")], CANCEL]))


@router.callback_query(F.data == "bk:yes", SettingsFlow.confirm)
async def restore_do(cb: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    src = Path(d["path"])
    if not src.exists():
        await state.clear()
        raise ServiceError("Файл копии не найден. Пришлите его ещё раз: Настройки → Восстановить из копии.")
    try:
        safety = backup.restore_backup(src, CFG["db"], CFG["backups"])
    finally:
        init_db(CFG["db"])  # переоткрыть соединения (и после ошибки, иначе база останется закрытой)
    src.unlink(missing_ok=True)
    changes.mark_dirty()  # восстановленные данные сразу уходят копией в Telegram
    await state.clear()
    await show(cb, f"Данные восстановлены. Прежняя база сохранена: {safety.name}")


# ---------- помощники ----------
HELPER_RIGHTS = ("Помощник может: оформлять заказы (бот сам считает страницы и цену по файлу), принимать оплату, "
                 "смотреть клиентов и должников, калькулятор.\n"
                 "Не может: менять цены и каталог, видеть доходы, расходы и статистику, экспорт, копии базы, "
                 "отменять заказы, списывать долги и возвращать деньги.\n"
                 "О каждом его заказе и оплате бот сразу пишет вам.")


@router.callback_query(F.data == "tm:list")
async def helpers_list(cb: CallbackQuery, state: FSMContext):
    with session_scope() as s:
        hs = [(h.id, h.name, h.created_at) for h in team_svc.list_helpers(s)]
    lines = [f"• {n} (с {d:%d.%m.%Y})" for _, n, d in hs] or ["Пока никого."]
    rows = [[(f"Отключить: {n}", f"tm:rm:{i}")] for i, n, _ in hs]
    rows.append([("Пригласить помощника", "tm:inv")])
    await show(cb, "Помощники:\n" + "\n".join(lines) + "\n\n" + HELPER_RIGHTS, ikb(rows))


@router.callback_query(F.data == "tm:inv")
async def helper_invite(cb: CallbackQuery, state: FSMContext):
    with session_scope() as s:
        token = team_svc.create_invite(s)
    me = await cb.bot.me()
    link = f"https://t.me/{me.username}?start=inv_{token}"
    await cb.answer()
    await cb.message.answer(
        "Отправьте эту ссылку помощнику (брату, сотруднику). Он откроет её и нажмёт «Старт» — "
        f"и сразу сможет работать.\nСсылка одноразовая и действует {team_svc.INVITE_HOURS} ч.\n\n{link}",
        disable_web_page_preview=True)


@router.callback_query(F.data.regexp(r"^tm:rm:\d+$"))
async def helper_remove_ask(cb: CallbackQuery, state: FSMContext):
    hid = int(cb.data.split(":")[2])
    await show(cb, "Отключить помощника? Он больше не сможет пользоваться ботом. Его заказы и оплаты останутся.",
               ikb([[("Да, отключить", f"tm:rmy:{hid}")], [("Назад", "tm:list")]]))


@router.callback_query(F.data.regexp(r"^tm:rmy:\d+$"))
async def helper_remove(cb: CallbackQuery, state: FSMContext):
    with session_scope() as s:
        h = team_svc.remove_helper(s, int(cb.data.split(":")[2]))
        name, uid = (h.name, h.user_id) if h else ("Помощник", None)
    if uid:
        await team.set_helper_commands(cb.bot, uid, active=False)
    await show(cb, f"{name} отключён.", ikb([[("К списку помощников", "tm:list")]]))
