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
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nexus.notify.channels import SMTP_PASSWORD, TELEGRAM_TOKEN

_KEY = re.compile(r"^\s*([A-Z0-9_]+)\s*=")
_EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
# Shapes of the two secrets, used to refuse a mistyped or doubled paste before it is stored
# and to warn when one is typed at a visible prompt by mistake.
_GMAIL_APP_PASSWORD = re.compile(r"^[a-z]{16}$")
_BOT_TOKEN = re.compile(r"^\d{5,20}:[A-Za-z0-9_-]{30,64}$")
_LOOKS_SECRET = re.compile(r"^[a-z]{4}( ?[a-z]{4}){3}$|^\d{5,20}:[A-Za-z0-9_-]{30,64}$")
TELEGRAM_WAIT_S = 120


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
        if _LOOKS_SECRET.match(value):
            io.say("  that looks like a password or token: it was NOT saved. Secrets are typed "
                   "only at a hidden prompt. If it was a real one, revoke it and create a new "
                   "one, because it is now visible on your screen.")
        io.say("  that does not look right; try again")
    raise SetupError(f"no valid value for: {prompt}")


def _secret(io: Io, name: str, prompt: str,
            normalize: Callable[[str], str] = str.strip,
            check: Callable[[str], bool] | None = None, shape: str = "") -> None:
    if io.has_secret(name) and _yes(io, f"{name} is already stored. Keep it?", default=True):
        return
    for _ in range(3):
        value = normalize(io.ask_secret(f"{prompt} (input hidden): "))
        if value and (check is None or check(value)):
            io.store_secret(name, value)
            io.say(f"  {name} stored in Windows Credential Manager")
            return
        if value:  # never echo it; say only what shape was expected and what arrived
            io.say(f"  not stored: expected {shape}, got {len(value)} characters "
                   "(a doubled or partial paste?). Try again.")
    raise SetupError(f"{name} was not entered")


def _gmail_password(value: str) -> str:
    return "".join(value.split()).lower()  # Google shows it in 4 groups; spaces are optional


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
    if host.lower() == "smtp.gmail.com":
        _secret(io, SMTP_PASSWORD, "Gmail app password", normalize=_gmail_password,
                check=lambda v: bool(_GMAIL_APP_PASSWORD.match(v)),
                shape="16 letters (4 groups of 4)")
    else:
        _secret(io, SMTP_PASSWORD, "SMTP password")
    return {"NEXUS_SMTP_HOST": host, "NEXUS_SMTP_PORT": port, "NEXUS_SMTP_USER": sender,
            "NEXUS_NOTIFY_EMAIL_FROM": sender, "NEXUS_NOTIFY_EMAIL_TO": to}


def wait_for_chats(io: Io, find_chats: Callable[[], list[dict[str, Any]]],
                   sleep: Callable[[float], None], wait_s: int = TELEGRAM_WAIT_S,
                   every_s: int = 5) -> list[dict[str, Any]]:
    """Poll the bot (read-only, nothing is consumed) until a chat has messaged it."""
    waited = 0
    while True:
        try:
            chats = find_chats()
        except Exception as exc:  # noqa: BLE001 - shown to the owner, token never included
            io.say(f"  could not read the bot's chats: {exc}")
            chats = []
        if chats or waited >= wait_s:
            return chats
        sleep(every_s)
        waited += every_s


def setup_telegram(io: Io, current: Mapping[str, str],
                   find_chats: Callable[[], list[dict[str, Any]]],
                   sleep: Callable[[float], None] = time.sleep) -> dict[str, str]:
    io.say("Telegram: create a bot with @BotFather (/newbot) and copy its token.")
    _secret(io, TELEGRAM_TOKEN, "Bot token", check=lambda v: bool(_BOT_TOKEN.match(v)),
            shape="a token like 123456789:ABC... from @BotFather")
    chats: list[dict[str, Any]] = []
    for _ in range(3):
        io.ask("In the Telegram app (not here), open your bot, press Start or send it any "
               "message, then press Enter here ")
        io.say(f"  waiting up to {TELEGRAM_WAIT_S} s for the message to reach the bot...")
        chats = wait_for_chats(io, find_chats, sleep)
        if chats:
            break
        io.say("  no message has reached this bot yet: check that it is the bot whose token "
               "you stored")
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
              record_arrival: Callable[[str, str, bool], None],
              sleep: Callable[[float], None] = time.sleep) -> int:
    """Returns 0 when every channel the owner set up delivered and was confirmed received."""
    def save(values: dict[str, str]) -> None:  # each finished section is kept at once
        update_env(root / ".env", values)
        io.say(f"  saved {', '.join(sorted(values))} to .env (no secrets)")

    try:
        if _yes(io, "Set up email alerts?"):
            save(setup_email(io, current))
        if _yes(io, "Set up Telegram alerts?"):
            save(setup_telegram(io, current, find_chats, sleep))
    except SetupError as exc:
        io.say(f"stopped: {exc}")
        return 2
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
