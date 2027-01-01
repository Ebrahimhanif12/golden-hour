"""A bank's own notices. The AI uses them to answer questions; no code path lets one allow a freeze."""
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import session_scope
from app.models import Notice, utcnow
from app.portal.cases import iso
from app.portal.security import Officer, Viewer

router = APIRouter(prefix="/api/notices", tags=["notices"])


class NoticeIn(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


def _shown(notice: Notice) -> dict[str, Any]:
    return {"id": notice.id, "bank_id": notice.bank_id, "text": notice.body, "updated_at": iso(notice.updated_at)}


def _own(session: Session, viewer: Viewer, notice_id: int) -> Notice:
    notice = session.scalar(select(Notice).where(Notice.id == notice_id, Notice.bank_id == viewer.bank_id))
    if notice is None:
        raise HTTPException(404, "This record was not found.")
    return notice


@router.get("")
def list_notices(viewer: Officer) -> list[dict[str, Any]]:
    with session_scope() as session:
        found = session.scalars(select(Notice).where(Notice.bank_id == viewer.bank_id).order_by(Notice.updated_at.desc()))
        return [_shown(notice) for notice in found]


@router.post("", status_code=201)
def add_notice(body: NoticeIn, viewer: Officer) -> dict[str, Any]:
    with session_scope() as session:
        notice = Notice(bank_id=viewer.bank_id, body=body.text, created_by=viewer.user_id)
        session.add(notice)
        session.flush()
        return _shown(notice)


@router.put("/{notice_id}")
def replace_notice(notice_id: int, body: NoticeIn, viewer: Officer) -> dict[str, Any]:
    with session_scope() as session:
        notice = _own(session, viewer, notice_id)
        notice.body, notice.updated_at = body.text, utcnow()
        session.flush()
        return _shown(notice)


@router.delete("/{notice_id}")
def remove_notice(notice_id: int, viewer: Officer) -> dict[str, str]:
    with session_scope() as session:
        session.delete(_own(session, viewer, notice_id))
    return {"status": "removed"}
