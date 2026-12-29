from logging.config import fileConfig
from app.core.config import settings
from app.core.database import Base, prepare_asyncpg_connection_params
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import pool
import asyncio
from alembic import context
from app.features.auth.infrastructure.persistence.models import User
from app.features.conversations.infrastructure.persistence.models import (
    Conversation,
    Message,
)
from app.features.documents.infrastructure.persistence.models import Document
# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

asyncpg_url, asyncpg_connect_args = prepare_asyncpg_connection_params(
    str(settings.DATABASE_URL)
)
config.set_main_option(
    "sqlalchemy.url",
    asyncpg_url.render_as_string(hide_password=False).replace("%", "%%"),
)

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def include_name(name, type_, parent_names):
    if type_ == "table":
        return name in target_metadata.tables
    else:
        return True


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_name=include_name,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection):
    context.configure(connection=connection, target_metadata=target_metadata, include_name=include_name)

    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online():
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = create_async_engine(
        asyncpg_url,
        poolclass=pool.NullPool,
        connect_args=asyncpg_connect_args,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
