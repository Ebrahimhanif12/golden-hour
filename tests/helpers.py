"""Events as the city sends them."""
from app.db import session_scope
from app.models import RunInstance


def joined(n=1, bank="BCB", token="tok-1", run_id="R-1"):
    return dict(run_id=run_id, n=n, at="2027-01-01T23:00:00+06:00", kind="BANK_JOINED", bank=bank, name=bank, token=token)


def started(n=2):
    at = "2027-01-01T23:00:00+06:00"
    return dict(run_id="R-1", n=n, at=at, kind="RUN_STARTED", starts_at=at, ends_at=at, seconds_per_minute=9)


def ended(n=3):
    return dict(run_id="R-1", n=n, at="2027-01-02T00:00:00+06:00", kind="RUN_ENDED")


def set_status(instance_id, status):
    with session_scope() as session:
        session.get_one(RunInstance, instance_id).status = status


def status_of(instance_id):
    with session_scope() as session:
        return session.get_one(RunInstance, instance_id).status
