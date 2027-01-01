"""Signing in, and asking for an officer account."""
import time
from collections import defaultdict
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db import session_scope
from app.models import Bank, User
from app.portal.security import check_access, create_token, hash_password, password_matches

router = APIRouter(prefix="/api/auth", tags=["auth"])

Email = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
]
MAX_FAILURES, FAILURE_SECONDS = 10, 300
_failures: dict[str, list[float]] = defaultdict(list)
_NO_ONE = hash_password("nobody has this password")


class Login(BaseModel):
    email: Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=200)]
    password: str = Field(max_length=200)


class Signup(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    email: Email
    password: str = Field(min_length=8, max_length=200)
    bank_id: str


@router.post("/login")
def login(body: Login) -> dict[str, Any]:
    recent = [t for t in _failures[body.email] if t > time.time() - FAILURE_SECONDS]
    if len(recent) >= MAX_FAILURES:
        raise HTTPException(429, "Too many wrong passwords. Wait five minutes and try again.")
    with session_scope() as session:
        user = session.scalar(select(User).where(User.email == body.email))
        # An unknown email takes as long as a wrong password, so that nobody can find out who has an account.
        if not password_matches(body.password, user.password_hash if user else _NO_ONE) or user is None:
            _failures[body.email] = [*recent, time.time()]
            raise HTTPException(401, "Wrong email or password.")
        _failures.pop(body.email, None)
        check_access(user, session.get(Bank, user.bank_id) if user.bank_id else None)
        return {"token": create_token(user.id), "role": user.role, "bank_id": user.bank_id, "name": user.name}


@router.post("/signup")
def signup(body: Signup) -> dict[str, str]:
    try:
        with session_scope() as session:
            if session.get(Bank, body.bank_id) is None:
                raise HTTPException(422, "Choose one of the banks.")
            session.add(
                User(
                    name=body.name, email=body.email, password_hash=hash_password(body.password), role="officer",
                    bank_id=body.bank_id, status="pending",
                )  # fmt: skip
            )
    except IntegrityError as error:
        raise HTTPException(409, "An account with this email already exists.") from error
    return {"status": "pending"}
