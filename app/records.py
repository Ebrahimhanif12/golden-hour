"""Writes what the system did. These functions block: call them with asyncio.to_thread."""
import logging
from typing import Any

from sqlalchemy import select

from app.db import session_scope
from app.models import ApiCall, LlmCall, Step
from app.privacy import mask_phones, scrub

log = logging.getLogger("records")


def record_step(
    run_instance_id: int,
    kind: str,
    summary: str,
    *,
    event_n: int | None = None,
    case_id: int | None = None,
    bank_id: str | None = None,
    city_at: str | None = None,
    ok: bool = True,
    request: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    reason: str | None = None,
    documents: list[str] | None = None,
    evidence: list[str] | None = None,
    uncertainty: str | None = None,
    llm_cost_usd: float = 0.0,
) -> int:
    """Adds one step. A step about an event is written once, even if the event is replayed."""
    with session_scope() as session:
        if event_n is not None:
            known = session.scalar(
                select(Step.id).where(
                    Step.run_instance_id == run_instance_id, Step.event_n == event_n, Step.kind == kind
                )
            )
            if known is not None:
                return known
        step = Step(
            run_instance_id=run_instance_id,
            event_n=event_n,
            case_id=case_id,
            bank_id=bank_id,
            city_at=city_at,
            kind=kind,
            ok=ok,
            summary=mask_phones(summary),
            request=scrub(request),
            result=scrub(result),
            reason=mask_phones(reason) if reason else None,
            documents=documents or [],
            evidence=evidence or [],
            uncertainty=mask_phones(uncertainty) if uncertainty else None,
            llm_cost_usd=llm_cost_usd,
        )
        session.add(step)
        session.flush()
        return step.id


def record_api_call(**fields: Any) -> None:
    """A lost log line must never stop a freeze, so errors here are only reported."""
    try:
        fields["request"] = scrub(fields.get("request"))
        fields["response"] = scrub(fields.get("response"))
        with session_scope() as session:
            session.add(ApiCall(**fields))
    except Exception:
        log.exception("could not record an API call")


def record_llm_call(**fields: Any) -> None:
    try:
        with session_scope() as session:
            session.add(LlmCall(**fields))
    except Exception:
        log.exception("could not record an LLM call")
