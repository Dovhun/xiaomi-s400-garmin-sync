"""Unit tests for configuration validation (config.py) and HTTP retry helpers (http_utils.py)."""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from typing import Any

import pytest
import requests

from s400_garmin_sync import config as config_mod
from s400_garmin_sync.config import (
    ConfigError,
    collect_env_secrets,
    load_profiles,
    load_xiaomi_config,
    parse_profiles_json,
)
from s400_garmin_sync.http_utils import (
    NonRetryableHTTPError,
    call_with_retry,
    extract_http_status,
    request_with_retry,
)


def _http_error(status_code: int) -> requests.HTTPError:
    resp = requests.Response()
    resp.status_code = status_code
    return requests.HTTPError(f"HTTP {status_code}", response=resp)


# --- config.py tests ---


def test_load_xiaomi_config_defaults_and_overrides() -> None:
    minimal = load_xiaomi_config(
        {"XIAOMI_USER_ID": " 12345 ", "XIAOMI_PASS_TOKEN": " PASS_TOK "},
        load_env_file=False,
    )
    assert minimal.user_id == "12345"
    assert minimal.pass_token == "PASS_TOK"
    assert minimal.region == "de"
    assert minimal.lookback_days == 7
    assert minimal.muscle_mass_field == "smm"

    custom = load_xiaomi_config(
        {
            "XIAOMI_USER_ID": "999",
            "XIAOMI_PASS_TOKEN": "TOK",
            "XIAOMI_REGION": " CN ",
            "LOOKBACK_DAYS": "365",
            "MUSCLE_MASS_FIELD": " SLM ",
        },
        load_env_file=False,
    )
    assert custom.region == "cn"
    assert custom.lookback_days == 365
    assert custom.muscle_mass_field == "slm"


@pytest.mark.parametrize(
    ("env", "expected_error"),
    [
        ({"XIAOMI_PASS_TOKEN": "TOK"}, "XIAOMI_USER_ID"),
        ({"XIAOMI_USER_ID": "123"}, "XIAOMI_PASS_TOKEN"),
        ({"XIAOMI_USER_ID": "123", "XIAOMI_PASS_TOKEN": "TOK", "XIAOMI_REGION": "mars"}, "region"),
        (
            {"XIAOMI_USER_ID": "123", "XIAOMI_PASS_TOKEN": "TOK", "LOOKBACK_DAYS": "abc"},
            "integer",
        ),
        ({"XIAOMI_USER_ID": "123", "XIAOMI_PASS_TOKEN": "TOK", "LOOKBACK_DAYS": "0"}, "between"),
        ({"XIAOMI_USER_ID": "123", "XIAOMI_PASS_TOKEN": "TOK", "LOOKBACK_DAYS": "366"}, "between"),
        (
            {"XIAOMI_USER_ID": "123", "XIAOMI_PASS_TOKEN": "TOK", "MUSCLE_MASS_FIELD": "bone"},
            "MUSCLE_MASS_FIELD",
        ),
    ],
)
def test_load_xiaomi_config_validation_errors(
    env: dict[str, str],
    expected_error: str,
) -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_xiaomi_config(env, load_env_file=False)
    assert expected_error.lower() in str(exc_info.value).lower()


@pytest.mark.parametrize(
    ("raw_json", "expected_fragment"),
    [
        ("{not valid json", "Invalid JSON"),
        ('["not-an-object"]', "JSON object"),
        ('[{"alias": "", "xiaomi_member_id": "1", "garmin_tokens_env": "G1"}]', "alias"),
        (
            json.dumps(
                [
                    {"alias": "dup", "xiaomi_member_id": "1", "garmin_tokens_env": "G1"},
                    {"alias": "dup", "xiaomi_member_id": "2", "garmin_tokens_env": "G2"},
                ]
            ),
            "Duplicate profile alias",
        ),
        (
            '[{"alias": "u1", "xiaomi_member_id": "1", "garmin_tokens_env": "  "}]',
            "garmin_tokens_env",
        ),
        (
            '[{"alias": "u1", "xiaomi_member_id": true, "garmin_tokens_env": "G1"}]',
            "xiaomi_member_id",
        ),
        (
            '[{"alias": "u1", "xiaomi_member_name": 123, "garmin_tokens_env": "G1"}]',
            "xiaomi_member_name",
        ),
        (
            '[{"alias": "u1", "xiaomi_member_id": "1", "garmin_tokens_env": "G1", '
            '"weight_min_kg": -5}]',
            "finite number > 0",
        ),
        (
            '[{"alias": "u1", "xiaomi_member_id": "1", "garmin_tokens_env": "G1", '
            '"weight_min_kg": true}]',
            "positive number",
        ),
        (
            '[{"alias": "u1", "xiaomi_member_id": "1", "garmin_tokens_env": "G1", '
            '"weight_min_kg": 90, "weight_max_kg": 80}]',
            "cannot exceed",
        ),
    ],
)
def test_parse_profiles_json_validation_errors(
    raw_json: str,
    expected_fragment: str,
) -> None:
    with pytest.raises(ConfigError, match=expected_fragment):
        parse_profiles_json(raw_json)


def test_load_profiles_reads_file_and_errors_when_missing(tmp_path: Path) -> None:
    missing_path = tmp_path / "does_not_exist.json"
    with pytest.raises(ConfigError, match="Profiles configuration not found"):
        load_profiles({"PROFILES_FILE": str(missing_path)})

    profiles_file = tmp_path / "profiles.json"
    profiles_file.write_text(
        json.dumps(
            [
                {
                    "alias": "person_1",
                    "xiaomi_member_id": "1001",
                    "weight_min_kg": 60,
                    "weight_max_kg": 95,
                    "garmin_tokens_env": "GARMIN_TOKENS_USER1",
                }
            ]
        ),
        encoding="utf-8",
    )
    loaded = load_profiles({"PROFILES_FILE": str(profiles_file)})
    assert len(loaded) == 1
    assert loaded[0].alias == "person_1"
    assert loaded[0].weight_min_kg == 60.0
    assert loaded[0].weight_max_kg == 95.0


def test_load_local_dotenv_does_not_traverse_parent_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_env = tmp_path / ".env"
    parent_env.write_text(
        "XIAOMI_USER_ID=999999\nXIAOMI_PASS_TOKEN=PARENT_SECRET\n", encoding="utf-8"
    )
    child_dir = tmp_path / "subdir"
    child_dir.mkdir()

    monkeypatch.chdir(child_dir)
    monkeypatch.delenv("XIAOMI_USER_ID", raising=False)
    monkeypatch.delenv("XIAOMI_PASS_TOKEN", raising=False)

    with pytest.raises(ConfigError, match="XIAOMI_USER_ID"):
        load_xiaomi_config(env=None, load_env_file=True)


def test_config_warns_on_permissive_posix_permissions_and_strips_env_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    profiles_file = tmp_path / "profiles.json"
    profiles_file.write_text(
        json.dumps(
            [{"alias": "u1", "xiaomi_member_id": "1", "garmin_tokens_env": "GARMIN_TOKENS_U1"}]
        ),
        encoding="utf-8",
    )

    real_stat = os.stat
    profiles_file_str = os.fspath(profiles_file)

    def _permissive_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        st = real_stat(path, *args, **kwargs)
        if os.fspath(path) != profiles_file_str:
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

    monkeypatch.setattr(config_mod.os, "name", "posix")
    monkeypatch.setattr(config_mod.os, "stat", _permissive_stat)
    loaded = load_profiles({"PROFILES_FILE": str(profiles_file)})
    assert len(loaded) == 1
    assert "(0644)" in caplog.text
    assert "chmod 600" in caplog.text

    secrets = collect_env_secrets(
        {
            "XIAOMI_PASS_TOKEN": "  PADDED_PASS_SECRET  ",
            "GARMIN_TOKENS_U1": "  PADDED_GARMIN_TOK  ",
        },
        loaded,
    )
    assert "PADDED_PASS_SECRET" in secrets
    assert "  PADDED_PASS_SECRET  " in secrets
    assert "PADDED_GARMIN_TOK" in secrets
    assert "  PADDED_GARMIN_TOK  " in secrets


# --- http_utils.py tests ---


def test_call_with_retry_retries_5xx_and_network_errors_then_succeeds() -> None:
    attempts = 0
    sleeps: list[float] = []

    def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _http_error(503)
        if attempts == 2:
            raise requests.ConnectionError("temporary reset")
        return "ok"

    result = call_with_retry(
        flaky,
        operation_name="test.flaky",
        max_attempts=3,
        backoff_base_seconds=0.25,
        sleep_fn=sleeps.append,
    )
    assert result == "ok"
    assert attempts == 3
    assert sleeps == [0.25, 0.5]


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 409, 429])
def test_call_with_retry_never_retries_4xx(status_code: int) -> None:
    attempts = 0

    def failing() -> None:
        nonlocal attempts
        attempts += 1
        raise _http_error(status_code)

    with pytest.raises(requests.HTTPError):
        call_with_retry(failing, operation_name="test.4xx", sleep_fn=lambda _: None)

    assert attempts == 1


def test_call_with_retry_never_retries_non_network_exception() -> None:
    attempts = 0

    def bad_logic() -> None:
        nonlocal attempts
        attempts += 1
        raise ValueError("bug")

    with pytest.raises(ValueError, match="bug"):
        call_with_retry(bad_logic, operation_name="test.value_error", sleep_fn=lambda _: None)

    assert attempts == 1


def test_retry_helpers_reject_invalid_max_attempts_and_retry_network_timeout() -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        call_with_retry(lambda: None, operation_name="invalid", max_attempts=0)

    class _FlakySession:
        def __init__(self) -> None:
            self.calls = 0

        def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
            self.calls += 1
            if self.calls == 1:
                raise requests.Timeout("timed out")
            resp = requests.Response()
            resp.status_code = 200
            return resp

    session = _FlakySession()
    with pytest.raises(ValueError, match="max_attempts"):
        request_with_retry(session, "GET", "https://example.test", max_attempts=0)  # type: ignore[arg-type]

    sleeps: list[float] = []
    resp = request_with_retry(
        session,  # type: ignore[arg-type]
        "GET",
        "https://example.test",
        backoff_base_seconds=0.5,
        sleep_fn=sleeps.append,
    )
    assert resp.status_code == 200
    assert session.calls == 2
    assert sleeps == [0.5]


def test_extract_http_status_handles_direct_nested_and_chained_errors() -> None:
    assert extract_http_status(NonRetryableHTTPError(429, "rate limited")) == 429
    assert extract_http_status(_http_error(502)) == 502

    class _WrapperError(Exception):
        def __init__(self, inner: Exception) -> None:
            super().__init__("wrapped")
            self.error = inner

    assert extract_http_status(_WrapperError(_http_error(403))) == 403

    try:
        try:
            raise _http_error(401)
        except requests.HTTPError as err:
            raise RuntimeError("outer") from err
    except RuntimeError as outer:
        assert extract_http_status(outer) == 401

    assert extract_http_status(ValueError("no status")) is None
