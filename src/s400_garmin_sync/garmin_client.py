"""Isolated per-profile pure-Python Garmin Connect client (requests + requests-oauthlib)."""

from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from s400_garmin_sync.garmin_auth import (
    GARMIN_TOKEN_CACHE_ENV,
    GARMIN_USER_AGENT,
    TOKEN_REFRESH_MARGIN_SECONDS,
    GarminAuthError,
    dumps_garmin_tokens,
    exchange_oauth1_for_oauth2,
    load_cached_oauth2_token,
    loads_garmin_tokens,
    needs_oauth2_refresh,
    resolve_token_cache_path,
    save_cached_tokens_atomic,
    validate_garmin_domain,
)
from s400_garmin_sync.http_utils import (
    call_with_retry,
    extract_http_status,
)
from s400_garmin_sync.security import (
    register_garmin_client_secrets,
    register_runtime_secret,
)

logger = logging.getLogger(__name__)

GARMIN_HTTP_TIMEOUT_SECONDS = 30
DATE_BUFFER_DAYS = 1
HTTP_UNAUTHORIZED_STATUS = 401
HTTP_CONFLICT_STATUS = 409
FIT_UPLOAD_FILENAME = "weight.fit"

_UNSET: Any = object()


class GarminClientError(RuntimeError):
    """Raised when Garmin Connect session restoration or API interaction fails."""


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

    if not math.isfinite(numeric) or numeric <= 0:
        return None
    # Garmin returns milliseconds since epoch (>= 10^11); handle seconds defensively.
    seconds = numeric / 1000.0 if numeric >= 100_000_000_000 else numeric
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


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
    """Isolated Garmin Connect client backed by a dedicated requests.Session.

    Each profile holds its own OAuth1/OAuth2 token dicts and HTTP session in memory,
    with optional disk caching of refreshed OAuth2 tokens via GARMIN_TOKEN_CACHE_DIR.
    """

    def __init__(
        self,
        tokens_dump: str,
        *,
        alias: str = "unknown",
        session: requests.Session | None = None,
        token_cache_dir: str | Path | None = _UNSET,
        timeout_seconds: int = GARMIN_HTTP_TIMEOUT_SECONDS,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        if not tokens_dump or not tokens_dump.strip():
            raise GarminClientError(f"Garmin token string is empty for profile {alias!r}")

        self._alias = alias
        self._timeout_seconds = timeout_seconds
        self._sleep_fn = sleep_fn
        self._time_fn = time_fn
        self._owns_session = session is None
        self._session = session if session is not None else requests.Session()

        register_runtime_secret(tokens_dump)

        try:
            oauth1_token, oauth2_token = loads_garmin_tokens(tokens_dump)
        except GarminAuthError as exc:
            self.close()
            raise GarminClientError(
                f"Failed to restore Garmin session in memory for profile {alias!r}"
            ) from exc

        self.oauth1_token: dict[str, Any] = oauth1_token
        self.oauth2_token: dict[str, Any] = oauth2_token
        register_garmin_client_secrets(self)

        self._cache_path: Path | None = self._resolve_cache_path(token_cache_dir)
        self._load_fresher_cached_oauth2()

    def close(self) -> None:
        """Close the underlying HTTP session if created by this client."""
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> GarminClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _resolve_cache_path(self, token_cache_dir: str | Path | None) -> Path | None:
        if token_cache_dir is _UNSET:
            raw_dir = os.environ.get(GARMIN_TOKEN_CACHE_ENV, "").strip()
            if not raw_dir:
                return None
            return resolve_token_cache_path(raw_dir, self._alias)
        if token_cache_dir is None:
            return None
        dir_str = str(token_cache_dir).strip()
        if not dir_str:
            return None
        return resolve_token_cache_path(dir_str, self._alias)

    def _load_fresher_cached_oauth2(self) -> None:
        if self._cache_path is None:
            return
        cached_oauth2 = load_cached_oauth2_token(
            self._cache_path,
            expected_oauth1_token=self.oauth1_token["oauth_token"],
            current_oauth2_token=self.oauth2_token,
        )
        if cached_oauth2 is not None:
            self.oauth2_token = cached_oauth2
            register_garmin_client_secrets(self)
            logger.info(
                "Loaded fresher cached Garmin OAuth2 token for profile %r",
                self._alias,
            )

    def _persist_token_cache(self) -> None:
        if self._cache_path is None:
            return
        try:
            save_cached_tokens_atomic(self._cache_path, self.oauth1_token, self.oauth2_token)
            logger.debug(
                "Persisted refreshed Garmin OAuth2 token cache for profile %r",
                self._alias,
            )
        except OSError as exc:
            logger.warning(
                "Failed to persist Garmin token cache for profile %r: %s",
                self._alias,
                exc,
            )

    @property
    def domain(self) -> str:
        """Return the validated Garmin domain for this account (e.g. 'garmin.com')."""
        return validate_garmin_domain(self.oauth1_token.get("domain"))

    @property
    def session(self) -> requests.Session:
        """Return the isolated requests.Session instance for this profile."""
        return self._session

    def dumps(self) -> str:
        """Serialize current OAuth1/OAuth2 tokens as a base64-encoded JSON pair."""
        return dumps_garmin_tokens(self.oauth1_token, self.oauth2_token)

    def _refresh_oauth2_token(self) -> None:
        new_oauth2 = call_with_retry(
            lambda: exchange_oauth1_for_oauth2(
                self.oauth1_token,
                session=self._session,
                timeout=self._timeout_seconds,
                time_fn=self._time_fn,
            ),
            operation_name=f"garmin.refresh_oauth2[{self._alias}]",
            sleep_fn=self._sleep_fn,
        )
        self.oauth2_token = new_oauth2
        register_garmin_client_secrets(self)
        self._persist_token_cache()
        logger.info("Refreshed Garmin OAuth2 token for profile %r", self._alias)

    def _build_api_headers(self, extra_headers: dict[str, str] | None = None) -> dict[str, str]:
        access_token = self.oauth2_token.get("access_token")
        if not isinstance(access_token, str) or not access_token.strip():
            raise GarminClientError(f"Missing Garmin access_token for profile {self._alias!r}")
        headers: dict[str, str] = {
            "Authorization": f"Bearer {access_token}",
            "User-Agent": GARMIN_USER_AGENT,
        }
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def _request_api(
        self,
        method: str,
        path: str,
        *,
        operation_name: str,
        params: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> requests.Response:
        if needs_oauth2_refresh(
            self.oauth2_token,
            now=self._time_fn(),
            margin_seconds=TOKEN_REFRESH_MARGIN_SECONDS,
        ):
            self._refresh_oauth2_token()

        url = f"https://connectapi.{self.domain}{path}"

        def _execute_with_retry() -> requests.Response:
            def _send_once() -> requests.Response:
                headers = self._build_api_headers(extra_headers)
                response = self._session.request(
                    method,
                    url,
                    params=params,
                    files=files,
                    headers=headers,
                    timeout=self._timeout_seconds,
                    allow_redirects=False,
                )
                response.raise_for_status()
                if 300 <= response.status_code < 400:
                    raise GarminClientError(
                        f"Unexpected HTTP {response.status_code} redirect from Garmin API ({path})"
                    )
                return response

            return call_with_retry(
                _send_once,
                operation_name=operation_name,
                sleep_fn=self._sleep_fn,
            )

        try:
            return _execute_with_retry()
        except Exception as exc:
            if extract_http_status(exc) != HTTP_UNAUTHORIZED_STATUS:
                raise
            logger.info(
                "Garmin API returned HTTP 401 for profile %r; refreshing OAuth2 token once",
                self._alias,
            )
            self._refresh_oauth2_token()
            return _execute_with_retry()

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
        response = self._request_api(
            "GET",
            path,
            operation_name=f"garmin.get_existing_weights[{self._alias}]",
            params={"includeAll": "true"},
            extra_headers={"Accept": "application/json"},
        )
        payload = response.json()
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
        (already exists). Never retries 401/403/409/429 (except one token refresh on 401).
        """
        if not fit_bytes:
            raise ValueError("fit_bytes must not be empty")

        try:
            self._request_api(
                "POST",
                "/upload-service/upload/.fit",
                operation_name=f"garmin.upload_fit[{self._alias}]",
                files={"file": (FIT_UPLOAD_FILENAME, fit_bytes, "application/octet-stream")},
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
