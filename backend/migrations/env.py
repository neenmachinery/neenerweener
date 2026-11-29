from logging.config import fileConfig
import os

from alembic import context

import auth  # noqa: F401 -- register auth tables in shared migration metadata
from timeline import database_engine, metadata

config = context.config
if config.config_file_name:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def run_migrations_offline() -> None:
    context.configure(
        url=os.environ["DATABASE_URL"],
        target_metadata=metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # fail an ALTER fast during a deploy overlap instead of queueing it (and all reads) behind open transactions
    engine = database_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c lock_timeout=5s"})
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
