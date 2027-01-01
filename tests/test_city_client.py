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


def test_a_bank_that_answers_after_our_time_limit_leaves_the_outcome_open(monkeypatch):
    """A real connection: the city sends its 504 later than we wait, and meanwhile other requests go through."""
    monkeypatch.setattr(city_client, "REQUEST_TIMEOUT_SECONDS", 0.4)
    store_event(joined())
    sent = []

    async def city(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        sent.append(head.split(" ")[0])
        slow = head.startswith("POST")
        await asyncio.sleep(1 if slow else 0)
        body = b'{"error": "BANK_TIMEOUT"}' if slow else b'{"account_id": "X"}'
        status = b"504 Gateway Timeout" if slow else b"200 OK"
        writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
        writer.close()

    async def scenario():
        server = await asyncio.start_server(city, "127.0.0.1", 0)
        monkeypatch.setattr(city_client.settings, "city_url", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        client = CityClient()
        freeze = asyncio.ensure_future(start_freeze(client))
        await asyncio.sleep(0.1)
        account = await client.get_account(RUN, "X")
        waiting = not freeze.done()
        result = (await asyncio.gather(freeze, return_exceptions=True))[0]
        await client.close()
        server.close()
        return account, waiting, result

    account, waiting, result = asyncio.run(scenario())
    assert account["account_id"] == "X" and waiting
    assert isinstance(result, OutcomeUnknown) and result.code == "ReadTimeout"
    assert sent.count("POST") == 1
