"""`nexus notify setup`: secrets go to the secret store only, .env gets plain settings."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from nexus.notify.channels import SMTP_PASSWORD, TELEGRAM_TOKEN
from nexus.notify.setup_wizard import Io, SetupError, run_setup, update_env

# synthetic, correctly shaped, built so no scanner matches this file
FAKE_PASSWORD = " ".join(["abcd", "efgh", "ijkl", "mnop"])  # as Google displays it
FAKE_PASSWORD_STORED = FAKE_PASSWORD.replace(" ", "")
FAKE_TOKEN = "123456789:" + "TESTtokenNotReal" * 2 + "xyz"


class Script:
    def __init__(self, answers: list[str], hidden: list[str]) -> None:
        self.answers, self.hidden = list(answers), list(hidden)
        self.said: list[str] = []
        self.prompts: list[str] = []
        self.stored: dict[str, str] = {}

    def io(self) -> Io:
        def ask(prompt: str) -> str:
            self.prompts.append(prompt)
            return self.answers.pop(0)

        def ask_secret(prompt: str) -> str:
            self.prompts.append(prompt)
            return self.hidden.pop(0)

        return Io(ask=ask, ask_secret=ask_secret, say=self.said.append,
                  store_secret=self.stored.__setitem__, has_secret=lambda n: n in self.stored)


def test_update_env_replaces_in_place_and_keeps_other_lines(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_bytes(b"\xef\xbb\xbf# comment\r\nNEXUS_SMTP_HOST=old\r\nOTHER=1\r\n")
    update_env(env, {"NEXUS_SMTP_HOST": "smtp.example.com", "NEXUS_SMTP_PORT": "587"})
    raw = env.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.decode() == ("# comment\r\nNEXUS_SMTP_HOST=smtp.example.com\r\nOTHER=1\r\n"
                            "NEXUS_SMTP_PORT=587\r\n")


@pytest.mark.parametrize("values", [{SMTP_PASSWORD: "x"}, {TELEGRAM_TOKEN: "x"},
                                    {"NEXUS_SMTP_HOST": "a\nEVIL=1"}])
def test_update_env_refuses_secrets_and_injection(tmp_path: Path,
                                                  values: dict[str, str]) -> None:
    with pytest.raises(SetupError):
        update_env(tmp_path / ".env", values)


def test_update_env_keeps_lf_files_lf(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_bytes(b"A=1\n")
    update_env(env, {"B": "2"})
    assert env.read_bytes() == b"A=1\nB=2\n"


def test_full_setup_stores_secrets_hidden_and_records_arrival(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("OTHER=1\n", encoding="utf-8")
    script = Script(
        answers=["y", "owner@example.com", "", "", "", "y", "", "", "y", "y", "y"],
        hidden=[FAKE_PASSWORD, FAKE_TOKEN])
    sent: list[str] = []
    arrivals: list[tuple[str, str, bool]] = []

    def send_test(test_id: str) -> dict[str, Any]:
        sent.append(test_id)
        return {"deliveries": [{"channel": "email", "status": "sent", "receipt": "250 OK"},
                               {"channel": "telegram", "status": "sent", "receipt": "id 9"}]}

    code = run_setup(tmp_path, script.io(), current={},
                     find_chats=lambda: [{"id": 4242, "type": "private", "name": "me"}],
                     send_test=send_test,
                     record_arrival=lambda *a: arrivals.append(a))
    assert code == 0
    assert script.stored == {SMTP_PASSWORD: FAKE_PASSWORD_STORED, TELEGRAM_TOKEN: FAKE_TOKEN}
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "OTHER=1" in env and "NEXUS_SMTP_HOST=smtp.gmail.com" in env
    assert "NEXUS_NOTIFY_EMAIL_TO=owner@example.com" in env
    assert "NEXUS_TELEGRAM_CHAT_ID=4242" in env
    for secret_value in (FAKE_PASSWORD, FAKE_PASSWORD_STORED, FAKE_TOKEN):
        assert secret_value not in env
        assert all(secret_value not in line for line in script.said + script.prompts)
    assert len(sent) == 1 and arrivals == [(sent[0], "email", True), (sent[0], "telegram", True)]
    assert any("TEST" in line and sent[0] in line for line in script.said)


def test_failed_or_unconfirmed_delivery_is_not_success(tmp_path: Path) -> None:
    script = Script(answers=["n", "n", "y", "n"], hidden=[])
    code = run_setup(tmp_path, script.io(), current={}, find_chats=list,
                     send_test=lambda _t: {"deliveries": [
                         {"channel": "email", "status": "failed", "last_error": "auth"},
                         {"channel": "telegram", "status": "sent", "receipt": "id 1"}]},
                     record_arrival=lambda *a: None)
    assert code == 1  # email failed and the Telegram message was not confirmed


def test_stored_secret_can_be_kept_without_retyping(tmp_path: Path) -> None:
    script = Script(answers=["y", "a@example.com", "", "", "", "", "n", "n"], hidden=[])
    script.stored[SMTP_PASSWORD] = "existing"
    assert run_setup(tmp_path, script.io(), current={}, find_chats=list,
                     send_test=lambda _t: {}, record_arrival=lambda *a: None) == 0
    assert script.stored == {SMTP_PASSWORD: "existing"}


def test_a_doubled_paste_is_refused_without_echo(tmp_path: Path) -> None:
    doubled = " ".join(["qrst", "uvwx", *FAKE_PASSWORD.split()])  # 6 groups: seen for real
    script = Script(answers=["y", "a@example.com", "", "", "", "n", "n"],
                    hidden=[doubled, FAKE_PASSWORD])
    assert run_setup(tmp_path, script.io(), current={}, find_chats=list,
                     send_test=lambda _t: {}, record_arrival=lambda *a: None) == 0
    assert script.stored == {SMTP_PASSWORD: FAKE_PASSWORD_STORED}
    assert any("not stored: expected 16 letters" in line and "24 characters" in line
               for line in script.said)
    assert all(doubled.replace(" ", "") not in line and "qrst" not in line
               for line in script.said)


def test_a_secret_typed_at_a_visible_prompt_is_flagged_not_saved(tmp_path: Path) -> None:
    script = Script(answers=["y", "a@example.com", FAKE_PASSWORD, "", "", "", "n", "n"],
                    hidden=[FAKE_PASSWORD])
    assert run_setup(tmp_path, script.io(), current={}, find_chats=list,
                     send_test=lambda _t: {}, record_arrival=lambda *a: None) == 0
    assert any("looks like a password or token: it was NOT saved" in s for s in script.said)
    assert FAKE_PASSWORD not in (tmp_path / ".env").read_text(encoding="utf-8")


def test_telegram_waits_for_the_message_instead_of_checking_once(tmp_path: Path) -> None:
    polls: list[int] = []
    slept: list[float] = []

    def find_chats() -> list[dict[str, Any]]:
        polls.append(1)  # the message reaches the bot only on the third poll
        return [{"id": 77, "type": "private", "name": "me"}] if len(polls) >= 3 else []

    script = Script(answers=["n", "y", "", "", "n"], hidden=[FAKE_TOKEN])
    assert run_setup(tmp_path, script.io(), current={}, find_chats=find_chats,
                     send_test=lambda _t: {}, record_arrival=lambda *a: None,
                     sleep=slept.append) == 0
    assert len(polls) == 3 and slept == [5, 5]  # one Enter, then polling
    assert "NEXUS_TELEGRAM_CHAT_ID=77" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_email_settings_are_kept_when_telegram_setup_stops(tmp_path: Path) -> None:
    # Telegram: 3 x (Enter, then polling finds nothing), then 3 empty chat-id answers
    script = Script(answers=["y", "a@example.com", "", "", "", "y", "", "", "", "", "", ""],
                    hidden=[FAKE_PASSWORD, FAKE_TOKEN])
    code = run_setup(tmp_path, script.io(), current={}, find_chats=list,
                     send_test=lambda _t: {}, record_arrival=lambda *a: None,
                     sleep=lambda _s: None)
    assert code == 2  # no chat found and no chat id typed
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "NEXUS_SMTP_USER=a@example.com" in env and "TELEGRAM" not in env
