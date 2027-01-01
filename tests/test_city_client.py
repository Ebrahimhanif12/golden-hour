import asyncio

import httpx
import pytest
from sqlalchemy import select

from app import city_client
from app.city_client import CityClient, CityError, OutcomeUnknown, RunRef
from app.db import session_scope
from app.events import store_event
from app.models import ApiCall
from tests.helpers import joined


@pytest.fixture
def no_waiting(monkeypatch):
    monkeypatch.setattr(city_client, "FIRST_BACKOFF_SECONDS", 0.001)




def call_city(responses, action):
    seen = []

    def answer(request):
        seen.append(request)
        result = responses[min(len(seen), len(responses)) - 1]
        if isinstance(result, Exception):
            raise result
        return result

    async def scenario():
        client = CityClient(transport=httpx.MockTransport(answer))
        try:
            return await action(client)
        finally:
            await client.close()

    try:
        return asyncio.run(scenario()), seen
    except CityError as error:
        return error, seen


RUN = RunRef("R-1", 1)
FREEZE = {"type": "REQUEST_FREEZE", "account_id": "X", "amount": 1, "basis": "D", "evidence": []}


def start_freeze(client):
    return client.start_action(RUN, "C-1", FREEZE, "key-1")


def test_slow_down_and_unavailable_are_repeated_with_the_same_key(no_waiting):
    store_event(joined())
    ok = httpx.Response(202, json={"action_id": "A-1", "ready_at": "x"})
    result, seen = call_city(
        [httpx.Response(429, json={"error": "SLOW_DOWN"}), httpx.Response(503, json={"error": "BANK_UNAVAILABLE"}), ok],
        start_freeze,
    )
    assert result["action_id"] == "A-1"
    assert [r.headers["Idempotency-Key"] for r in seen] == ["key-1"] * 3


@pytest.mark.parametrize("lost", [httpx.Response(504, json={"error": "BANK_TIMEOUT"}), httpx.ReadTimeout("x")])
def test_an_action_without_an_answer_is_never_repeated(no_waiting, lost):
    store_event(joined())
    result, seen = call_city([lost], start_freeze)
    assert isinstance(result, OutcomeUnknown)
    assert len(seen) == 1


def test_a_lookup_without_an_answer_is_repeated(no_waiting):
    store_event(joined())
    ok = httpx.Response(200, json={"account_id": "X", "phone": "01712-345678"})
    result, seen = call_city([httpx.ReadTimeout("x"), ok], lambda c: c.get_account(RUN, "X"))
    assert result["phone"] == "01712-345678" and len(seen) == 2
    with session_scope() as session:
        logged = session.scalars(select(ApiCall).order_by(ApiCall.id)).all()
    assert [c.error for c in logged] == ["ReadTimeout", None]
    assert logged[1].response["phone"] == "[phone hidden]"


def test_rate_limit():
    async def scenario():
        limiter = city_client.RateLimiter(5)
        start = asyncio.get_running_loop().time()
        await asyncio.gather(*(limiter.wait() for _ in range(11)))
        return asyncio.get_running_loop().time() - start

    assert asyncio.run(scenario()) >= 2.0
