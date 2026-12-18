"""Unit tests for GarminClient isolation, deduplication, dry-run, and error isolation."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import garth
import pytest
import requests

from s400_garmin_sync.config import AppConfig, XiaomiConfig
from s400_garmin_sync.garmin_client import GarminClient
from s400_garmin_sync.models import ScaleMeasurement, UserProfile
from s400_garmin_sync.sync import is_duplicate_timestamp, run_sync
from s400_garmin_sync.xiaomi_client import XiaomiFetchResult


class _FakeGarthClient:
    """Isolated stand-in for garth.Client verifying loads/connectapi/upload calls."""

    def __init__(
        self,
        *,
        weight_response: dict[str, Any] | None = None,
        upload_error: Exception | None = None,
    ) -> None:
        self.loaded_tokens: str | None = None
        self.connectapi_calls: list[tuple[str, dict[str, Any]]] = []
        self.uploaded_payloads: list[tuple[str, bytes]] = []
        self.oauth1_token = {"oauth_token": "SYNTH_OAUTH1", "oauth_token_secret": "SYNTH_SECRET1"}
        self.oauth2_token = {"access_token": "SYNTH_ACCESS2"}
        self._weight_response = weight_response or {}
        self._upload_error = upload_error

    def loads(self, s: str) -> None:
        self.loaded_tokens = s

    def connectapi(self, path: str, **kwargs: Any) -> dict[str, Any]:
        self.connectapi_calls.append((path, kwargs))
        return self._weight_response

    def upload(self, fp: Any) -> dict[str, Any]:
        if self._upload_error is not None:
            raise self._upload_error
        self.uploaded_payloads.append((fp.name, fp.read()))
        return {"detailedImportResult": {"successes": [{"internalId": 1}]}}


def _http_error(status_code: int) -> requests.HTTPError:
    resp = requests.Response()
    resp.status_code = status_code
    return requests.HTTPError(f"HTTP {status_code}", response=resp)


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

    fake_garth = _FakeGarthClient(
        weight_response={
            "dailyWeightSummaries": [
                {
                    "allWeightMetrics": [
                        {"timestampGMT": existing_ms, "weight": 80500},
                    ]
                }
            ]
        },
        upload_error=_http_error(409),
    )

    client = GarminClient(
        "SYNTH_GARMIN_TOKEN_P1",
        alias="person_1",
        garth_client=fake_garth,  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
    )

    # Global garth.client must remain untouched
    assert garth.client.oauth1_token is None
    assert garth.client.oauth2_token is None

    timestamps = client.get_existing_weight_timestamps(days=7, now_utc=now_utc)
    assert timestamps == [existing_dt]

    # Verify +/- 1 day buffer: 2026-03-15 minus (7+1) = 2026-03-07 .. 2026-03-16
    assert len(fake_garth.connectapi_calls) == 1
    path, kwargs = fake_garth.connectapi_calls[0]
    assert path == "/weight-service/weight/range/2026-03-07/2026-03-16"
    assert kwargs == {"params": {"includeAll": "true"}}

    # 409 Conflict must return False with warning and NOT raise
    uploaded = client.upload_fit(b"FAKE_FIT_PAYLOAD")
    assert uploaded is False
    assert "409 Conflict" in caplog.text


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
        "GARMIN_TOKENS_USER1": "SYNTH_TOKEN_USER1",
        "GARMIN_TOKENS_USER2": "SYNTH_TOKEN_USER2",
    }

    created_garth: dict[str, _FakeGarthClient] = {}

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
        fake = _FakeGarthClient(weight_response=resp)
        created_garth[profile.alias] = fake
        return GarminClient(
            tokens_dump,
            alias=profile.alias,
            garth_client=fake,  # type: ignore[arg-type]
            sleep_fn=lambda _: None,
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
    assert created_garth["person_1"] is not created_garth["person_2"]
    assert created_garth["person_1"].loaded_tokens == "SYNTH_TOKEN_USER1"
    assert created_garth["person_2"].loaded_tokens == "SYNTH_TOKEN_USER2"
    assert created_garth["person_1"].uploaded_payloads == []
    assert created_garth["person_2"].uploaded_payloads == []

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
    assert len(created_garth["person_1"].uploaded_payloads) == 1
    assert len(created_garth["person_2"].uploaded_payloads) == 1
    assert created_garth["person_1"].uploaded_payloads[0][0] == "weight.fit"
    assert b".FIT" in created_garth["person_1"].uploaded_payloads[0][1][:14]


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
        "GARMIN_TOKENS_USER1": "EXPIRED_TOKEN_USER1",
        "GARMIN_TOKENS_USER2": "VALID_TOKEN_USER2",
    }

    p2_garth = _FakeGarthClient(weight_response={"dailyWeightSummaries": []})

    def factory(tokens_dump: str, profile: UserProfile) -> GarminClient:
        if profile.alias == "person_1":
            raise _http_error(401)
        return GarminClient(
            tokens_dump,
            alias=profile.alias,
            garth_client=p2_garth,  # type: ignore[arg-type]
            sleep_fn=lambda _: None,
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
    assert len(p2_garth.uploaded_payloads) == 1
