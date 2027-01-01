"""Database engine and sessions. SQLite locally, Postgres when deployed."""
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import BANKS, settings


class Base(DeclarativeBase):
    pass


_is_sqlite = settings.database_url.startswith("sqlite")
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    connect_args={"check_same_thread": False, "timeout": 30} if _is_sqlite else {},
)
SessionLocal = sessionmaker(engine, expire_on_commit=False)

if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(connection, _record) -> None:
        cursor = connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")  # readers don't block the writer
        cursor.execute("PRAGMA synchronous=NORMAL")  # safe with WAL if the process crashes
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """One transaction: commits at the end, rolls back on an error."""
    with SessionLocal() as session, session.begin():
        yield session


def init_db() -> None:
    from app import models  # registers the tables

    Base.metadata.create_all(engine)
    with session_scope() as session:
        for bank_id, name in BANKS.items():
            if session.get(models.Bank, bank_id) is None:
                session.add(models.Bank(id=bank_id, name=name))
