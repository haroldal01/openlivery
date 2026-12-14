import base64
import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import bcrypt
import jwt
from cryptography.fernet import Fernet
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .config import get_settings
from .models import RevokedSession


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode(), password_hash.encode())


def create_access_token(user_id: str) -> str:
    settings = get_settings()
    expires = datetime.now(timezone.utc) + timedelta(minutes=settings.access_token_minutes)
    return jwt.encode({"sub": user_id, "exp": expires, "jti": uuid4().hex}, settings.secret_key, algorithm="HS256")


def _decode_session(token: str) -> dict | None:
    try:
        return jwt.decode(token, get_settings().secret_key, algorithms=["HS256"], options={"require": ["sub", "exp"]})
    except jwt.PyJWTError:
        return None


def _token_digest(token: str) -> str:
    # Use the verified signing input so alternate encodings of the signature share a revocation.
    return hashlib.sha256(token.rsplit(".", 1)[0].encode()).hexdigest()


def active_session(db: Session, token: str | None) -> dict | None:
    if not token:
        return None
    payload = _decode_session(token)
    if payload and not db.get(RevokedSession, _token_digest(token)):
        return payload
    return None


def revoke_session(db: Session, token: str | None, *, portal_slug: str | None = None) -> None:
    if not token:
        return
    payload = _decode_session(token)
    if not payload:
        return
    if portal_slug is None:
        if payload.get("type") is not None:
            return
    elif payload.get("type") != "portal" or payload.get("portal_slug") != portal_slug:
        return
    db.execute(delete(RevokedSession).where(RevokedSession.expires_at <= datetime.now(timezone.utc)))
    db.execute(insert(RevokedSession).values(
        token_digest=_token_digest(token), expires_at=datetime.fromtimestamp(payload["exp"], timezone.utc),
    ).on_conflict_do_nothing())
    db.commit()


def create_portal_token(client_id: str, portal_slug: str, portal_user_id: str | None = None) -> str:
    """Session for a client's portal.

    ``sub`` stays the client, so tokens issued before portal users existed keep
    resolving. ``pu`` names the person when there is one, which is what lets a
    reply be attributed and a device be tied to someone rather than to the whole
    business.
    """
    settings = get_settings()
    expires = datetime.now(timezone.utc) + timedelta(minutes=settings.access_token_minutes)
    payload: dict = {"sub": client_id, "portal_slug": portal_slug, "type": "portal", "exp": expires, "jti": uuid4().hex}
    if portal_user_id:
        payload["pu"] = portal_user_id
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


def decode_portal_token(db: Session, token: str | None) -> dict | None:
    payload = active_session(db, token)
    return payload if payload and payload.get("type") == "portal" else None


def _fernet() -> Fernet:
    digest = hashlib.sha256(get_settings().encryption_key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt_secret(value: str) -> str:
    return _fernet().decrypt(value.encode()).decode()


def mask_secret(value: str) -> str:
    if len(value) <= 8:
        return "••••••••"
    return f"{value[:3]}••••••••{value[-4:]}"
