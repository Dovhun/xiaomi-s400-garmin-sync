"""Unit tests for Garmin CLI ticket auth and pure-Python OAuth1/OAuth2 exchange."""

from __future__ import annotations

import base64
import io
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
import requests
from requests_oauthlib import OAuth1

from s400_garmin_sync import cli, garmin_auth
from s400_garmin_sync.cli import (
    complete_ticket_login,
    extract_garmin_ticket,
    extract_garmin_ticket_and_login_url,
)


def _json_response(payload: Any, status_code: int = 200) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp.headers["Content-Type"] = "application/json"
    resp._content = json.dumps(payload).encode("utf-8")
    return resp


def _text_response(text: str, status_code: int = 200) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = text.encode("utf-8")
    return resp


class _FakeAuthSession:
    """Minimal mock of requests.Session capturing OAuth consumer, preauthorized, and exchange."""

    def __init__(
        self,
        *,
        preauth_text: str = "oauth_token=SYNTH_O1&oauth_token_secret=SYNTH_O1_SEC",
        exchange_payload: dict[str, Any] | None = None,
        exchange_status: int = 200,
    ) -> None:
        self.get_calls: list[tuple[str, dict[str, Any]]] = []
        self.post_calls: list[tuple[str, dict[str, Any]]] = []
        self._preauth_text = preauth_text
        self._exchange_status = exchange_status
        self._exchange_payload = exchange_payload or {
            "scope": "CONNECT_READ CONNECT_WRITE",
            "jti": "synth-jti-1",
            "token_type": "bearer",
            "access_token": "SYNTH_ACCESS_TOKEN",
            "refresh_token": "SYNTH_REFRESH_TOKEN",
            "expires_in": 3600,
            "refresh_token_expires_in": 86400,
        }

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        self.get_calls.append((url, kwargs))
        if url == garmin_auth.OAUTH_CONSUMER_URL:
            return _json_response(
                {
                    "consumer_key": "SYNTH_CONSUMER_KEY_1234",
                    "consumer_secret": "SYNTH_CONSUMER_SECRET_5678",
                }
            )
        if "/oauth-service/oauth/preauthorized" in url:
            return _text_response(self._preauth_text)
        raise AssertionError(f"Unexpected GET URL: {url}")

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        self.post_calls.append((url, kwargs))
        if "/oauth-service/oauth/exchange/user/2.0" in url:
            return _json_response(self._exchange_payload, status_code=self._exchange_status)
        raise AssertionError(f"Unexpected POST URL: {url}")


@pytest.fixture(autouse=True)
def _reset_consumer_cache() -> None:
    garmin_auth.clear_oauth_consumer_cache()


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


def test_complete_ticket_exchange_builds_compatible_tokens_and_caches_consumer() -> None:
    fake_session = _FakeAuthSession(
        preauth_text=(
            "oauth_token=SYNTH_O1&oauth_token_secret=SYNTH_O1_SEC"
            "&mfa_token=SYNTH_MFA&mfa_expiration_timestamp=2027-01-01T00:00:00.000"
        ),
    )

    oauth1, oauth2 = garmin_auth.complete_ticket_exchange(
        "ST-424242-mock",
        domain="garmin.cn",
        session=fake_session,  # type: ignore[arg-type]
        time_fn=lambda: 1_700_000_000.0,
    )

    # Second call must reuse in-memory cached OAuth consumer (no second GET to S3)
    garmin_auth.complete_ticket_exchange(
        "ST-424243-mock",
        domain="garmin.com",
        session=fake_session,  # type: ignore[arg-type]
        time_fn=lambda: 1_700_000_100.0,
    )

    consumer_gets = [c for c in fake_session.get_calls if c[0] == garmin_auth.OAUTH_CONSUMER_URL]
    assert len(consumer_gets) == 1

    # Verify preauthorized request details
    consumer_url, consumer_kwargs = fake_session.get_calls[0]
    assert consumer_url == garmin_auth.OAUTH_CONSUMER_URL
    assert consumer_kwargs["allow_redirects"] is False
    assert consumer_kwargs["stream"] is True

    preauth_url, preauth_kwargs = fake_session.get_calls[1]
    assert preauth_url == "https://connectapi.garmin.cn/oauth-service/oauth/preauthorized"
    assert preauth_kwargs["allow_redirects"] is False
    assert preauth_kwargs["params"] == {
        "ticket": "ST-424242-mock",
        "login-url": "https://sso.garmin.cn/sso/embed",
        "accepts-mfa-tokens": "true",
    }
    assert preauth_kwargs["headers"]["User-Agent"] == "com.garmin.android.apps.connectmobile"
    assert isinstance(preauth_kwargs["auth"], OAuth1)

    # Verify exchange request details
    exchange_url, exchange_kwargs = fake_session.post_calls[0]
    assert exchange_url == "https://connectapi.garmin.cn/oauth-service/oauth/exchange/user/2.0"
    assert exchange_kwargs["allow_redirects"] is False
    assert isinstance(exchange_kwargs["auth"], OAuth1)
    assert exchange_kwargs["auth"].client.resource_owner_key == "SYNTH_O1"
    assert exchange_kwargs["auth"].client.resource_owner_secret == "SYNTH_O1_SEC"
    assert exchange_kwargs["data"] == {"mfa_token": "SYNTH_MFA"}

    # Verify token format and computed timestamps
    assert oauth1 == {
        "oauth_token": "SYNTH_O1",
        "oauth_token_secret": "SYNTH_O1_SEC",
        "mfa_token": "SYNTH_MFA",
        "mfa_expiration_timestamp": "2027-01-01T00:00:00.000",
        "domain": "garmin.cn",
    }
    assert oauth2 == {
        "scope": "CONNECT_READ CONNECT_WRITE",
        "jti": "synth-jti-1",
        "token_type": "bearer",
        "access_token": "SYNTH_ACCESS_TOKEN",
        "refresh_token": "SYNTH_REFRESH_TOKEN",
        "expires_in": 3600,
        "expires_at": 1_700_003_600,
        "refresh_token_expires_in": 86400,
        "refresh_token_expires_at": 1_700_086_400,
    }


@pytest.mark.parametrize(
    ("raw_input", "expected_ticket", "expected_login_url"),
    [
        (
            "ST-123456-abcDEF_09",
            "ST-123456-abcDEF_09",
            "https://sso.garmin.com/sso/embed",
        ),
        (
            '"ST-999-quoted"',
            "ST-999-quoted",
            "https://sso.garmin.com/sso/embed",
        ),
        (
            "?ticket=ST-321-queryonly",
            "ST-321-queryonly",
            "https://sso.garmin.com/sso/embed",
        ),
        (
            "https://mobile.integration.garmin.com/gcm/android?ticket=ST-777888-abcdef",
            "ST-777888-abcdef",
            "https://mobile.integration.garmin.com/gcm/android",
        ),
        (
            "https://mobile.integration.garmin.com/gcm/android?foo=bar&ticket=ST-555-test&x=1#frag",
            "ST-555-test",
            "https://mobile.integration.garmin.com/gcm/android",
        ),
        (
            "https://sso.garmin.com/sso/embed?ticket=ST-111-embed&service=test#done",
            "ST-111-embed",
            "https://sso.garmin.com/sso/embed",
        ),
    ],
)
def test_extract_garmin_ticket_and_login_url(
    raw_input: str,
    expected_ticket: str,
    expected_login_url: str,
) -> None:
    ticket, login_url = extract_garmin_ticket_and_login_url(raw_input)
    assert ticket == expected_ticket
    assert login_url == expected_login_url


@pytest.mark.parametrize(
    ("ticket_input", "expected_login_url"),
    [
        (
            "https://mobile.integration.garmin.com/gcm/android?ticket=ST-424242-mobile",
            "https://mobile.integration.garmin.com/gcm/android",
        ),
        (
            "https://sso.garmin.com/sso/embed?ticket=ST-424242-embed&foo=bar#section",
            "https://sso.garmin.com/sso/embed",
        ),
        (
            "ST-424242-bare",
            "https://sso.garmin.com/sso/embed",
        ),
    ],
)
def test_complete_ticket_login_forwards_detected_login_url_to_preauthorized(
    ticket_input: str,
    expected_login_url: str,
) -> None:
    fake_session = _FakeAuthSession()

    complete_ticket_login(
        ticket_input,
        domain="garmin.com",
        session=fake_session,  # type: ignore[arg-type]
    )

    preauth_calls = [
        kwargs
        for url, kwargs in fake_session.get_calls
        if "/oauth-service/oauth/preauthorized" in url
    ]
    assert len(preauth_calls) == 1
    assert preauth_calls[0]["params"]["login-url"] == expected_login_url


def test_complete_ticket_login_returns_base64_json_token_pair() -> None:
    fake_session = _FakeAuthSession()
    redirect_url = "https://mobile.integration.garmin.com/gcm/android?ticket=ST-424242-mock"

    dumped = complete_ticket_login(
        redirect_url,
        domain="garmin.com",
        session=fake_session,  # type: ignore[arg-type]
    )

    decoded = json.loads(base64.b64decode(dumped).decode("utf-8"))
    assert isinstance(decoded, list)
    assert len(decoded) == 2
    oauth1_dict, oauth2_dict = decoded
    for key in (
        "oauth_token",
        "oauth_token_secret",
        "mfa_token",
        "mfa_expiration_timestamp",
        "domain",
    ):
        assert key in oauth1_dict
    for key in (
        "access_token",
        "refresh_token",
        "expires_in",
        "expires_at",
        "refresh_token_expires_in",
        "refresh_token_expires_at",
        "token_type",
        "scope",
        "jti",
    ):
        assert key in oauth2_dict
    assert fake_session.post_calls[0][1]["data"] is None


def test_cli_auth_garmin_ticket_interactive_and_stdout(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    observed: dict[str, object] = {}

    def fake_exchange(
        ticket: str,
        *,
        domain: str = "garmin.com",
        login_url: str = "https://sso.garmin.com/sso/embed",
        session: object = None,
        timeout: int | float | tuple[float, float] = 30,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        observed["ticket"] = ticket
        observed["domain"] = domain
        observed["login_url"] = login_url
        return (
            {
                "oauth_token": "T1",
                "oauth_token_secret": "S1",
                "mfa_token": None,
                "mfa_expiration_timestamp": None,
                "domain": domain,
            },
            {
                "access_token": "A2",
                "refresh_token": "R2",
                "expires_in": 3600,
                "expires_at": 1_700_003_600,
                "refresh_token_expires_in": 86400,
                "refresh_token_expires_at": 1_700_086_400,
                "token_type": "bearer",
                "scope": "CONNECT_READ",
                "jti": "jti-1",
            },
        )

    monkeypatch.setattr(cli, "complete_ticket_exchange", fake_exchange)
    monkeypatch.setattr(
        "builtins.input",
        lambda _prompt="": "https://mobile.integration.garmin.com/gcm/android?ticket=ST-9001-ok",
    )

    exit_code = cli.main(["auth-garmin", "--ticket", "--stdout"])

    assert exit_code == 0
    assert observed == {
        "ticket": "ST-9001-ok",
        "domain": "garmin.com",
        "login_url": "https://mobile.integration.garmin.com/gcm/android",
    }
    captured = capsys.readouterr()
    token_line = captured.out.strip().splitlines()[-1]
    decoded = json.loads(base64.b64decode(token_line).decode("utf-8"))
    assert decoded[0]["oauth_token"] == "T1"
    assert decoded[1]["access_token"] == "A2"


def test_cli_auth_garmin_ticket_failure_prints_hint(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    resp = requests.Response()
    resp.status_code = 401
    http_err = requests.HTTPError("401 Unauthorized", response=resp)

    def fake_exchange(*args: Any, **kwargs: Any) -> Any:
        raise http_err

    monkeypatch.setattr(cli, "complete_ticket_exchange", fake_exchange)

    exit_code = cli.main(["auth-garmin", "--ticket", "ST-9001-expired", "--stdout"])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "single-use" in captured.err
    assert "Incognito" in captured.err


def test_cli_auth_garmin_without_ticket_flag_prompts_for_sso_ticket(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        cli,
        "complete_ticket_exchange",
        lambda ticket, **kwargs: (
            {
                "oauth_token": "T_PROMPT",
                "oauth_token_secret": "S_PROMPT",
                "mfa_token": None,
                "mfa_expiration_timestamp": None,
                "domain": "garmin.com",
            },
            {
                "access_token": "A_PROMPT",
                "refresh_token": "R_PROMPT",
                "expires_in": 3600,
                "expires_at": 1_700_003_600,
                "refresh_token_expires_in": None,
                "refresh_token_expires_at": None,
                "token_type": "bearer",
                "scope": None,
                "jti": None,
            },
        ),
    )
    monkeypatch.setattr("builtins.input", lambda _prompt="": "ST-7777-prompted")

    exit_code = cli.main(["auth-garmin", "--stdout"])

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "sso.garmin.com" in captured.out
    token_line = captured.out.strip().splitlines()[-1]
    decoded = json.loads(base64.b64decode(token_line).decode("utf-8"))
    assert decoded[0]["oauth_token"] == "T_PROMPT"


def test_cli_auth_garmin_rejects_untrusted_domain(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = cli.main(["auth-garmin", "--domain", "evil.example/foo#", "--ticket", "ST-123"])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "Unsupported Garmin domain" in captured.err


def test_render_sync_summary_masks_secrets_in_error_column() -> None:
    from s400_garmin_sync.models import ProfileSyncResult, SyncSummary
    from s400_garmin_sync.security import register_runtime_secret

    secret_val = "SYNTH_SUMMARY_SECRET_987654"
    register_runtime_secret(secret_val, emit_ci_mask=False)
    summary = SyncSummary(
        total_fetched=1,
        routed_total=1,
        unmatched_count=0,
        ambiguous_count=0,
        results=(
            ProfileSyncResult(
                alias="person_1",
                matched=1,
                error=f"HTTPError: failed with {secret_val} and ticket=ST-999-LEAK",
            ),
        ),
    )

    rendered = cli._render_sync_summary(summary, dry_run=False)
    assert secret_val not in rendered
    assert "ST-999-LEAK" not in rendered
    assert "***" in rendered


def test_cli_fetch_and_sync_reject_days_above_max(monkeypatch: pytest.MonkeyPatch) -> None:
    from s400_garmin_sync.config import AppConfig, XiaomiConfig
    from s400_garmin_sync.models import UserProfile

    xiaomi_cfg = XiaomiConfig(user_id="123", pass_token="SYNTH_PASS", region="de", lookback_days=7)
    app_cfg = AppConfig(
        xiaomi=xiaomi_cfg,
        profiles=(
            UserProfile(
                alias="person_1",
                xiaomi_member_id="1",
                garmin_tokens_env="GARMIN_TOKENS_USER1",
            ),
        ),
    )
    monkeypatch.setattr(cli, "load_xiaomi_config", lambda: xiaomi_cfg)
    monkeypatch.setattr(cli, "load_app_config", lambda: app_cfg)

    assert cli.main(["fetch", "--days", "366"]) == 2
    assert cli.main(["sync", "--days", "366"]) == 2


def test_cli_fetch_renders_tables_writes_0600_dump_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import os
    import stat
    from datetime import UTC, datetime

    from s400_garmin_sync.config import ConfigError, XiaomiConfig
    from s400_garmin_sync.models import ScaleMeasurement, XiaomiMember
    from s400_garmin_sync.xiaomi_client import XiaomiFetchResult

    # ConfigError -> exit 2
    monkeypatch.setattr(
        cli, "load_xiaomi_config", lambda: (_ for _ in ()).throw(ConfigError("bad"))
    )
    assert cli.main(["fetch"]) == 2

    xiaomi_cfg = XiaomiConfig(user_id="123", pass_token="SYNTH_PASS", region="de", lookback_days=7)
    monkeypatch.setattr(cli, "load_xiaomi_config", lambda: xiaomi_cfg)

    class _FakeXiaomiClient:
        def __init__(self, _cfg: XiaomiConfig) -> None:
            self.closed = False

        def __enter__(self) -> _FakeXiaomiClient:
            return self

        def __exit__(self, *args: object) -> None:
            self.closed = True

        def fetch_data(
            self,
            *,
            lookback_days: int | None = None,
            include_account_list: bool = True,
        ) -> XiaomiFetchResult:
            assert lookback_days == 3
            assert include_account_list is True
            return XiaomiFetchResult(
                members=(XiaomiMember(member_id="1001", name="Alice"),),
                measurements=(
                    ScaleMeasurement(
                        timestamp_utc=datetime(2026, 3, 15, 7, 30, 0, tzinfo=UTC),
                        member_id="1001",
                        member_name="Alice",
                        weight_kg=62.5,
                        bmi=21.4,
                    ),
                ),
                raw_items=({"accountId": 1001, "weight": 62.5},),
            )

    monkeypatch.setattr(cli, "XiaomiCloudClient", _FakeXiaomiClient)
    dump_file = tmp_path / "dump.json"

    exit_code = cli.main(["fetch", "--days", "3", "--dump-json", str(dump_file)])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Alice" in captured.out
    assert "62.50" in captured.out
    assert dump_file.is_file()
    assert json.loads(dump_file.read_text(encoding="utf-8")) == [
        {"accountId": 1001, "weight": 62.5}
    ]
    if os.name == "posix":
        assert stat.S_IMODE(dump_file.stat().st_mode) == 0o600

    # Runtime error during fetch -> exit 1
    class _FailingXiaomiClient(_FakeXiaomiClient):
        def fetch_data(self, **kwargs: Any) -> XiaomiFetchResult:
            raise RuntimeError("network down")

    monkeypatch.setattr(cli, "XiaomiCloudClient", _FailingXiaomiClient)
    assert cli.main(["fetch"]) == 1


def test_cli_sync_exit_codes_and_flag_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from s400_garmin_sync.config import AppConfig, ConfigError, XiaomiConfig
    from s400_garmin_sync.models import ProfileSyncResult, SyncSummary, UserProfile

    # ConfigError -> exit 2
    monkeypatch.setattr(cli, "load_app_config", lambda: (_ for _ in ()).throw(ConfigError("bad")))
    assert cli.main(["sync"]) == 2

    app_cfg = AppConfig(
        xiaomi=XiaomiConfig(user_id="123", pass_token="SYNTH_PASS", region="de", lookback_days=7),
        profiles=(
            UserProfile(
                alias="person_1",
                xiaomi_member_id="1",
                garmin_tokens_env="GARMIN_TOKENS_USER1",
            ),
        ),
    )
    monkeypatch.setattr(cli, "load_app_config", lambda: app_cfg)

    seen_calls: list[tuple[bool, int]] = []

    def fake_run_sync(
        cfg: AppConfig, *, dry_run: bool = False, days: int | None = None
    ) -> SyncSummary:
        assert cfg is app_cfg
        seen_calls.append((dry_run, days or 0))
        return SyncSummary(
            total_fetched=2,
            routed_total=2,
            unmatched_count=0,
            ambiguous_count=0,
            results=(ProfileSyncResult(alias="person_1", matched=2, skipped_dry_run=2),),
        )

    monkeypatch.setattr(cli, "run_sync", fake_run_sync)
    assert cli.main(["sync", "--dry-run", "--days", "5"]) == 0
    assert seen_calls == [(True, 5)]
    assert "DRY-RUN" in capsys.readouterr().out

    # Profile error -> exit 1
    monkeypatch.setattr(
        cli,
        "run_sync",
        lambda *_a, **_kw: SyncSummary(
            total_fetched=1,
            routed_total=1,
            unmatched_count=0,
            ambiguous_count=0,
            results=(ProfileSyncResult(alias="person_1", matched=1, error="HTTP 401"),),
        ),
    )
    assert cli.main(["sync"]) == 1

    # Pre-profile crash -> exit 1
    monkeypatch.setattr(
        cli,
        "run_sync",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("xiaomi auth failed")),
    )
    assert cli.main(["sync"]) == 1


def test_get_oauth_consumer_rejects_redirects_oversized_and_invalid_fields() -> None:
    # Real Garmin-shaped UUID consumer_key (with hyphens) + alphanumeric secret must pass
    # and always close the streamed response.
    closed_flags: list[bool] = []

    class _TrackingResponse(requests.Response):
        def close(self) -> None:
            closed_flags.append(True)
            super().close()

    class _ValidUuidStreamSession:
        def get(self, url: str, **kwargs: Any) -> requests.Response:
            assert kwargs["allow_redirects"] is False
            assert kwargs["stream"] is True
            resp = _TrackingResponse()
            resp.status_code = 200
            payload = json.dumps(
                {
                    "consumer_key": "fc3e99d2-118c-44b8-8ae3-03370dde24c0",
                    "consumer_secret": "E08WAR897WEy2knn7aFBrvegVAf0AFdWBBF",
                }
            ).encode("utf-8")
            resp.raw = io.BytesIO(payload)
            return resp

    key, secret = garmin_auth.get_oauth_consumer(
        session=_ValidUuidStreamSession()  # type: ignore[arg-type]
    )
    assert key == "fc3e99d2-118c-44b8-8ae3-03370dde24c0"
    assert secret == "E08WAR897WEy2knn7aFBrvegVAf0AFdWBBF"
    assert closed_flags == [True]
    garmin_auth.clear_oauth_consumer_cache()

    class _RedirectSession:
        def get(self, url: str, **kwargs: Any) -> requests.Response:
            assert kwargs["allow_redirects"] is False
            assert kwargs["stream"] is True
            resp = _TrackingResponse()
            resp.status_code = 302
            resp.raw = io.BytesIO(b"")
            return resp

    closed_flags.clear()
    with pytest.raises(garmin_auth.GarminAuthError, match="HTTP 302"):
        garmin_auth.get_oauth_consumer(session=_RedirectSession())  # type: ignore[arg-type]
    assert closed_flags == [True]

    # Oversized streamed body (> 16 KiB) must be rejected early and close stream
    class _OversizedStreamSession:
        def get(self, url: str, **kwargs: Any) -> requests.Response:
            resp = _TrackingResponse()
            resp.status_code = 200
            big_payload = json.dumps(
                {
                    "consumer_key": "SYNTH_CONSUMER_KEY_1234",
                    "consumer_secret": "A" * (garmin_auth.OAUTH_CONSUMER_MAX_BYTES + 1024),
                }
            ).encode("utf-8")
            resp.raw = io.BytesIO(big_payload)
            return resp

    closed_flags.clear()
    with pytest.raises(garmin_auth.GarminAuthError, match="maximum allowed size"):
        garmin_auth.get_oauth_consumer(session=_OversizedStreamSession())  # type: ignore[arg-type]
    assert closed_flags == [True]

    # Short / whitespace consumer_secret must be rejected before masking
    for bad_payload in (
        {"consumer_key": "short", "consumer_secret": "SYNTH_CONSUMER_SECRET_5678"},
        {"consumer_key": "SYNTH_CONSUMER_KEY_1234", "consumer_secret": "has space inside value"},
        {"consumer_key": "SYNTH_CONSUMER_KEY_1234", "consumer_secret": "INFO"},
    ):

        class _BadPayloadSession:
            def __init__(self, payload: dict[str, Any]) -> None:
                self._payload = payload

            def get(self, url: str, **kwargs: Any) -> requests.Response:
                return _json_response(self._payload)

        with pytest.raises(garmin_auth.GarminAuthError):
            garmin_auth.get_oauth_consumer(
                session=_BadPayloadSession(bad_payload)  # type: ignore[arg-type]
            )


def test_oauth_ticket_and_exchange_reject_redirects() -> None:
    class _RedirectAuthSession(_FakeAuthSession):
        def get(self, url: str, **kwargs: Any) -> requests.Response:
            if "/oauth-service/oauth/preauthorized" in url:
                assert kwargs["allow_redirects"] is False
                return _text_response("", status_code=302)
            return super().get(url, **kwargs)

        def post(self, url: str, **kwargs: Any) -> requests.Response:
            assert kwargs["allow_redirects"] is False
            return _text_response("", status_code=307)

    with pytest.raises(garmin_auth.GarminAuthError, match="HTTP 302 redirect"):
        garmin_auth.get_oauth1_token_from_ticket(
            "ST-123456-redirect",
            session=_RedirectAuthSession(),  # type: ignore[arg-type]
        )

    with pytest.raises(garmin_auth.GarminAuthError, match="HTTP 307 redirect"):
        garmin_auth.exchange_oauth1_for_oauth2(
            {"oauth_token": "O1", "oauth_token_secret": "S1", "domain": "garmin.com"},
            session=_RedirectAuthSession(),  # type: ignore[arg-type]
        )


def test_write_private_json_atomic_refuses_symlink_and_cleans_up_temp_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "dump.json"

    real_lstat = os.lstat
    target_str = os.fspath(target)
    fake_symlink_stat = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def _symlink_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if os.fspath(path) == target_str:
            return fake_symlink_stat
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(cli.os, "lstat", _symlink_lstat)
    with pytest.raises(OSError, match="Refusing to write JSON dump to symlink"):
        cli._write_private_json_atomic(target, [{"accountId": 1}])
    assert not target.exists()


def test_try_copy_to_clipboard_uses_absolute_executable_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_cmds: list[tuple[list[str], int | None]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> None:
        seen_cmds.append((cmd, kwargs.get("timeout")))

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    # Windows: must use absolute <SYSTEMROOT>\System32\clip.exe (never bare "clip")
    fake_win_root = tmp_path / "Windows"
    fake_clip = fake_win_root / "System32" / "clip.exe"
    fake_clip.parent.mkdir(parents=True)
    fake_clip.write_bytes(b"")
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setenv("SYSTEMROOT", str(fake_win_root))
    assert cli._try_copy_to_clipboard("TOKEN") is True
    assert seen_cmds[-1] == ([str(fake_clip)], cli.CLIPBOARD_COPY_TIMEOUT_SECONDS)

    # POSIX: must pass shutil.which resolved absolute path with timeout
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(
        cli.shutil,
        "which",
        lambda name: "/usr/bin/xclip" if name == "xclip" else None,
    )
    assert cli._try_copy_to_clipboard("TOKEN") is True
    assert seen_cmds[-1] == (
        ["/usr/bin/xclip", "-selection", "clipboard"],
        cli.CLIPBOARD_COPY_TIMEOUT_SECONDS,
    )


def test_cli_auth_garmin_ticket_stdin_and_cli_arg_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import logging

    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(
        cli,
        "complete_ticket_exchange",
        lambda ticket, **kwargs: (
            {
                "oauth_token": f"O1_{ticket}",
                "oauth_token_secret": "S1",
                "mfa_token": None,
                "mfa_expiration_timestamp": None,
                "domain": "garmin.com",
            },
            {
                "access_token": "A2",
                "refresh_token": "R2",
                "expires_in": 3600,
                "expires_at": 1_700_003_600,
                "refresh_token_expires_in": None,
                "refresh_token_expires_at": None,
                "token_type": "bearer",
                "scope": None,
                "jti": None,
            },
        ),
    )

    # Stdin via `--ticket -` works cleanly without CLI argument warning
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("ST-STDIN-42\n"))
    assert cli.main(["auth-garmin", "--ticket", "-", "--stdout"]) == 0
    assert "shell history" not in caplog.text
    token_line = capsys.readouterr().out.strip().splitlines()[-1]
    decoded = json.loads(base64.b64decode(token_line).decode("utf-8"))
    assert decoded[0]["oauth_token"] == "O1_ST-STDIN-42"

    # Literal `--ticket VALUE` still works but logs a security warning
    assert cli.main(["auth-garmin", "--ticket", "ST-ARG-99", "--stdout"]) == 0
    assert "shell history" in caplog.text


def test_cli_auth_garmin_cn_uses_garmin_cn_sso_and_embed_urls(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    observed: dict[str, object] = {}

    def fake_exchange(
        ticket: str,
        *,
        domain: str = "garmin.com",
        login_url: str | None = None,
        session: object = None,
        timeout: int | float | tuple[float, float] = 30,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        observed["ticket"] = ticket
        observed["domain"] = domain
        observed["login_url"] = login_url
        return (
            {
                "oauth_token": "T_CN",
                "oauth_token_secret": "S_CN",
                "mfa_token": None,
                "mfa_expiration_timestamp": None,
                "domain": domain,
            },
            {
                "access_token": "A_CN",
                "refresh_token": None,
                "expires_in": 3600,
                "expires_at": 1_700_003_600,
                "refresh_token_expires_in": None,
                "refresh_token_expires_at": None,
                "token_type": "bearer",
                "scope": None,
                "jti": None,
            },
        )

    monkeypatch.setattr(cli, "complete_ticket_exchange", fake_exchange)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "ST-CN-777")

    assert cli.main(["auth-garmin", "--domain", "garmin.cn", "--stdout"]) == 0
    out = capsys.readouterr().out
    assert "https://sso.garmin.cn/portal/sso/en-US/sign-in" in out
    assert "mobile.integration.garmin.cn" in out
    assert observed == {
        "ticket": "ST-CN-777",
        "domain": "garmin.cn",
        "login_url": "https://sso.garmin.cn/sso/embed",
    }
