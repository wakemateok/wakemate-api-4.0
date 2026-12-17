"""LINE Login binding and reminder controls. LINE Login is used only to bind an account."""
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import line_client
from app.auth import get_current_user
from app.database import get_db
from app.line_dispatch import dispatch_due_reminders, refresh_quota
from app.line_flex import normalize_language
from app.line_models import LineBinding, LineBindState, LineQuotaSnapshot
from app.models import User

router = APIRouter(tags=["LINE"])


class BindStart(BaseModel):
    language_code: str = Field(default="zh", max_length=16)


class LanguageUpdate(BaseModel):
    language_code: str = Field(default="zh", max_length=16)


def _now():
    return datetime.now(timezone.utc)


def _binding_payload(binding):
    if binding is None:
        return {"linked": False, "enabled": False, "language_code": None}
    return {
        "linked": True,
        "enabled": bool(binding.enabled),
        "language_code": binding.language_code,
        "linked_at": binding.linked_at,
    }


@router.get("/line/config")
def line_config():
    return {
        "enabled": line_client.login_configured(),
        "sending_enabled": line_client.sending_enabled(),
    }


@router.get("/line/status")
def line_status(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    binding = db.query(LineBinding).filter(LineBinding.user_id == user.user_id).first()
    return {
        **_binding_payload(binding),
        "login_configured": line_client.login_configured(),
        "sending_enabled": line_client.sending_enabled(),
    }


@router.post("/line/bind/start")
def start_bind(data: BindStart, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Start LINE Login for a WakeMate session.

    Both orders work: the person may add the official account first, or add it
    during this login. A follow event before login does not create a binding.
    """
    if not line_client.login_configured():
        raise HTTPException(503, "line_not_configured")
    state = secrets.token_urlsafe(24)
    db.add(LineBindState(
        state=state,
        user_id=user.user_id,
        language_code=normalize_language(data.language_code),
        expires_at=_now() + timedelta(minutes=10),
    ))
    db.commit()
    return {"authorize_url": line_client.authorize_url(state)}


@router.get("/line/login/callback")
def line_callback(
    code: str | None = Query(None),
    state: str | None = Query(None),
    error: str | None = Query(None),
    db: Session = Depends(get_db),
):
    site = line_client.public_url()
    if error == "access_denied":
        return HTMLResponse(_page("已取消 LINE 授權。", site, "cancelled"), status_code=400)
    if error or not code or not state:
        return HTMLResponse(_page("LINE 綁定未完成。", site, "failed"), status_code=400)
    row = db.query(LineBindState).filter(LineBindState.state == state).first()
    expires = row.expires_at if row is not None else None
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if row is None or row.used_at is not None or expires is None or expires <= _now():
        return HTMLResponse(_page("LINE 綁定連結已失效。", site, "expired"), status_code=400)
    row.used_at = _now()
    db.commit()
    try:
        access_token = line_client.exchange_code(code)
        line_user_id = line_client.fetch_profile(access_token)
    except RuntimeError:
        return HTMLResponse(_page("LINE 綁定失敗，請回到 WakeMate 再試一次。", site, "failed"), status_code=400)

    taken = db.query(LineBinding).filter(LineBinding.line_user_id == line_user_id).first()
    if taken is not None and taken.user_id != row.user_id:
        return HTMLResponse(_page("這個 LINE 帳號已綁定其他 WakeMate 帳號。", site, "taken"), status_code=409)

    binding = db.query(LineBinding).filter(LineBinding.user_id == row.user_id).first()
    if binding is None:
        binding = LineBinding(user_id=row.user_id, line_user_id=line_user_id)
        db.add(binding)
    binding.line_user_id = line_user_id
    binding.enabled = True
    binding.disabled_by_user = False
    binding.language_code = row.language_code
    binding.updated_at = _now()
    if binding.linked_at is None:
        binding.linked_at = _now()
    db.commit()
    return HTMLResponse(_page("LINE 帳號已綁定。請回到 WakeMate。", site, "linked"))


@router.post("/line/enable")
def enable_line(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    binding = db.query(LineBinding).filter(LineBinding.user_id == user.user_id).first()
    if binding is None:
        raise HTTPException(404, "line_not_linked")
    binding.enabled = True
    binding.disabled_by_user = False
    binding.updated_at = _now()
    db.commit()
    return _binding_payload(binding)


@router.post("/line/disable")
def disable_line(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    binding = db.query(LineBinding).filter(LineBinding.user_id == user.user_id).first()
    if binding is None:
        raise HTTPException(404, "line_not_linked")
    binding.enabled = False
    binding.disabled_by_user = True
    binding.updated_at = _now()
    db.commit()
    return _binding_payload(binding)


@router.post("/line/unlink")
def unlink_line(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    binding = db.query(LineBinding).filter(LineBinding.user_id == user.user_id).first()
    if binding is not None:
        db.delete(binding)
        db.commit()
    return {"linked": False, "enabled": False}


@router.post("/line/language")
def update_language(data: LanguageUpdate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    binding = db.query(LineBinding).filter(LineBinding.user_id == user.user_id).first()
    if binding is None:
        raise HTTPException(404, "line_not_linked")
    binding.language_code = normalize_language(data.language_code)
    binding.updated_at = _now()
    db.commit()
    return _binding_payload(binding)


@router.get("/line/quota")
def quota_status(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    latest = db.query(LineQuotaSnapshot).order_by(LineQuotaSnapshot.id.desc()).first()
    if latest is None and line_client.messaging_configured():
        refresh_quota(db)
        latest = db.query(LineQuotaSnapshot).order_by(LineQuotaSnapshot.id.desc()).first()
    if latest is None:
        return {"available": False}
    return {
        "available": True,
        "quota_type": latest.quota_type,
        "quota_value": latest.quota_value,
        "consumption": latest.consumption,
        "remaining": latest.remaining,
        "checked_at": latest.checked_at,
    }


@router.post("/line/internal/dispatch")
def internal_dispatch(request: Request, db: Session = Depends(get_db)):
    expected = os.getenv("LINE_CRON_SECRET", "").strip()
    supplied = request.headers.get("x-wakemate-line-cron", "")
    if not expected or len(supplied) != len(expected) or not secrets.compare_digest(supplied, expected):
        raise HTTPException(401, "not_permitted")
    return dispatch_due_reminders(db)


def notification_return_url(site, result):
    base = (site or "").strip().rstrip("/") or "https://wakemate.wakemateok.workers.dev"
    return f"{base}/?line_bind={quote(result)}"


def _page(message, site, result):
    target = notification_return_url(site, result)
    href = escape(target, quote=True)
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>WakeMate</title>"
        f"<meta http-equiv='refresh' content='0;url={href}'></head>"
        "<body style='font-family:sans-serif;background:#fff;color:#60371F;padding:24px'>"
        f"<p>{escape(message)}</p><p><a href='{href}'>返回通知中心</a></p>"
        f"<script>location.replace({json.dumps(target)})</script>"
        "</body></html>"
    )
