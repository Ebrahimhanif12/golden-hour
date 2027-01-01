"""Starts actions in the city and waits for their results, without losing or repeating one.

An action is saved before it is sent, and its key never changes. If no answer comes, the agent looks at what the
city has before it sends the same request again.
"""
import asyncio
import logging
from collections import defaultdict
from datetime import timedelta
from typing import Any

from app.agent import store
from app.agent.clock import CityClock, parse
from app.agent.store import db
from app.city_client import CityClient, CityError, CityUnavailable, OutcomeUnknown, RunRef
from app.models import Action

log = logging.getLogger("actions")

GRACE_MINUTES = 1.5  # how late a result event may be before we ask for it
FREEZE_MINUTES = 6  # how long a bank usually takes to decide on a freeze
LIST_MINUTES = 1  # how long LIST_REQUESTS takes; it shows the city as it is when it is ready


class RunOver(Exception):
    """The run has ended or the case is closed, so nothing more can be done in it."""


def stop_if_over(error: CityError) -> None:
    if error.code in ("RUN_FINISHED", "CASE_CLOSED"):
        raise RunOver(error.code) from error


class ActionDesk:
    """Hands each ACTION_RESULT event to whoever waits for it."""

    def __init__(self) -> None:
        self._results: dict[tuple[int, str], asyncio.Future] = {}

    def result(self, instance_id: int, action_id: str) -> asyncio.Future:
        key = (instance_id, action_id)
        if key not in self._results:
            self._results[key] = asyncio.get_running_loop().create_future()
        return self._results[key]

    def deliver(self, instance_id: int, action_id: str, result: dict[str, Any]) -> None:
        future = self.result(instance_id, action_id)
        if not future.done():
            future.set_result(result)


class CaseActions:
    """The actions of one case."""

    def __init__(self, city: CityClient, desk: ActionDesk, run: RunRef, city_case_id: str, clock: CityClock):
        self._city = city
        self._desk = desk
        self._run = run
        self._city_case_id = city_case_id
        self._clock = clock
        # Only requests that could be mistaken for each other wait for each other. The rest of the case goes on.
        self._sending: dict[tuple, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._lists = 0

    async def perform(self, key: str, body: dict[str, Any]) -> Action:
        """Carries out an action once and returns it with its result. Safe to call again with the same key."""
        action = await db(store.find_action, self._run.instance_id, key)
        if action is None:
            action = await db(
                store.create_action, run_instance_id=self._run.instance_id, case_id=self._run.case_id,
                idempotency_key=key, type=body["type"], body=body,
            )  # fmt: skip
            await self._send(action, maybe_sent=False)
        elif action.action_id is None and action.result is None:
            await self._send(action, maybe_sent=True)  # we stopped while sending it
        if action.result is None:
            action.result = scrub_phone(await self._wait(action))
            await db(store.update_action, action.id, result=action.result)
        return action

    async def _send(self, action: Action, maybe_sent: bool) -> None:
        while True:
            async with self._sending[_mistakable(action.body)]:
                try:
                    if maybe_sent and await self._recover(action):
                        break
                    started = await self._city.start_action(
                        self._run, self._city_case_id, action.body, action.idempotency_key
                    )
                    await self._started(action, started["action_id"], started["ready_at"])
                    return
                except OutcomeUnknown:
                    log.warning("case %s: no answer to %s, looking before repeating", self._city_case_id, action.type)
                    maybe_sent = True
                except CityUnavailable:
                    log.warning("case %s: the bank is down, %s waits", self._city_case_id, action.type)
                except CityError as error:
                    stop_if_over(error)
                    raise
            if self._clock.minutes_left() <= 0:
                raise RunOver("the run ended before the bank answered")
            await self._clock.sleep(0.5)
        if action.action_id is None and action.result is None:
            await self._hear_of_freeze(action)

    async def _started(self, action: Action, action_id: str, ready_at: str) -> None:
        action.action_id, action.ready_at = action_id, ready_at
        await db(store.update_action, action.id, action_id=action_id, ready_at=ready_at)

    async def _wait(self, action: Action) -> dict[str, Any]:
        future = self._desk.result(self._run.instance_id, action.action_id)
        while True:
            minutes = max(0.0, self._clock.minutes_until(parse(action.ready_at))) + GRACE_MINUTES
            try:
                return await asyncio.wait_for(asyncio.shield(future), self._clock.real_seconds(minutes) + 1)
            except TimeoutError:
                shown = await self._city.get_action(self._run, action.action_id)
                if shown["result"] is not None:
                    return shown["result"]
                if self._clock.minutes_left() < -GRACE_MINUTES:
                    raise RunOver("the run ended before the result came") from None

    # ------------------------------------------------------------ after a lost answer

    async def _recover(self, action: Action) -> bool:
        """Finds out whether an unanswered request was carried out. True if it was."""
        if action.type == "REQUEST_FREEZE":
            return await self._recover_freeze(action)
        known = await db(store.known_action_ids, self._run.instance_id)
        run = await self._city.get_run(self._run)
        ours = next((c for c in run["cases"] if c["case_id"] == self._city_case_id), None)
        for action_id in ours["action_ids"] if ours else []:
            if action_id not in known:
                shown = await self._city.get_action(self._run, action_id)
                if shown["type"] == action.type:
                    await self._started(action, action_id, shown["ready_at"])
                    return True
        return False

    async def _recover_freeze(self, action: Action) -> bool:
        """Asks the banks whether they received this freeze request. If so, `ready_at` keeps when it was sent."""
        others = [
            a for a in await db(store.case_actions, action.case_id, "REQUEST_FREEZE")
            if a.id != action.id and _same_freeze(a.body, action.body) and (a.action_id or a.result or a.ready_at)
        ]  # fmt: skip
        same = [request for request in await self._list_requests() if _same_freeze(request, action.body)]
        if len(same) <= len(others):
            return False
        for other in others:  # those found in the same way are known by their time
            taken = next((r for r in same if other.action_id is None and r["sent_at"] == other.ready_at), None)
            if taken:
                same.remove(taken)
        await self._found(action, max(same, key=lambda request: request["sent_at"]))
        return True

    async def _found(self, action: Action, request: dict[str, Any]) -> None:
        action.ready_at = request["sent_at"]  # the earliest it can have been decided
        if request["status"] != "PENDING":
            wanted = ("status", "freeze_id", "kind", "renewed", "reason")
            action.result = {k: request[k] for k in wanted if request.get(k) is not None}
        await db(store.update_action, action.id, result=action.result, ready_at=action.ready_at)

    async def _hear_of_freeze(self, action: Action) -> None:
        """The bank has the request, but no event will tell its answer, so the agent asks when it is due."""
        sent_at = action.ready_at
        due = parse(sent_at) + timedelta(minutes=FREEZE_MINUTES)
        while action.result is None:
            await self._clock.sleep(max(0.5, self._clock.minutes_until(due) - LIST_MINUTES + 0.2))
            for request in await self._list_requests():
                if _same_freeze(request, action.body) and request["sent_at"] == sent_at:
                    await self._found(action, request)
                    break
            if action.result is None and self._clock.minutes_left() < 0:
                raise RunOver("the run ended before the bank answered")

    async def _list_requests(self) -> list[dict[str, Any]]:
        """Only a question, so unlike the others it may be sent again freely."""
        while True:
            self._lists += 1
            key = f"{self._run.case_id}:list:{self._clock.now():%H%M%S}:{self._lists}"
            try:
                started = await self._city.start_action(
                    self._run, self._city_case_id, {"type": "LIST_REQUESTS"}, key
                )
                future = self._desk.result(self._run.instance_id, started["action_id"])
                while True:
                    try:
                        seconds = self._clock.real_seconds(1 + GRACE_MINUTES) + 1
                        return (await asyncio.wait_for(asyncio.shield(future), seconds))["requests"]
                    except TimeoutError:
                        shown = await self._city.get_action(self._run, started["action_id"])
                        if shown["result"] is not None:
                            return shown["result"]["requests"]
                        if self._clock.minutes_left() < 0:
                            raise RunOver("the run ended") from None
            except (OutcomeUnknown, CityUnavailable):
                if self._clock.minutes_left() < 0:
                    raise RunOver("the run ended") from None
                await self._clock.sleep(0.5)


def scrub_phone(result: dict[str, Any]) -> dict[str, Any]:
    return {**result, "phone": "[phone hidden]"} if "phone" in result else result


def _same_freeze(one: dict[str, Any], other: dict[str, Any]) -> bool:
    return all(one.get(k) == other.get(k) for k in ("account_id", "amount", "basis"))


def _mistakable(body: dict[str, Any]) -> tuple:
    """After a lost answer, two requests with the same mark can't be told apart."""
    return (body["type"], *(body.get(k) for k in ("account_id", "amount", "basis") if body["type"] == "REQUEST_FREEZE"))
