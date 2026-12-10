"""Authenticated feedback to a fixed team mailbox; no feedback stored in the database."""
import base64
import binascii
import io
import http.client
import json
import os
from email.message import EmailMessage
from email.policy import SMTP
from typing import Literal
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request as MailRequest, build_opener

from fastapi import APIRouter, Depends, HTTPException, Request
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from app.auth import consume_limit, get_current_user
from app.database import get_db

router = APIRouter()
RECIPIENT = "wakemateok@gmail.com"
MAX_SCREENSHOT = 2 * 1024 * 1024
MAX_BODY = 4 * ((MAX_SCREENSHOT + 2) // 3) + 65536


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    category: Literal["general", "recommendation", "notification", "account", "suggestion"]
    subject: str = Field(default="", max_length=100)
    description: str = Field(min_length=1, max_length=4000)
    version: str | None = Field(default=None, max_length=64)
    screenshot: str | None = Field(default=None, max_length=4 * ((MAX_SCREENSHOT + 2) // 3))


def clean_attachment(encoded):
    try:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > MAX_SCREENSHOT:
            raise ValueError()
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG")) as image:
            if image.width * image.height > 8_000_000:
                raise ValueError()
            image.thumbnail((1600, 1600))
            clean = image.convert("RGB")
            clean.info.clear()
            out = io.BytesIO()
            clean.save(out, "JPEG", quality=85)
        return out.getvalue()
    except (ValueError, OSError, binascii.Error, Image.DecompressionBombError, UnidentifiedImageError):
        raise HTTPException(422, "invalid_screenshot") from None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/wakemateok%40gmail.com/messages/send"
SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"


def credentials():
    # One Render secret; no mailbox, sender or endpoint comes from the client.
    try:
        config = json.loads(os.environ["FEEDBACK_GMAIL_OAUTH_JSON"])
        fields = ("client_id", "client_secret", "refresh_token")
        if not all(isinstance(config[k], str) and config[k].strip() for k in fields):
            raise ValueError()
        return {k: config[k] for k in fields}
    except (KeyError, TypeError, ValueError):
        raise HTTPException(503, "feedback_unavailable") from None


def provider_post(request, timeout):
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            if response.status != 200:
                raise ValueError()
            value = json.loads(response.read(16384))
            if not isinstance(value, dict):
                raise ValueError()
            return value
    except (OSError, ValueError, EOFError, http.client.HTTPException):
        # Never include Google response bodies, tokens or feedback in logs/errors.
        raise HTTPException(503, "feedback_unconfirmed") from None


def deliver(report):
    message = EmailMessage(policy=SMTP)
    message["From"] = f"WakeMate <{RECIPIENT}>"
    message["To"] = RECIPIENT
    message["Subject"] = "[WakeMate] " + report.category
    body = [report.subject, report.description]
    if report.version:
        body.append("WakeMate: " + report.version)
    message.set_content("\n\n".join(filter(None, body)))
    if report.screenshot is not None:
        message.add_attachment(clean_attachment(report.screenshot),
                               maintype="image", subtype="jpeg", filename="screenshot.jpg")
    config = credentials()
    token_response = provider_post(MailRequest(
        TOKEN_URL, method="POST", data=urlencode({**config, "grant_type": "refresh_token",
                                                  "scope": SEND_SCOPE}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout=5)
    token = token_response.get("access_token")
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise HTTPException(503, "feedback_unconfirmed")
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
    result = provider_post(MailRequest(
        SEND_URL, method="POST", data=json.dumps({"raw": raw}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}), timeout=10)
    if not isinstance(result.get("id"), str) or not result["id"].strip():
        raise HTTPException(503, "feedback_unconfirmed")


async def read_report(request: Request, user=Depends(get_current_user), db: Session = Depends(get_db)):
    consume_limit(db, "feedback", str(user.user_id), 5, seconds=3600)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "feedback_too_large")
        data.extend(chunk)
    try:
        return Report.model_validate_json(data)
    except ValidationError:
        raise HTTPException(422, "invalid_feedback") from None


@router.post("/feedback/", status_code=202)
def submit_feedback(report: Report = Depends(read_report)):
    deliver(report)
    return {"status": "accepted"}
