"""Find the Telegram chat id for NEXUS_TELEGRAM_CHAT_ID, using the bot token already stored in
Windows Credential Manager (or the environment). The token is never printed or logged, and
network errors are reported by class name only because the request URL contains the token."""

from __future__ import annotations

from typing import Any

import httpx

from nexus.notify.channels import TELEGRAM_TOKEN, secret
from nexus.notify.service import DeliveryError, clean


def find_chats(transport: httpx.BaseTransport | None = None) -> list[dict[str, Any]]:
    """Chats that recently messaged the bot: [{"id", "type", "name"}], newest first."""
    token = secret(TELEGRAM_TOKEN)
    if not token:
        raise DeliveryError(f"{TELEGRAM_TOKEN} is not set: run `uv run nexus keys set "
                            f"{TELEGRAM_TOKEN}` first", permanent=True)
    try:
        with httpx.Client(timeout=15, transport=transport) as client:
            response = client.get(f"https://api.telegram.org/bot{token}/getUpdates")
    except httpx.HTTPError as exc:
        raise DeliveryError(f"telegram request failed: {exc.__class__.__name__}") from None
    if response.status_code in (401, 404):
        raise DeliveryError("Telegram rejected the bot token", permanent=True)
    if response.status_code >= 400:
        raise DeliveryError(f"telegram HTTP {response.status_code}")
    try:
        updates = response.json().get("result") or []
    except ValueError:
        raise DeliveryError("telegram returned an unreadable reply") from None
    chats: dict[int, dict[str, Any]] = {}
    for update in reversed(updates):
        message = (update.get("message") or update.get("channel_post")
                   or (update.get("my_chat_member") or {}))
        chat = message.get("chat") if isinstance(message, dict) else None
        if not isinstance(chat, dict) or not isinstance(chat.get("id"), int):
            continue
        name = chat.get("title") or chat.get("username") or chat.get("first_name") or ""
        chats.setdefault(chat["id"], {"id": chat["id"], "type": str(chat.get("type", "")),
                                      "name": clean(str(name), 64)})
    return list(chats.values())
