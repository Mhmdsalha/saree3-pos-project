"""
Alembic env.py — مصدر الحقيقة الوحيد لشكل قاعدة البيانات.

طرق التشغيل:
- من سطر الأوامر: يقرأ DATABASE_URL من البيئة (أو alembic.ini).
- من داخل التطبيق (services/db_migrations.py): يمرّر اتصالاً جاهزاً عبر
  config.attributes["connection"] حتى لا يُفتح اتصال ثانٍ ولا تُمسّ إعدادات الـ logging.
"""
import os
import sys
from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import models  # noqa: E402,F401 — يسجّل الجداول في Base.metadata
from database import SYNC_DATABASE_URL, Base  # noqa: E402

config = context.config

# عند الاستدعاء من التطبيق لا نعيد ضبط الـ logging (fileConfig يعطّل loggers التطبيق).
if config.config_file_name is not None and not config.attributes.get("skip_logging_config"):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

if not config.attributes.get("connection"):
    explicit_url = config.attributes.get("url")
    config.set_main_option("sqlalchemy.url", explicit_url or SYNC_DATABASE_URL or config.get_main_option("sqlalchemy.url"))

_CONFIGURE_KW = dict(
    target_metadata=target_metadata,
    compare_type=True,
    compare_server_default=True,
    render_as_batch=True,
)


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **_CONFIGURE_KW,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_with_connection(connection) -> None:
    context.configure(connection=connection, **_CONFIGURE_KW)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        _run_with_connection(connection)
        return

    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        _run_with_connection(connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
