"""The only way out to Byte City: key, rate limit, retries and a log of every call."""
import asyncio
import logging
import random
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import settings
from app.records import record_api_call

log = logging.getLogger("city")

MAX_ATTEMPTS = 6
FIRST_BACKOFF_SECONDS = 0.5
MAX_BACKOFF_SECONDS = 8.0
REQUEST_TIMEOUT_SECONDS = 20.0


class CityError(Exception):
    """Byte City refused a request. `code` is its fixed error code."""

    def __init__(self, status: int | None, code: str, message: str = "", body: dict | None = None):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.body = body or {}


class CityUnavailable(CityError):
    """No useful answer after every retry. The request was not carried out, or is safe to repeat."""


class OutcomeUnknown(CityError):
    """No answer came, so the request MAY have worked.

    Don't just send it again: look first (LIST_REQUESTS, or GET the run), and if it has to be
    repeated, use the same idempotency key. Not every bank recognises a repeated key.
    """


@dataclass(frozen=True)
class RunRef:
    """Which run a call belongs to, and where to file it in our records."""

    run_id: str
    instance_id: int
    case_id: int | None = None  # our own case row, for the log only


class RateLimiter:
    """At most `limit` calls in any window of one second."""

    WINDOW_SECONDS = 1.05  # slightly over one second, because calls arrive with some jitter

    def __init__(self, limit: int):
        self._limit = limit
        self._sent: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            if len(self._sent) >= self._limit:
                delay = self._sent[0] + self.WINDOW_SECONDS - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                self._sent.popleft()
            self._sent.append(time.monotonic())


class _RecentLookups:
    """Shares a lookup for a moment, so that several checks of one account cost one request."""

    SECONDS = 1.0

    def __init__(self) -> None:
        self._found: dict[tuple, tuple[float, asyncio.Task]] = {}

    async def get(self, key: tuple, look_up: Callable[[], Awaitable[Any]]) -> Any:
        now = time.monotonic()
        if key not in self._found or now - self._found[key][0] > self.SECONDS:
            self._found = {k: v for k, v in self._found.items() if now - v[0] <= self.SECONDS}
            self._found[key] = (now, asyncio.ensure_future(look_up()))
        return await asyncio.shield(self._found[key][1])


class CityClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(
            base_url=settings.city_url,
            headers={"Authorization": f"Bearer {settings.city_key}"},
            timeout=REQUEST_TIMEOUT_SECONDS,
            transport=transport,
        )
        self._recent = _RecentLookups()
        # One limiter for each run, and one (None) for documents outside a run.
        self._limiters: dict[str | None, RateLimiter] = defaultdict(
            lambda: RateLimiter(settings.city_requests_per_second)
        )

    async def close(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------ documents

    async def list_documents(self) -> list[dict[str, Any]]:
        """Every page of the library."""
        documents: list[dict[str, Any]] = []
        path: str | None = "/v1/documents?limit=50"
        while path:
            page = (await self._send("GET", path, log_body=False)).json()
            documents += page["documents"]
            path = page["next"]
        return documents

    async def download(self, url: str, run: RunRef | None = None) -> bytes:
        """A PDF: a bank document, or a caller's file. `url` comes from the city."""
        return (await self._send("GET", url, run=run, log_body=False)).content

    # ------------------------------------------------------------ runs

    async def connect_bank(self, run: RunRef, bank: str, token: str) -> dict[str, Any]:
        return await self._json("POST", f"/banks/{bank}/connect", run, body={"token": token})

    async def get_run(self, run: RunRef) -> dict[str, Any]:
        return await self._json("GET", "", run)

    async def inbox(self, run: RunRef, after: int = 0) -> list[dict[str, Any]]:
        response = await self._send(
            "GET", f"/v1/runs/{run.run_id}/inbox", run=run, params={"after": after}, log_body=False
        )
        return response.json()["events"]

    # ------------------------------------------------------------ look up

    async def get_transfer(self, run: RunRef, transfer_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/transfers/{transfer_id}", run)

    async def get_account(self, run: RunRef, account_id: str, *, fresh: bool = False) -> dict[str, Any]:
        """`fresh` is for amounts that money depends on: it never uses a lookup from a moment ago."""
        if fresh:
            return await self._json("GET", f"/accounts/{account_id}", run)
        key = (run.instance_id, "account", account_id)
        return await self._recent.get(key, lambda: self._json("GET", f"/accounts/{account_id}", run))

    async def get_account_transfers(self, run: RunRef, account_id: str) -> list[dict[str, Any]]:
        """The newest 200 transfers, newest first. That is months of an ordinary account."""
        path = f"/accounts/{account_id}/transfers"
        key = (run.instance_id, "transfers", account_id)
        return (await self._recent.get(key, lambda: self._json("GET", path, run, log_body=False)))["transfers"]

    async def get_action(self, run: RunRef, action_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/actions/{action_id}", run)

    async def get_freeze(self, run: RunRef, freeze_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/freezes/{freeze_id}", run)

    # ------------------------------------------------------------ act

    async def reply(self, run: RunRef, message_id: str, message: str) -> None:
        await self._json("POST", f"/messages/{message_id}/reply", run, body={"message": message}, repeatable=False)

    async def open_case(self, run: RunRef, message_ids: list[str]) -> str:
        """Repeating is safe: a message that already has a case gives MESSAGE_IN_CASE with its id."""
        return (await self._json("POST", "/cases", run, body={"message_ids": message_ids}))["case_id"]

    async def add_message(self, run: RunRef, city_case_id: str, message_id: str) -> None:
        await self._json("POST", f"/cases/{city_case_id}/messages", run, body={"message_id": message_id})

    async def start_action(
        self, run: RunRef, city_case_id: str, action: dict[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        """Returns {action_id, ready_at}. Raises OutcomeUnknown if the bank didn't answer."""
        return await self._json(
            "POST",
            f"/cases/{city_case_id}/actions",
            run,
            body=action,
            headers={"Idempotency-Key": idempotency_key},
            repeatable=False,
        )

    async def close_case(self, run: RunRef, city_case_id: str, closing: dict[str, Any]) -> dict[str, Any]:
        return await self._json("POST", f"/cases/{city_case_id}/close", run, body=closing)

    # ------------------------------------------------------------ transport

    async def _json(self, method: str, run_path: str, run: RunRef, **options: Any) -> dict[str, Any]:
        return (await self._send(method, f"/v1/runs/{run.run_id}{run_path}", run=run, **options)).json()

    async def _send(
        self,
        method: str,
        path: str,
        *,
        run: RunRef | None = None,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        repeatable: bool = True,
        log_body: bool = True,
    ) -> httpx.Response:
        """Sends a request, and repeats it only when that can't do the same thing twice.

        SLOW_DOWN and BANK_UNAVAILABLE mean that nothing was done, so they are always repeated.
        After a timeout nobody knows, so only a `repeatable` request is sent again.
        """
        limiter = self._limiters[run.run_id if run else None]
        last_error = CityUnavailable(None, "NO_ANSWER")
        for attempt in range(1, MAX_ATTEMPTS + 1):
            await limiter.wait()
            started = time.monotonic()
            response: httpx.Response | None = None
            failure: httpx.TransportError | None = None
            try:
                response = await self._http.request(method, path, json=body, params=params, headers=headers)
            except httpx.TransportError as error:
                failure = error
            duration_ms = round((time.monotonic() - started) * 1000)

            error_body = _error_body(response)
            status = response.status_code if response is not None else None
            code = error_body.get("error") if response is not None else type(failure).__name__
            await asyncio.to_thread(
                record_api_call,
                run_instance_id=run.instance_id if run else None,
                case_id=run.case_id if run else None,
                method=method,
                path=path,
                attempt=attempt,
                status=status,
                error=code,
                duration_ms=duration_ms,
                request=body or params,
                response=_loggable(response, log_body),
            )
            log.info("%s %s -> %s %s (%d ms)", method, path, status, code or "", duration_ms)

            if response is not None and response.is_success:
                return response

            never_sent = isinstance(failure, (httpx.ConnectError, httpx.ConnectTimeout))
            not_done = status in (429, 503) or never_sent
            unknown = status == 504 or (failure is not None and not never_sent)
            if unknown and not repeatable:
                raise OutcomeUnknown(status, code or "NO_ANSWER", "the request may have worked", error_body)
            if not (not_done or unknown or (status is not None and status >= 500)):
                raise CityError(status, code or "UNKNOWN", error_body.get("message", ""), error_body)
            last_error = CityUnavailable(status, code or "NO_ANSWER", "gave up after retries", error_body)
            if attempt < MAX_ATTEMPTS:
                await asyncio.sleep(_backoff(attempt))
        raise last_error


def _backoff(attempt: int) -> float:
    delay = min(FIRST_BACKOFF_SECONDS * 2 ** (attempt - 1), MAX_BACKOFF_SECONDS)
    return delay * random.uniform(0.8, 1.2)


def _error_body(response: httpx.Response | None) -> dict[str, Any]:
    if response is None or response.is_success:
        return {}
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _loggable(response: httpx.Response | None, log_body: bool) -> Any:
    if response is None:
        return None
    if response.is_success and not log_body:
        return {"bytes": len(response.content)}
    try:
        return response.json()
    except ValueError:
        return {"bytes": len(response.content)}
