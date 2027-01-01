"""The admin panel: banks and officers, what the system did, and what the LLM cost."""
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func, or_, select

from app.config import settings
from app.db import session_scope
from app.models import ApiCall, Bank, Case, LlmCall, RunBank, RunInstance, Step, User
from app.portal.cases import iso, public_id
from app.portal.security import Admin

router = APIRouter(prefix="/api/admin", tags=["admin"])

MAX_ACTIVITY = 500


@router.get("/banks")
def list_banks(_: Admin) -> list[dict[str, Any]]:
    with session_scope() as session:
        latest = (
            select(func.max(RunInstance.id)).where(RunInstance.env_label == settings.env_label).scalar_subquery()
        )
        connected = set(
            session.scalars(select(RunBank.bank_id).where(RunBank.run_instance_id == latest, RunBank.connected.is_(True)))
        )
        officers = session.scalars(select(User).where(User.role == "officer").order_by(User.id)).all()
        return [
            {
                "bank_id": bank.id, "name": bank.name, "status": bank.status, "connected": bank.id in connected,
                "officers": [
                    {"id": o.id, "name": o.name, "email": o.email, "status": o.status} for o in officers if o.bank_id == bank.id
                ],
            }
            for bank in session.scalars(select(Bank).order_by(Bank.id))
        ]  # fmt: skip


@router.post("/officers/{officer_id}/{decision}")
def decide_officer(officer_id: int, decision: Literal["approve", "suspend"], _: Admin) -> dict[str, str]:
    with session_scope() as session:
        officer = session.scalar(select(User).where(User.id == officer_id, User.role == "officer"))
        if officer is None:
            raise HTTPException(404, "This record was not found.")
        officer.status = "approved" if decision == "approve" else "suspended"
        return {"status": officer.status}


@router.post("/banks/{bank_id}/{decision}")
def decide_bank(bank_id: str, decision: Literal["suspend", "activate"], _: Admin) -> dict[str, str]:
    """This only closes the bank's portal. The agent never looks at it, so the bank's cases go on."""
    with session_scope() as session:
        bank = session.get(Bank, bank_id)
        if bank is None:
            raise HTTPException(404, "This record was not found.")
        bank.status = "suspended" if decision == "suspend" else "active"
        return {"status": bank.status}


@router.get("/activity")
def activity(_: Admin) -> list[dict[str, Any]]:
    """Every step of every bank, and every city request that failed. Newest first."""
    with session_scope() as session:
        steps = session.execute(
            select(Step.created_at, RunInstance.run_id, Step.bank_id, Step.kind, Step.ok, Step.summary)
            .join(RunInstance, RunInstance.id == Step.run_instance_id)
            .order_by(Step.id.desc())
            .limit(MAX_ACTIVITY)
        ).all()
        calls = session.execute(
            select(ApiCall, RunInstance.run_id)
            .outerjoin(RunInstance, RunInstance.id == ApiCall.run_instance_id)
            .where(or_(ApiCall.status.is_(None), ApiCall.status >= 400))
            .order_by(ApiCall.id.desc())
            .limit(MAX_ACTIVITY)
        ).all()
        rows = [
            {"time": iso(at), "run_id": run_id, "bank_id": bank, "kind": kind.lower(), "ok": ok, "detail": summary}
            for at, run_id, bank, kind, ok, summary in steps
        ]
        rows += [
            {
                "time": iso(call.at), "run_id": run_id, "bank_id": None, "kind": "city_request", "ok": False,
                "detail": f"{call.method} {call.path}: "
                + (f"{call.status} {call.error or ''}".strip() if call.status else f"no answer ({call.error})")
                + f", attempt {call.attempt}",
            }
            for call, run_id in calls
        ]  # fmt: skip
    return sorted(rows, key=lambda row: row["time"], reverse=True)[:MAX_ACTIVITY]


@router.get("/costs")
def costs(_: Admin) -> dict[str, Any]:
    with session_scope() as session:
        rows = session.execute(
            select(Case.id, Case.city_case_id, RunInstance.run_id, func.sum(LlmCall.cost_usd))
            .join(LlmCall, LlmCall.case_id == Case.id)
            .join(RunInstance, RunInstance.id == Case.run_instance_id)
            .group_by(Case.id, Case.city_case_id, RunInstance.run_id)
            .order_by(Case.id.desc())
        ).all()
        everything = session.scalar(select(func.sum(LlmCall.cost_usd))) or 0.0
    cases = [
        {"case_id": public_id(Case(id=i, city_case_id=city_id)), "run_id": run_id, "cost_usd": cost}
        for i, city_id, run_id, cost in rows
    ]
    total = sum(row["cost_usd"] for row in cases)
    # Reading the documents happens once and belongs to no case.
    return {"total_usd": total, "other_usd": max(0.0, everything - total), "cases": cases}


@router.post("/documents/ingest", status_code=202)
def start_ingest(_: Admin, request: Request) -> dict[str, str]:
    """Reads new and changed bank documents in the background. What is already read costs nothing."""
    return {"status": "started" if request.app.state.start_ingest() else "already running"}
