"""Multi-user synchronization orchestrator with per-profile error isolation."""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Protocol

from s400_garmin_sync.config import AppConfig
from s400_garmin_sync.fit_encoder import encode_weight_scale_fit
from s400_garmin_sync.garmin_auth import GARMIN_TOKEN_CACHE_ENV
from s400_garmin_sync.garmin_client import GarminClient, GarminClientError
from s400_garmin_sync.models import (
    ProfileSyncResult,
    ScaleMeasurement,
    SyncSummary,
    UserProfile,
)
from s400_garmin_sync.router import route_measurements
from s400_garmin_sync.security import get_active_masking_filter
from s400_garmin_sync.xiaomi_client import XiaomiCloudClient, XiaomiFetchResult

logger = logging.getLogger(__name__)

DEDUP_TOLERANCE_SECONDS = 60


class XiaomiFetcher(Protocol):
    """Protocol for fetching measurements from Xiaomi Home Cloud."""

    def fetch_data(
        self,
        *,
        lookback_days: int | None = None,
        now_utc: datetime | None = None,
        include_account_list: bool = True,
    ) -> XiaomiFetchResult: ...


class GarminUploader(Protocol):
    """Protocol for interacting with one isolated Garmin Connect account."""

    def get_existing_weight_timestamps(
        self,
        days: int,
        *,
        now_utc: datetime | None = None,
    ) -> list[datetime]: ...

    def upload_fit(self, fit_bytes: bytes) -> bool: ...


GarminClientFactory = Callable[[str, UserProfile], GarminUploader]


def _format_masked_error(exc: BaseException) -> str:
    """Format an exception message with active secret redaction applied."""
    return get_active_masking_filter().mask_text(f"{type(exc).__name__}: {exc}")


def is_duplicate_timestamp(
    target_utc: datetime,
    existing_timestamps: Sequence[datetime],
    *,
    tolerance_seconds: int = DEDUP_TOLERANCE_SECONDS,
) -> bool:
    """Return True if any existing timestamp is within +/- tolerance_seconds."""
    target_epoch = target_utc.timestamp()
    return any(
        abs(target_epoch - existing.timestamp()) <= tolerance_seconds
        for existing in existing_timestamps
    )


def _close_if_supported(client: object) -> None:
    close_fn = getattr(client, "close", None)
    if callable(close_fn):
        close_fn()


def _resolve_effective_cache_dir(
    config: AppConfig,
    env: Mapping[str, str],
) -> Path | None:
    if config.garmin_token_cache_dir is not None:
        return config.garmin_token_cache_dir
    raw = env.get(GARMIN_TOKEN_CACHE_ENV, "").strip()
    return Path(raw) if raw else None


def _sync_single_profile(
    profile: UserProfile,
    measurements: Sequence[ScaleMeasurement],
    *,
    days: int,
    dry_run: bool,
    env: Mapping[str, str],
    token_cache_dir: Path | None,
    garmin_client_factory: GarminClientFactory | None,
    tolerance_seconds: int,
    now_utc: datetime | None,
) -> ProfileSyncResult:
    matched_count = len(measurements)
    if matched_count == 0:
        logger.info(
            "Profile %r: no measurements matched in the last %d day(s)", profile.alias, days
        )
        return ProfileSyncResult(alias=profile.alias, matched=0)

    tokens_dump = env.get(profile.garmin_tokens_env, "").strip()
    if not tokens_dump:
        raise GarminClientError(
            f"Missing Garmin tokens environment variable {profile.garmin_tokens_env!r} "
            f"for profile {profile.alias!r}"
        )

    if garmin_client_factory is None:
        garmin_client: GarminUploader = GarminClient(
            tokens_dump,
            alias=profile.alias,
            token_cache_dir=token_cache_dir,
        )
    else:
        garmin_client = garmin_client_factory(tokens_dump, profile)

    try:
        existing_timestamps = list(
            garmin_client.get_existing_weight_timestamps(days, now_utc=now_utc)
        )

        uploaded = 0
        skipped_duplicate = 0
        skipped_dry_run = 0
        encoding_errors: list[str] = []

        for measurement in measurements:
            if is_duplicate_timestamp(
                measurement.timestamp_utc,
                existing_timestamps,
                tolerance_seconds=tolerance_seconds,
            ):
                skipped_duplicate += 1
                logger.info(
                    "Profile %r: skipping duplicate measurement at %s (%.2f kg)",
                    profile.alias,
                    measurement.timestamp_utc.isoformat(),
                    measurement.weight_kg,
                )
                continue

            try:
                fit_bytes = encode_weight_scale_fit(measurement)
            except ValueError as exc:
                logger.error(
                    "Profile %r: skipping unencodable measurement at %s (%.2f kg): %s",
                    profile.alias,
                    measurement.timestamp_utc.isoformat(),
                    measurement.weight_kg,
                    exc,
                )
                encoding_errors.append(_format_masked_error(exc))
                continue

            if dry_run:
                skipped_dry_run += 1
                existing_timestamps.append(measurement.timestamp_utc)
                logger.info(
                    "Profile %r [DRY-RUN]: would upload measurement at %s (%.2f kg, %d FIT bytes)",
                    profile.alias,
                    measurement.timestamp_utc.isoformat(),
                    measurement.weight_kg,
                    len(fit_bytes),
                )
                continue

            try:
                was_uploaded = garmin_client.upload_fit(fit_bytes)
            except Exception as exc:
                logger.exception(
                    "Profile %r: upload failed at %s (%.2f kg); "
                    "stopping remaining uploads for profile",
                    profile.alias,
                    measurement.timestamp_utc.isoformat(),
                    measurement.weight_kg,
                )
                return ProfileSyncResult(
                    alias=profile.alias,
                    matched=matched_count,
                    uploaded=uploaded,
                    skipped_duplicate=skipped_duplicate,
                    skipped_dry_run=skipped_dry_run,
                    error=_format_masked_error(exc),
                )

            existing_timestamps.append(measurement.timestamp_utc)
            if was_uploaded:
                uploaded += 1
                logger.info(
                    "Profile %r: uploaded measurement at %s (%.2f kg)",
                    profile.alias,
                    measurement.timestamp_utc.isoformat(),
                    measurement.weight_kg,
                )
            else:
                skipped_duplicate += 1
    finally:
        _close_if_supported(garmin_client)

    error_summary: str | None = None
    if encoding_errors:
        if len(encoding_errors) == 1:
            error_summary = encoding_errors[0]
        else:
            error_summary = (
                f"{len(encoding_errors)} measurement(s) failed FIT encoding: {encoding_errors[0]}"
            )

    return ProfileSyncResult(
        alias=profile.alias,
        matched=matched_count,
        uploaded=uploaded,
        skipped_duplicate=skipped_duplicate,
        skipped_dry_run=skipped_dry_run,
        error=error_summary,
    )


def run_sync(
    config: AppConfig,
    *,
    dry_run: bool = False,
    days: int | None = None,
    env: Mapping[str, str] | None = None,
    xiaomi_client: XiaomiFetcher | None = None,
    garmin_client_factory: GarminClientFactory | None = None,
    tolerance_seconds: int = DEDUP_TOLERANCE_SECONDS,
    now_utc: datetime | None = None,
) -> SyncSummary:
    """Execute one full Xiaomi Cloud -> multi-account Garmin Connect sync cycle."""
    effective_days = days if days is not None else config.xiaomi.lookback_days
    effective_env = env if env is not None else os.environ
    effective_cache_dir = _resolve_effective_cache_dir(config, effective_env)

    with contextlib.ExitStack() as stack:
        fetcher: XiaomiFetcher
        if xiaomi_client is not None:
            fetcher = xiaomi_client
        else:
            fetcher = stack.enter_context(XiaomiCloudClient(config.xiaomi))
        fetch_result = fetcher.fetch_data(
            lookback_days=effective_days,
            now_utc=now_utc,
            include_account_list=False,
        )

    routing = route_measurements(fetch_result.measurements, config.profiles)
    routed_total = sum(len(items) for items in routing.by_profile.values())

    profile_results: list[ProfileSyncResult] = []
    for profile in config.profiles:
        assigned = routing.by_profile.get(profile.alias, ())
        try:
            result = _sync_single_profile(
                profile,
                assigned,
                days=effective_days,
                dry_run=dry_run,
                env=effective_env,
                token_cache_dir=effective_cache_dir,
                garmin_client_factory=garmin_client_factory,
                tolerance_seconds=tolerance_seconds,
                now_utc=now_utc,
            )
        except Exception as exc:
            logger.exception("Profile %r sync failed", profile.alias)
            result = ProfileSyncResult(
                alias=profile.alias,
                matched=len(assigned),
                error=_format_masked_error(exc),
            )
        profile_results.append(result)

    return SyncSummary(
        total_fetched=len(fetch_result.measurements),
        routed_total=routed_total,
        unmatched_count=len(routing.unmatched),
        ambiguous_count=len(routing.ambiguous),
        results=tuple(profile_results),
    )
