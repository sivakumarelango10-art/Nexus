import logging

from nexus.redaction import MASK, RedactingFilter, redact, redact_obj
from tests.conftest import FAKE_TOKEN


def test_redacts_known_token_formats() -> None:
    samples = [
        FAKE_TOKEN,
        "github_pat_" + "x" * 60,
        "AIza" + "B" * 35,
        "gsk_" + "c" * 40,
        "sk-ant-" + "d" * 40,
        "AKIA" + "E" * 16,
    ]
    for secret in samples:
        out = redact(f"value={secret} end")
        assert secret not in out
        assert MASK in out


def test_redacts_sarvam_style_keys_but_not_ordinary_names() -> None:
    key = "sk_" + "a1b2c3d4" + "_" + "Zz9" * 8
    assert redact(f"key={key} end") == "key=[REDACTED] end"
    assert redact("sk_" + "q7" * 16) == "[REDACTED]"
    for name in ("sk_learn_model", "sk_test", "task_sk_internationalisation", "disk_usage_1"):
        assert redact(name) == name


def test_authorization_header_keeps_scheme() -> None:
    out = redact("Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345")
    assert out == f"Authorization: Bearer {MASK}"


def test_private_key_block() -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n-----END RSA PRIVATE KEY-----"
    assert redact(f"key:\n{pem}\n") == f"key:\n{MASK}\n"


def test_plain_text_untouched() -> None:
    text = "Discovered 41 repositories for sivakumarelango10-art"
    assert redact(text) == text


def test_redact_obj_masks_sensitive_keys_and_nested_values() -> None:
    data = {"api_key": "plain", "nested": [{"note": f"tok {FAKE_TOKEN}"}], "count": 3}
    out = redact_obj(data)
    assert out["api_key"] == MASK
    assert FAKE_TOKEN not in str(out)
    assert out["count"] == 3


def test_logging_filter_redacts_args(caplog) -> None:  # type: ignore[no-untyped-def]
    logger = logging.getLogger("nexus.test.redaction")
    logger.addFilter(RedactingFilter())
    with caplog.at_level(logging.INFO, logger="nexus.test.redaction"):
        logger.info("token is %s", FAKE_TOKEN)
    assert FAKE_TOKEN not in caplog.text
    assert MASK in caplog.text
