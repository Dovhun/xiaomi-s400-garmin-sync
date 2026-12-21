"""Unit tests for measurement routing and profile configuration validation."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from s400_garmin_sync.config import ConfigError, load_profiles, parse_profiles_json
from s400_garmin_sync.models import ScaleMeasurement, UserProfile
from s400_garmin_sync.router import normalize_member_id, route_measurements


def _measurement(
    *,
    member_id: str | None,
    member_name: str | None,
    weight_kg: float,
    minute: int = 0,
) -> ScaleMeasurement:
    return ScaleMeasurement(
        timestamp_utc=datetime(2026, 3, 15, 7, minute, 0, tzinfo=UTC),
        member_id=member_id,
        member_name=member_name,
        weight_kg=weight_kg,
    )


def test_normalize_member_id_handles_int_zero_and_none() -> None:
    assert normalize_member_id(0) == "0"
    assert normalize_member_id("0") == "0"
    assert normalize_member_id(" 100001 ") == "100001"
    assert normalize_member_id("") is None
    assert normalize_member_id("   ") is None
    assert normalize_member_id(None) is None


def test_route_measurements_by_id_name_guest_ambiguous_and_weight_guard(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)

    profiles = (
        UserProfile(
            alias="person_1",
            xiaomi_member_id="0",
            xiaomi_member_name="Person One",
            weight_min_kg=70.0,
            weight_max_kg=95.0,
            garmin_tokens_env="GARMIN_TOKENS_USER1",
        ),
        UserProfile(
            alias="person_2",
            xiaomi_member_id=None,
            xiaomi_member_name="Person Two",
            weight_min_kg=45.0,
            weight_max_kg=65.0,
            garmin_tokens_env="GARMIN_TOKENS_USER2",
        ),
    )

    m_p1_by_id = _measurement(member_id="0", member_name="Renamed Later", weight_kg=81.2, minute=1)
    m_p2_by_name = _measurement(
        member_id="999",
        member_name="  person   TWO  ",
        weight_kg=56.4,
        minute=2,
    )
    m_guest = _measurement(member_id="777", member_name="Guest Visitor", weight_kg=68.0, minute=3)
    m_wrong_weight_for_p1 = _measurement(
        member_id="0",
        member_name="Person One",
        weight_kg=55.0,  # Below person_1 weight_min_kg (70.0)
        minute=4,
    )
    # Priority 1: person_1 has xiaomi_member_id="0"; mismatched ID must NOT match by name
    m_id_mismatch = _measurement(
        member_id="555",
        member_name="Person One",
        weight_kg=80.0,
        minute=5,
    )

    result = route_measurements(
        [m_p1_by_id, m_p2_by_name, m_guest, m_wrong_weight_for_p1, m_id_mismatch],
        profiles,
    )

    assert result.by_profile["person_1"] == (m_p1_by_id,)
    assert result.by_profile["person_2"] == (m_p2_by_name,)
    assert result.unmatched == (m_guest, m_wrong_weight_for_p1, m_id_mismatch)
    assert result.ambiguous == ()
    assert "failed weight guard" in caplog.text
    assert "unmatched/guest" in caplog.text


def test_route_measurements_skips_ambiguous_matches(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    profiles = (
        UserProfile(
            alias="person_1",
            xiaomi_member_id=None,
            xiaomi_member_name="Person Shared",
            garmin_tokens_env="GARMIN_TOKENS_USER1",
        ),
        UserProfile(
            alias="person_2",
            xiaomi_member_id=None,
            xiaomi_member_name="person shared",
            garmin_tokens_env="GARMIN_TOKENS_USER2",
        ),
    )

    m_ambiguous = _measurement(member_id="42", member_name="Person Shared", weight_kg=72.0)
    result = route_measurements([m_ambiguous], profiles)

    assert result.by_profile["person_1"] == ()
    assert result.by_profile["person_2"] == ()
    assert result.ambiguous == (m_ambiguous,)
    assert result.unmatched == ()
    assert "ambiguous" in caplog.text


@pytest.mark.parametrize(
    ("raw_json", "expected_fragment"),
    [
        ('{"alias":"person_1","secret_marker":"DO_NOT_LEAK"}', "got dict"),
        ("42", "got int"),
        ('"wrapped_json_string"', "got str"),
        ("[]", "got empty list"),
    ],
)
def test_config_reports_received_type_without_leaking_secret_content(
    raw_json: str,
    expected_fragment: str,
) -> None:
    with pytest.raises(ConfigError) as exc_info:
        parse_profiles_json(raw_json)
    message = str(exc_info.value)
    assert expected_fragment in message
    assert "DO_NOT_LEAK" not in message
    assert "wrapped_json_string" not in message


def test_config_rejects_profile_without_matching_criterion() -> None:
    raw = json.dumps(
        [
            {
                "alias": "person_1",
                "garmin_tokens_env": "GARMIN_TOKENS_USER1",
            }
        ]
    )
    with pytest.raises(ConfigError, match="at least one matching criterion"):
        parse_profiles_json(raw)


def test_config_profiles_json_takes_priority_over_profiles_file(tmp_path: Path) -> None:
    file_path = tmp_path / "profiles.json"
    file_path.write_text(
        json.dumps(
            [
                {
                    "alias": "from_file",
                    "xiaomi_member_name": "File User",
                    "garmin_tokens_env": "GARMIN_TOKENS_USER1",
                }
            ]
        ),
        encoding="utf-8",
    )

    env = {
        "PROFILES_FILE": str(file_path),
        "PROFILES_JSON": json.dumps(
            [
                {
                    "alias": "from_env",
                    "xiaomi_member_id": 0,
                    "garmin_tokens_env": "GARMIN_TOKENS_USER1",
                }
            ]
        ),
    }

    profiles = load_profiles(env)
    assert len(profiles) == 1
    assert profiles[0].alias == "from_env"
    assert profiles[0].xiaomi_member_id == "0"


@pytest.mark.parametrize("bad_value", ["NaN", "Infinity", "-Infinity"])
def test_config_rejects_non_finite_weight_bounds(bad_value: str) -> None:
    raw = (
        f'[{{"alias": "person_1", "xiaomi_member_id": "1", '
        f'"garmin_tokens_env": "GARMIN_TOKENS_USER1", "weight_min_kg": {bad_value}}}]'
    )
    with pytest.raises(ConfigError, match="finite number"):
        parse_profiles_json(raw)
