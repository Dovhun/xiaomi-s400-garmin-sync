"""Security tests: secret redaction in logs/tracebacks, CI masking, HTTP logger silencing."""

from __future__ import annotations

import io
import logging
from types import SimpleNamespace

import pytest

from s400_garmin_sync.security import (
    NOISY_HTTP_LOGGERS,
    REDACTED,
    SecretMaskingFilter,
    configure_logging,
    mask_in_ci,
    register_garmin_client_secrets,
)


def test_secret_masking_filter_redacts_both_users_xiaomi_and_tracebacks() -> None:
    xiaomi_pass = "SYNTH_XIAOMI_PASS_TOKEN_ABC123"
    xiaomi_service = "SYNTH_SERVICE_TOKEN_XYZ789"
    xiaomi_ssec = "SYNTH_SSECURITY_KEY_QWERTY"
    garmin_user1 = "SYNTH_GARMIN_DUMP_USER1_SECRET"
    garmin_user2 = "SYNTH_GARMIN_DUMP_USER2_SECRET"
    oauth1_tok = "SYNTH_OAUTH1_TOKEN_INNER"
    oauth1_sec = "SYNTH_OAUTH1_SECRET_INNER"
    oauth2_acc = "SYNTH_OAUTH2_ACCESS_INNER"

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    mask_filter = SecretMaskingFilter(initial_secrets=[xiaomi_pass, garmin_user1, garmin_user2])
    mask_filter.register_secrets([xiaomi_service, xiaomi_ssec], emit_ci_mask=False)

    fake_garmin_client = SimpleNamespace(
        oauth1_token=SimpleNamespace(
            oauth_token=oauth1_tok,
            oauth_token_secret=oauth1_sec,
            mfa_token=None,
        ),
        oauth2_token=SimpleNamespace(
            access_token=oauth2_acc,
            refresh_token=None,
        ),
    )
    register_garmin_client_secrets(fake_garmin_client, masking_filter=mask_filter)
    handler.addFilter(mask_filter)

    test_logger = logging.getLogger("s400_garmin_sync.test_security_isolated")
    test_logger.propagate = False
    test_logger.setLevel(logging.DEBUG)
    test_logger.handlers.clear()
    test_logger.addHandler(handler)

    test_logger.info(
        "Tokens: %s %s %s %s %s %s %s %s",
        xiaomi_pass,
        xiaomi_service,
        xiaomi_ssec,
        garmin_user1,
        garmin_user2,
        oauth1_tok,
        oauth1_sec,
        oauth2_acc,
    )
    test_logger.warning(
        "Headers: Authorization: Bearer SECRET_BEARER_TOKEN_123\n"
        "Cookie: userId=1; passToken=RAW_PASS_VAL; serviceToken=RAW_SVC_VAL"
    )

    try:
        raise RuntimeError(
            f"Upstream failure with user1={garmin_user1}, user2={garmin_user2}, "
            f"passToken={xiaomi_pass}, oauth_token={oauth1_tok}, access_token={oauth2_acc}"
        )
    except RuntimeError:
        test_logger.exception("Sync crashed with sensitive context")

    output = stream.getvalue()

    for secret in (
        xiaomi_pass,
        xiaomi_service,
        xiaomi_ssec,
        garmin_user1,
        garmin_user2,
        oauth1_tok,
        oauth1_sec,
        oauth2_acc,
        "SECRET_BEARER_TOKEN_123",
        "RAW_PASS_VAL",
        "RAW_SVC_VAL",
    ):
        assert secret not in output

    assert REDACTED in output
    assert "RuntimeError" in output


def test_mask_in_ci_handles_single_line_multiline_and_non_ci(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Outside GitHub Actions -> emits nothing
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    buf = io.StringIO()
    assert mask_in_ci("SINGLE_LINE_TOKEN", stream=buf) is False
    assert buf.getvalue() == ""

    # Inside GitHub Actions
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    # Single-line non-empty -> masked
    buf_ok = io.StringIO()
    assert mask_in_ci("SINGLE_LINE_TOKEN", stream=buf_ok) is True
    assert buf_ok.getvalue() == "::add-mask::SINGLE_LINE_TOKEN\n"

    # Multiline (e.g., formatted PROFILES_JSON) -> skipped safely, nothing leaked
    buf_multi = io.StringIO()
    assert mask_in_ci('[\n  {"alias": "person_1"}\n]', stream=buf_multi) is False
    assert buf_multi.getvalue() == ""

    # Empty / whitespace -> skipped
    buf_empty = io.StringIO()
    assert mask_in_ci("   ", stream=buf_empty) is False
    assert buf_empty.getvalue() == ""


def test_configure_logging_suppresses_noisy_http_loggers() -> None:
    for lib in NOISY_HTTP_LOGGERS:
        logging.getLogger(lib).setLevel(logging.DEBUG)

    configure_logging(level=logging.DEBUG)

    for lib in NOISY_HTTP_LOGGERS:
        assert logging.getLogger(lib).level >= logging.WARNING


def test_secret_masking_redacts_url_encoded_secrets_and_expanded_keys() -> None:
    raw_secret = "SYNTH+PASS/TOKEN=ABC=="
    mask_filter = SecretMaskingFilter(initial_secrets=[raw_secret])

    text = (
        "Failed GET https://connectapi.garmin.com/oauth-service/oauth/preauthorized"
        "?ticket=ST-555-SECRET&clientSign=SIG%2BVAL%3D&oauth_signature=OAUTH_SIG_SECRET "
        "raw=SYNTH+PASS/TOKEN=ABC== "
        "encoded=SYNTH%2BPASS%2FTOKEN%3DABC%3D%3D "
        "mfa_token=MFA_SECRET_999 consumer_secret=CONS_SECRET_888"
    )
    masked = mask_filter.mask_text(text)

    for forbidden in (
        raw_secret,
        "SYNTH%2BPASS%2FTOKEN%3DABC%3D%3D",
        "ST-555-SECRET",
        "SIG%2BVAL%3D",
        "OAUTH_SIG_SECRET",
        "MFA_SECRET_999",
        "CONS_SECRET_888",
    ):
        assert forbidden not in masked
    assert REDACTED in masked


def test_register_secret_emits_ci_mask_for_stripped_and_encoded_forms(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    mask_filter = SecretMaskingFilter()

    mask_filter.register_secret("  SYNTH+TOK/1=  ", emit_ci_mask=True)
    out = capsys.readouterr().out
    assert "::add-mask::SYNTH+TOK/1=" in out
    assert "::add-mask::SYNTH%2BTOK%2F1%3D" in out

    # Both padded and stripped forms are redacted in text
    assert "SYNTH+TOK/1=" not in mask_filter.mask_text("leaked=SYNTH+TOK/1=")
    assert "SYNTH%2BTOK%2F1%3D" not in mask_filter.mask_text("url=SYNTH%2BTOK%2F1%3D")

    # Multiline secret must NOT emit ::add-mask:: (neither raw nor encoded)
    mask_filter.register_secret('[\n  {"alias": "person_1"}\n]', emit_ci_mask=True)
    assert capsys.readouterr().out == ""
