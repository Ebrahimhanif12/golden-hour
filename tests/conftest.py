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

from app import db, models  # noqa: E402, F401


@pytest.fixture(autouse=True)
def empty_database():
    db.Base.metadata.drop_all(db.engine)
    db.init_db()
