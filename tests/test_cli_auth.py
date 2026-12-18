"""Unit tests for Garmin CLI --ticket auth bypass and HTTP 429 guidance."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from s400_garmin_sync import cli
from s400_garmin_sync.cli import complete_ticket_login, extract_garmin_ticket


@pytest.mark.parametrize(
    ("raw_input", "expected"),
    [
        ("ST-123456-abcDEF_09", "ST-123456-abcDEF_09"),
        ("  ST-999-xyz.123  ", "ST-999-xyz.123"),
        ('"ST-999-quoted"', "ST-999-quoted"),
        (
            "https://mobile.integration.garmin.com/gcm/android?ticket=ST-777888-abcdef",
            "ST-777888-abcdef",
        ),
        (
            "https://mobile.integration.garmin.com/gcm/android?foo=bar&ticket=ST-555-test&x=1",
            "ST-555-test",
        ),
    ],
)
def test_extract_garmin_ticket_valid_inputs(raw_input: str, expected: str) -> None:
    assert extract_garmin_ticket(raw_input) == expected


@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "   ",
        "ST-",
        "not-a-ticket",
        "https://mobile.integration.garmin.com/gcm/android?ticket=",
        "https://mobile.integration.garmin.com/gcm/android?ticket=INVALID-123",
        "ST-123 with spaces",
    ],
)
def test_extract_garmin_ticket_rejects_invalid_inputs(bad_input: str) -> None:
    with pytest.raises(ValueError):
        extract_garmin_ticket(bad_input)


def test_complete_ticket_login_resets_last_resp_and_exchanges_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_oauth1 = SimpleNamespace(
        oauth_token="SYNTH_OAUTH1_TOK",
        oauth_token_secret="SYNTH_OAUTH1_SEC",
        mfa_token=None,
    )
    fake_oauth2 = SimpleNamespace(
        access_token="SYNTH_OAUTH2_ACCESS",
        refresh_token="SYNTH_OAUTH2_REFRESH",
    )

    observed: dict[str, object] = {}

    def fake_complete_login(ticket: str, client: object) -> tuple[object, object]:
        observed["ticket"] = ticket
        observed["last_resp_at_call"] = getattr(client, "last_resp", "MISSING")
        observed["client"] = client
        return fake_oauth1, fake_oauth2

    monkeypatch.setattr(cli.garth.sso, "_complete_login", fake_complete_login)

    fake_client = SimpleNamespace(
        last_resp="STALE_RESPONSE",
        oauth1_token=None,
        oauth2_token=None,
    )
    redirect_url = "https://mobile.integration.garmin.com/gcm/android?ticket=ST-424242-mock"

    ticket = complete_ticket_login(redirect_url, fake_client)  # type: ignore[arg-type]

    assert ticket == "ST-424242-mock"
    assert observed["ticket"] == "ST-424242-mock"
    assert observed["last_resp_at_call"] is None
    assert observed["client"] is fake_client
    assert fake_client.oauth1_token is fake_oauth1
    assert fake_client.oauth2_token is fake_oauth2


def test_cli_auth_garmin_ticket_interactive_and_stdout(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_oauth1 = SimpleNamespace(oauth_token="T1", oauth_token_secret="S1", mfa_token=None)
    fake_oauth2 = SimpleNamespace(access_token="A2", refresh_token="R2")

    fake_client = MagicMock()
    fake_client.last_resp = "OLD"
    fake_client.dumps.return_value = "SYNTH_DUMPED_GARTH_TOKENS"

    monkeypatch.setattr(cli, "GarthClient", lambda: fake_client)
    monkeypatch.setattr(
        cli.garth.sso,
        "_complete_login",
        lambda ticket, client: (fake_oauth1, fake_oauth2),
    )
    monkeypatch.setattr(
        "builtins.input",
        lambda _prompt="": "https://mobile.integration.garmin.com/gcm/android?ticket=ST-9001-ok",
    )

    exit_code = cli.main(["auth-garmin", "--ticket", "--stdout"])

    assert exit_code == 0
    assert fake_client.last_resp is None
    assert fake_client.oauth1_token is fake_oauth1
    assert fake_client.oauth2_token is fake_oauth2
    captured = capsys.readouterr()
    assert "SYNTH_DUMPED_GARTH_TOKENS" in captured.out


def test_cli_auth_garmin_prints_ticket_hint_on_http_429(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    resp = requests.Response()
    resp.status_code = 429
    rate_limit_error = requests.HTTPError("429 Client Error: Too Many Requests", response=resp)

    fake_client = MagicMock()
    fake_client.login.side_effect = rate_limit_error

    monkeypatch.setattr(cli, "GarthClient", lambda: fake_client)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "user@example.com")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt="": "SYNTH_PASSWORD")

    exit_code = cli.main(["auth-garmin"])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "429" in captured.err
    assert "--ticket" in captured.err
    assert "sso.garmin.com" in captured.err
