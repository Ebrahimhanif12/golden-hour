"""Cases, freezes and officer corrections, each cut down to what the viewer's bank may see."""
import re
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.orm import Session, defer

from app.agent import store
from app.config import BANKS
from app.db import session_scope
from app.models import Action, Case, Correction, Freeze, LlmCall, Message, RunInstance, Step, User
from app.portal.security import SignedIn, Viewer
from app.portal.visibility import Mask, account_bank, customers, for_others, may_see

router = APIRouter(prefix="/api", tags=["cases"])

MAX_QUOTE = 600
_MESSAGE_ID = re.compile(r"\bMSG-\w+")


class CorrectionIn(BaseModel):
    step_id: int
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


def iso(at: datetime | None) -> str | None:
    """SQLite gives UTC times back without their zone."""
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).isoformat() if at else None


def public_id(case: Case) -> str:
    """The city counts K-1, K-2 … again in every run, so our own number makes the id unique."""
    return f"{case.city_case_id or 'MSG'}.{case.id}"


def _visible_cases(viewer: Viewer) -> Any:
    return (
        select(Case, RunInstance.run_id)
        .join(RunInstance, RunInstance.id == Case.run_instance_id)
        .where(may_see(viewer))
        .options(defer(Case.state))
    )


def _find(session: Session, viewer: Viewer, case_id: str) -> tuple[Case, str]:
    number = case_id.rpartition(".")[2]
    row = None
    if number.isascii() and number.isdigit() and len(number) < 10:
        row = session.execute(_visible_cases(viewer).where(Case.id == int(number))).first()
    if row is None or public_id(row[0]) != case_id:
        raise HTTPException(404, "This record was not found.")
    return row[0], row[1]


def _banks_of(case: Case, others: set[str]) -> list[str]:
    trail = {row[side] for row in case.money_trail or [] for side in ("from_bank", "to_bank")}
    involved = {*(case.banks or []), *trail, *others}
    return [bank for bank in BANKS if bank in involved]


def _extra_banks(session: Session, case_ids: list[int]) -> dict[int, set[str]]:
    """Banks that a customer wrote to, and banks with our freezes."""
    found: dict[int, set[str]] = {i: set() for i in case_ids}
    for table in (Message, Freeze):
        for case_id, bank in session.execute(
            select(table.case_id, table.bank_id).where(table.case_id.in_(case_ids)).distinct()
        ):
            found[case_id].add(bank)
    return found


def _summary(case: Case, run_id: str, banks: list[str], mask: Mask) -> dict[str, Any]:
    return {
        "case_id": public_id(case), "run_id": run_id, "title": mask.text(case.title), "banks": banks,
        "status": case.status.lower(), "outcome": case.outcome.lower() if case.outcome else None,
        "urgent": bool(case.urgent), "unsure": bool(case.unsure), "amount": case.amount_reported,
        "updated_at": iso(case.updated_at),
    }  # fmt: skip


def _mask(case: Case, viewer: Viewer, names: dict[int, dict[str, set[str]]]) -> Mask:
    return Mask(viewer, names.get(case.run_instance_id, {}), case.money_trail[0]["from_bank"] if case.money_trail else None)


@router.get("/cases")
def list_cases(viewer: SignedIn) -> list[dict[str, Any]]:
    with session_scope() as session:
        rows = session.execute(_visible_cases(viewer).order_by(Case.updated_at.desc())).all()
        extra = _extra_banks(session, [case.id for case, _ in rows])
        names = customers(session, {case.run_instance_id for case, _ in rows}) if viewer.bank_id else {}
        return [
            _summary(case, run_id, _banks_of(case, extra[case.id]), _mask(case, viewer, names))
            for case, run_id in rows
        ]


@router.get("/cases/{case_id}")
def get_case(case_id: str, viewer: SignedIn) -> dict[str, Any]:
    with session_scope() as session:
        case, run_id = _find(session, viewer, case_id)
        names = customers(session, {case.run_instance_id}) if viewer.bank_id else {}
        mask = _mask(case, viewer, names)
        messages = session.scalars(select(Message).where(Message.case_id == case.id).order_by(Message.id)).all()
        written_to = {m.message_id: m.bank_id for m in messages}
        first_bank = messages[0].bank_id if messages else None
        trail = [
            {
                "tx": row["tx"], "at": row["at"], "from_account": mask.account(row["from_account"]),
                "from_bank": row["from_bank"], "to_account": mask.account(row["to_account"]), "to_bank": row["to_bank"],
                "amount": row["amount"], "frozen_amount": row["frozen_amount"],
            }
            for row in case.money_trail or []
        ]  # fmt: skip
        caller_message = mask.text(case.message_to_caller)
        if caller_message and viewer.bank_id not in (None, first_bank):
            caller_message = f"Only {BANKS.get(first_bank, 'the bank the customer wrote to')} can read this message."
        steps = session.scalars(select(Step).where(Step.case_id == case.id).order_by(Step.id)).all()
        linked = session.scalars(_visible_cases(viewer).where(Case.id.in_(case.linked_case_ids or []))).all()
        corrections = session.execute(
            select(Correction, User.name)
            .outerjoin(User, User.id == Correction.user_id)
            .where(Correction.case_id == case.id)
            .order_by(Correction.id)
        ).all()
        return {
            **_summary(case, run_id, _banks_of(case, _extra_banks(session, [case.id])[case.id]), mask),
            "cost_usd": session.scalar(select(func.sum(LlmCall.cost_usd)).where(LlmCall.case_id == case.id)) or 0.0,
            "caller_message": caller_message,
            "bank_report": mask.text(case.report_to_bank),
            "linked_case_ids": [public_id(c) for c in linked],
            "money_trail": trail,
            "steps": [shown for step in steps if (shown := _step(step, viewer, mask, written_to))],
            "corrections": [
                {"time": iso(c.created_at), "officer": name or "Officer", "note": mask.text(c.correction), "step_id": c.step_id}
                for c, name in corrections
            ],
        }


def _step(step: Step, viewer: Viewer, mask: Mask, written_to: dict[str, str]) -> dict[str, Any] | None:
    """One step as this viewer may see it. None: not for them."""
    if step.kind == "TRANSFER_SEEN" and mask.concerns_only_others(step.summary):
        return None
    named = _MESSAGE_ID.search(step.summary)
    message_id = (step.request or {}).get("message_id") or (step.result or {}).get("message_id") or (named and named.group())
    bank = written_to.get(message_id, step.bank_id) if message_id else step.bank_id
    foreign = viewer.bank_id is not None and bank is not None and bank != viewer.bank_id
    # A caller's words are shown only if it is certain that they wrote to this bank.
    quote = viewer.bank_id is None or bank == viewer.bank_id
    return {
        "id": step.id,
        "time": step.city_at or iso(step.created_at),
        "kind": step.kind.lower(),
        "summary": mask.text(step.summary),
        "result": _result(step, quote=quote, mask=mask),
        "reason": for_others(bank) if foreign else mask.text(step.reason),
        "documents": step.documents or [],
        "evidence": [] if foreign else [mask.account(e) for e in step.evidence or []],
        "uncertainty": None if foreign else mask.text(step.uncertainty),
    }


def _result(step: Step, *, quote: bool, mask: Mask) -> str | None:
    """How a step ended, in a few words."""
    result = step.result or {}
    if step.kind in ("MESSAGE_FILED", "ASKED_CALLER", "CALLER_UPDATE") and result.get("text"):
        return mask.text(f"“{result['text'][:MAX_QUOTE]}”") if quote else None
    status = result.get("status")
    if status == "LATER":
        return "Waiting: the caller will send it later"
    if status == "NONE":
        return "The caller doesn't have it"
    if isinstance(status, str) and status.isupper():
        words = status.replace("_", " ").capitalize()
        return f"{words}: {result['reason']}" if result.get("reason") and status != "ACCEPTED" else words
    return None if step.ok else "Failed"


@router.post("/cases/{case_id}/corrections", status_code=201)
def correct(case_id: str, body: CorrectionIn, viewer: SignedIn) -> dict[str, str]:
    """An officer marks a decision as wrong. The agent is shown this in later cases of the same kind."""
    with session_scope() as session:
        case, _ = _find(session, viewer, case_id)
        step = session.get(Step, body.step_id)
        if step is None or step.case_id != case.id:
            raise HTTPException(404, "This step was not found in the case.")
        found = case.id
    store.add_correction(found, body.note, user_id=viewer.user_id, bank_id=viewer.bank_id, step_id=body.step_id)
    return {"status": "saved"}


# ---------------------------------------------------------------- freezes


@router.get("/freezes")
def list_freezes(viewer: SignedIn) -> list[dict[str, Any]]:
    """Our freezes, and the requests that were refused or are still being decided. An officer sees those at their bank."""
    with session_scope() as session:
        held = select(Freeze, Case).outerjoin(Case, Case.id == Freeze.case_id).options(defer(Case.state))
        if viewer.bank_id:
            held = held.where(Freeze.bank_id == viewer.bank_id)
        shown = [
            _freeze(f.freeze_id, case, f.bank_id, f.account_id, f.amount, f.kind, f.status, f.basis, f.created_at)
            for f, case in session.execute(held)
        ]
        asked = (
            select(Action, Case).join(Case, Case.id == Action.case_id).options(defer(Case.state))
            .where(Action.type == "REQUEST_FREEZE", may_see(viewer))
        )  # fmt: skip
        for action, case in session.execute(asked):
            bank = account_bank(action.body["account_id"])
            status = (action.result or {}).get("status")
            if status == "ACCEPTED" or viewer.bank_id not in (None, bank) or (status is None and case.status == "CLOSED"):
                continue
            shown.append(
                _freeze(
                    action.action_id or f"Request {action.id}", case, bank, action.body["account_id"], action.body["amount"],
                    None, "rejected" if status else "waiting", action.body["basis"], action.created_at,
                )
            )  # fmt: skip
    return sorted(shown, key=lambda f: f["created_at"], reverse=True)


def _freeze(
    freeze_id: str, case: Case | None, bank: str | None, account: str, amount: int, kind: str | None, status: str,
    document: str | None, created_at: datetime,
) -> dict[str, Any]:  # fmt: skip
    return {
        "freeze_id": freeze_id, "case_id": public_id(case) if case else None, "bank_id": bank, "account_id": account,
        "amount": amount, "kind": kind.lower() if kind else None, "status": status.lower(), "document_id": document,
        "created_at": iso(created_at),
    }  # fmt: skip
