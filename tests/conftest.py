import os

# Must be set before the app modules are imported.
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["API_KEYS"] = "key-a:tenant_a,key-b:tenant_b"
os.environ["SEED_TENANT"] = ""

import pytest  # noqa: E402

from app.db import Base, SessionLocal, engine, init_db  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.drop_all(engine)
    init_db()
    yield


@pytest.fixture
def session():
    with SessionLocal() as s:
        yield s
