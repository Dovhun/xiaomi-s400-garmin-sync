"""Unit tests for pure-Python GarminClient, token cache, dedup, dry-run, and isolation."""

from __future__ import annotations

import json
import logging
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from s400_garmin_sync import garmin_auth
from s400_garmin_sync.config import AppConfig, XiaomiConfig
from s400_garmin_sync.garmin_client import GarminClient
from s400_garmin_sync.models import ScaleMeasurement, UserProfile
from s400_garmin_sync.sync import is_duplicate_timestamp, run_sync
from s400_garmin_sync.xiaomi_client import XiaomiFetchResult

BASE_NOW = 1_773_576_000.0  # 2026-03-15T12:00:00Z


def _make_tokens_dump(
    *,
    oauth_token: str = "SYNTH_OAUTH1",
    oauth_token_secret: str = "SYNTH_SECRET1",
    access_token: str = "SYNTH_ACCESS2",
    expires_at: int = int(BASE_NOW) + 3600,
    domain: str = "garmin.com",
) -> str:
    return garmin_auth.dumps_garmin_tokens(
        {
            "oauth_token": oauth_token,
            "oauth_token_secret": oauth_token_secret,
            "mfa_token": None,
            "mfa_expiration_timestamp": None,
            "domain": domain,
        },
        {
            "scope": "CONNECT_READ CONNECT_WRITE",
            "jti": "synth-jti",
            "token_type": "bearer",
            "access_token": access_token,
            "refresh_token": "SYNTH_REFRESH2",
            "expires_in": 3600,
            "expires_at": expires_at,
            "refresh_token_expires_in": 86400,
            "refresh_token_expires_at": expires_at + 82800,
        },
    )


def _json_response(payload: Any, status_code: int = 200) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp.headers["Content-Type"] = "application/json"
    resp._content = json.dumps(payload).encode("utf-8")
    return resp


class _FakeSession:
    """Isolated stand-in for requests.Session verifying Garmin API and refresh calls."""

    def __init__(
        self,
        *,
        weight_responses: list[requests.Response] | None = None,
        upload_responses: list[requests.Response] | None = None,
        exchange_responses: list[requests.Response] | None = None,
    ) -> None:
        self.request_calls: list[tuple[str, str, dict[str, Any]]] = []
        self.exchange_calls: list[tuple[str, dict[str, Any]]] = []
        self.consumer_fetches = 0
        self._weight_responses = list(weight_responses or [_json_response({})])
        self._upload_responses = list(upload_responses or [_json_response({"ok": True})])
        self._exchange_responses = list(
            exchange_responses
            or [
                _json_response(
                    {
                        "scope": "CONNECT_READ CONNECT_WRITE",
                        "jti": "new-jti",
                        "token_type": "bearer",
                        "access_token": "REFRESHED_ACCESS_TOKEN",
                        "refresh_token": "REFRESHED_REFRESH_TOKEN",
                        "expires_in": 3600,
                        "refresh_token_expires_in": 86400,
                    }
                )
            ]
        )

    def _pop(self, queue: list[requests.Response]) -> requests.Response:
        if len(queue) == 1:
            return queue[0]
        return queue.pop(0)

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        if url == garmin_auth.OAUTH_CONSUMER_URL:
            self.consumer_fetches += 1
            return _json_response(
                {
                    "consumer_key": "SYNTH_CONSUMER_KEY_1234",
                    "consumer_secret": "SYNTH_CONSUMER_SECRET_5678",
                }
            )
        raise AssertionError(f"Unexpected GET URL: {url}")

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        self.exchange_calls.append((url, kwargs))
        if "/oauth-service/oauth/exchange/user/2.0" in url:
            return self._pop(self._exchange_responses)
        raise AssertionError(f"Unexpected POST URL: {url}")

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        self.request_calls.append((method, url, kwargs))
        if method == "GET" and "/weight-service/weight/range/" in url:
            return self._pop(self._weight_responses)
        if method == "POST" and "/upload-service/upload/.fit" in url:
            return self._pop(self._upload_responses)
        raise AssertionError(f"Unexpected {method} URL: {url}")


@pytest.fixture(autouse=True)
def _reset_consumer_cache() -> None:
    garmin_auth.clear_oauth_consumer_cache()


def test_is_duplicate_timestamp_within_60s_boundary() -> None:
    base = datetime(2026, 3, 15, 7, 30, 0, tzinfo=UTC)
    existing = [base]

    assert is_duplicate_timestamp(datetime(2026, 3, 15, 7, 30, 0, tzinfo=UTC), existing) is True
    assert is_duplicate_timestamp(datetime(2026, 3, 15, 7, 31, 0, tzinfo=UTC), existing) is True
    assert is_duplicate_timestamp(datetime(2026, 3, 15, 7, 29, 0, tzinfo=UTC), existing) is True
    assert is_duplicate_timestamp(datetime(2026, 3, 15, 7, 31, 1, tzinfo=UTC), existing) is False
    assert is_duplicate_timestamp(datetime(2026, 3, 15, 7, 28, 59, tzinfo=UTC), existing) is False


def test_garmin_client_date_buffer_timestamp_ms_and_409_conflict(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    now_utc = datetime(2026, 3, 15, 12, 0, 0, tzinfo=UTC)
    existing_dt = datetime(2026, 3, 14, 7, 15, 0, tzinfo=UTC)
    existing_ms = int(existing_dt.timestamp() * 1000)

    fake_session = _FakeSession(
        weight_responses=[
            _json_response(
                {
                    "dailyWeightSummaries": [
                        {
                            "allWeightMetrics": [
                                {"timestampGMT": existing_ms, "weight": 80500},
                            ]
                        }
                    ]
                }
            )
        ],
        upload_responses=[_json_response({"error": "conflict"}, status_code=409)],
    )

    client = GarminClient(
        _make_tokens_dump(access_token="VALID_ACCESS_P1", expires_at=int(BASE_NOW) + 3600),
        alias="person_1",
        session=fake_session,  # type: ignore[arg-type]
        token_cache_dir=None,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )

    timestamps = client.get_existing_weight_timestamps(days=7, now_utc=now_utc)
    assert timestamps == [existing_dt]

    # Verify +/- 1 day buffer and Bearer Authorization header
    assert len(fake_session.request_calls) == 1
    method, url, kwargs = fake_session.request_calls[0]
    assert method == "GET"
    assert url == "https://connectapi.garmin.com/weight-service/weight/range/2026-03-07/2026-03-16"
    assert kwargs["allow_redirects"] is False
    assert kwargs["params"] == {"includeAll": "true"}
    assert kwargs["headers"]["Authorization"] == "Bearer VALID_ACCESS_P1"

    # 409 Conflict must return False with warning and NOT raise
    uploaded = client.upload_fit(b"FAKE_FIT_PAYLOAD")
    assert uploaded is False
    assert "409 Conflict" in caplog.text


def test_garmin_client_token_roundtrip_preserves_garth_schema() -> None:
    original_dump = _make_tokens_dump(
        oauth_token="ROUNDTRIP_O1",
        oauth_token_secret="ROUNDTRIP_S1",
        access_token="ROUNDTRIP_A2",
        expires_at=1_800_000_000,
        domain="garmin.cn",
    )
    oauth1, oauth2 = garmin_auth.loads_garmin_tokens(original_dump)
    redumped = garmin_auth.dumps_garmin_tokens(oauth1, oauth2)
    oauth1_after, oauth2_after = garmin_auth.loads_garmin_tokens(redumped)
    assert oauth1_after == oauth1
    assert oauth2_after == oauth2
    assert set(oauth1_after.keys()) >= {
        "oauth_token",
        "oauth_token_secret",
        "mfa_token",
        "mfa_expiration_timestamp",
        "domain",
    }
    assert set(oauth2_after.keys()) >= {
        "access_token",
        "refresh_token",
        "expires_in",
        "expires_at",
        "refresh_token_expires_in",
        "refresh_token_expires_at",
        "token_type",
        "scope",
        "jti",
    }


def test_garmin_client_auto_refreshes_when_expiring_under_60s() -> None:
    fake_session = _FakeSession(weight_responses=[_json_response({"dailyWeightSummaries": []})])
    # Expires in 59 seconds -> triggers preemptive refresh
    dump = _make_tokens_dump(access_token="ALMOST_EXPIRED", expires_at=int(BASE_NOW) + 59)

    client = GarminClient(
        dump,
        alias="person_1",
        session=fake_session,  # type: ignore[arg-type]
        token_cache_dir=None,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )
    client.get_existing_weight_timestamps(days=7, now_utc=datetime(2026, 3, 15, 12, 0, tzinfo=UTC))

    assert len(fake_session.exchange_calls) == 1
    assert fake_session.request_calls[0][2]["headers"]["Authorization"] == (
        "Bearer REFRESHED_ACCESS_TOKEN"
    )
    assert client.oauth2_token["access_token"] == "REFRESHED_ACCESS_TOKEN"
    assert client.oauth2_token["expires_at"] == int(BASE_NOW) + 3600


def test_garmin_client_refreshes_once_on_401_and_stops_on_second_401() -> None:
    fake_session = _FakeSession(
        weight_responses=[
            _json_response({"error": "expired"}, status_code=401),
            _json_response({"dailyWeightSummaries": []}),
        ]
    )
    client = GarminClient(
        _make_tokens_dump(access_token="STALE_SERVER_SIDE", expires_at=int(BASE_NOW) + 3600),
        alias="person_1",
        session=fake_session,  # type: ignore[arg-type]
        token_cache_dir=None,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )

    timestamps = client.get_existing_weight_timestamps(
        days=7,
        now_utc=datetime(2026, 3, 15, 12, 0, tzinfo=UTC),
    )
    assert timestamps == []
    assert len(fake_session.exchange_calls) == 1
    assert len(fake_session.request_calls) == 2
    assert fake_session.request_calls[0][2]["headers"]["Authorization"] == (
        "Bearer STALE_SERVER_SIDE"
    )
    assert fake_session.request_calls[1][2]["headers"]["Authorization"] == (
        "Bearer REFRESHED_ACCESS_TOKEN"
    )

    # Persistent 401 must only refresh once and then raise HTTPError(401)
    failing_session = _FakeSession(
        weight_responses=[
            _json_response({"error": "unauthorized"}, status_code=401),
            _json_response({"error": "still unauthorized"}, status_code=401),
        ]
    )
    failing_client = GarminClient(
        _make_tokens_dump(access_token="BAD_ACCESS", expires_at=int(BASE_NOW) + 3600),
        alias="person_1",
        session=failing_session,  # type: ignore[arg-type]
        token_cache_dir=None,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )
    with pytest.raises(requests.HTTPError):
        failing_client.get_existing_weight_timestamps(days=7)
    assert len(failing_session.exchange_calls) == 1
    assert len(failing_session.request_calls) == 2


def _make_v2_cache_payload(
    *,
    oauth_token: str,
    access_token: str,
    expires_at: int,
    expires_in: int = 7200,
) -> dict[str, Any]:
    return {
        "version": garmin_auth.TOKEN_CACHE_SCHEMA_VERSION,
        "oauth1_token_sha256": garmin_auth._hash_oauth1_token(oauth_token),
        "oauth2_token": {
            "scope": "CONNECT_READ",
            "jti": "cached-jti",
            "token_type": "bearer",
            "access_token": access_token,
            "refresh_token": "CACHED_FRESH_REFRESH",
            "expires_in": expires_in,
            "expires_at": expires_at,
            "refresh_token_expires_in": 86400,
            "refresh_token_expires_at": expires_at + 80000,
        },
    }


def test_token_cache_reads_fresher_cache_without_calling_exchange_or_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "garmin_cache"
    cache_dir.mkdir()
    cache_file = garmin_auth.resolve_token_cache_path(cache_dir, "person_1")

    fresher_expires_at = int(BASE_NOW) + 7200
    cached_payload = _make_v2_cache_payload(
        oauth_token="SAME_O1",
        access_token="CACHED_FRESH_ACCESS",
        expires_at=fresher_expires_at,
    )
    cache_file.write_text(json.dumps(cached_payload), encoding="utf-8")

    monkeypatch.setenv("GARMIN_TOKEN_CACHE_DIR", str(cache_dir))
    save_spy = MagicMock()
    monkeypatch.setattr("s400_garmin_sync.garmin_client.save_cached_tokens_atomic", save_spy)

    fake_session = _FakeSession(weight_responses=[_json_response({"dailyWeightSummaries": []})])
    # Env dump has an expired oauth2 token, but cache has fresher one for the same oauth_token
    env_dump = _make_tokens_dump(
        oauth_token="SAME_O1",
        oauth_token_secret="SAME_S1",
        access_token="OLD_ENV_ACCESS",
        expires_at=int(BASE_NOW) - 100,
    )

    client = GarminClient(
        env_dump,
        alias="person_1",
        session=fake_session,  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )
    client.get_existing_weight_timestamps(days=7)

    assert len(fake_session.exchange_calls) == 0
    assert save_spy.call_count == 0
    assert fake_session.request_calls[0][2]["headers"]["Authorization"] == (
        "Bearer CACHED_FRESH_ACCESS"
    )


def test_token_cache_writes_only_when_token_refreshed_and_omits_oauth1_secrets(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "garmin_cache"
    cache_file = garmin_auth.resolve_token_cache_path(cache_dir, "person_1")

    # 1) Valid token -> no refresh -> no cache file written
    valid_session = _FakeSession(weight_responses=[_json_response({"dailyWeightSummaries": []})])
    valid_client = GarminClient(
        _make_tokens_dump(access_token="STILL_VALID", expires_at=int(BASE_NOW) + 3600),
        alias="person_1",
        session=valid_session,  # type: ignore[arg-type]
        token_cache_dir=cache_dir,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )
    valid_client.get_existing_weight_timestamps(days=7)
    assert len(valid_session.exchange_calls) == 0
    assert not cache_file.exists()

    # 2) Expiring token -> refresh occurs -> v2 cache written atomically without OAuth1 secrets
    expiring_session = _FakeSession(weight_responses=[_json_response({"dailyWeightSummaries": []})])
    expiring_client = GarminClient(
        garmin_auth.dumps_garmin_tokens(
            {
                "oauth_token": "O1_REFRESH",
                "oauth_token_secret": "S1_REFRESH_SECRET",
                "mfa_token": "MFA_SECRET_TOKEN",
                "mfa_expiration_timestamp": None,
                "domain": "garmin.com",
            },
            {
                "scope": "CONNECT_READ",
                "jti": "old-jti",
                "token_type": "bearer",
                "access_token": "OLD_EXPIRING",
                "refresh_token": "OLD_REFRESH",
                "expires_in": 3600,
                "expires_at": int(BASE_NOW) + 10,
                "refresh_token_expires_in": 86400,
                "refresh_token_expires_at": int(BASE_NOW) + 86400,
            },
        ),
        alias="person_1",
        session=expiring_session,  # type: ignore[arg-type]
        token_cache_dir=cache_dir,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )
    expiring_client.get_existing_weight_timestamps(days=7)
    assert len(expiring_session.exchange_calls) == 1
    assert cache_file.is_file()
    raw_saved_text = cache_file.read_text(encoding="utf-8")
    assert "O1_REFRESH" not in raw_saved_text
    assert "S1_REFRESH_SECRET" not in raw_saved_text
    assert "MFA_SECRET_TOKEN" not in raw_saved_text
    assert "REFRESHED_REFRESH_TOKEN" not in raw_saved_text

    saved = json.loads(raw_saved_text)
    assert saved["version"] == garmin_auth.TOKEN_CACHE_SCHEMA_VERSION
    assert saved["oauth1_token_sha256"] == garmin_auth._hash_oauth1_token("O1_REFRESH")
    assert set(saved["oauth2_token"].keys()) == {
        "token_type",
        "access_token",
        "expires_in",
        "expires_at",
    }
    assert saved["oauth2_token"]["access_token"] == "REFRESHED_ACCESS_TOKEN"
    assert saved["oauth2_token"]["expires_at"] == int(BASE_NOW) + 3600
    if os.name == "posix":
        mode = stat.S_IMODE(cache_file.stat().st_mode)
        assert mode == 0o600
        dir_mode = stat.S_IMODE(cache_dir.stat().st_mode)
        assert dir_mode == 0o700


def test_token_cache_ignores_cache_from_different_oauth_token(tmp_path: Path) -> None:
    cache_dir = tmp_path / "garmin_cache"
    cache_dir.mkdir()
    cache_file = garmin_auth.resolve_token_cache_path(cache_dir, "person_1")

    other_account_cache = _make_v2_cache_payload(
        oauth_token="OTHER_ACCOUNT_O1",
        access_token="OTHER_ACCOUNT_ACCESS",
        expires_at=int(BASE_NOW) + 9999,
        expires_in=9999,
    )
    cache_file.write_text(json.dumps(other_account_cache), encoding="utf-8")

    fake_session = _FakeSession(weight_responses=[_json_response({"dailyWeightSummaries": []})])
    env_dump = _make_tokens_dump(
        oauth_token="CURRENT_ACCOUNT_O1",
        oauth_token_secret="CURRENT_S1",
        access_token="EXPIRED_CURRENT_ACCESS",
        expires_at=int(BASE_NOW) - 60,
    )

    client = GarminClient(
        env_dump,
        alias="person_1",
        session=fake_session,  # type: ignore[arg-type]
        token_cache_dir=cache_dir,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )
    client.get_existing_weight_timestamps(days=7)

    # Must NOT use OTHER_ACCOUNT_ACCESS; must refresh with CURRENT_ACCOUNT_O1 and overwrite cache
    assert len(fake_session.exchange_calls) == 1
    assert fake_session.request_calls[0][2]["headers"]["Authorization"] == (
        "Bearer REFRESHED_ACCESS_TOKEN"
    )
    updated = json.loads(cache_file.read_text(encoding="utf-8"))
    assert updated["version"] == garmin_auth.TOKEN_CACHE_SCHEMA_VERSION
    assert updated["oauth1_token_sha256"] == garmin_auth._hash_oauth1_token("CURRENT_ACCOUNT_O1")
    assert updated["oauth2_token"]["access_token"] == "REFRESHED_ACCESS_TOKEN"


def test_token_cache_ignores_legacy_list_format_and_overwrites_on_refresh(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    cache_dir = tmp_path / "garmin_cache"
    cache_dir.mkdir()
    cache_file = garmin_auth.resolve_token_cache_path(cache_dir, "person_1")
    cache_file.write_text(
        json.dumps([{"oauth_token": "LEGACY_O1"}, {"access_token": "LEGACY_ACCESS"}]),
        encoding="utf-8",
    )

    fake_session = _FakeSession(weight_responses=[_json_response({"dailyWeightSummaries": []})])
    client = GarminClient(
        _make_tokens_dump(
            oauth_token="LEGACY_O1",
            access_token="EXPIRED_ENV",
            expires_at=int(BASE_NOW) - 60,
        ),
        alias="person_1",
        session=fake_session,  # type: ignore[arg-type]
        token_cache_dir=cache_dir,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )
    client.get_existing_weight_timestamps(days=7)

    assert "Ignoring invalid or legacy Garmin token cache structure" in caplog.text
    assert len(fake_session.exchange_calls) == 1
    updated = json.loads(cache_file.read_text(encoding="utf-8"))
    assert updated["version"] == garmin_auth.TOKEN_CACHE_SCHEMA_VERSION


def test_token_cache_ignores_corrupt_json(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    cache_dir = tmp_path / "garmin_cache"
    cache_dir.mkdir()
    (garmin_auth.resolve_token_cache_path(cache_dir, "person_1")).write_text(
        "{not valid json", encoding="utf-8"
    )

    fake_session = _FakeSession(weight_responses=[_json_response({"dailyWeightSummaries": []})])
    client = GarminClient(
        _make_tokens_dump(access_token="VALID_ENV_ACCESS", expires_at=int(BASE_NOW) + 3600),
        alias="person_1",
        session=fake_session,  # type: ignore[arg-type]
        token_cache_dir=cache_dir,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )
    client.get_existing_weight_timestamps(days=7)
    assert "Ignoring unreadable Garmin token cache file" in caplog.text
    assert fake_session.request_calls[0][2]["headers"]["Authorization"] == (
        "Bearer VALID_ENV_ACCESS"
    )


def test_garmin_client_rejects_untrusted_domain_in_token_payload() -> None:
    import base64

    bad_payload = [
        {
            "oauth_token": "O1",
            "oauth_token_secret": "S1",
            "domain": "evil.example/path#",
        },
        {
            "access_token": "A2",
            "expires_at": int(BASE_NOW) + 3600,
        },
    ]
    bad_dump = base64.b64encode(json.dumps(bad_payload).encode("utf-8")).decode("ascii")

    with pytest.raises(garmin_auth.GarminAuthError, match="Unsupported Garmin domain"):
        garmin_auth.loads_garmin_tokens(bad_dump)


def test_garmin_client_401_then_503_refresh_failure_does_not_retry_stale_token() -> None:
    fake_session = _FakeSession(
        weight_responses=[
            _json_response({"error": "unauthorized"}, status_code=401),
            _json_response({"dailyWeightSummaries": []}),
        ],
        exchange_responses=[
            _json_response({"error": "upstream down"}, status_code=503),
            _json_response({"error": "upstream down"}, status_code=503),
            _json_response({"error": "upstream down"}, status_code=503),
        ],
    )
    client = GarminClient(
        _make_tokens_dump(access_token="STALE_TOKEN", expires_at=int(BASE_NOW) + 3600),
        alias="person_1",
        session=fake_session,  # type: ignore[arg-type]
        token_cache_dir=None,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )

    with pytest.raises(requests.HTTPError) as exc_info:
        client.get_existing_weight_timestamps(days=7)

    assert exc_info.value.response is not None
    assert exc_info.value.response.status_code == 503
    # Exactly 1 API call with the stale token, and 3 attempts on refresh (no nested retry!)
    assert len(fake_session.request_calls) == 1
    assert len(fake_session.exchange_calls) == 3


def test_sync_dedup_dry_run_and_isolated_clients() -> None:
    now_utc = datetime(2026, 3, 15, 12, 0, 0, tzinfo=UTC)
    ts_dup = datetime(2026, 3, 14, 7, 0, 20, tzinfo=UTC)
    ts_existing_garmin = datetime(2026, 3, 14, 7, 0, 0, tzinfo=UTC)  # 20s diff -> duplicate
    ts_new_p1 = datetime(2026, 3, 15, 7, 0, 0, tzinfo=UTC)
    ts_new_p2 = datetime(2026, 3, 15, 7, 10, 0, tzinfo=UTC)

    measurements = (
        ScaleMeasurement(
            timestamp_utc=ts_dup,
            member_id="100001",
            member_name="Person One",
            weight_kg=80.0,
        ),
        ScaleMeasurement(
            timestamp_utc=ts_new_p1,
            member_id="100001",
            member_name="Person One",
            weight_kg=79.8,
            bmi=24.0,
            fat_pct=18.5,
        ),
        ScaleMeasurement(
            timestamp_utc=ts_new_p2,
            member_id="100002",
            member_name="Person Two",
            weight_kg=56.5,
            bmi=20.2,
        ),
    )

    fake_xiaomi = MagicMock()
    fake_xiaomi.fetch_data.return_value = XiaomiFetchResult(
        members=(),
        measurements=measurements,
        raw_items=(),
    )

    config = AppConfig(
        xiaomi=XiaomiConfig(user_id="123", pass_token="SYNTH_XIAOMI", region="de", lookback_days=7),
        profiles=(
            UserProfile(
                alias="person_1",
                xiaomi_member_id="100001",
                garmin_tokens_env="GARMIN_TOKENS_USER1",
            ),
            UserProfile(
                alias="person_2",
                xiaomi_member_id="100002",
                garmin_tokens_env="GARMIN_TOKENS_USER2",
            ),
        ),
    )
    env = {
        "GARMIN_TOKENS_USER1": _make_tokens_dump(
            oauth_token="O1_USER1", access_token="ACC_USER1", expires_at=int(BASE_NOW) + 3600
        ),
        "GARMIN_TOKENS_USER2": _make_tokens_dump(
            oauth_token="O1_USER2", access_token="ACC_USER2", expires_at=int(BASE_NOW) + 3600
        ),
    }

    created_sessions: dict[str, _FakeSession] = {}

    def factory(tokens_dump: str, profile: UserProfile) -> GarminClient:
        resp = (
            {
                "dailyWeightSummaries": [
                    {
                        "allWeightMetrics": [
                            {"timestampGMT": int(ts_existing_garmin.timestamp() * 1000)}
                        ]
                    }
                ]
            }
            if profile.alias == "person_1"
            else {"dailyWeightSummaries": []}
        )
        fake = _FakeSession(weight_responses=[_json_response(resp)])
        created_sessions[profile.alias] = fake
        return GarminClient(
            tokens_dump,
            alias=profile.alias,
            session=fake,  # type: ignore[arg-type]
            token_cache_dir=None,
            sleep_fn=lambda _: None,
            time_fn=lambda: BASE_NOW,
        )

    # 1) Dry-run: must deduplicate and encode FIT, but perform zero uploads
    dry_summary = run_sync(
        config,
        dry_run=True,
        env=env,
        xiaomi_client=fake_xiaomi,
        garmin_client_factory=factory,
        now_utc=now_utc,
    )
    assert not dry_summary.has_errors
    assert created_sessions["person_1"] is not created_sessions["person_2"]
    assert all(m == "GET" for m, _, _ in created_sessions["person_1"].request_calls)
    assert all(m == "GET" for m, _, _ in created_sessions["person_2"].request_calls)
    assert created_sessions["person_1"].request_calls[0][2]["headers"]["Authorization"] == (
        "Bearer ACC_USER1"
    )
    assert created_sessions["person_2"].request_calls[0][2]["headers"]["Authorization"] == (
        "Bearer ACC_USER2"
    )

    p1_dry, p2_dry = dry_summary.results
    assert p1_dry.skipped_duplicate == 1
    assert p1_dry.skipped_dry_run == 1
    assert p1_dry.uploaded == 0
    assert p2_dry.skipped_dry_run == 1
    assert p2_dry.uploaded == 0

    # 2) Live sync: uploads only non-duplicate measurements to each isolated client
    live_summary = run_sync(
        config,
        dry_run=False,
        env=env,
        xiaomi_client=fake_xiaomi,
        garmin_client_factory=factory,
        now_utc=now_utc,
    )
    assert not live_summary.has_errors
    p1_live, p2_live = live_summary.results
    assert p1_live.uploaded == 1
    assert p1_live.skipped_duplicate == 1
    assert p2_live.uploaded == 1

    p1_uploads = [c for c in created_sessions["person_1"].request_calls if c[0] == "POST"]
    p2_uploads = [c for c in created_sessions["person_2"].request_calls if c[0] == "POST"]
    assert len(p1_uploads) == 1
    assert len(p2_uploads) == 1
    filename, fit_bytes, content_type = p1_uploads[0][2]["files"]["file"]
    assert filename == "weight.fit"
    assert content_type == "application/octet-stream"
    assert b".FIT" in fit_bytes[:14]


def test_sync_isolates_failure_in_one_profile_and_reports_error() -> None:
    ts = datetime(2026, 3, 15, 7, 0, 0, tzinfo=UTC)
    measurements = (
        ScaleMeasurement(timestamp_utc=ts, member_id="100001", member_name="P1", weight_kg=80.0),
        ScaleMeasurement(timestamp_utc=ts, member_id="100002", member_name="P2", weight_kg=58.0),
    )

    fake_xiaomi = MagicMock()
    fake_xiaomi.fetch_data.return_value = XiaomiFetchResult(
        members=(),
        measurements=measurements,
        raw_items=(),
    )

    config = AppConfig(
        xiaomi=XiaomiConfig(user_id="123", pass_token="SYNTH_XIAOMI", region="de", lookback_days=7),
        profiles=(
            UserProfile(
                alias="person_1",
                xiaomi_member_id="100001",
                garmin_tokens_env="GARMIN_TOKENS_USER1",
            ),
            UserProfile(
                alias="person_2",
                xiaomi_member_id="100002",
                garmin_tokens_env="GARMIN_TOKENS_USER2",
            ),
        ),
    )
    env = {
        "GARMIN_TOKENS_USER1": _make_tokens_dump(
            oauth_token="O1_BAD", access_token="ACC_BAD", expires_at=int(BASE_NOW) + 3600
        ),
        "GARMIN_TOKENS_USER2": _make_tokens_dump(
            oauth_token="O1_OK", access_token="ACC_OK", expires_at=int(BASE_NOW) + 3600
        ),
    }

    p2_session = _FakeSession(weight_responses=[_json_response({"dailyWeightSummaries": []})])

    def factory(tokens_dump: str, profile: UserProfile) -> GarminClient:
        if profile.alias == "person_1":
            resp = requests.Response()
            resp.status_code = 401
            raise requests.HTTPError("HTTP 401", response=resp)
        return GarminClient(
            tokens_dump,
            alias=profile.alias,
            session=p2_session,  # type: ignore[arg-type]
            token_cache_dir=None,
            sleep_fn=lambda _: None,
            time_fn=lambda: BASE_NOW,
        )

    summary = run_sync(
        config,
        dry_run=False,
        env=env,
        xiaomi_client=fake_xiaomi,
        garmin_client_factory=factory,
    )

    assert summary.has_errors is True
    p1_res, p2_res = summary.results
    assert p1_res.ok is False
    assert p1_res.error is not None
    assert p2_res.ok is True
    assert p2_res.uploaded == 1
    p2_uploads = [c for c in p2_session.request_calls if c[0] == "POST"]
    assert len(p2_uploads) == 1


def test_sync_preserves_partial_counts_and_masks_upload_error() -> None:
    from s400_garmin_sync.security import register_runtime_secret

    ts1 = datetime(2026, 3, 14, 7, 0, 0, tzinfo=UTC)
    ts2 = datetime(2026, 3, 15, 7, 0, 0, tzinfo=UTC)
    ts3 = datetime(2026, 3, 16, 7, 0, 0, tzinfo=UTC)
    measurements = (
        ScaleMeasurement(timestamp_utc=ts1, member_id="100001", member_name="P1", weight_kg=80.0),
        ScaleMeasurement(timestamp_utc=ts2, member_id="100001", member_name="P1", weight_kg=79.5),
        ScaleMeasurement(timestamp_utc=ts3, member_id="100001", member_name="P1", weight_kg=79.2),
    )

    fake_xiaomi = MagicMock()
    fake_xiaomi.fetch_data.return_value = XiaomiFetchResult(
        members=(),
        measurements=measurements,
        raw_items=(),
    )

    leaked_secret = "SYNTH_UPLOAD_ERR_SECRET_42"
    register_runtime_secret(leaked_secret, emit_ci_mask=False)

    class _PartialFailingUploader:
        def __init__(self) -> None:
            self.calls = 0

        def get_existing_weight_timestamps(
            self,
            days: int,
            *,
            now_utc: datetime | None = None,
        ) -> list[datetime]:
            return []

        def upload_fit(self, fit_bytes: bytes) -> bool:
            self.calls += 1
            if self.calls == 1:
                return True
            raise RuntimeError(f"Upstream rejected with token={leaked_secret}")

    uploader = _PartialFailingUploader()
    config = AppConfig(
        xiaomi=XiaomiConfig(user_id="123", pass_token="SYNTH_XIAOMI", region="de", lookback_days=7),
        profiles=(
            UserProfile(
                alias="person_1",
                xiaomi_member_id="100001",
                garmin_tokens_env="GARMIN_TOKENS_USER1",
            ),
        ),
    )
    env = {"GARMIN_TOKENS_USER1": _make_tokens_dump()}

    summary = run_sync(
        config,
        dry_run=False,
        env=env,
        xiaomi_client=fake_xiaomi,
        garmin_client_factory=lambda _t, _p: uploader,
    )

    assert summary.has_errors is True
    res = summary.results[0]
    assert res.matched == 3
    assert res.uploaded == 1
    assert uploader.calls == 2  # Stopped after failing on #2 (did not attempt #3)
    assert res.error is not None
    assert leaked_secret not in res.error
    assert "***" in res.error


def test_sync_continues_past_single_unencodable_measurement() -> None:
    ts1 = datetime(2026, 3, 14, 7, 0, 0, tzinfo=UTC)
    ts2 = datetime(2026, 3, 15, 7, 0, 0, tzinfo=UTC)
    measurements = (
        # Invalid visceral_fat (300 > uint8 max 254) triggers FIT encoding ValueError
        ScaleMeasurement(
            timestamp_utc=ts1,
            member_id="100001",
            member_name="P1",
            weight_kg=80.0,
            visceral_fat=300,
        ),
        ScaleMeasurement(timestamp_utc=ts2, member_id="100001", member_name="P1", weight_kg=79.5),
    )

    fake_xiaomi = MagicMock()
    fake_xiaomi.fetch_data.return_value = XiaomiFetchResult(
        members=(),
        measurements=measurements,
        raw_items=(),
    )

    fake_session = _FakeSession(weight_responses=[_json_response({"dailyWeightSummaries": []})])
    config = AppConfig(
        xiaomi=XiaomiConfig(user_id="123", pass_token="SYNTH_XIAOMI", region="de", lookback_days=7),
        profiles=(
            UserProfile(
                alias="person_1",
                xiaomi_member_id="100001",
                garmin_tokens_env="GARMIN_TOKENS_USER1",
            ),
        ),
    )
    env = {"GARMIN_TOKENS_USER1": _make_tokens_dump()}

    summary = run_sync(
        config,
        dry_run=False,
        env=env,
        xiaomi_client=fake_xiaomi,
        garmin_client_factory=lambda tokens_dump, profile: GarminClient(
            tokens_dump,
            alias=profile.alias,
            session=fake_session,  # type: ignore[arg-type]
            token_cache_dir=None,
            sleep_fn=lambda _: None,
            time_fn=lambda: BASE_NOW,
        ),
    )

    assert summary.has_errors is True
    res = summary.results[0]
    assert res.matched == 2
    assert res.uploaded == 1
    assert res.error is not None
    assert "ValueError" in res.error


def test_resolve_token_cache_path_prevents_alias_collisions(tmp_path: Path) -> None:
    paths = [
        garmin_auth.resolve_token_cache_path(tmp_path, alias)
        for alias in ("user_1", "user 1", "user@1", "User_1", "../user_1")
    ]
    assert len(set(paths)) == len(paths)
    base = tmp_path.resolve()
    for path in paths:
        assert path.is_relative_to(base)


def test_garmin_client_closes_only_owned_session(monkeypatch: pytest.MonkeyPatch) -> None:
    injected = MagicMock(spec=requests.Session)
    with GarminClient(
        _make_tokens_dump(),
        alias="person_1",
        session=injected,
        token_cache_dir=None,
    ):
        pass
    injected.close.assert_not_called()

    owned_session = MagicMock(spec=requests.Session)
    monkeypatch.setattr("s400_garmin_sync.garmin_client.requests.Session", lambda: owned_session)
    with GarminClient(_make_tokens_dump(), alias="person_1", token_cache_dir=None):
        pass
    owned_session.close.assert_called_once()


def test_oauth_consumer_env_override_skips_s3_and_rejects_partial_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = _FakeSession()
    monkeypatch.setenv("GARMIN_OAUTH_CONSUMER_KEY", "LOCAL_KEY")
    monkeypatch.setenv("GARMIN_OAUTH_CONSUMER_SECRET", "LOCAL_SECRET_XYZ")

    key, secret = garmin_auth.get_oauth_consumer(session=fake_session)  # type: ignore[arg-type]
    assert (key, secret) == ("LOCAL_KEY", "LOCAL_SECRET_XYZ")
    assert fake_session.consumer_fetches == 0

    garmin_auth.clear_oauth_consumer_cache()
    monkeypatch.delenv("GARMIN_OAUTH_CONSUMER_SECRET")
    with pytest.raises(garmin_auth.GarminAuthError, match="must be set together"):
        garmin_auth.get_oauth_consumer(session=fake_session)  # type: ignore[arg-type]


def test_load_app_config_reads_cache_dir_and_collects_consumer_secret(tmp_path: Path) -> None:
    from s400_garmin_sync.config import collect_env_secrets, load_app_config

    cache_dir = tmp_path / "cache"
    env = {
        "XIAOMI_USER_ID": "12345",
        "XIAOMI_PASS_TOKEN": "PASS_TOK",
        "PROFILES_JSON": json.dumps(
            [
                {
                    "alias": "person_1",
                    "xiaomi_member_id": 0,
                    "garmin_tokens_env": "GARMIN_TOKENS_USER1",
                }
            ]
        ),
        "GARMIN_TOKENS_USER1": "TOK_U1",
        "GARMIN_TOKEN_CACHE_DIR": str(cache_dir),
        "GARMIN_OAUTH_CONSUMER_SECRET": "LOCAL_CONS_SECRET",
    }

    cfg = load_app_config(env, load_env_file=False)
    assert cfg.garmin_token_cache_dir == cache_dir
    secrets = collect_env_secrets(env, cfg.profiles)
    assert "LOCAL_CONS_SECRET" in secrets
    assert "TOK_U1" in secrets
    assert "PASS_TOK" in secrets


def test_token_cache_rejects_symlinks_oversized_files_and_warns_permissive_posix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    cache_file = garmin_auth.resolve_token_cache_path(tmp_path, "person_1")

    # 1) Oversized file (> 65_536 bytes) must be ignored
    cache_file.write_text("x" * (garmin_auth.MAX_TOKEN_CACHE_FILE_BYTES + 10), encoding="utf-8")
    assert (
        garmin_auth.load_cached_oauth2_token(
            cache_file,
            expected_oauth1_token="O1",
            current_oauth2_token=None,
        )
        is None
    )
    assert "oversized Garmin token cache file" in caplog.text

    # 2) Valid file with overly permissive POSIX mode logs warning but still loads
    caplog.clear()
    payload = _make_v2_cache_payload(
        oauth_token="O1",
        access_token="FRESH_CACHED",
        expires_at=int(BASE_NOW) + 7200,
    )
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    real_lstat = os.lstat
    cache_file_str = os.fspath(cache_file)

    def _permissive_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        st = real_lstat(path, *args, **kwargs)
        if os.fspath(path) != cache_file_str:
            return st
        return os.stat_result(
            (
                stat.S_IFREG | 0o644,
                st.st_ino,
                st.st_dev,
                st.st_nlink,
                st.st_uid,
                st.st_gid,
                st.st_size,
                st.st_atime,
                st.st_mtime,
                st.st_ctime,
            )
        )

    monkeypatch.setattr(garmin_auth.os, "name", "posix")
    monkeypatch.setattr(garmin_auth.os, "lstat", _permissive_lstat)
    loaded = garmin_auth.load_cached_oauth2_token(
        cache_file,
        expected_oauth1_token="O1",
        current_oauth2_token={"access_token": "OLD", "expires_at": int(BASE_NOW) - 10},
    )
    assert loaded is not None
    assert loaded["access_token"] == "FRESH_CACHED"
    assert "overly permissive mode 0644" in caplog.text

    # 3) Symlink must be rejected via lstat
    caplog.clear()
    symlink_stat = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def _symlink_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if os.fspath(path) == cache_file_str:
            return symlink_stat
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(garmin_auth.os, "lstat", _symlink_lstat)
    assert (
        garmin_auth.load_cached_oauth2_token(
            cache_file,
            expected_oauth1_token="O1",
            current_oauth2_token=None,
        )
        is None
    )
    assert "Ignoring symlink Garmin token cache file" in caplog.text


def test_resolve_token_cache_path_truncates_long_aliases_without_collisions(
    tmp_path: Path,
) -> None:
    prefix = "a" * 200
    path_a = garmin_auth.resolve_token_cache_path(tmp_path, prefix + "_one")
    path_b = garmin_auth.resolve_token_cache_path(tmp_path, prefix + "_two")
    assert path_a != path_b
    assert len(path_a.name) <= garmin_auth.MAX_TOKEN_CACHE_ALIAS_LEN + 1 + 8 + 5
    assert len(path_b.name) <= garmin_auth.MAX_TOKEN_CACHE_ALIAS_LEN + 1 + 8 + 5


def test_garmin_client_upload_fit_rejects_redirect_instead_of_returning_true() -> None:
    from s400_garmin_sync.garmin_client import GarminClientError

    fake_session = _FakeSession(
        upload_responses=[_json_response({}, status_code=302)],
    )
    client = GarminClient(
        _make_tokens_dump(access_token="VALID_ACCESS", expires_at=int(BASE_NOW) + 3600),
        alias="person_1",
        session=fake_session,  # type: ignore[arg-type]
        token_cache_dir=None,
        sleep_fn=lambda _: None,
        time_fn=lambda: BASE_NOW,
    )

    with pytest.raises(GarminClientError, match="HTTP 302 redirect"):
        client.upload_fit(b"FAKE_FIT_BYTES")
    assert fake_session.request_calls[0][2]["allow_redirects"] is False


@pytest.mark.parametrize(
    "bad_ts",
    [float("inf"), float("-inf"), float("nan"), "Infinity", "NaN", 10**20, "1e300"],
)
def test_normalize_garmin_timestamp_handles_non_finite_and_overflow_values(bad_ts: Any) -> None:
    from s400_garmin_sync.garmin_client import _normalize_garmin_timestamp

    assert _normalize_garmin_timestamp(bad_ts) is None
