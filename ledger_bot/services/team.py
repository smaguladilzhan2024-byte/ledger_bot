"""Помощники владельца: приглашение по одноразовой ссылке, список, отключение."""
import secrets
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import Helper, HelperInvite
from ..timeutil import now

INVITE_HOURS = 24  # ссылка действует сутки и только один раз


def create_invite(s: Session) -> str:
    token = secrets.token_urlsafe(12)
    s.add(HelperInvite(token=token))
    return token


def accept_invite(s: Session, token: str, user_id: int, name: str) -> Helper | None:
    """Помощник по ссылке. None — ссылка неверная, уже использована или устарела."""
    inv = s.get(HelperInvite, token)
    if inv is None or inv.used_at is not None or now() - inv.created_at > timedelta(hours=INVITE_HOURS):
        return None
    inv.used_at, inv.used_by = now(), user_id
    h = s.scalar(select(Helper).where(Helper.user_id == user_id))
    if h is None:
        h = Helper(user_id=user_id, name=(name or "Помощник")[:80])
        s.add(h)
    h.is_active = True
    s.flush()
    return h


def active_helper(s: Session, user_id: int) -> Helper | None:
    return s.scalar(select(Helper).where(Helper.user_id == user_id, Helper.is_active.is_(True)))


def list_helpers(s: Session) -> list[Helper]:
    return list(s.scalars(select(Helper).where(Helper.is_active.is_(True)).order_by(Helper.id)))


def remove_helper(s: Session, helper_id: int) -> Helper | None:
    h = s.get(Helper, helper_id)
    if h:
        h.is_active = False
    return h
