"""API key slots: read from `.env`/environment or Windows Credential Manager (keyring).

Keys are wrapped so they never appear in repr/str/logs. Slots that share a quota group
(same Google Cloud project / Groq organization) are budgeted together by the quota manager.
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

log = logging.getLogger(__name__)
KEYRING_SERVICE = "nexus-ai"
SLOTS = {"gemini": 10, "groq": 5}
GITHUB_TOKEN_ROLES: dict[str, str] = {
    "NEXUS_GITHUB_READ_TOKEN": "read",
    "NEXUS_GITHUB_CLONE_TOKEN": "clone",
    "NEXUS_GITHUB_TOKEN": "write",
}
GITHUB_TOKEN_NAMES: tuple[str, ...] = tuple(GITHUB_TOKEN_ROLES)


@dataclass(frozen=True)
class KeySlot:
    provider: str
    slot: int
    quota_group: str
    source: str  # env | keyring
    _key: str = field(repr=False)

    @property
    def secret(self) -> str:
        return self._key

    @property
    def env_name(self) -> str:
        return f"{self.provider.upper()}_API_KEY_{self.slot:02d}"

    def __repr__(self) -> str:
        return (f"KeySlot({self.provider}#{self.slot:02d}, group={self.quota_group}, "
                f"source={self.source})")

    __str__ = __repr__


def _keyring_get(name: str) -> str | None:
    try:
        import keyring  # local import: optional backend
        from keyring.errors import KeyringError
    except ImportError:  # pragma: no cover - keyring is a declared dependency
        return None
    try:
        return keyring.get_password(KEYRING_SERVICE, name)
    except (KeyringError, RuntimeError, OSError):
        return None


def keyring_set(name: str, value: str) -> None:
    import keyring

    cleaned = value.strip()
    if not cleaned:
        raise ValueError("empty value cannot be stored in Windows Credential Manager")
    keyring.set_password(KEYRING_SERVICE, name, cleaned)


def keyring_delete(name: str) -> None:
    import keyring
    from keyring.errors import PasswordDeleteError

    with contextlib.suppress(PasswordDeleteError):
        keyring.delete_password(KEYRING_SERVICE, name)


def resolve_secret(
    name: str,
    env: Mapping[str, str] | None = None,
    *,
    use_keyring: bool = True,
    keyring_lookup: Callable[[str], str | None] | None = None,
) -> tuple[str | None, str]:
    """Resolve a named secret from process env first, then Windows Credential Manager.

    Returns ``(value, source)`` where ``source`` is ``"env"``, ``"keyring"``, or ``"missing"``.
    """
    source_env = os.environ if env is None else env
    env_val = (source_env.get(name) or "").strip()
    if env_val:
        return env_val, "env"
    if use_keyring:
        lookup = keyring_lookup if keyring_lookup is not None else _keyring_get
        kr_val = (lookup(name) or "").strip()
        if kr_val:
            return kr_val, "keyring"
    return None, "missing"


def load_slots(env: Mapping[str, str], use_keyring: bool = True) -> list[KeySlot]:
    slots: list[KeySlot] = []
    for provider, count in SLOTS.items():
        for i in range(1, count + 1):
            name = f"{provider.upper()}_API_KEY_{i:02d}"
            value = (env.get(name) or "").strip()
            source = "env"
            if not value and use_keyring:
                value = (_keyring_get(name) or "").strip()
                source = "keyring"
            if not value:
                continue
            group = (env.get(f"{provider.upper()}_QUOTA_GROUP_{i:02d}") or "").strip()
            # Unknown project/org => all keys of this provider share ONE quota (safe default).
            slots.append(KeySlot(provider, i, group or f"{provider}-default", source, value))
    return slots
