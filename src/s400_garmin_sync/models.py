"""Typed domain models for Xiaomi S400 to Garmin Connect sync."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

MuscleMassField = Literal["smm", "slm"]


def normalize_member_id(value: Any) -> str | None:
    """Normalize a Xiaomi accountId/member_id (including integer 0) to str or None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned if cleaned else None
    cleaned = str(value).strip()
    return cleaned if cleaned else None


@dataclass(frozen=True, slots=True)
class XiaomiMember:
    """User profile configured inside the Xiaomi S400 scale."""

    member_id: str
    name: str


@dataclass(frozen=True, slots=True)
class UserProfile:
    """Routing and Garmin target configuration for one household user."""

    alias: str
    garmin_tokens_env: str
    xiaomi_member_id: str | None = None
    xiaomi_member_name: str | None = None
    weight_min_kg: float | None = None
    weight_max_kg: float | None = None


@dataclass(frozen=True, slots=True)
class ScaleMeasurement:
    """Normalized body-composition measurement from yunmai.scales.ms104."""

    timestamp_utc: datetime
    member_id: str | None
    member_name: str | None
    weight_kg: float
    bmi: float | None = None
    fat_pct: float | None = None
    water_pct: float | None = None
    muscle_mass_kg: float | None = None
    bone_mass_kg: float | None = None
    visceral_fat: int | None = None
    metabolic_age: int | None = None
    physique_rating: int | None = None
    heart_rate: int | None = None
    slm_kg: float | None = None
    smm_kg: float | None = None


@dataclass(frozen=True, slots=True)
class RoutingResult:
    """Outcome of routing scale measurements across configured user profiles."""

    by_profile: dict[str, tuple[ScaleMeasurement, ...]]
    unmatched: tuple[ScaleMeasurement, ...]
    ambiguous: tuple[ScaleMeasurement, ...]


@dataclass(frozen=True, slots=True)
class ProfileSyncResult:
    """Per-profile synchronization outcome."""

    alias: str
    matched: int = 0
    uploaded: int = 0
    skipped_duplicate: int = 0
    skipped_dry_run: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        """Return True when this profile synced without errors."""
        return self.error is None


@dataclass(frozen=True, slots=True)
class SyncSummary:
    """Aggregate synchronization summary across all profiles."""

    total_fetched: int
    routed_total: int
    unmatched_count: int
    ambiguous_count: int
    results: tuple[ProfileSyncResult, ...]

    @property
    def has_errors(self) -> bool:
        """Return True if at least one profile failed."""
        return any(not result.ok for result in self.results)
