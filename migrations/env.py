from logging.config import fileConfig

from alembic import context

from app import config as app_config
from app import models  # noqa: F401  (registers tables on Base.metadata)
from app.db import Base, make_engine


def run(connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


# Tests hand in an open connection. The CLI connects with DATABASE_URL.
connection = context.config.attributes.get("connection")
if connection is not None:
    run(connection)
else:
    fileConfig(context.config.config_file_name)
    with make_engine(app_config.DATABASE_URL).connect() as conn:
        run(conn)
