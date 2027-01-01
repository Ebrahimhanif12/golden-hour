"""Tests use their own empty database (or TEST_DATABASE_URL, which they EMPTY) and a city that lives in memory."""
import os
import tempfile

os.environ.update(
    DATABASE_URL=os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{tempfile.mkdtemp()}/test.db",
    CITY_KEY="test-key",
    CITY_URL="http://city.test",
    ENV_LABEL="TEST",
    OPENAI_API_KEY="",
    INGEST_ON_STARTUP="false",
)

import pytest  # noqa: E402
from sqlalchemy import inspect, text  # noqa: E402

from app import db, models  # noqa: E402, F401


@pytest.fixture(scope="session", autouse=True)
def tables():
    db.Base.metadata.drop_all(db.engine)


@pytest.fixture(autouse=True)
def empty_database(tables):
    if db.engine.dialect.name == "postgresql" and inspect(db.engine).has_table("users"):
        names = ", ".join(table.name for table in db.Base.metadata.sorted_tables)
        with db.engine.begin() as connection:  # much faster than making every table again
            connection.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    else:
        db.Base.metadata.drop_all(db.engine)
    db.init_db()
