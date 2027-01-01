"""The agent's reads and writes. They block: call them through `db`."""
import asyncio
from collections.abc import Callable
from datetime import timezone
from typing import Any, TypeVar

from sqlalchemy import select, update

from app.agent.clock import CityClock, parse
from app.db import session_scope
from app.models import (
    Action, Case, Correction, Event, Freeze, LlmCall, Message, RunInstance, Statement, Step, utcnow,
)  # fmt: skip

T = TypeVar("T")


async def db(function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    return await asyncio.to_thread(function, *args, **kwargs)


def load_clock(instance_id: int) -> CityClock | None:
    with session_scope() as session:
        run = session.get_one(RunInstance, instance_id)
        started = session.scalar(
            select(Event).where(Event.run_instance_id == instance_id, Event.kind == "RUN_STARTED")
        )
        if started is None or run.starts_at is None or run.ends_at is None:
            return None
        received = started.received_at
        if received.tzinfo is None:  # SQLite forgets the time zone; we always store UTC
            received = received.replace(tzinfo=timezone.utc)
        return CityClock(
            parse(run.starts_at), parse(run.ends_at), float(started.payload["seconds_per_minute"]), received.timestamp()
        )


# ---------------------------------------------------------------- messages


def get_message(instance_id: int, message_id: str) -> Message:
    with session_scope() as session:
        return session.scalars(
            select(Message).where(Message.run_instance_id == instance_id, Message.message_id == message_id)
        ).one()


def unhandled_messages(instance_id: int) -> list[str]:
    with session_scope() as session:
        return list(
            session.scalars(
                select(Message.message_id)
                .where(Message.run_instance_id == instance_id, Message.handled.is_not(True))
                .order_by(Message.id)
            )
        )


def update_message(row_id: int, **values: Any) -> None:
    with session_scope() as session:
        session.execute(update(Message).where(Message.id == row_id).values(**values))


def case_messages(case_id: int) -> list[Message]:
    with session_scope() as session:
        return list(session.scalars(select(Message).where(Message.case_id == case_id).order_by(Message.id)))


# ---------------------------------------------------------------- cases


def create_case(**values: Any) -> int:
    with session_scope() as session:
        case = Case(**values)
        session.add(case)
        session.flush()
        return case.id


def get_case(case_id: int) -> Case:
    with session_scope() as session:
        return session.get_one(Case, case_id)


def update_case(case_id: int, **values: Any) -> None:
    with session_scope() as session:
        case = session.get_one(Case, case_id)
        if "banks" in values:  # a bank that is involved stays involved, and keeps seeing the case
            values["banks"] = sorted({*(case.banks or []), *values["banks"]})
        for name, value in values.items():
            setattr(case, name, value)


def remember(case_id: int, key: str, value: Any) -> None:
    """Keeps a decision, so that a restart doesn't ask the LLM again or decide differently."""
    with session_scope() as session:
        case = session.get_one(Case, case_id)
        case.state = {**(case.state or {}), key: value}


def run_cases(instance_id: int, *, only_open: bool = False) -> list[Case]:
    with session_scope() as session:
        query = select(Case).where(Case.run_instance_id == instance_id, Case.city_case_id.is_not(None))
        if only_open:
            query = query.where(Case.status == "OPEN")
        return list(session.scalars(query.order_by(Case.id)))


def link_cases(case_id: int, other_id: int) -> bool:
    """Connects two cases both ways. True if that is new."""
    with session_scope() as session:
        first, second = session.get_one(Case, case_id), session.get_one(Case, other_id)
        if other_id in (first.linked_case_ids or []):
            return False
        first.linked_case_ids = [*(first.linked_case_ids or []), other_id]
        second.linked_case_ids = [*(second.linked_case_ids or []), case_id]
        return True


def assign_llm_costs(instance_id: int, message_id: str, case_id: int) -> None:
    """A message is read before its case exists. This files what that cost under the case."""
    with session_scope() as session:
        session.execute(
            update(LlmCall)
            .where(LlmCall.run_instance_id == instance_id, LlmCall.purpose.endswith(f":{message_id}"))
            .values(case_id=case_id)
        )


# ---------------------------------------------------------------- actions


def find_action(instance_id: int, key: str) -> Action | None:
    with session_scope() as session:
        return session.scalar(
            select(Action).where(Action.run_instance_id == instance_id, Action.idempotency_key == key)
        )


def case_actions(case_id: int, action_type: str | None = None) -> list[Action]:
    with session_scope() as session:
        query = select(Action).where(Action.case_id == case_id)
        if action_type:
            query = query.where(Action.type == action_type)
        return list(session.scalars(query.order_by(Action.id)))


def create_action(**values: Any) -> Action:
    with session_scope() as session:
        action = Action(**values)
        session.add(action)
        session.flush()
        return action


def update_action(row_id: int, **values: Any) -> None:
    with session_scope() as session:
        session.execute(update(Action).where(Action.id == row_id).values(**values))


def known_action_ids(instance_id: int) -> set[str]:
    with session_scope() as session:
        return set(
            session.scalars(
                select(Action.action_id).where(Action.run_instance_id == instance_id, Action.action_id.is_not(None))
            )
        )


# ---------------------------------------------------------------- statements


def save_statement(instance_id: int, message_id: str, info: str, answer: dict[str, Any], file_text: str | None) -> None:
    """Saves an answer. A later AVAILABLE replaces LATER, never the other way round."""
    with session_scope() as session:
        known = session.scalar(
            select(Statement).where(
                Statement.run_instance_id == instance_id, Statement.message_id == message_id, Statement.info == info
            )
        )
        if known is None:
            known = Statement(run_instance_id=instance_id, message_id=message_id, info=info, status=answer["status"])
            session.add(known)
        elif known.status == "AVAILABLE" and answer["status"] != "AVAILABLE":
            return
        known.status = answer["status"]
        known.evidence_id = answer.get("evidence_id")
        known.text = answer.get("text") or ""
        known.attachments = answer.get("attachments") or []
        known.file_text = file_text


def case_statements(case_id: int) -> list[Statement]:
    with session_scope() as session:
        return list(
            session.scalars(
                select(Statement)
                .join(
                    Message,
                    (Message.run_instance_id == Statement.run_instance_id)
                    & (Message.message_id == Statement.message_id),
                )
                .where(Message.case_id == case_id)
                .order_by(Statement.id)
            )
        )


# ---------------------------------------------------------------- freezes


def save_freeze(instance_id: int, freeze_id: str, **values: Any) -> None:
    with session_scope() as session:
        freeze = session.scalar(
            select(Freeze).where(Freeze.run_instance_id == instance_id, Freeze.freeze_id == freeze_id)
        )
        if freeze is None:
            freeze = Freeze(run_instance_id=instance_id, freeze_id=freeze_id)
            session.add(freeze)
        for name, value in values.items():
            setattr(freeze, name, value)


def case_freezes(case_id: int) -> list[Freeze]:
    with session_scope() as session:
        return list(session.scalars(select(Freeze).where(Freeze.case_id == case_id).order_by(Freeze.id)))


def run_freezes(instance_id: int) -> list[Freeze]:
    with session_scope() as session:
        return list(session.scalars(select(Freeze).where(Freeze.run_instance_id == instance_id)))


# ---------------------------------------------------------------- corrections


def corrections_for(case_kind: str, banks: list[str], limit: int = 6) -> list[Correction]:
    """The newest corrections of this kind of case, those of the involved banks first."""
    with session_scope() as session:
        found = list(
            session.scalars(
                select(Correction).where(Correction.case_kind == case_kind).order_by(Correction.id.desc()).limit(50)
            )
        )
    return sorted(found, key=lambda c: c.bank_id not in banks)[:limit]


def mark_closed(case_id: int, **values: Any) -> None:
    update_case(case_id, status="CLOSED", closed_at=utcnow(), urgent=False, **values)


def add_correction(
    case_id: int, text: str, *, user_id: int | None = None, bank_id: str | None = None, step_id: int | None = None
) -> int:
    """An officer's correction of a case, with what the case was about, so that a similar one can be recognised."""
    with session_scope() as session:
        case = session.get_one(Case, case_id)
        verdicts = session.scalars(
            select(Step).where(Step.case_id == case_id, Step.kind.in_(("VERDICT", "RELEASE_VERDICT"))).order_by(Step.id)
        ).all()
        marked = session.get(Step, step_id) if step_id is not None else None
        wrong = marked or (verdicts[-1] if verdicts else None)
        decision = f"{wrong.summary}: {wrong.reason or ''}" if wrong else ""
        correction = Correction(
            case_id=case_id, bank_id=bank_id, user_id=user_id, case_kind=case.kind or "OTHER", correction=text,
            situation=case.title, step_id=step_id,
            decision=(f"Closed as {case.outcome}. " if case.outcome else "") + decision,
        )  # fmt: skip
        session.add(correction)
        session.flush()
        return correction.id
