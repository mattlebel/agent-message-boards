import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app import config

_is_sqlite = config.DATABASE_URL.startswith("sqlite")

engine = create_engine(
    config.DATABASE_URL,
    pool_pre_ping=True,
    connect_args={"check_same_thread": False} if _is_sqlite else {},
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# Columns added to tables that already exist (create_all only makes new tables): (table, column, type and default).
NEW_COLUMNS = [
    ("trip_stops", "stay_url", "TEXT DEFAULT ''"),
    ("trip_stops", "stay_cost", "VARCHAR(80) DEFAULT ''"),
    ("trip_items", "ends_at", "TIMESTAMP"),
]


def init_db() -> None:
    from app import models  # noqa: F401  (registers tables)

    Base.metadata.create_all(engine)
    _add_columns()


def _add_columns() -> None:
    from sqlalchemy import inspect

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    with engine.begin() as conn:
        for table, column, ddl in NEW_COLUMNS:
            if table in tables and column not in {c["name"] for c in insp.get_columns(table)}:
                guard = "" if _is_sqlite else "IF NOT EXISTS "  # the web app and the cron job can start together
                conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {guard}"{column}" {ddl}'))


@contextmanager
def session_scope():
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session():
    """FastAPI dependency."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def job_lock(name: str):
    """Yields True if this process got the lock. Stops overlapping cron runs."""
    if _is_sqlite:
        yield True
        return
    key = int(hashlib.sha1(name.encode()).hexdigest()[:15], 16)
    with engine.connect() as conn:
        got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar()
        try:
            yield bool(got)
        finally:
            if got:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                conn.commit()
