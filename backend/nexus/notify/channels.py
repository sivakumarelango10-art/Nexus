"""External notification channels. All are optional and free:

- desktop:  Windows toast through the built-in Windows PowerShell 5.1 WinRT API (no extra package).
- email:    any SMTP account you already have (e.g. a Gmail app password).
- telegram: a Telegram bot you create with @BotFather (free).

Secrets (SMTP password, Telegram bot token) are read when a message is sent, from the environment
or Windows Credential Manager (`nexus keys set NEXUS_SMTP_PASSWORD`), and never stored, logged
or included in error messages.
"""

from __future__ import annotations

import os
import re
import smtplib
import sys
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import make_msgid

import httpx

from nexus.ai.keys import _keyring_get  # noqa: PLC2701 - shared Credential Manager accessor
from nexus.config import Settings
from nexus.db.models import Notification
from nexus.execution.process import run
from nexus.github.auth import strip_github_credential_env
from nexus.notify.service import Channel, DeliveryError, channel_minimums

# Names of the secrets (not the secrets themselves).
SMTP_PASSWORD = "NEXUS_SMTP_PASSWORD"  # noqa: S105
TELEGRAM_TOKEN = "NEXUS_TELEGRAM_BOT_TOKEN"  # noqa: S105
SECRET_NAMES = (SMTP_PASSWORD, TELEGRAM_TOKEN)
# Windows PowerShell's own AppUserModelID: lets an unpackaged script show toasts.
POWERSHELL_APP_ID = ("{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}"
                     "\\WindowsPowerShell\\v1.0\\powershell.exe")

# Text is passed through environment variables and inserted with CreateTextNode, so message
# content can never inject XML or PowerShell.
_WINRT = ("[void][Windows.UI.Notifications.ToastNotificationManager, "
          "Windows.UI.Notifications, ContentType = WindowsRuntime]")
_TOAST_SCRIPT = "$ErrorActionPreference = 'Stop'\n" + _WINRT + r"""
$type = [Windows.UI.Notifications.ToastTemplateType]::ToastText02
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent($type)
$texts = $xml.GetElementsByTagName('text')
[void]$texts.Item(0).AppendChild($xml.CreateTextNode($env:NEXUS_TOAST_TITLE))
[void]$texts.Item(1).AppendChild($xml.CreateTextNode($env:NEXUS_TOAST_BODY))
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$toast.Tag = $env:NEXUS_TOAST_TAG
$toast.Group = 'nexus'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:NEXUS_TOAST_APP).Show($toast)
"""


def secret(name: str) -> str | None:
    return (os.environ.get(name) or "").strip() or _keyring_get(name)


_EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
_CHAT_ID = re.compile(r"^(-?\d{1,20}|@[A-Za-z][A-Za-z0-9_]{4,31})$")
_SEVERITIES = {"INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"}


def validate_channels(settings: Settings,
                      lookup: Callable[[str], str | None] = secret) -> list[str]:
    """Configuration problems of the email and Telegram channels, without any value in them.

    A half-configured channel is otherwise silently "off" (no host, no recipient) or only fails
    when a real alert is sent (no password, no token). Names settings, never prints secrets.
    """
    s, problems = settings, []
    email_parts = {"NEXUS_SMTP_HOST": s.smtp_host, "NEXUS_NOTIFY_EMAIL_TO": s.notify_email_to}
    email_started = any(email_parts.values()) or bool(s.smtp_user or s.notify_email_from)
    if email_started:
        missing = [name for name, value in email_parts.items() if not value]
        if missing:
            problems.append(f"email is half-configured: {', '.join(missing)} not set, so "
                            "email is off")
        for address in (s.notify_email_to or "").split(","):
            if address.strip() and not _EMAIL.match(address.strip()):
                problems.append("NEXUS_NOTIFY_EMAIL_TO has an entry that is not an email "
                                "address")
        if s.notify_email_from and not _EMAIL.match(s.notify_email_from):
            problems.append("NEXUS_NOTIFY_EMAIL_FROM is not an email address")
        if not 1 <= s.smtp_port <= 65535:
            problems.append("NEXUS_SMTP_PORT is not a valid port (587 STARTTLS, 465 TLS)")
        if s.smtp_user and not lookup(SMTP_PASSWORD):
            problems.append(f"NEXUS_SMTP_USER is set but {SMTP_PASSWORD} is not stored "
                            f"(`uv run nexus keys set {SMTP_PASSWORD}`)")
    token = bool(lookup(TELEGRAM_TOKEN))
    if s.telegram_chat_id and not token:
        problems.append(f"NEXUS_TELEGRAM_CHAT_ID is set but {TELEGRAM_TOKEN} is not stored "
                        f"(`uv run nexus keys set {TELEGRAM_TOKEN}`)")
    if token and not s.telegram_chat_id:
        problems.append("a Telegram bot token is stored but NEXUS_TELEGRAM_CHAT_ID is not set "
                        "(`uv run nexus notify telegram-chats` finds it), so Telegram is off")
    if s.telegram_chat_id and not _CHAT_ID.match(s.telegram_chat_id):
        problems.append("NEXUS_TELEGRAM_CHAT_ID is neither a numeric chat id nor @channelname")
    for name, value in (("NEXUS_NOTIFY_DESKTOP_MIN", s.notify_desktop_min),
                        ("NEXUS_NOTIFY_EMAIL_MIN", s.notify_email_min),
                        ("NEXUS_NOTIFY_TELEGRAM_MIN", s.notify_telegram_min)):
        if value.upper() not in _SEVERITIES:
            problems.append(f"{name} is not one of {', '.join(sorted(_SEVERITIES))} "
                            "(treated as ERROR)")
    return problems


def _headline(n: Notification) -> str:
    return f"NEXUS {n.severity}: {n.title}"


def _body(n: Notification, limit: int) -> str:
    parts = [n.message or ""]
    if n.repository:
        parts.append(f"Repository: {n.repository}")
    if n.job_id:
        parts.append(f"Job: #{n.job_id}")
    text = "\n".join(p for p in parts if p)
    return text if len(text) <= limit else text[: limit - 1] + "…"


class DesktopChannel:
    name = "desktop"

    def __init__(self, powershell: str = "powershell.exe", runner=None) -> None:  # type: ignore[no-untyped-def]
        self._powershell = powershell
        self._run = runner  # None: the module-level `run`, looked up at send time

    def send(self, notification: Notification) -> str | None:
        if sys.platform != "win32":
            raise DeliveryError("desktop notifications need Windows", permanent=True)
        env = {**strip_github_credential_env(os.environ),
               "NEXUS_TOAST_TITLE": _headline(notification)[:120],
               "NEXUS_TOAST_BODY": _body(notification, 240) or notification.category,
               "NEXUS_TOAST_TAG": f"nexus-{notification.id}"[:64],
               "NEXUS_TOAST_APP": POWERSHELL_APP_ID}
        runner = self._run or run
        result = runner([self._powershell, "-NoProfile", "-NonInteractive",
                            "-ExecutionPolicy", "Bypass", "-Command", _TOAST_SCRIPT],
                           env=env, timeout_s=30)
        if result.timed_out or result.returncode != 0:
            raise DeliveryError(f"toast failed (exit {result.returncode}): "
                                f"{(result.stderr or result.stdout)[-200:]}")
        return "shown by Windows"


class EmailChannel:
    name = "email"

    def __init__(self, settings: Settings, smtp_factory=None) -> None:  # type: ignore[no-untyped-def]
        self.settings = settings
        self._factory = smtp_factory

    def send(self, notification: Notification) -> str | None:
        s = self.settings
        if not (s.smtp_host and s.notify_email_to):
            raise DeliveryError("email is not configured", permanent=True)
        password = secret(SMTP_PASSWORD) if s.smtp_user else None
        if s.smtp_user and not password:
            raise DeliveryError(f"{SMTP_PASSWORD} is not set", permanent=True)
        msg = EmailMessage()
        msg_id = make_msgid(domain="nexus.local")
        msg["Message-ID"] = msg_id
        msg["Subject"] = _headline(notification)
        msg["From"] = s.notify_email_from or s.smtp_user or s.notify_email_to
        msg["To"] = s.notify_email_to
        msg.set_content(f"{_body(notification, 4000)}\n\nSent by NEXUS AI at "
                        f"{notification.created_at.isoformat()} (source: {notification.source}).")
        try:
            if self._factory is not None:
                client = self._factory(s.smtp_host, s.smtp_port)
            elif s.smtp_port == 465:
                client = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=20)
            else:
                client = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20)
            with client:
                if s.smtp_port != 465 and self._factory is None:
                    client.starttls()
                if s.smtp_user and password:
                    client.login(s.smtp_user, password)
                refused = client.send_message(msg)
        except smtplib.SMTPAuthenticationError as exc:
            raise DeliveryError(f"SMTP login rejected ({exc.smtp_code})", permanent=True) from None
        except smtplib.SMTPRecipientsRefused as exc:
            codes = sorted({code for code, _msg in exc.recipients.values()})
            raise DeliveryError(f"SMTP refused the recipient ({', '.join(map(str, codes))})",
                                permanent=all(500 <= c < 600 for c in codes)) from None
        except smtplib.SMTPResponseException as exc:
            # 5xx is a final answer (bad sender, policy, size); 4xx is "try again later"
            raise DeliveryError(f"SMTP error: {exc.__class__.__name__} ({exc.smtp_code})",
                                permanent=500 <= exc.smtp_code < 600) from None
        except (smtplib.SMTPException, OSError) as exc:
            raise DeliveryError(f"SMTP error: {exc.__class__.__name__}") from None
        if refused:
            raise DeliveryError("SMTP refused the recipient", permanent=True)
        return (f"SMTP server accepted the message (message_id {msg_id}; "
                "delivery to the inbox is not confirmed)")


class TelegramChannel:
    name = "telegram"

    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self.settings = settings
        self._transport = transport

    def send(self, notification: Notification) -> str | None:
        token = secret(TELEGRAM_TOKEN)
        if not token or not self.settings.telegram_chat_id:
            raise DeliveryError(f"{TELEGRAM_TOKEN} or chat id is not set", permanent=True)
        text = f"{_headline(notification)}\n{_body(notification, 3500)}"
        try:
            with httpx.Client(timeout=15, transport=self._transport) as client:
                response = client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                       json={"chat_id": self.settings.telegram_chat_id,
                                             "text": text, "disable_web_page_preview": True})
        except httpx.HTTPError as exc:  # the URL contains the token: never echo the exception
            raise DeliveryError(f"telegram request failed: {exc.__class__.__name__}") from None
        if response.status_code >= 400:
            permanent = response.status_code in (400, 401, 403, 404)
            raise DeliveryError(f"telegram HTTP {response.status_code}", permanent=permanent)
        try:
            body = response.json()
        except ValueError:
            body = None
        result = body.get("result") if isinstance(body, dict) and body.get("ok") else None
        if not isinstance(result, dict) or "message_id" not in result:
            raise DeliveryError("telegram answered without a message id")
        return f"telegram message_id {result['message_id']}"


def build_channels(settings: Settings) -> dict[str, Channel]:
    """Only the channels that are switched on. A delivery queued for a channel that has since
    been turned off finds no channel and fails permanently instead of being sent."""
    enabled = channel_minimums(settings)
    every: dict[str, Channel] = {"desktop": DesktopChannel(), "email": EmailChannel(settings),
                                 "telegram": TelegramChannel(settings)}
    return {name: channel for name, channel in every.items() if name in enabled}
