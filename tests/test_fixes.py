"""Автокопии при сбое отправки, раздельное хранение копий, восстановление, старые кнопки, длина напоминания."""
import logging
import sqlite3
import time
from datetime import timedelta

import pytest
from aiogram.methods import AnswerCallbackQuery, SendDocument

from ledger_bot.autobackup import send_backup_once
from ledger_bot.db import changes
from ledger_bot.db.session import session_scope
from ledger_bot.services import backup, clients as client_svc, orders, reminders
from ledger_bot.timeutil import now, today
from .conftest import svc
from .test_bot_flow import FakeSession, Harness, OWNER, run


class FailFor(FakeSession):
    """Telegram не доставляет сообщения указанным чатам (не нажали /start или заблокировали бота)."""

    def __init__(self, bad):
        super().__init__()
        self.bad = set(bad)

    async def make_request(self, bot, method, timeout=None):
        if getattr(method, "chat_id", None) in self.bad:
            raise RuntimeError("Forbidden: bot was blocked by the user")
        return await super().make_request(bot, method, timeout)


# ---------- 1. автокопия ----------
def test_backup_not_resent_to_owner_who_got_it_when_other_owner_fails(db, tmp_path):
    async def go():
        h = Harness()
        h.bot.session = FailFor({2})
        sent = await send_backup_once(h.bot, [1, 2], db, tmp_path / "bk")
        return sent, h.bot.session.calls
    sent, calls = run(go())
    assert sent == 1 and [c.chat_id for c in calls if isinstance(c, SendDocument)] == [1]


def test_backup_raises_when_nobody_got_it(db, tmp_path):
    async def go():
        h = Harness()
        h.bot.session = FailFor({1, 2})
        await send_backup_once(h.bot, [1, 2], db, tmp_path / "bk")
    with pytest.raises(RuntimeError):
        run(go())


# ---------- 2. автокопии не вытесняют ежедневные ----------
def test_auto_backups_do_not_rotate_out_daily_ones(db, tmp_path):
    bk = tmp_path / "bk"
    daily = [backup.create_backup(db, bk) for _ in range(3)]
    for _ in range(15):
        backup.create_backup(db, bk, keep=10, prefix="auto")
    assert all(p.exists() for p in daily)
    assert len(list(bk.glob("auto_*.db"))) == 10 and len(list(bk.glob("ledger_*.db"))) == 3


# ---------- 3–4. восстановление ----------
def _ctx(h):
    return h.dp.fsm.get_context(bot=h.bot, chat_id=OWNER, user_id=OWNER)


def test_restore_sends_backup_and_removes_uploaded_file(db, tmp_path):
    from ledger_bot.bot.handlers import settings
    settings.CFG.update(db=db, backups=tmp_path / "bk")
    upload = settings._upload_path()
    src = sqlite3.connect(db)
    dst = sqlite3.connect(upload)
    src.backup(dst)
    dst.close()
    src.close()

    async def go():
        h = Harness()
        ctx = _ctx(h)
        await ctx.set_state(settings.SettingsFlow.confirm)
        await ctx.update_data(path=str(upload))
        changes.clear()
        await h.tap("bk:yes")
        return h.last_text()
    text = run(go())
    assert "Данные восстановлены" in text
    assert not upload.exists()
    assert changes.should_send(now=time.monotonic() + 1000)   # копия восстановленных данных уйдёт в Telegram
    assert list((tmp_path / "bk").glob("before_restore_*.db"))


def test_restore_file_over_20mb_is_refused_clearly(db, tmp_path):
    from ledger_bot.bot.handlers import settings
    settings.CFG.update(db=db, backups=tmp_path / "bk")

    async def go():
        h = Harness()
        await h.tap("bk:restore")
        h.n += 1
        await h._feed({"message": h._msg(OWNER, document={
            "file_id": "big", "file_unique_id": "ubig", "file_name": "ledger.db", "file_size": 25 * 1024 * 1024})})
        return h.session.calls
    alerts = [c.text for c in run(go()) if getattr(c, "text", None)]
    assert any("20 МБ" in t for t in alerts)


# ---------- 5. старые кнопки ----------
@pytest.mark.parametrize("data", ["fd:today", "fd:other", "fc:0", "fc:new", "fo:999", "cl:od:999",
                                  "cl:wo:999", "pay:o:999", "pa:full", "cg:cat:999"])
def test_stale_buttons_give_clear_answer_not_crash(db, caplog, data):
    async def go():
        h = Harness()
        await h.tap(data)
        return h.session.calls
    with caplog.at_level(logging.ERROR, logger="ledger_bot"):
        calls = run(go())
    assert "Необработанная ошибка" not in caplog.text
    answers = [c for c in calls if isinstance(c, AnswerCallbackQuery) and c.show_alert]
    assert answers and answers[0].text != "Произошла ошибка. Операция не выполнена, данные не изменены."


# ---------- 6. напоминание не длиннее лимита Telegram ----------
def test_digest_fits_telegram_even_for_one_client_with_huge_orders(db):
    with session_scope() as s:
        cid = client_svc.create_client(s, "Айгерим").id
        sid = svc(s, "Односторонняя печать").id
        for k in range(5):
            items = [{"sid": sid, "vid": None, "qty": (i + 1) * 1000} for i in range(40)]
            o, _ = orders.create_order(s, items=items, client_id=cid, key=f"big{k}")
            o.created_at = now() - timedelta(days=5 + k)
        entries = reminders.due(s, today(), 3)
        text, client_ids, order_ids = reminders.digest(entries, 3, as_html=True)
    assert len(text) <= 4096 and client_ids == [cid] and order_ids
    assert text.count("<code>") == text.count("</code>")       # HTML не разрезан посередине
