"""Isolated per-profile Garmin Connect client built strictly on garth.Client()."""

from __future__ import annotations

import io
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from garth.http import Client as GarthClient

from s400_garmin_sync.http_utils import (
    call_with_retry,
    extract_http_status,
)
from s400_garmin_sync.security import (
    register_garth_client_secrets,
    register_runtime_secret,
)

logger = logging.getLogger(__name__)

GARMIN_HTTP_TIMEOUT_SECONDS = 30
GARMIN_RETRY_STATUS_FORCELIST: tuple[int, ...] = (500, 502, 503, 504)
DATE_BUFFER_DAYS = 1
HTTP_CONFLICT_STATUS = 409
FIT_UPLOAD_FILENAME = "weight.fit"


class GarminClientError(RuntimeError):
    """Raised when Garmin Connect session restoration or API interaction fails."""


class _NamedBytesIO(io.BytesIO):
    """In-memory byte stream carrying a filename for garth.Client.upload()."""

    def __init__(self, initial_bytes: bytes, filename: str = FIT_UPLOAD_FILENAME) -> None:
        super().__init__(initial_bytes)
        self.name = filename


def _normalize_garmin_timestamp(raw: Any) -> datetime | None:
    """Normalize Garmin timestampGMT (typically epoch ms) to a UTC datetime."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        numeric = float(raw)
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        try:
            numeric = float(cleaned)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
            except ValueError:
                return None
            return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    else:
        return None

    if numeric <= 0:
        return None
    # Garmin returns milliseconds since epoch (>= 10^11); handle seconds defensively.
    seconds = numeric / 1000.0 if numeric >= 100_000_000_000 else numeric
    return datetime.fromtimestamp(seconds, tz=UTC)


def extract_weight_timestamps(payload: Any) -> list[datetime]:
    """Extract normalized UTC timestamps from Garmin weight-service API payload."""
    if not isinstance(payload, dict):
        return []

    timestamps: list[datetime] = []
    seen_epoch_seconds: set[int] = set()

    def _collect_entry(entry: Any) -> None:
        if not isinstance(entry, dict):
            return
        raw_ts = (
            entry.get("timestampGMT")
            if entry.get("timestampGMT") is not None
            else entry.get("date")
        )
        dt = _normalize_garmin_timestamp(raw_ts)
        if dt is None:
            return
        key = round(dt.timestamp())
        if key not in seen_epoch_seconds:
            seen_epoch_seconds.add(key)
            timestamps.append(dt)

    summaries = payload.get("dailyWeightSummaries")
    if isinstance(summaries, list):
        for summary in summaries:
            if not isinstance(summary, dict):
                continue
            metrics = summary.get("allWeightMetrics")
            if isinstance(metrics, list):
                for metric in metrics:
                    _collect_entry(metric)
            latest = summary.get("latestWeight")
            if isinstance(latest, dict):
                _collect_entry(latest)

    date_weight_list = payload.get("dateWeightList")
    if isinstance(date_weight_list, list):
        for entry in date_weight_list:
            _collect_entry(entry)

    timestamps.sort()
    return timestamps


class GarminClient:
    """Isolated Garmin Connect client using a dedicated garth.Client() instance.

    Global garth.client is strictly never imported or touched so multiple user
    accounts remain completely isolated in memory.
    """

    def __init__(
        self,
        tokens_dump: str,
        *,
        alias: str = "unknown",
        garth_client: GarthClient | None = None,
        timeout_seconds: int = GARMIN_HTTP_TIMEOUT_SECONDS,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not tokens_dump or not tokens_dump.strip():
            raise GarminClientError(f"Garmin token string is empty for profile {alias!r}")

        self._alias = alias
        self._sleep_fn = sleep_fn

        register_runtime_secret(tokens_dump)

        if garth_client is not None:
            client = garth_client
        else:
            client = GarthClient()
            client.configure(
                timeout=timeout_seconds,
                retries=0,
                status_forcelist=GARMIN_RETRY_STATUS_FORCELIST,
                telemetry_enabled=False,
            )

        try:
            client.loads(tokens_dump)
        except Exception as exc:
            raise GarminClientError(
                f"Failed to restore Garmin session in memory for profile {alias!r}"
            ) from exc

        register_garth_client_secrets(client)
        self._client = client

    @property
    def client(self) -> GarthClient:
        """Return the isolated garth.Client instance for this profile."""
        return self._client

    def get_existing_weight_timestamps(
        self,
        days: int,
        *,
        now_utc: datetime | None = None,
    ) -> list[datetime]:
        """Fetch existing Garmin Connect weight timestamps over the last N days (±1 day buffer)."""
        if days < 1:
            raise ValueError(f"days must be >= 1, got {days}")

        current = now_utc if now_utc is not None else datetime.now(tz=UTC)
        start_date = (current - timedelta(days=days + DATE_BUFFER_DAYS)).date()
        end_date = (current + timedelta(days=DATE_BUFFER_DAYS)).date()

        path = f"/weight-service/weight/range/{start_date.isoformat()}/{end_date.isoformat()}"

        payload = call_with_retry(
            lambda: self._client.connectapi(path, params={"includeAll": "true"}),
            operation_name=f"garmin.get_existing_weights[{self._alias}]",
            sleep_fn=self._sleep_fn,
        )
        timestamps = extract_weight_timestamps(payload)
        logger.info(
            "Fetched %d existing Garmin weight timestamp(s) for profile %r (%s..%s)",
            len(timestamps),
            self._alias,
            start_date.isoformat(),
            end_date.isoformat(),
        )
        return timestamps

    def upload_fit(self, fit_bytes: bytes) -> bool:
        """Upload an in-memory .fit payload to Garmin Connect.

        Returns True when newly uploaded, or False when Garmin reports HTTP 409 Conflict
        (already exists). Never retries 401/403/409/429.
        """
        if not fit_bytes:
            raise ValueError("fit_bytes must not be empty")

        def _do_upload() -> Any:
            stream = _NamedBytesIO(fit_bytes, filename=FIT_UPLOAD_FILENAME)
            return self._client.upload(stream)

        try:
            call_with_retry(
                _do_upload,
                operation_name=f"garmin.upload_fit[{self._alias}]",
                sleep_fn=self._sleep_fn,
            )
            return True
        except Exception as exc:
            status_code = extract_http_status(exc)
            if status_code == HTTP_CONFLICT_STATUS:
                logger.warning(
                    "Garmin Connect reported HTTP 409 Conflict for profile %r; "
                    "treating measurement as already uploaded",
                    self._alias,
                )
                return False
            raise
