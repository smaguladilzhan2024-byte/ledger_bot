from difflib import SequenceMatcher
from datetime import date

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..db.models import Adjustment, Client, Order, Payment
from ..errors import ServiceError
from . import balance, payments


def create_client(s: Session, name: str, phone=None, note=None) -> Client:
    name = (name or "").strip()
    if not name or len(name) > 80:
        raise ServiceError("Имя: от 1 до 80 символов.")
    c = Client(name=name, phone=(phone or "").strip() or None, note=(note or "").strip() or None)
    s.add(c)
    s.flush()
    return c


def get_client(s: Session, client_id: int) -> Client:
    c = s.get(Client, client_id)
    while c and c.merged_into_id:  # кнопка старого дубля ведёт на объединённую карточку
        c = s.get(Client, c.merged_into_id)
    if not c:
        raise ServiceError("Клиент не найден.")
    return c


def update_client(s: Session, client_id: int, field: str, value: str) -> Client:
    c = get_client(s, client_id)
    value = (value or "").strip()
    if field == "name":
        if not value or len(value) > 80:
            raise ServiceError("Имя: от 1 до 80 символов.")
        c.name = value
    elif field in ("phone", "note"):
        setattr(c, field, None if value in ("", "-") else value)
    else:
        raise ServiceError("Неизвестное поле.")
    return c


def set_archived(s: Session, client_id: int, archived: bool) -> Client:
    c = get_client(s, client_id)
    if archived and balance.client_debt(s, c.id) > 0:
        raise ServiceError("Нельзя архивировать клиента с долгом.")
    c.is_archived = archived
    return c


def norm(text: str | None) -> str:
    """Имя для сравнения: без регистра и лишних пробелов, ё = е, казахские буквы = похожие русские."""
    return " ".join((text or "").casefold().split()).translate(_SAME_LETTERS)


_SAME_LETTERS = str.maketrans("ёәғқңөұүһі", "еагкноуухи")


def _digits(text: str | None) -> str:
    return "".join(ch for ch in (text or "") if ch.isdigit())


def _rank(c: Client, q: str, digits: str) -> int | None:
    """Насколько клиент подходит к запросу: 0 — имя совпало целиком, дальше хуже; None — не подходит."""
    name = norm(c.name)
    if name == q:
        return 0
    if name.startswith(q):
        return 1
    if any(w.startswith(q) for w in name.split()):
        return 2
    if q in name:
        return 3
    phone = _digits(c.phone)
    if digits and phone and (digits in phone or (len(digits) > 3 and digits[0] in "78" and digits[1:] in phone)):
        return 4  # 8 701… и +7 701… — один и тот же номер
    return None


def _all(s: Session):
    return s.scalars(select(Client).where(Client.merged_into_id.is_(None)))


def search(s: Session, query: str, limit: int | None = 15) -> list[Client]:
    """Часть имени или телефона. Сначала точные совпадения, поэтому лимит их не отрезает."""
    q = norm(query)
    digits = _digits(q) if not any(ch.isalpha() for ch in q) else ""
    res = [(r, c.is_archived, norm(c.name), c.id, c) for c in _all(s) if (r := _rank(c, q, digits)) is not None]
    res.sort(key=lambda x: x[:4])
    return [x[4] for x in res[:limit]]


def suggest(s: Session, query: str, limit: int | None = 8) -> tuple[list[Client], bool]:
    """Поиск «как человек»: часть имени/телефона, а если не нашлось — похожие имена (опечатки).

    Возвращает (клиенты, это_похожие_а_не_точные).
    """
    found = search(s, query, limit)
    if found:
        return found, False
    q = norm(query)
    if not q:
        return [], False
    scored = []
    for c in _all(s):
        name = norm(c.name)
        best = max(SequenceMatcher(None, q, w).ratio() for w in [name, *name.split()])
        if best >= 0.6:
            scored.append((best, c))
    scored.sort(key=lambda x: -x[0])
    return [c for _, c in scored[:limit or 8]], True


def same_name(s: Session, name: str, archived: bool = True) -> list[Client]:
    """Клиенты с таким же именем (для защиты от дублей). Действующие и старые карточки — первыми."""
    q = norm(name)
    res = [c for c in _all(s) if q and norm(c.name) == q and (archived or not c.is_archived)]
    return sorted(res, key=lambda c: (c.is_archived, c.id))


def get_or_create(s: Session, name: str) -> Client:
    """Повторное нажатие «Создать клиента» не делает вторую карточку."""
    same = same_name(s, name, archived=False)
    return same[0] if same else create_client(s, name)


def listing(s: Session, archived: bool = False) -> list[Client]:
    """Все клиенты по алфавиту."""
    return sorted((c for c in _all(s) if c.is_archived == archived), key=lambda c: (norm(c.name), c.id))


def duplicates(s: Session) -> list[list[Client]]:
    """Группы карточек с одинаковым именем."""
    groups: dict[str, list[Client]] = {}
    for c in _all(s):
        groups.setdefault(norm(c.name), []).append(c)
    return [sorted(g, key=lambda c: (c.is_archived, c.id)) for _, g in sorted(groups.items()) if len(g) > 1]


def orders_count(s: Session, client_id: int) -> int:
    return s.scalar(select(func.count(Order.id)).where(Order.client_id == client_id)) or 0


def merge_clients(s: Session, src_id: int, dst_id: int) -> Client:
    """Переносит заказы, платежи и списания src к dst. Карточка src остаётся в базе скрытой ссылкой на dst."""
    src, dst = get_client(s, src_id), get_client(s, dst_id)
    if src.id == dst.id:
        raise ServiceError("Это уже один и тот же клиент.")
    for model in (Order, Payment, Adjustment):
        s.execute(update(model).where(model.client_id == src.id).values(client_id=dst.id))
    notes = [dst.note, src.note]
    if src.phone and dst.phone and _digits(src.phone) != _digits(dst.phone):
        notes.append(f"Второй телефон: {src.phone}")
    dst.phone = dst.phone or src.phone
    dst.note = "\n".join(dict.fromkeys(n for n in notes if n)) or None
    dst.is_archived = False
    src.is_archived, src.merged_into_id = True, dst.id
    s.flush()
    payments.apply_credit(s, dst.id)  # переплата одной карточки закрывает долги другой
    return dst


def recent_clients(s: Session, limit: int = 8) -> list[Client]:
    last = {}
    for cid, dt in s.execute(select(Order.client_id, Order.created_at).where(
            Order.client_id.is_not(None))):
        if cid not in last or dt > last[cid]:
            last[cid] = dt
    clients = list(s.scalars(select(Client).where(~Client.is_archived)))
    clients.sort(key=lambda c: (last.get(c.id) is None, -(last[c.id].timestamp()) if c.id in last else 0, c.name))
    return clients[:limit]


def debtors(s: Session) -> list[tuple[Client, int]]:
    res = []
    for c in s.scalars(select(Client).where(~Client.is_archived)):
        d = balance.client_debt(s, c.id)
        if d > 0:
            res.append((c, d))
    res.sort(key=lambda x: -x[1])
    return res


def debtors_with_since(s: Session) -> list[tuple[Client, int, "date"]]:
    """Должники: (клиент, долг, дата самого старого неоплаченного заказа). Старые долги — первыми."""
    res = []
    for c in s.scalars(select(Client).where(~Client.is_archived)):
        open_ = balance.open_orders(s, c.id)
        if open_:
            res.append((c, sum(d for _, d in open_), min(o.created_at for o, _ in open_).date()))
    res.sort(key=lambda x: (x[2], -x[1]))
    return res


def history(s: Session, client_id: int) -> list[dict]:
    """Все операции клиента от новых к старым: заказы, отмены, платежи, возвраты, списания."""
    ev = []
    for o in s.scalars(select(Order).where(Order.client_id == client_id)):
        ev.append({"dt": o.created_at, "text": f"Заказ №{o.id}", "amount": o.total_minor})
        if o.status == "cancelled":
            ev.append({"dt": o.cancelled_at, "text": f"Отмена заказа №{o.id}", "amount": -o.total_minor})
    for p in s.scalars(select(Payment).where(Payment.client_id == client_id)):
        if p.kind == "payment":
            ev.append({"dt": p.created_at, "text": "Оплата", "amount": p.amount_minor})
        else:
            ev.append({"dt": p.created_at, "text": "Возврат переплаты", "amount": -p.amount_minor})
    for a in s.scalars(select(Adjustment).where(Adjustment.client_id == client_id)):
        ev.append({"dt": a.created_at, "text": f"Списание долга по заказу №{a.order_id}",
                   "amount": -a.amount_minor})
    ev.sort(key=lambda e: e["dt"], reverse=True)
    return ev
