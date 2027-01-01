"""Passwords, tokens, and who may come in. Rights are read from the database at every request, so a suspension works at once."""
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, update

from app.config import settings
from app.db import session_scope
from app.models import Bank, User

log = logging.getLogger("security")

PBKDF2_ROUNDS = 310_000
TOKEN_SECONDS = 24 * 3600
# Without JWT_SECRET, tokens still can't be forged, but a restart signs everyone out.
_SECRET = (settings.jwt_secret or secrets.token_urlsafe(48)).encode()


# ---------------------------------------------------------------- passwords


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def password_matches(password: str, stored: str) -> bool:
    _, rounds, salt, digest = stored.split("$")
    found = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
    return hmac.compare_digest(found.hex(), digest)


# ---------------------------------------------------------------- tokens (JWT, HS256)


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(text: str) -> str:
    return _encode(hmac.new(_SECRET, text.encode(), hashlib.sha256).digest())


def create_token(user_id: int, lifetime: int = TOKEN_SECONDS) -> str:
    header = _encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _encode(json.dumps({"sub": str(user_id), "exp": int(time.time()) + lifetime}).encode())
    return f"{header}.{payload}.{_sign(f'{header}.{payload}')}"


def read_token(token: str) -> int | None:
    """The user id, or None. The algorithm is fixed here, so the token's header can't choose a weaker one."""
    try:
        signed, _, signature = token.rpartition(".")
        if not hmac.compare_digest(_sign(signed).encode(), signature.encode()):
            return None
        payload: dict[str, Any] = json.loads(_decode(signed.split(".")[1]))
        return int(payload["sub"]) if payload["exp"] > time.time() else None
    except (ValueError, KeyError, IndexError):
        return None


# ---------------------------------------------------------------- who is asking


@dataclass(frozen=True)
class Viewer:
    user_id: int
    name: str
    role: str  # admin officer
    bank_id: str | None  # None: the admin


def check_access(user: User, bank: Bank | None) -> None:
    """Throws unless this person may use the site now."""
    if user.status == "pending":
        raise HTTPException(403, "Your account is waiting for admin approval.")
    if user.status != "approved":
        raise HTTPException(403, "Your account is suspended.")
    if user.role != "admin" and (bank is None or bank.status != "active"):
        raise HTTPException(403, "The portal of your bank is suspended.")


def signed_in(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]) -> Viewer:
    user_id = read_token(credentials.credentials) if credentials else None
    with session_scope() as session:
        user = session.get(User, user_id) if user_id is not None else None
        if user is None:
            raise HTTPException(401, "Your session has ended. Sign in again.")
        check_access(user, session.get(Bank, user.bank_id) if user.bank_id else None)
        return Viewer(user.id, user.name, user.role, user.bank_id if user.role != "admin" else None)


def only_admin(viewer: Annotated[Viewer, Depends(signed_in)]) -> Viewer:
    if viewer.role != "admin":
        raise HTTPException(403, "Only the administrator can do this.")
    return viewer


def only_officer(viewer: Annotated[Viewer, Depends(signed_in)]) -> Viewer:
    if viewer.bank_id is None:
        raise HTTPException(403, "Only an officer of a bank can do this.")
    return viewer


SignedIn = Annotated[Viewer, Depends(signed_in)]
Admin = Annotated[Viewer, Depends(only_admin)]
Officer = Annotated[Viewer, Depends(only_officer)]


def seed_admin() -> None:
    """Makes the admin from the environment. A changed password or email there takes effect at the next start."""
    email = settings.admin_email.strip().lower()
    if not email or not settings.admin_password:
        log.warning("ADMIN_EMAIL or ADMIN_PASSWORD is missing, so nobody can use the admin panel")
        return
    if not settings.jwt_secret:
        log.warning("JWT_SECRET is missing, so everyone is signed out at each restart")
    with session_scope() as session:
        session.execute(update(User).where(User.role == "admin", User.email != email).values(status="suspended"))
        user = session.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(name="Admin", email=email, password_hash=hash_password(settings.admin_password), role="admin")
            session.add(user)
        elif not password_matches(settings.admin_password, user.password_hash):
            user.password_hash = hash_password(settings.admin_password)
        user.role, user.status, user.bank_id = "admin", "approved", None
