"""Works through stored events: one worker for each run, in order of `n`.

The events table is the queue, so a restart loses nothing. A crash in the middle of an event means
that it is handled again, so every handler can run twice without harm.
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from app.agent.dispatcher import Agent
from app.city_client import CityClient, CityError, CityUnavailable, RunRef
from app.config import settings
from app.db import session_scope
from app.documents import read_rule_change, store_rule_change
from app.events import abandon, store_event
from app.llm import Llm
from app.models import Action, Event, Freeze, Message, RunBank, RunInstance, utcnow
from app.records import record_step

log = logging.getLogger("worker")

HANDLER_ATTEMPTS = 3
CATCH_UP_RETRY_SECONDS = 10
ACTIVE = ("JOINING", "RUNNING")


class Workers:
    """Starts and stops the worker of each run."""

    def __init__(self, city: CityClient, llm: Llm):
        self.city = city
        self.llm = llm
        self.agent = Agent(city, llm)
        self._signals: dict[int, asyncio.Queue[None]] = {}
        self._tasks: set[asyncio.Task] = set()

    def wake(self, instance_id: int) -> None:
        """Tells a run's worker that there is something to do."""
        if instance_id not in self._signals:
            self._signals[instance_id] = asyncio.Queue()
            self.spawn(self._work(instance_id, self._signals[instance_id]))
        self._signals[instance_id].put_nowait(None)

    def spawn(self, work: Awaitable[Any]) -> None:
        """Runs something beside the event loop's other work, and keeps its errors visible."""
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.error("a background task failed", exc_info=task.exception())

    async def stop(self) -> None:
        await self.agent.stop()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------ one run

    async def _work(self, instance_id: int, signal: asyncio.Queue[None]) -> None:
        gaps_checked: set[int] = set()
        while True:
            await signal.get()
            try:
                while (event := await asyncio.to_thread(_next_pending, instance_id)) is not None:
                    # The city numbers events from 1, so a hole means that we missed one.
                    if event.n not in gaps_checked and await asyncio.to_thread(_has_gap_before, event):
                        gaps_checked.add(event.n)
                        await self._fill_gap(instance_id)
                        continue
                    await self._handle(event)
            except Exception:
                log.exception("run instance %d: the worker had a problem and goes on", instance_id)
                await asyncio.sleep(1)
                signal.put_nowait(None)

    async def _fill_gap(self, instance_id: int) -> None:
        try:
            await self.catch_up(instance_id)
        except CityError as error:
            log.warning("run instance %d: could not fill a gap: %s", instance_id, error)

    async def _handle(self, event: Event) -> None:
        run = await asyncio.to_thread(_run_ref, event.run_instance_id)
        handler = HANDLERS.get(event.kind)
        if handler is None:
            log.warning("%s n=%d: unknown event kind %s", run.run_id, event.n, event.kind)
            await asyncio.to_thread(_finish, event.id, "FAILED", "unknown kind")
            return
        for attempt in range(1, HANDLER_ATTEMPTS + 1):
            try:
                await handler(Context(run, event.n, event.payload, self))
                await asyncio.to_thread(_finish, event.id, "DONE", None)
                return
            except Exception as error:
                refused = isinstance(error, CityError) and not isinstance(error, CityUnavailable)
                log.error("%s n=%d %s failed (attempt %d): %s", run.run_id, event.n, event.kind, attempt, error,
                          exc_info=not isinstance(error, CityError))  # fmt: skip
                if refused or attempt == HANDLER_ATTEMPTS:
                    await asyncio.to_thread(_finish, event.id, "FAILED", str(error))
                    await asyncio.to_thread(
                        record_step, run.instance_id, "EVENT_FAILED", f"{event.kind} could not be handled: {error}",
                        event_n=event.n, city_at=event.city_at, bank_id=event.payload.get("bank"), ok=False,
                    )  # fmt: skip
                    return
                await asyncio.sleep(attempt)

    # ------------------------------------------------------------ restarts

    async def recover(self) -> None:
        """After a start: finish stored events and fetch the ones that came while we were down."""
        for instance_id in await asyncio.to_thread(_active_instances):
            self.spawn(self._recover_run(instance_id))

    async def _recover_run(self, instance_id: int) -> None:
        while True:
            try:
                await self.catch_up(instance_id)
                break
            except CityUnavailable as error:
                log.warning("run instance %d: catch-up will be tried again: %s", instance_id, error)
                await asyncio.sleep(CATCH_UP_RETRY_SECONDS)
            except CityError as error:
                log.error("run instance %d: catch-up was refused: %s", instance_id, error)
                break
        # A rule change may have been stored but not read when we stopped.
        run = await asyncio.to_thread(_run_ref, instance_id)
        for event in await asyncio.to_thread(_handled_rule_changes, instance_id):
            self.spawn(read_rule_change(event, run, self.city, self.llm))
        await self.agent.resume(run)
        self.wake(instance_id)

    async def catch_up(self, instance_id: int) -> None:
        """Stores every event that the city has and we don't.

        It reads the whole inbox, not only what is after the last event. That also fills holes, and
        the bank tokens show whether this is still the same run or a new one with the same id.
        """
        run = await asyncio.to_thread(_run_ref, instance_id)
        try:
            inbox = await self.city.inbox(run, after=0)
        except CityError as error:
            if error.code != "RUN_NOT_FOUND":
                raise
            log.warning("%s#%d is unknown to the city now, so it is over", run.run_id, instance_id)
            await asyncio.to_thread(_abandon, instance_id)
            return

        same_run = await asyncio.to_thread(_is_same_run, instance_id, inbox)
        if same_run:
            results = [await asyncio.to_thread(store_event, event, instance_id) for event in inbox]
        else:
            log.warning("%s now names another run, so #%d is over", run.run_id, instance_id)
            await asyncio.to_thread(_abandon, instance_id)
            results = [await asyncio.to_thread(store_event, event) for event in inbox]
        added = sum(is_new for _, is_new in results)
        log.info("%s#%d caught up: %d events in the inbox, %d were missing", run.run_id, instance_id, len(inbox), added)
        for other in {found for found, _ in results} - {instance_id}:
            self.wake(other)


# ---------------------------------------------------------------- handlers


@dataclass(frozen=True)
class Context:
    """What a handler gets."""

    run: RunRef
    n: int
    event: dict[str, Any]
    workers: Workers

    async def step(self, kind: str, summary: str, **details: Any) -> None:
        await asyncio.to_thread(
            record_step, self.run.instance_id, kind, summary,
            event_n=self.n, city_at=self.event.get("at"), **details,
        )  # fmt: skip


async def on_bank_joined(ctx: Context) -> None:
    bank = ctx.event["bank"]
    await asyncio.to_thread(_save_bank, ctx.run.instance_id, bank, connected=False)
    await ctx.workers.city.connect_bank(ctx.run, bank, ctx.event["token"])
    await asyncio.to_thread(_save_bank, ctx.run.instance_id, bank, connected=True)
    await ctx.step("BANK_CONNECTED", f"{ctx.event['name']} connected", bank_id=bank)
    log.info("%s: %s connected", ctx.run.run_id, bank)


async def on_run_started(ctx: Context) -> None:
    event = ctx.event
    await asyncio.to_thread(
        _set_run, ctx.run.instance_id, status="RUNNING",
        starts_at=event["starts_at"], ends_at=event["ends_at"], seconds_per_minute=event["seconds_per_minute"],
    )  # fmt: skip
    await ctx.step("RUN_STARTED", f"The run started and ends at {event['ends_at']}")


async def on_message(ctx: Context) -> None:
    await asyncio.to_thread(_save_message, ctx.run.instance_id, ctx.event)
    await ctx.step(
        "MESSAGE_RECEIVED",
        f"Message {ctx.event['id']} from {ctx.event['customer']['name']}",
        bank_id=ctx.event["bank"],
        result={k: ctx.event[k] for k in ("text", "transfer_ref", "attachments")},
    )
    ctx.workers.agent.on_message(ctx.run, ctx.event["id"])


async def on_action_result(ctx: Context) -> None:
    ctx.workers.agent.on_action_result(ctx.run, ctx.event["action_id"], ctx.event["result"])
    await ctx.step("ACTION_RESULT", f"Result of {ctx.event['action_id']}", result=ctx.event["result"])


async def on_caller_update(ctx: Context) -> None:
    event = ctx.event
    await ctx.step(
        "CALLER_UPDATE",
        f"The caller of {event['message_id']} sent {event['info']}",
        result={"text": event["text"], "attachments": event["attachments"]},
        evidence=[event["evidence_id"]],
        case_id=await asyncio.to_thread(_case_of_message, ctx.run.instance_id, event["message_id"]),
    )
    ctx.workers.agent.on_caller_update(ctx.run, event)


async def on_transfer_seen(ctx: Context) -> None:
    ctx.workers.agent.on_change(ctx.run)
    await ctx.step(
        "TRANSFER_SEEN",
        f"{ctx.event['transfer']['dir']} {ctx.event['transfer']['amount']} Tk on {ctx.event['account_id']}",
        result=ctx.event["transfer"],
        evidence=[ctx.event["transfer"]["ref"]],
        case_id=await asyncio.to_thread(_case_of_action, ctx.run.instance_id, ctx.event["action_id"]),
    )


async def on_freeze_lapsed(ctx: Context) -> None:
    case_id = await asyncio.to_thread(_lapse, ctx.run.instance_id, ctx.event["freeze_id"], ctx.event["at"])
    await ctx.step(
        "FREEZE_LAPSED",
        f"{ctx.event['freeze_id']} on {ctx.event['account_id']} ended: {ctx.event['amount']} Tk is free again",
        ok=False, case_id=case_id, evidence=[ctx.event["freeze_id"]],
    )
    ctx.workers.agent.on_change(ctx.run)


async def on_rule_change(ctx: Context) -> None:
    event = ctx.event
    await asyncio.to_thread(_set_freezes, ctx.run.instance_id, event["freezes_under_review"], "UNDER_REVIEW")
    await asyncio.to_thread(store_rule_change, event, ctx.run.instance_id)
    # Beside the queue, so that a slow model can't hold up the run's other events.
    ctx.workers.spawn(read_rule_change(event, ctx.run, ctx.workers.city, ctx.workers.llm))
    await ctx.step(
        "RULE_CHANGE",
        f"{event['bank']} replaced {event['withdrawn']} with {event['document']['id']}",
        bank_id=event["bank"],
        documents=[event["withdrawn"], event["document"]["id"]],
        result={"freezes_under_review": event["freezes_under_review"]},
    )
    ctx.workers.agent.on_change(ctx.run)


async def on_run_ended(ctx: Context) -> None:
    await asyncio.to_thread(_set_run, ctx.run.instance_id, status="ENDED")
    await ctx.step("RUN_ENDED", "The run ended")
    log.info("%s ended", ctx.run.run_id)


HANDLERS: dict[str, Callable[[Context], Awaitable[None]]] = {
    "BANK_JOINED": on_bank_joined,
    "RUN_STARTED": on_run_started,
    "MESSAGE": on_message,
    "ACTION_RESULT": on_action_result,
    "CALLER_UPDATE": on_caller_update,
    "TRANSFER_SEEN": on_transfer_seen,
    "FREEZE_LAPSED": on_freeze_lapsed,
    "RULE_CHANGE": on_rule_change,
    "RUN_ENDED": on_run_ended,
}


# ---------------------------------------------------------------- database (blocking)


def _next_pending(instance_id: int) -> Event | None:
    with session_scope() as session:
        return session.scalar(
            select(Event)
            .where(Event.run_instance_id == instance_id, Event.status == "PENDING")
            .order_by(Event.n)
            .limit(1)
        )


def _has_gap_before(event: Event) -> bool:
    with session_scope() as session:
        stored = set(
            session.scalars(
                select(Event.n).where(Event.run_instance_id == event.run_instance_id, Event.n < event.n)
            )
        )
    return any(n not in stored for n in range(1, event.n))


def _finish(event_id: int, status: str, error: str | None) -> None:
    with session_scope() as session:
        event = session.get_one(Event, event_id)
        event.status, event.error, event.processed_at = status, error, utcnow()
        instance = session.get_one(RunInstance, event.run_instance_id)
        instance.last_n_processed = max(instance.last_n_processed, event.n)


def _active_instances() -> list[int]:
    """Runs to recover. Also ended ones that still have stored events to handle."""
    with session_scope() as session:
        pending = select(Event.run_instance_id).where(Event.status == "PENDING")
        return list(
            session.scalars(
                select(RunInstance.id).where(
                    RunInstance.env_label == settings.env_label,
                    RunInstance.status.in_(ACTIVE) | ((RunInstance.status == "ENDED") & RunInstance.id.in_(pending)),
                )
            )
        )


def _handled_rule_changes(instance_id: int) -> list[dict[str, Any]]:
    with session_scope() as session:
        return list(
            session.scalars(
                select(Event.payload).where(
                    Event.run_instance_id == instance_id, Event.kind == "RULE_CHANGE", Event.status == "DONE"
                )
            )
        )


def _run_ref(instance_id: int) -> RunRef:
    with session_scope() as session:
        return RunRef(session.get_one(RunInstance, instance_id).run_id, instance_id)


def _is_same_run(instance_id: int, inbox: list[dict[str, Any]]) -> bool:
    with session_scope() as session:
        joins = session.scalars(
            select(Event).where(Event.run_instance_id == instance_id, Event.kind == "BANK_JOINED")
        ).all()
    tokens = {e["bank"]: e["token"] for e in inbox if e["kind"] == "BANK_JOINED"}
    return all(tokens.get(join.payload["bank"]) == join.payload["token"] for join in joins)


def _set_run(instance_id: int, **values: Any) -> None:
    with session_scope() as session:
        instance = session.get_one(RunInstance, instance_id)
        for name, value in values.items():
            setattr(instance, name, value)


def _abandon(instance_id: int) -> None:
    with session_scope() as session:
        abandon(session, session.get_one(RunInstance, instance_id))


def _save_bank(instance_id: int, bank_id: str, *, connected: bool) -> None:
    with session_scope() as session:
        bank = session.merge(RunBank(run_instance_id=instance_id, bank_id=bank_id))
        if connected:
            bank.connected, bank.connected_at = True, utcnow()


def _save_message(instance_id: int, event: dict[str, Any]) -> None:
    with session_scope() as session:
        known = session.scalar(
            select(Message.id).where(Message.run_instance_id == instance_id, Message.message_id == event["id"])
        )
        if known is None:
            session.add(
                Message(
                    run_instance_id=instance_id,
                    message_id=event["id"],
                    bank_id=event["bank"],
                    customer=event["customer"],
                    text=event["text"],
                    transfer_ref=event["transfer_ref"],
                    attachments=event["attachments"],
                    city_at=event["at"],
                )
            )


def _case_of_message(instance_id: int, message_id: str) -> int | None:
    with session_scope() as session:
        return session.scalar(
            select(Message.case_id).where(Message.run_instance_id == instance_id, Message.message_id == message_id)
        )


def _case_of_action(instance_id: int, action_id: str) -> int | None:
    with session_scope() as session:
        return session.scalar(
            select(Action.case_id).where(Action.run_instance_id == instance_id, Action.action_id == action_id)
        )


def _lapse(instance_id: int, freeze_id: str, city_at: str) -> int | None:
    """Marks a freeze as ended. Returns its case."""
    with session_scope() as session:
        freeze = session.scalar(
            select(Freeze).where(Freeze.run_instance_id == instance_id, Freeze.freeze_id == freeze_id)
        )
        if freeze is None:
            return None
        freeze.status, freeze.lapsed_at = "LAPSED", city_at
        return freeze.case_id


def _set_freezes(instance_id: int, freeze_ids: list[str], status: str) -> None:
    with session_scope() as session:
        for freeze in session.scalars(
            select(Freeze).where(Freeze.run_instance_id == instance_id, Freeze.freeze_id.in_(freeze_ids))
        ):
            freeze.status = status
