from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import StaticPool

from app.db import Base


def test_migrations_build_the_schema_the_models_describe():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    with engine.begin() as conn:
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")
        command.check(cfg)  # raises if models.py has changes with no migration
        assert set(Base.metadata.tables) <= set(inspect(conn).get_table_names())
