"""Выбор клиента: поиск по имени, полный список по страницам, защита от дублей (заказ, оплата, клиенты)."""
from collections import Counter

from ..money import fmt_money
from ..services import balance, clients as client_svc

PAGE = 10    # клиентов на странице полного списка
FOUND = 15   # клиентов в ответе на поиск


def label(s, c) -> str:
    """Подпись на кнопке: имя, телефон и долг."""
    debt = balance.client_debt(s, c.id)
    return (" ".join(x for x in (c.name, c.phone) if x) + (f" — долг {fmt_money(debt)}" if debt else "")
            + (" (архив)" if c.is_archived else ""))


def describe(s, c) -> str:
    """Подпись для карточек с одинаковым именем: видно, какая настоящая."""
    return f"{label(s, c)} · заказов: {client_svc.orders_count(s, c.id)} · №{c.id}"


def _button(s, c, pick_prefix: str, archived_ok: bool, same: bool) -> list:
    text = describe(s, c) if same else label(s, c)
    if c.is_archived and not archived_ok:
        return [(f"{text} — вернуть и выбрать", f"{pick_prefix}un:{c.id}")]
    return [(text, f"{pick_prefix}{c.id}")]


def _rows(s, found, pick_prefix, archived_ok) -> list:
    names = Counter(client_svc.norm(c.name) for c in found)
    return [_button(s, c, pick_prefix, archived_ok, names[client_svc.norm(c.name)] > 1) for c in found]


def build(s, query: str, *, pick_prefix: str, create_cb: str | None, archived_ok: bool = False,
          exclude: int | None = None) -> tuple[str, list]:
    """(текст, строки кнопок). Если точного клиента нет, внизу кнопка «Создать клиента «имя»».

    archived_ok=False: клиент из архива тоже виден, но сначала возвращается из архива.
    """
    q = (query or "").strip()
    found, fuzzy = client_svc.suggest(s, q, None)
    found = [c for c in found if c.id != exclude]
    exact = any(client_svc.norm(c.name) == client_svc.norm(q) for c in found)
    if not found:
        text = f"Клиента «{q}» нет в списке."
    elif fuzzy:
        text = f"Точного совпадения с «{q}» нет. Возможно, вы имели в виду:"
    else:
        text = "Нашёл:"
    if len(found) > FOUND:
        text = f"Нашёл: {len(found)}. Показаны первые {FOUND}, напишите имя точнее."
    rows = _rows(s, found[:FOUND], pick_prefix, archived_ok)
    looks_like_phone = q.replace("+", "").replace(" ", "").replace("-", "").isdigit()
    if create_cb and q and len(q) <= 80 and not exact and not looks_like_phone:
        rows.append([(f"➕ Создать клиента «{q[:40]}»", create_cb)])
    return text, rows


def same_name(s, name: str, *, pick_prefix: str, force_cb: str, archived_ok: bool = False):
    """Клиент с таким именем уже есть: (текст, кнопки) с выбором. None — имя свободно."""
    same = client_svc.same_name(s, name)
    if not same:
        return None
    rows = [_button(s, c, pick_prefix, archived_ok, True) for c in same[:FOUND]]
    rows.append([("➕ Это другой человек, создать ещё одного", force_cb)])
    return f"Клиент «{name.strip()}» уже есть. Выберите его, чтобы не появился дубль:", rows


def page(s, n: int, *, pick_prefix: str, nav: str, archived: bool = False) -> tuple[str, list]:
    """Полный список по алфавиту, по PAGE на странице. nav — начало callback для листания."""
    everyone = client_svc.listing(s, archived)
    if not everyone:
        return ("Архив пуст." if archived else "Клиентов пока нет."), []
    pages = (len(everyone) + PAGE - 1) // PAGE
    n = max(0, min(n, pages - 1))
    rows = _rows(s, everyone[n * PAGE:(n + 1) * PAGE], pick_prefix, True)
    title = "Архив" if archived else "Все клиенты"
    return f"{title}: {len(everyone)}, страница {n + 1} из {pages}.", rows + pager(n, pages, nav)


def pager(n: int, pages: int, nav: str) -> list:
    row = []
    if n > 0:
        row.append(("◀️ Назад", f"{nav}{n - 1}"))
    if n < pages - 1:
        row.append(("Дальше ▶️", f"{nav}{n + 1}"))
    return [row] if row else []
