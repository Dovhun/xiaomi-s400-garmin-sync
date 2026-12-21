"""Xiaomi Home Cloud client for Xiaomi Body Composition Scale S400 (yunmai.scales.ms104)."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import requests

from s400_garmin_sync.config import SUPPORTED_XIAOMI_REGIONS, XiaomiConfig
from s400_garmin_sync.http_utils import (
    DEFAULT_HTTP_TIMEOUT,
    request_with_retry,
)
from s400_garmin_sync.models import (
    MuscleMassField,
    ScaleMeasurement,
    XiaomiMember,
    normalize_member_id,
)
from s400_garmin_sync.security import register_runtime_secret

logger = logging.getLogger(__name__)

XIAOMI_HOME_SID = "xiaomiio"
DEFAULT_SCALE_MODEL = "yunmai.scales.ms104"
XIAOMI_LOGIN_URL = f"https://account.xiaomi.com/pass/serviceLogin?_json=true&sid={XIAOMI_HOME_SID}"
LOGIN_RESPONSE_PREFIX = "&&&START&&&"
ALLOWED_XIAOMI_AUTH_DOMAINS: tuple[str, ...] = ("mi.com", "xiaomi.com")

RC4_DROP_BYTES = 1024
NONCE_RANDOM_BYTES = 8
PAGE_SIZE = 20
MAX_PAGINATION_PAGES = 100
CLOCK_SKEW_BUFFER_SECONDS = 300

USER_AGENT = (
    "Android-7.1.1-1.0.0-ONEPLUS A3010-136-1111111111111111 APP/xiaomi.smarthome APPV/62830"
)


class XiaomiAuthError(RuntimeError):
    """Raised when Xiaomi Home Cloud authentication fails."""


class XiaomiAPIError(RuntimeError):
    """Raised when a Xiaomi Home Cloud API request fails or returns an error code."""


@dataclass(frozen=True, slots=True)
class XiaomiFetchResult:
    """Result of fetching members and measurements from Xiaomi Home Cloud."""

    members: tuple[XiaomiMember, ...]
    measurements: tuple[ScaleMeasurement, ...]
    raw_items: tuple[dict[str, Any], ...]


def rc4_crypt(key: bytes, data: bytes, *, drop_bytes: int = RC4_DROP_BYTES) -> bytes:
    """Apply RC4 stream cipher with Xiaomi's standard 1024-byte keystream drop."""
    if not key:
        raise ValueError("RC4 key must not be empty")

    sbox = list(range(256))
    j = 0
    key_len = len(key)
    for i in range(256):
        j = (j + sbox[i] + key[i % key_len]) & 0xFF
        sbox[i], sbox[j] = sbox[j], sbox[i]

    i = 0
    j = 0
    for _ in range(drop_bytes):
        i = (i + 1) & 0xFF
        j = (j + sbox[i]) & 0xFF
        sbox[i], sbox[j] = sbox[j], sbox[i]

    output = bytearray(len(data))
    for idx, byte in enumerate(data):
        i = (i + 1) & 0xFF
        j = (j + sbox[i]) & 0xFF
        sbox[i], sbox[j] = sbox[j], sbox[i]
        keystream_byte = sbox[(sbox[i] + sbox[j]) & 0xFF]
        output[idx] = byte ^ keystream_byte
    return bytes(output)


def generate_nonce(now_ts: int | None = None) -> bytes:
    """Generate a 12-byte Xiaomi Cloud nonce (8 random bytes + uint32 minute timestamp)."""
    ts_minutes = (int(time.time()) if now_ts is None else now_ts) // 60
    return os.urandom(NONCE_RANDOM_BYTES) + struct.pack(">I", ts_minutes)


def generate_signed_nonce(ssecurity: bytes, nonce: bytes) -> bytes:
    """Compute SHA-256(ssecurity || nonce) used as RC4 key and signature salt."""
    return hashlib.sha256(ssecurity + nonce).digest()


def generate_signature(
    method: str,
    api_path: str,
    params: dict[str, str],
    signed_nonce: bytes,
) -> str:
    """Compute base64-encoded SHA-1 signature for a Xiaomi Cloud RC4 request."""
    parts = [method.upper(), api_path, f"data={params['data']}"]
    if "rc4_hash__" in params:
        parts.append(f"rc4_hash__={params['rc4_hash__']}")
    parts.append(base64.b64encode(signed_nonce).decode("ascii"))
    payload = "&".join(parts).encode("utf-8")
    return base64.b64encode(hashlib.sha1(payload).digest()).decode("ascii")


def build_client_sign(nonce: str | int, ssecurity_b64: str) -> str:
    """Compute Xiaomi serviceLogin clientSign = base64(sha1('nonce={nonce}&{ssecurity}'))."""
    raw = f"nonce={nonce}&{ssecurity_b64}".encode()
    return base64.b64encode(hashlib.sha1(raw).digest()).decode("ascii")


def validate_xiaomi_auth_location(location: str) -> None:
    """Ensure Xiaomi serviceLogin redirect URL uses HTTPS on an official Xiaomi domain."""
    parsed = urlsplit(location.strip())
    host = (parsed.hostname or "").lower()
    is_allowed_host = any(
        host == domain or host.endswith(f".{domain}") for domain in ALLOWED_XIAOMI_AUTH_DOMAINS
    )
    if parsed.scheme != "https" or not is_allowed_host:
        raise XiaomiAuthError(
            f"Refusing untrusted Xiaomi serviceLogin redirect URL "
            f"(scheme={parsed.scheme!r}, host={host!r})"
        )


def append_client_sign(location: str, nonce: str | int | None, ssecurity_b64: str) -> str:
    """Append clientSign query param to serviceLogin location URL if missing."""
    if nonce is None or not str(nonce).strip():
        return location
    split = urlsplit(location)
    query_pairs = parse_qsl(split.query, keep_blank_values=True)
    if any(key == "clientSign" for key, _ in query_pairs):
        return location
    client_sign = build_client_sign(nonce, ssecurity_b64)
    encoded_existing = urlencode(query_pairs)
    sign_part = f"clientSign={quote(client_sign, safe='')}"
    new_query = f"{encoded_existing}&{sign_part}" if encoded_existing else sign_part
    return urlunsplit((split.scheme, split.netloc, split.path, new_query, split.fragment))


def xiaomi_home_base_url(region: str) -> str:
    """Return the Xiaomi Home Cloud API base URL for the given validated region."""
    if not isinstance(region, str):
        raise XiaomiAPIError(f"Unsupported Xiaomi region type: {type(region).__name__}")
    normalized = region.strip().lower()
    if not normalized:
        normalized = "cn"
    if normalized not in SUPPORTED_XIAOMI_REGIONS:
        supported = ", ".join(sorted(SUPPORTED_XIAOMI_REGIONS))
        raise XiaomiAPIError(f"Unsupported Xiaomi region: {normalized!r}. Supported: {supported}")
    if normalized == "cn":
        return "https://api.io.mi.com/app"
    return f"https://{normalized}.api.io.mi.com/app"


MIN_HEURISTIC_COOKIE_SECRET_LEN = 8


def _should_mask_cookie(name: str, value: str) -> bool:
    """Return True if a Xiaomi session cookie value should be registered for log masking."""
    lower = name.strip().lower()
    if lower in ("servicetoken", "passtoken", "ssecurity") or lower.endswith(("_slh", "_ph")):
        return True
    if any(marker in lower for marker in ("token", "secret", "auth", "session")):
        return len(value.strip()) >= MIN_HEURISTIC_COOKIE_SECRET_LEN
    return False


def _parse_optional_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        try:
            val = float(cleaned)
        except ValueError:
            return None
    else:
        return None
    return val if math.isfinite(val) and val > 0 else None


def _parse_optional_int(raw: Any) -> int | None:
    val = _parse_optional_float(raw)
    if val is None:
        return None
    int_val = round(val)
    return int_val if int_val > 0 else None


def _select_muscle_mass(
    *,
    smm_kg: float | None,
    slm_kg: float | None,
    preferred: MuscleMassField,
) -> float | None:
    if preferred == "slm":
        return slm_kg if slm_kg is not None else smm_kg
    return smm_kg if smm_kg is not None else slm_kg


def _parse_timestamp_ms(raw: Any) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        numeric = int(str(raw).strip())
    except ValueError:
        return None
    if numeric <= 0:
        return None
    # Values >= 10^11 are milliseconds; smaller positive values are seconds.
    seconds = numeric / 1000.0 if numeric >= 100_000_000_000 else float(numeric)
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def parse_ms104_item(
    item: dict[str, Any],
    *,
    muscle_mass_field: MuscleMassField = "smm",
) -> ScaleMeasurement | None:
    """Parse one raw Xiaomi Cloud record for yunmai.scales.ms104 into ScaleMeasurement."""
    raw_data = item.get("data")
    if isinstance(raw_data, str):
        try:
            payload = json.loads(raw_data)
        except json.JSONDecodeError:
            logger.warning("Skipping Xiaomi scale item with invalid inner JSON payload")
            return None
    elif isinstance(raw_data, dict):
        payload = raw_data
    else:
        return None

    if not isinstance(payload, dict):
        return None

    from_source = item.get("fromSource")
    body_metrics: dict[str, Any] = payload
    if from_source == 3:
        raw_body_res = payload.get("bodyResData")
        if isinstance(raw_body_res, str) and raw_body_res.strip():
            try:
                parsed_body_res = json.loads(raw_body_res)
                if isinstance(parsed_body_res, dict):
                    body_metrics = parsed_body_res
            except json.JSONDecodeError:
                logger.warning("Failed to parse bodyResData JSON in fromSource=3 item")
        elif isinstance(raw_body_res, dict):
            body_metrics = raw_body_res

    weight_kg = _parse_optional_float(payload.get("weight"))
    if weight_kg is None:
        return None

    timestamp_utc = (
        _parse_timestamp_ms(payload.get("time"))
        if from_source == 3 and payload.get("time")
        else _parse_timestamp_ms(item.get("createTime"))
    )
    if timestamp_utc is None:
        timestamp_utc = _parse_timestamp_ms(item.get("createTime")) or _parse_timestamp_ms(
            payload.get("time")
        )
    if timestamp_utc is None:
        return None

    raw_user = payload.get("user")
    user_obj: dict[str, Any] = raw_user if isinstance(raw_user, dict) else {}
    member_id = normalize_member_id(item.get("accountId"))
    if member_id is None:
        member_id = normalize_member_id(user_obj.get("accountId"))
    if member_id is None:
        member_id = normalize_member_id(user_obj.get("uid"))

    raw_name = user_obj.get("name")
    member_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None

    slm_kg = _parse_optional_float(body_metrics.get("slm"))
    smm_kg = _parse_optional_float(body_metrics.get("smm"))
    muscle_mass_kg = _select_muscle_mass(
        smm_kg=smm_kg,
        slm_kg=slm_kg,
        preferred=muscle_mass_field,
    )

    bmi = _parse_optional_float(body_metrics.get("bmi"))
    if bmi is None:
        bmi = _parse_optional_float(payload.get("bmi"))

    heart_rate = _parse_optional_int(payload.get("heartRate"))
    if heart_rate is None:
        heart_rate = _parse_optional_int(body_metrics.get("heartRate"))

    return ScaleMeasurement(
        timestamp_utc=timestamp_utc,
        member_id=member_id,
        member_name=member_name,
        weight_kg=weight_kg,
        bmi=bmi,
        fat_pct=_parse_optional_float(body_metrics.get("bfp")),
        water_pct=_parse_optional_float(body_metrics.get("bwp")),
        muscle_mass_kg=muscle_mass_kg,
        bone_mass_kg=_parse_optional_float(body_metrics.get("bmc")),
        visceral_fat=_parse_optional_int(body_metrics.get("vfl")),
        metabolic_age=_parse_optional_int(body_metrics.get("ma")),
        physique_rating=_parse_optional_int(body_metrics.get("bt")),
        heart_rate=heart_rate,
        slm_kg=slm_kg,
        smm_kg=smm_kg,
    )


class XiaomiCloudClient:
    """In-memory Xiaomi Home Cloud client using passToken authentication."""

    def __init__(
        self,
        config: XiaomiConfig,
        *,
        model: str = DEFAULT_SCALE_MODEL,
        session: requests.Session | None = None,
        timeout: tuple[float, float] = DEFAULT_HTTP_TIMEOUT,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._base_url = xiaomi_home_base_url(config.region)
        self._model = model
        self._owns_session = session is None
        self._session = session if session is not None else requests.Session()
        self._timeout = timeout
        self._sleep_fn = sleep_fn

        self._ssecurity: bytes | None = None
        self._cookies_header: str | None = None
        self._authenticated_user_id: str = config.user_id

    def close(self) -> None:
        """Close the underlying HTTP session if created by this client."""
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> XiaomiCloudClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @property
    def is_authenticated(self) -> bool:
        """Return True when short-lived session credentials are loaded in memory."""
        return self._ssecurity is not None and bool(self._cookies_header)

    def authenticate(self) -> None:
        """Exchange XIAOMI_USER_ID + XIAOMI_PASS_TOKEN for in-memory session tokens."""
        register_runtime_secret(self._config.pass_token)

        login_headers = {
            "User-Agent": USER_AGENT,
            "Cookie": f"userId={self._config.user_id}; passToken={self._config.pass_token}",
        }
        response = request_with_retry(
            self._session,
            "GET",
            XIAOMI_LOGIN_URL,
            headers=login_headers,
            timeout=self._timeout,
            sleep_fn=self._sleep_fn,
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise XiaomiAuthError(f"Xiaomi serviceLogin failed with HTTP {response.status_code}")

        body_text = response.text
        if not body_text.startswith(LOGIN_RESPONSE_PREFIX):
            raise XiaomiAuthError("Unexpected Xiaomi serviceLogin response format")

        try:
            login_data = json.loads(body_text[len(LOGIN_RESPONSE_PREFIX) :])
        except json.JSONDecodeError as exc:
            raise XiaomiAuthError("Invalid JSON returned by Xiaomi serviceLogin") from exc
        if not isinstance(login_data, dict):
            raise XiaomiAuthError("Unexpected Xiaomi serviceLogin JSON format")

        ssecurity_b64 = login_data.get("ssecurity")
        location = login_data.get("location")
        if not isinstance(ssecurity_b64, str) or not ssecurity_b64 or not location:
            desc = login_data.get("desc") or login_data.get("description") or "invalid passToken"
            raise XiaomiAuthError(f"Xiaomi passToken authentication rejected: {desc}")

        register_runtime_secret(ssecurity_b64)
        returned_pass_token = login_data.get("passToken")
        if isinstance(returned_pass_token, str) and returned_pass_token:
            register_runtime_secret(returned_pass_token)

        try:
            ssecurity_bytes = base64.b64decode(ssecurity_b64)
        except Exception as exc:
            raise XiaomiAuthError("Invalid base64 ssecurity in serviceLogin response") from exc

        location_str = str(location)
        validate_xiaomi_auth_location(location_str)
        signed_location = append_client_sign(
            location_str,
            login_data.get("nonce"),
            ssecurity_b64,
        )

        token_response = request_with_retry(
            self._session,
            "GET",
            signed_location,
            headers={"User-Agent": USER_AGENT},
            timeout=self._timeout,
            sleep_fn=self._sleep_fn,
            allow_redirects=False,
        )
        if token_response.status_code not in (200, 302):
            raise XiaomiAuthError(
                f"Xiaomi serviceToken exchange failed with HTTP {token_response.status_code}"
            )

        cookies_map = self._extract_session_cookies(token_response)
        service_token = cookies_map.get("serviceToken")
        if not service_token:
            raise XiaomiAuthError("Xiaomi serviceToken cookie missing from login exchange")

        register_runtime_secret(service_token)
        for cookie_name, cookie_val in cookies_map.items():
            if cookie_name != "serviceToken" and _should_mask_cookie(cookie_name, cookie_val):
                register_runtime_secret(cookie_val)
        cookie_header = "; ".join(f"{k}={v}" for k, v in cookies_map.items())
        register_runtime_secret(cookie_header)

        self._ssecurity = ssecurity_bytes
        self._cookies_header = cookie_header
        if login_data.get("userId") is not None:
            self._authenticated_user_id = str(login_data["userId"])

        logger.info("Authenticated with Xiaomi Home Cloud (region=%s)", self._config.region)

    @staticmethod
    def _extract_session_cookies(response: requests.Response) -> dict[str, str]:
        cookies: dict[str, str] = {}
        for name, value in response.cookies.items():
            if value:
                cookies[name] = value

        raw_headers = getattr(response, "raw", None)
        getlist = getattr(getattr(raw_headers, "headers", None), "getlist", None)
        set_cookie_values: list[str] = []
        if callable(getlist):
            set_cookie_values.extend(getlist("Set-Cookie"))
        else:
            single = response.headers.get("Set-Cookie")
            if single:
                set_cookie_values.append(single)

        for header_val in set_cookie_values:
            first_pair = header_val.split(";", 1)[0].strip()
            if "=" in first_pair:
                key, val = first_pair.split("=", 1)
                key = key.strip()
                val = val.strip()
                if key and val:
                    cookies[key] = val

        return cookies

    def _cn_numeric_uid(self) -> int:
        """Return integer Xiaomi UID required by CN-region endpoints."""
        try:
            return int(self._authenticated_user_id)
        except ValueError as exc:
            raise XiaomiAPIError("Xiaomi CN region requires a numeric XIAOMI_USER_ID") from exc

    def _api_request(self, api_path: str, payload: dict[str, Any]) -> Any:
        """Send an RC4-encrypted, signed POST request to Xiaomi Home Cloud."""
        if not self.is_authenticated:
            self.authenticate()
        if self._ssecurity is None or not self._cookies_header:
            raise XiaomiAuthError("Xiaomi Cloud client is not authenticated")

        params_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)

        nonce = generate_nonce()
        signed_nonce = generate_signed_nonce(self._ssecurity, nonce)

        form_plain = {"data": params_json}
        form_plain["rc4_hash__"] = generate_signature("POST", api_path, form_plain, signed_nonce)

        encrypted_form: dict[str, str] = {}
        for key, value in form_plain.items():
            ciphertext = rc4_crypt(signed_nonce, value.encode("utf-8"))
            encrypted_form[key] = base64.b64encode(ciphertext).decode("ascii")

        encrypted_form["signature"] = generate_signature(
            "POST", api_path, encrypted_form, signed_nonce
        )
        encrypted_form["_nonce"] = base64.b64encode(nonce).decode("ascii")

        headers = {
            "User-Agent": USER_AGENT,
            "Cookie": self._cookies_header,
            "Content-Type": "application/x-www-form-urlencoded",
            "MIOT-REQUEST-MODEL": self._model,
            "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
            "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
        }

        response = request_with_retry(
            self._session,
            "POST",
            f"{self._base_url}{api_path}",
            data=encrypted_form,
            headers=headers,
            timeout=self._timeout,
            sleep_fn=self._sleep_fn,
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise XiaomiAPIError(f"Xiaomi API {api_path} returned HTTP {response.status_code}")

        try:
            ciphertext = base64.b64decode(response.content)
            plaintext = rc4_crypt(signed_nonce, ciphertext)
            decoded = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:
            raise XiaomiAPIError(f"Failed to decrypt/decode response from {api_path}") from exc

        if not isinstance(decoded, dict):
            raise XiaomiAPIError(
                f"Unexpected response payload format from {api_path} (expected JSON object)"
            )

        code = decoded.get("code")
        if code != 0:
            message = decoded.get("message", "unknown error")
            raise XiaomiAPIError(f"Xiaomi API {api_path} error (code={code}): {message}")

        return decoded.get("result")

    def _fetch_account_list_optional(self) -> list[XiaomiMember]:
        """Best-effort fetch of scale member profiles from Xiaomi Cloud."""
        is_cn = self._config.region == "cn"
        api_path = "/eco/scale/account/list" if is_cn else "/eco/common/scale/account/list"
        try:
            uid_value: int | str = self._cn_numeric_uid() if is_cn else self._authenticated_user_id
            payload: dict[str, Any] = {
                "model": self._model,
                "uid": uid_value,
                "did": 0,
            }
            result = self._api_request(api_path, payload)
        except Exception as exc:
            logger.debug("Optional scale account list endpoint unavailable (%s): %s", api_path, exc)
            return []

        if not isinstance(result, list):
            return []

        members: list[XiaomiMember] = []
        for entry in result:
            if not isinstance(entry, dict):
                continue
            member_id = normalize_member_id(entry.get("accountId"))
            raw_name = entry.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else ""
            if member_id is not None and name:
                members.append(XiaomiMember(member_id=member_id, name=name))
        return members

    def fetch_data(
        self,
        *,
        lookback_days: int | None = None,
        now_utc: datetime | None = None,
        include_account_list: bool = True,
    ) -> XiaomiFetchResult:
        """Fetch scale member profiles and measurements for the lookback window."""
        days = lookback_days if lookback_days is not None else self._config.lookback_days
        current_utc = now_utc if now_utc is not None else datetime.now(tz=UTC)
        cutoff_utc = current_utc - timedelta(days=days)
        end_time_ms = int(cutoff_utc.timestamp() * 1000)
        cursor_ms = int(
            (current_utc + timedelta(seconds=CLOCK_SKEW_BUFFER_SECONDS)).timestamp() * 1000
        )

        is_cn = self._config.region == "cn"
        api_path = "/eco/scale/getData" if is_cn else "/eco/common/scale/getUserDataByPage"

        raw_items: list[dict[str, Any]] = []
        measurements: list[ScaleMeasurement] = []
        seen_keys: set[tuple[int, str | None, float]] = set()

        for page in range(1, MAX_PAGINATION_PAGES + 1):
            if is_cn:
                payload: dict[str, Any] = {
                    "param": {"endTime": end_time_ms, "beginTime": cursor_ms},
                    "model": self._model,
                    "uid": self._cn_numeric_uid(),
                    "did": 0,
                }
            else:
                payload = {
                    "endTime": end_time_ms,
                    "beginTime": cursor_ms,
                    "model": self._model,
                    "uid": self._authenticated_user_id,
                    "did": 0,
                    "accountId": 0,
                }

            result = self._api_request(api_path, payload)
            if not isinstance(result, list) or not result:
                break

            page_items = [entry for entry in result if isinstance(entry, dict)]
            raw_items.extend(page_items)

            for entry in page_items:
                parsed = parse_ms104_item(
                    entry,
                    muscle_mass_field=self._config.muscle_mass_field,
                )
                if parsed is None:
                    continue
                if parsed.timestamp_utc < cutoff_utc:
                    continue
                dedup_key = (
                    int(parsed.timestamp_utc.timestamp()),
                    parsed.member_id,
                    round(parsed.weight_kg, 2),
                )
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                measurements.append(parsed)

            if len(page_items) < PAGE_SIZE:
                break

            raw_last_ts = page_items[-1].get("createTime")
            try:
                next_cursor_ms = int(raw_last_ts)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                logger.warning("Stopping pagination at page %d: invalid createTime cursor", page)
                break

            if next_cursor_ms >= cursor_ms:
                logger.warning(
                    "Stopping pagination at page %d: cursor did not decrease (%d >= %d)",
                    page,
                    next_cursor_ms,
                    cursor_ms,
                )
                break

            if next_cursor_ms <= end_time_ms:
                break

            cursor_ms = next_cursor_ms
        else:
            logger.warning(
                "Reached MAX_PAGINATION_PAGES (%d); truncating fetch", MAX_PAGINATION_PAGES
            )

        measurements.sort(key=lambda item: item.timestamp_utc)

        members_by_id: dict[str, XiaomiMember] = {}
        if include_account_list:
            for member in self._fetch_account_list_optional():
                members_by_id[member.member_id] = member

        for measurement in measurements:
            if measurement.member_id is None:
                continue
            existing = members_by_id.get(measurement.member_id)
            if existing is None or (not existing.name and measurement.member_name):
                members_by_id[measurement.member_id] = XiaomiMember(
                    member_id=measurement.member_id,
                    name=measurement.member_name or "",
                )

        ordered_members = tuple(
            sorted(members_by_id.values(), key=lambda m: (m.name.casefold(), m.member_id))
        )

        logger.info(
            "Fetched %d measurement(s) and %d member profile(s) from Xiaomi Cloud (last %d day(s))",
            len(measurements),
            len(ordered_members),
            days,
        )
        return XiaomiFetchResult(
            members=ordered_members,
            measurements=tuple(measurements),
            raw_items=tuple(raw_items),
        )
