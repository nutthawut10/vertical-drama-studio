from __future__ import annotations

import secrets
from datetime import datetime, timedelta

import bcrypt
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from app.config import settings
from app.models import User

def active_providers() -> tuple[str, ...]:
    if settings.openrouter_enabled:
        return ("ai_gateway", "gemini", "openrouter", "elevenlabs", "tiktok", "youtube", "meta")
    return ("ai_gateway", "gemini", "elevenlabs", "tiktok", "youtube", "meta")


PROVIDERS = ("ai_gateway", "gemini", "openrouter", "elevenlabs", "tiktok", "youtube", "meta")
PLAN_SERIES_LIMIT = {"free": 1, "creator": 10, "studio": 50}
PLAN_QUEUE_LIMIT = {"free": 1, "creator": 3, "studio": 8}


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def get_fernet() -> Fernet:
    key = settings.fernet_key.strip()
    if not key:
        raise RuntimeError("FERNET_KEY is missing")
    return Fernet(key.encode("utf-8"))


def encrypt_secret(value: str) -> str:
    return get_fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_secret(value: str) -> str:
    try:
        return get_fernet().decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return ""


def ensure_csrf(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def check_csrf(request: Request, token: str) -> None:
    if not token or token != request.session.get("csrf"):
        raise HTTPException(status_code=400, detail="คำขอไม่ถูกต้อง ลองใหม่อีกครั้ง")


def current_user(request: Request, db: Session) -> User | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    user = db.get(User, int(uid))
    if user is None or not user.is_active:
        request.session.pop("uid", None)
        return None
    return user


def require_user(request: Request, db: Session) -> User:
    user = current_user(request, db)
    if user is None:
        raise HTTPException(status_code=401)
    return user


def flash(request: Request, message: str, kind: str = "info") -> None:
    bag = list(request.session.get("flash") or [])
    bag.append({"m": message, "k": kind})
    request.session["flash"] = bag


def pop_flash(request: Request) -> list[dict]:
    bag = list(request.session.get("flash") or [])
    request.session["flash"] = []
    return bag


def new_reset_token() -> tuple[str, datetime]:
    return secrets.token_urlsafe(32), datetime.utcnow() + timedelta(hours=2)
