"""Alembic environment. The URL comes from the caller (`db.session.upgrade`) or from Settings."""

from alembic import context
from sqlalchemy import create_engine, pool

from evidence_warden.config import get_settings
from evidence_warden.db.models import Base
from evidence_warden.db.session import sqlalchemy_url

config = context.config
url = config.get_main_option("sqlalchemy.url") or sqlalchemy_url(
    get_settings().database_url.get_secret_value()
)


def run_offline() -> None:
    context.configure(url=url, target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_offline()
else:
    run_online()
