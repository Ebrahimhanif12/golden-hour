"""POST /events: check the key, store the event, answer 200. The work happens in worker.py."""
import asyncio
import hmac
import logging
import threading
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.db import session_scope
from app.models import Event, RunInstance

log = logging.getLogger("events")
router = APIRouter()

# Choosing a run instance must happen one event at a time. The service runs as one process.
_intake_lock = threading.Lock()


@router.post("/events")
async def receive_event(request: Request) -> dict[str, bool]:
    _check_key(request.headers.get("Authorization", ""))
    event = await _read_event(request)
    if event["kind"] == "CONNECTION_CHECK":
        log.info("connection check answered")
        return {"ok": True}
    # Stored before the 200: if this fails, the city sends the event again.
    instance_id, is_new = await asyncio.to_thread(store_event, event)
    log.info(
        "%s#%d n=%d %s%s", event["run_id"], instance_id, event["n"], event["kind"], "" if is_new else " (duplicate)"
    )
    request.app.state.workers.wake(instance_id)
    return {"ok": True}


def _check_key(header: str) -> None:
    expected = f"Bearer {settings.city_key}"
    if not settings.city_key or not hmac.compare_digest(header.encode(), expected.encode()):
        raise HTTPException(401, "wrong or missing key")


async def _read_event(request: Request) -> dict[str, Any]:
    try:
        event = await request.json()
    except ValueError:
        raise HTTPException(400, "the body is not JSON") from None
    if (
        not isinstance(event, dict)
        or not isinstance(event.get("run_id"), str)
        or type(event.get("n")) is not int
        or not isinstance(event.get("kind"), str)
    ):
        raise HTTPException(400, "an event needs run_id, n and kind")
    return event


def store_event(event: dict[str, Any], instance_id: int | None = None) -> tuple[int, bool]:
    """Stores an event once. Returns its run instance, and whether it is new.

    Pass `instance_id` when the run is already known, as when catching up from the inbox.
    """
    event = _without_phone(event)
    with _intake_lock, session_scope() as session:
        if instance_id is None:
            instance_id = _find_instance(session, event).id
        known = session.scalar(select(Event.id).where(Event.run_instance_id == instance_id, Event.n == event["n"]))
        if known is not None:
            return instance_id, False
        session.add(
            Event(
                run_instance_id=instance_id,
                n=event["n"],
                kind=event["kind"],
                city_at=event.get("at"),
                payload=event,
            )
        )
        return instance_id, True


def _without_phone(event: dict[str, Any]) -> dict[str, Any]:
    """SEND_CODE shows the phone it was sent to. Nothing needs it, so it is never stored."""
    result = event.get("result")
    if isinstance(result, dict) and "phone" in result:
        return {**event, "result": {**result, "phone": "[phone hidden]"}}
    return event


def _find_instance(session: Session, event: dict[str, Any]) -> RunInstance:
    """The run this event belongs to. Ids repeat: a new Test Runner starts again at R-1."""
    latest = session.scalar(
        select(RunInstance)
        .where(RunInstance.env_label == settings.env_label, RunInstance.run_id == event["run_id"])
        .order_by(RunInstance.seq.desc())
        .limit(1)
    )
    if latest is not None and not _starts_new_run(session, latest, event):
        return latest
    if latest is not None and latest.status in ("JOINING", "RUNNING"):
        abandon(session, latest)
    instance = RunInstance(
        env_label=settings.env_label, run_id=event["run_id"], seq=latest.seq + 1 if latest else 1, status="JOINING"
    )
    session.add(instance)
    session.flush()
    return instance


def abandon(session: Session, instance: RunInstance) -> None:
    """Gives up a run that the city no longer plays. What was left to do there has no use now."""
    instance.status = "ABANDONED"
    session.execute(
        update(Event)
        .where(Event.run_instance_id == instance.id, Event.status == "PENDING")
        .values(status="SKIPPED", error="the run was abandoned")
    )


def _starts_new_run(session: Session, latest: RunInstance, event: dict[str, Any]) -> bool:
    """A bank's token is for one run only, so a token we haven't seen can mean a new run.

    The token is compared first: a late copy of an old BANK_JOINED must not split a run in two.
    """
    if event["kind"] != "BANK_JOINED":
        return False
    joins = session.scalars(select(Event).where(Event.run_instance_id == latest.id, Event.kind == "BANK_JOINED"))
    for join in joins:
        if join.payload["bank"] == event["bank"]:
            return join.payload["token"] != event["token"]
    return latest.status != "JOINING"
