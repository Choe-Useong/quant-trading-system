from __future__ import annotations

import json
import os
import smtplib
import ssl
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any

from live_common.env import load_dotenv


@dataclass(frozen=True)
class NotifyResult:
    sent: bool
    reason: str
    response: dict[str, Any] | None = None


def _provider() -> str:
    load_dotenv()
    return os.getenv("NOTIFY_PROVIDER", "").strip().lower()


def _telegram_credentials() -> tuple[str, str]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    return token, chat_id


def send_notification(message: str, *, timeout: float = 10.0) -> NotifyResult:
    provider = _provider()
    if not provider:
        return NotifyResult(sent=False, reason="provider_disabled")
    if provider != "telegram":
        return NotifyResult(sent=False, reason=f"unsupported_provider:{provider}")
    return send_telegram_message(message, timeout=timeout)


def send_telegram_message(message: str, *, timeout: float = 10.0) -> NotifyResult:
    token, chat_id = _telegram_credentials()
    if not token or not chat_id:
        return NotifyResult(sent=False, reason="telegram_credentials_missing")

    data = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": message,
            "disable_web_page_preview": "true",
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8", errors="replace")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        payload = {"raw": body}
    if not payload.get("ok"):
        return NotifyResult(sent=False, reason="telegram_api_error", response=payload)
    return NotifyResult(sent=True, reason="sent", response=payload)


# Outgoing mail server by sender domain. Port 465 = SSL, otherwise STARTTLS.
# SMTP_HOST (and SMTP_PORT) in .env override this for other providers.
MAIL_SERVERS = {
    "naver.com": ("smtp.naver.com", 587),
    "gmail.com": ("smtp.gmail.com", 587),
    "daum.net": ("smtp.daum.net", 465),
    "hanmail.net": ("smtp.daum.net", 465),
    "kakao.com": ("smtp.kakao.com", 465),
}


def mail_server(address: str) -> tuple[str, int] | None:
    host = os.getenv("SMTP_HOST", "").strip()
    if host:
        return host, int(os.getenv("SMTP_PORT", "").strip() or 587)
    domain = address.rsplit("@", 1)[-1].strip().lower() if "@" in address else ""
    return MAIL_SERVERS.get(domain)


def send_email(subject: str, body: str, *, timeout: float = 20.0) -> NotifyResult:
    """Plain-text mail from MAIL_ADDRESS to MAIL_TO (default: the same address).

    An empty NOTIFY_PROVIDER turns mail off too, so one switch silences every channel.
    Network and login errors are raised; callers catch them like Telegram errors.
    """
    if not _provider():
        return NotifyResult(sent=False, reason="provider_disabled")
    address = os.getenv("MAIL_ADDRESS", "").strip()
    password = os.getenv("MAIL_APP_PASSWORD", "").strip()
    if not address or not password:
        return NotifyResult(sent=False, reason="mail_credentials_missing")
    server = mail_server(address)
    if server is None:
        return NotifyResult(sent=False, reason="mail_server_unknown")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = address
    message["To"] = os.getenv("MAIL_TO", "").strip() or address
    message.set_content(body)
    host, port = server
    context = ssl.create_default_context()
    if port == 465:
        smtp: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    else:
        smtp = smtplib.SMTP(host, port, timeout=timeout)
    try:
        if port != 465:
            smtp.starttls(context=context)
        smtp.login(address, password)
        smtp.send_message(message)
    finally:
        try:
            smtp.quit()
        except (smtplib.SMTPException, OSError):
            pass
    return NotifyResult(sent=True, reason="sent")
