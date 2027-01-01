import asyncio

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db import session_scope
from app.events import store_event
from app.main import app
from app.models import Event, RunInstance, Step
from app.worker import Workers
from tests.helpers import ended, joined, set_status, started, status_of


def test_event_is_stored_once():
    first = store_event(joined())
    assert first[1] is True
    assert store_event(joined()) == (first[0], False)


def test_reused_run_id_gets_a_new_instance_but_a_late_copy_does_not():
    old, _ = store_event(joined(token="old"))
    assert store_event(joined(n=2, bank="NEON", token="old-neon"))[0] == old
    set_status(old, "RUNNING")
    assert store_event(joined(token="old")) == (old, False)
    new, is_new = store_event(joined(token="new"))
    assert is_new and new != old
    assert status_of(old) == "ABANDONED"
    assert store_event(started())[0] == new


def test_the_phone_of_a_code_is_never_stored():
    instance, _ = store_event(joined())
    event = dict(run_id="R-1", n=2, at="x", kind="ACTION_RESULT", action_id="A-1", result={"phone": "01XXX-110234", "code": "1"})
    store_event(event)
    with session_scope() as session:
        stored = session.scalars(select(Event).where(Event.n == 2)).one()
    assert stored.payload["result"] == {"phone": "[phone hidden]", "code": "1"}


def test_runs_are_kept_apart():
    assert store_event(joined(run_id="R-1"))[0] != store_event(joined(run_id="R-2"))[0]


def test_event_endpoint_checks_the_key_and_the_body():
    with TestClient(app) as client:
        key = {"Authorization": "Bearer test-key"}
        assert client.post("/events", json=joined()).status_code == 401
        assert client.post("/events", json=joined(), headers={"Authorization": "Bearer no"}).status_code == 401
        check = dict(run_id="CHECK", n=0, kind="CONNECTION_CHECK", at="x")
        assert client.post("/events", json=check, headers=key).status_code == 200
        assert client.post("/events", json=[1], headers=key).status_code == 400
        assert client.get("/health").json()["status"] == "ok"
    with session_scope() as session:
        assert session.scalar(select(func.count(Event.id))) == 0




class FakeCity:
    def __init__(self, inbox):
        self.events, self.connected = inbox, []

    async def inbox(self, run, after=0):
        return self.events

    async def connect_bank(self, run, bank, token):
        self.connected.append((run.instance_id, bank, token))


async def _run_until_done(workers, instance_id=None, seconds=5):
    def pending():
        with session_scope() as session:
            return session.scalar(select(func.count(Event.id)).where(Event.status == "PENDING"))

    async with asyncio.timeout(seconds):
        while pending() or (instance_id and status_of(instance_id) in ("JOINING", "RUNNING")):
            await asyncio.sleep(0.02)
    await workers.stop()


def test_a_restart_catches_up_and_handles_each_event_once():
    instance, _ = store_event(joined())
    city = FakeCity([joined(), started(), ended()])

    async def scenario():
        workers = Workers(city, None)
        await workers.recover()
        await _run_until_done(workers, instance)

    asyncio.run(scenario())
    assert status_of(instance) == "ENDED"
    assert city.connected == [(instance, "BCB", "tok-1")]
    with session_scope() as session:
        assert session.scalars(select(Step.kind).order_by(Step.id)).all() == [
            "BANK_CONNECTED", "RUN_STARTED", "RUN_ENDED",
        ]  # fmt: skip


def test_catch_up_does_not_mix_in_another_run_with_the_same_id():
    old, _ = store_event(joined(token="old"))
    city = FakeCity([joined(token="new"), started(), ended()])

    async def scenario():
        workers = Workers(city, None)
        await workers.catch_up(old)
        await _run_until_done(workers)

    asyncio.run(scenario())
    assert status_of(old) == "ABANDONED"
    with session_scope() as session:
        events = session.scalars(select(Event.n).where(Event.run_instance_id == old)).all()
        newest = session.scalar(select(func.max(RunInstance.id)))
    assert events == [1]
    assert status_of(newest) == "ENDED"
