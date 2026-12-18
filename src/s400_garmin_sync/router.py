"""Pure routing logic assigning Xiaomi scale measurements to user profiles."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from s400_garmin_sync.models import RoutingResult, ScaleMeasurement, UserProfile

logger = logging.getLogger(__name__)


def normalize_member_id(value: str | int | None) -> str | None:
    """Normalize a member_id/accountId (including integer 0) to str or None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    cleaned = value.strip()
    return cleaned if cleaned else None


def normalize_member_name(value: str | None) -> str | None:
    """Normalize a Xiaomi member name for case- and whitespace-insensitive matching."""
    if value is None:
        return None
    collapsed = " ".join(value.split())
    return collapsed.casefold() if collapsed else None


def _identity_matches(measurement: ScaleMeasurement, profile: UserProfile) -> bool:
    """Evaluate profile identity match (priority 1: member_id, priority 2: member_name)."""
    profile_id = normalize_member_id(profile.xiaomi_member_id)
    if profile_id is not None:
        measurement_id = normalize_member_id(measurement.member_id)
        return measurement_id == profile_id

    profile_name = normalize_member_name(profile.xiaomi_member_name)
    if profile_name is not None:
        measurement_name = normalize_member_name(measurement.member_name)
        return measurement_name == profile_name

    return False


def _within_weight_bounds(measurement: ScaleMeasurement, profile: UserProfile) -> bool:
    """Return True if measurement weight satisfies optional profile min/max bounds."""
    if profile.weight_min_kg is not None and measurement.weight_kg < profile.weight_min_kg:
        return False
    return not (profile.weight_max_kg is not None and measurement.weight_kg > profile.weight_max_kg)


def route_measurements(
    measurements: Sequence[ScaleMeasurement],
    profiles: Sequence[UserProfile],
) -> RoutingResult:
    """Route scale measurements across user profiles with weight-range safeguards.

    Rules:
    - Priority 1: exact match by ``xiaomi_member_id`` when configured on the profile.
    - Priority 2: normalized match by ``xiaomi_member_name`` when ID is not configured.
    - Safeguard: if ``weight_min_kg`` / ``weight_max_kg`` are set, weight must fit inside.
    - Measurements matching 0 profiles (guests / out-of-range) or >1 profiles (ambiguous)
      are skipped with a warning log.
    """
    buckets: dict[str, list[ScaleMeasurement]] = {profile.alias: [] for profile in profiles}
    unmatched: list[ScaleMeasurement] = []
    ambiguous: list[ScaleMeasurement] = []

    for measurement in measurements:
        matched_profiles: list[UserProfile] = []
        rejected_by_weight: list[str] = []

        for profile in profiles:
            if not _identity_matches(measurement, profile):
                continue
            if not _within_weight_bounds(measurement, profile):
                rejected_by_weight.append(profile.alias)
                logger.warning(
                    "Measurement at %s (%.2f kg, member_id=%r) matched profile %r "
                    "but failed weight guard [min=%s, max=%s]; rejecting match",
                    measurement.timestamp_utc.isoformat(),
                    measurement.weight_kg,
                    measurement.member_id,
                    profile.alias,
                    profile.weight_min_kg,
                    profile.weight_max_kg,
                )
                continue
            matched_profiles.append(profile)

        if len(matched_profiles) == 1:
            buckets[matched_profiles[0].alias].append(measurement)
        elif len(matched_profiles) > 1:
            aliases = ", ".join(p.alias for p in matched_profiles)
            logger.warning(
                "Skipping ambiguous measurement at %s (%.2f kg, member_id=%r): "
                "matched multiple profiles [%s]",
                measurement.timestamp_utc.isoformat(),
                measurement.weight_kg,
                measurement.member_id,
                aliases,
            )
            ambiguous.append(measurement)
        else:
            if not rejected_by_weight:
                logger.warning(
                    "Skipping unmatched/guest measurement at %s (%.2f kg, member_id=%r)",
                    measurement.timestamp_utc.isoformat(),
                    measurement.weight_kg,
                    measurement.member_id,
                )
            unmatched.append(measurement)

    return RoutingResult(
        by_profile={alias: tuple(items) for alias, items in buckets.items()},
        unmatched=tuple(unmatched),
        ambiguous=tuple(ambiguous),
    )
