"""Database engine and sessions. SQLite locally, Postgres when deployed."""
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import BANKS, settings


class Base(DeclarativeBase):
    pass


_is_sqlite = settings.database_url.startswith("sqlite")
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    # Cases, records and the portal's readers work at the same time, each in its own thread.
    **({"connect_args": {"check_same_thread": False, "timeout": 30}} if _is_sqlite else {"pool_size": 10, "max_overflow": 20}),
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
    _add_missing_columns()
    with session_scope() as session:
        for bank_id, name in BANKS.items():
            if session.get(models.Bank, bank_id) is None:
                session.add(models.Bank(id=bank_id, name=name))


def _add_missing_columns() -> None:
    """A small migration: a column that is new in models.py is added, empty, to an existing table."""
    inspector = inspect(engine)
    with engine.begin() as connection:
        for table in Base.metadata.sorted_tables:
            existing = {column["name"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name not in existing:
                    kind = column.type.compile(engine.dialect)
                    connection.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {column.name} {kind}"))
