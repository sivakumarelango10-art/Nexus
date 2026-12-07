"""Guided, local set-up of the email and Telegram channels (`nexus notify setup`).

Run by the owner in their own terminal. Non-secret settings (SMTP host, addresses, chat id) go
into the git-ignored ``.env``; the SMTP password and the bot token are typed with hidden input
straight into Windows Credential Manager, so they never appear on screen, in shell history, in
``.env``, in logs or in the audit trail. The wizard then sends one clearly marked TEST message,
shows each channel's delivery result and asks the owner whether it actually arrived; the answer
is written to the audit log as evidence.
"""

from __future__ import annotations

import re
import secrets as pysecrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nexus.notify.channels import SMTP_PASSWORD, TELEGRAM_TOKEN

_KEY = re.compile(r"^\s*([A-Z0-9_]+)\s*=")
_EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


class SetupError(ValueError):
    pass


def update_env(path: Path, values: Mapping[str, str]) -> None:
    """Set KEY=value lines in a .env file in place (other lines untouched), UTF-8 no BOM."""
    for key, value in values.items():
        if not re.fullmatch(r"[A-Z0-9_]+", key) or any(c in value for c in "\r\n\x00"):
            raise SetupError(f"refusing to write an unsafe value for {key}")
        if key in (SMTP_PASSWORD, TELEGRAM_TOKEN):
            raise SetupError(f"{key} is a secret and never goes into .env")
    raw = path.read_bytes() if path.exists() else b""
    newline = "\r\n" if b"\r\n" in raw else "\n"  # keep the file's own line endings
    lines = raw.decode("utf-8-sig").splitlines()
    pending = dict(values)
    for i, line in enumerate(lines):
        m = _KEY.match(line)
        if m and m.group(1) in pending:
            lines[i] = f"{m.group(1)}={pending.pop(m.group(1))}"
    lines += [f"{k}={v}" for k, v in pending.items()]
    path.write_bytes((newline.join(lines) + newline).encode("utf-8"))


@dataclass
class Io:
    ask: Callable[[str], str]  # visible input
    ask_secret: Callable[[str], str]  # hidden input (getpass)
    say: Callable[[str], None]
    store_secret: Callable[[str, str], None]
    has_secret: Callable[[str], bool]


def _yes(io: Io, prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    answer = io.ask(f"{prompt} [{hint}] ").strip().lower()
    return default if not answer else answer in ("y", "yes")


def _value(io: Io, prompt: str, default: str = "",
           check: Callable[[str], bool] | None = None) -> str:
    for _ in range(3):
        shown = f" [{default}]" if default else ""
        value = io.ask(f"{prompt}{shown}: ").strip() or default
        if value and (check is None or check(value)):
            return value
        io.say("  that does not look right; try again")
    raise SetupError(f"no valid value for: {prompt}")


def _secret(io: Io, name: str, prompt: str) -> None:
    if io.has_secret(name) and _yes(io, f"{name} is already stored. Keep it?", default=True):
        return
    for _ in range(3):
        value = io.ask_secret(f"{prompt} (input hidden): ").strip()
        if value:
            io.store_secret(name, value)
            io.say(f"  {name} stored in Windows Credential Manager")
            return
    raise SetupError(f"{name} was not entered")


def setup_email(io: Io, current: Mapping[str, str]) -> dict[str, str]:
    io.say("Email: use a Gmail *app password* (Google Account > Security > 2-Step Verification"
           " > App passwords), never your normal password. Outbound mail only.")
    sender = _value(io, "Sender address (the SMTP login)", current.get("NEXUS_SMTP_USER", ""),
                    lambda v: bool(_EMAIL.match(v)))
    to = _value(io, "Send alerts to", current.get("NEXUS_NOTIFY_EMAIL_TO", sender),
                lambda v: bool(_EMAIL.match(v)))
    host = _value(io, "SMTP server", current.get("NEXUS_SMTP_HOST", "smtp.gmail.com"),
                  lambda v: bool(re.fullmatch(r"[A-Za-z0-9.-]+", v)))
    port = _value(io, "SMTP port (587 STARTTLS, 465 TLS)",
                  current.get("NEXUS_SMTP_PORT", "587"), lambda v: v in ("587", "465"))
    _secret(io, SMTP_PASSWORD, "SMTP app password")
    return {"NEXUS_SMTP_HOST": host, "NEXUS_SMTP_PORT": port, "NEXUS_SMTP_USER": sender,
            "NEXUS_NOTIFY_EMAIL_FROM": sender, "NEXUS_NOTIFY_EMAIL_TO": to}


def setup_telegram(io: Io, current: Mapping[str, str],
                   find_chats: Callable[[], list[dict[str, Any]]]) -> dict[str, str]:
    io.say("Telegram: create a bot with @BotFather (/newbot) and copy its token.")
    _secret(io, TELEGRAM_TOKEN, "Bot token")
    chats: list[dict[str, Any]] = []
    for _ in range(3):
        io.ask("Now open your bot in Telegram, send it any message, then press Enter ")
        try:
            chats = find_chats()
        except Exception as exc:  # noqa: BLE001 - shown to the owner, token never included
            io.say(f"  could not read the bot's chats: {exc}")
            continue
        if chats:
            break
        io.say("  no message seen yet")
    for chat in chats:
        io.say(f"  chat {chat['id']} ({chat['type']}) {chat['name']}")
    default = str(chats[0]["id"]) if len(chats) == 1 else current.get(
        "NEXUS_TELEGRAM_CHAT_ID", "")
    chat_id = _value(io, "Chat id to alert", default,
                     lambda v: bool(re.fullmatch(r"-?\d{1,20}|@[A-Za-z][A-Za-z0-9_]{4,31}", v)))
    return {"NEXUS_TELEGRAM_CHAT_ID": chat_id}


def new_test_id() -> str:
    return pysecrets.token_hex(3).upper()


def run_setup(root: Path, io: Io, *, current: Mapping[str, str],
              find_chats: Callable[[], list[dict[str, Any]]],
              send_test: Callable[[str], dict[str, Any]],
              record_arrival: Callable[[str, str, bool], None]) -> int:
    """Returns 0 when every channel the owner set up delivered and was confirmed received."""
    values: dict[str, str] = {}
    try:
        if _yes(io, "Set up email alerts?"):
            values |= setup_email(io, current)
        if _yes(io, "Set up Telegram alerts?"):
            values |= setup_telegram(io, current, find_chats)
    except SetupError as exc:
        io.say(f"stopped: {exc}")
        return 2
    if values:
        update_env(root / ".env", values)
        io.say(f"saved {', '.join(sorted(values))} to .env (no secrets)")
    if not _yes(io, "Send a TEST notification now?", default=True):
        return 0
    test_id = new_test_id()
    result = send_test(test_id)
    io.say(f"TEST notification sent with test id {test_id}")
    ok = True
    for d in result.get("deliveries", []):
        channel, status = str(d.get("channel")), str(d.get("status"))
        detail = d.get("receipt") or d.get("last_error") or ""
        io.say(f"  {channel:<9} {status:<8} {detail}")
        if channel not in ("email", "telegram"):
            continue
        if status != "sent":
            ok = False
            continue
        arrived = _yes(io, f"Did the {channel} TEST message {test_id} arrive?")
        record_arrival(test_id, channel, arrived)
        ok = ok and arrived
    return 0 if ok else 1
