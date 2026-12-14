"""ترقية قاعدة البيانات عند الإقلاع عبر Alembic (بدل Base.metadata.create_all).

- قاعدة فارغة ← تُنشأ بالكامل من الـ migrations.
- قاعدة قديمة (بلا alembic_version، أو بنسخة من السلسلة القديمة) ← يعالجها الـ baseline
  لأنه idempotent.
- قبل أي ترقية على قاعدة SQLite فيها بيانات: نسخة احتياطية في مجلد backups بجانب الملف،
  وإن فشلت الترقية تُستعاد النسخة ويُرفض الإقلاع بدل العمل على قاعدة نصف مُرقّاة.
"""
from __future__ import annotations

import logging
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from alembic import command

logger = logging.getLogger("flowpos.migrations")

_KEEP_BACKUPS = 10


class MigrationError(RuntimeError):
    pass


def _script_location() -> Path:
    if getattr(sys, "frozen", False):
        bundled = Path(getattr(sys, "_MEIPASS", "")) / "alembic_scripts"
        if bundled.exists():
            return bundled
    return Path(__file__).resolve().parent.parent / "alembic"


def build_config(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(_script_location()))
    # ConfigParser يفسّر % كـ interpolation
    cfg.attributes["url"] = url.replace("%", "%%")
    cfg.attributes["skip_logging_config"] = True
    return cfg


def _sqlite_path(url: str) -> Path | None:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite" or not parsed.database or parsed.database == ":memory:":
        return None
    return Path(parsed.database)


def _backup(path: Path) -> Path:
    backups = path.parent / "backups"
    backups.mkdir(exist_ok=True)
    target = backups / f"{path.stem}-before-upgrade-{datetime.now():%Y%m%d-%H%M%S-%f}.db"
    # sqlite3.backup يأخذ لقطة متسقة حتى لو كان هناك ملف WAL
    with_source = sqlite3.connect(path)
    with_target = sqlite3.connect(target)
    try:
        with_source.backup(with_target)
    finally:
        with_target.close()
        with_source.close()
    for old in sorted(backups.glob(f"{path.stem}-before-upgrade-*.db"))[:-_KEEP_BACKUPS]:
        old.unlink(missing_ok=True)
    return target


def _restore(backup: Path, path: Path) -> None:
    source = sqlite3.connect(backup)
    target = sqlite3.connect(path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def current_revision(url: str) -> str | None:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            if not inspect(conn).has_table("alembic_version"):
                return None
            return conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    finally:
        engine.dispose()


def upgrade_database(url: str) -> bool:
    """يرقّي القاعدة إلى آخر نسخة. يُرجع True إذا حدثت ترقية فعلية."""
    cfg = build_config(url)
    script = ScriptDirectory.from_config(cfg)
    head = script.get_current_head()
    known = {rev.revision for rev in script.walk_revisions()}

    path = _sqlite_path(url)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)

    current = current_revision(url)
    if current == head:
        return False

    # اتصال مستقل عن محرّك التطبيق: foreign_keys يبقى OFF أثناء إعادة بناء الجداول في SQLite.
    engine = create_engine(url, poolclass=NullPool)
    backup: Path | None = None
    try:
        with engine.connect() as conn:
            has_data = inspect(conn).has_table("products")
        if has_data and path is not None:
            backup = _backup(path)
            logger.info("database backup created before upgrade: %s", backup.name)

        if current is not None and current not in known:
            logger.info("legacy alembic revision %s: replaying the idempotent baseline", current)
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM alembic_version"))

        command.upgrade(cfg, "head")

        if path is not None:
            with engine.connect() as conn:
                violations = conn.execute(text("PRAGMA foreign_key_check")).fetchall()
            if violations:
                logger.warning("foreign_key_check reports %d orphan rows after upgrade", len(violations))
    except Exception as exc:
        engine.dispose()
        if backup is not None and path is not None:
            _restore(backup, path)
            logger.exception("database upgrade failed; original data restored from %s", backup.name)
            raise MigrationError(
                f"فشلت ترقية قاعدة البيانات وتمت استعادة النسخة الأصلية. النسخة الاحتياطية: {backup}"
            ) from exc
        raise MigrationError("فشل إنشاء/ترقية قاعدة البيانات") from exc
    finally:
        engine.dispose()

    logger.info("database upgraded: %s -> %s", current, head)
    return True
