import sqlite3
from pathlib import Path

from ..db.session import dispose_engine
from ..errors import ServiceError
from ..timeutil import now


def create_backup(db_path: str, backup_dir: Path, keep: int = 30, prefix: str = "ledger") -> Path:
    """Копия базы. Старые копии удаляются только среди файлов с тем же prefix:
    частые автокопии («auto») не вытесняют ежедневные и ручные («ledger»)."""
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{now():%Y%m%d_%H%M%S}"
    dest = backup_dir / f"{prefix}_{stamp}.db"
    i = 1
    while dest.exists():
        dest = backup_dir / f"{prefix}_{stamp}_{i}.db"
        i += 1
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)  # согласованная копия даже при работающем боте
    finally:
        dst.close()
        src.close()
    for old in sorted(backup_dir.glob(f"{prefix}_*.db"))[:-keep]:
        old.unlink(missing_ok=True)
    return dest


# Основные таблицы: они есть в любой копии этого бота. Таблицы, добавленные позже (файлы, помощники и т.д.),
# в старых копиях отсутствуют — после восстановления они создаются сами (init_db), поэтому их не требуем.
CORE_TABLES = {"categories", "services", "service_variants", "clients", "orders", "order_items",
               "payments", "payment_allocations", "adjustments", "transactions"}


def validate_db_file(path: Path) -> None:
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ServiceError("Файл повреждён (integrity_check).")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            con.close()
    except sqlite3.DatabaseError:
        raise ServiceError("Это не файл базы SQLite.")
    missing = CORE_TABLES - tables
    if missing:
        raise ServiceError("Файл не похож на копию этого бота (нет таблиц: "
                           + ", ".join(sorted(missing)) + ").")


def restore_backup(src_path: Path, db_path: str, backup_dir: Path) -> Path:
    """Проверяет файл, делает страховочную копию текущей базы и заменяет её содержимое."""
    validate_db_file(src_path)
    safety = create_backup(db_path, backup_dir, keep=10, prefix="before_restore")
    dispose_engine()
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    dst = sqlite3.connect(db_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return safety
