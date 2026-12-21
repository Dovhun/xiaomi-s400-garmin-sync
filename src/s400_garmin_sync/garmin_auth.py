"""Pure-Python Garmin Connect OAuth1/OAuth2 auth, token serialization, and caching."""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import requests
from requests_oauthlib import OAuth1

from s400_garmin_sync.http_utils import call_with_retry
from s400_garmin_sync.security import register_runtime_secret

logger = logging.getLogger(__name__)

DEFAULT_GARMIN_DOMAIN = "garmin.com"
SUPPORTED_GARMIN_DOMAINS: frozenset[str] = frozenset({"garmin.com", "garmin.cn"})
GARMIN_USER_AGENT = "com.garmin.android.apps.connectmobile"
GARMIN_SSO_EMBED_URL = "https://sso.garmin.com/sso/embed"
OAUTH_CONSUMER_URL = "https://thegarth.s3.amazonaws.com/oauth_consumer.json"
OAUTH_CONSUMER_MAX_BYTES = 16 * 1024
OAUTH_CONSUMER_MIN_LEN = 16
OAUTH_CONSUMER_ENV_MIN_LEN = 4
OAUTH_CONSUMER_MAX_LEN = 128
GARMIN_OAUTH_CONSUMER_KEY_ENV = "GARMIN_OAUTH_CONSUMER_KEY"
GARMIN_OAUTH_CONSUMER_SECRET_ENV = "GARMIN_OAUTH_CONSUMER_SECRET"
TOKEN_REFRESH_MARGIN_SECONDS = 60
GARMIN_TOKEN_CACHE_ENV = "GARMIN_TOKEN_CACHE_DIR"
TOKEN_CACHE_SCHEMA_VERSION = 2
MAX_TOKEN_CACHE_FILE_BYTES = 65_536
MAX_TOKEN_CACHE_ALIAS_LEN = 64

_SAFE_ALIAS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_OAUTH_CONSUMER_VALUE_RE = re.compile(r"^[A-Za-z0-9._~+/=-]+$")
_CONSUMER_CACHE_LOCK = threading.Lock()
_CACHED_OAUTH_CONSUMER: tuple[str, str] | None = None

OAUTH1_TOKEN_FIELDS: tuple[str, ...] = (
    "oauth_token",
    "oauth_token_secret",
    "mfa_token",
    "mfa_expiration_timestamp",
    "domain",
)

OAUTH2_TOKEN_FIELDS: tuple[str, ...] = (
    "scope",
    "jti",
    "token_type",
    "access_token",
    "refresh_token",
    "expires_in",
    "expires_at",
    "refresh_token_expires_in",
    "refresh_token_expires_at",
)


class GarminAuthError(RuntimeError):
    """Raised when Garmin OAuth consumer loading, token parsing, or exchange fails."""


def validate_garmin_domain(domain: str | None) -> str:
    """Validate and normalize a Garmin Connect domain against the supported allowlist."""
    if domain is None:
        return DEFAULT_GARMIN_DOMAIN
    if not isinstance(domain, str):
        raise GarminAuthError(f"Unsupported Garmin domain type: {type(domain).__name__}")
    normalized = domain.strip().lower()
    if not normalized:
        return DEFAULT_GARMIN_DOMAIN
    if normalized not in SUPPORTED_GARMIN_DOMAINS:
        supported = ", ".join(sorted(SUPPORTED_GARMIN_DOMAINS))
        raise GarminAuthError(f"Unsupported Garmin domain: {normalized!r}. Supported: {supported}")
    return normalized


def garmin_sso_embed_url(domain: str = DEFAULT_GARMIN_DOMAIN) -> str:
    """Return the Garmin SSO embed login-url for the validated Garmin domain."""
    clean_domain = validate_garmin_domain(domain)
    return f"https://sso.{clean_domain}/sso/embed"


def clear_oauth_consumer_cache() -> None:
    """Clear the in-process cached OAuth1 consumer key/secret (primarily for tests)."""
    global _CACHED_OAUTH_CONSUMER
    with _CONSUMER_CACHE_LOCK:
        _CACHED_OAUTH_CONSUMER = None


def _read_bounded_response_bytes(response: requests.Response, *, max_bytes: int) -> bytes:
    """Read an HTTP response body up to max_bytes, aborting early if exceeded."""
    content_length = response.headers.get("Content-Length")
    if content_length is not None:
        try:
            declared_size = int(content_length.strip())
        except ValueError:
            declared_size = -1
        if declared_size > max_bytes:
            raise GarminAuthError(
                f"OAuth consumer response exceeds maximum allowed size ({max_bytes} bytes)"
            )

    if getattr(response, "raw", None) is not None or getattr(response, "_content_consumed", False):
        chunks = bytearray()
        for chunk in response.iter_content(chunk_size=4096):
            if not chunk:
                continue
            chunks.extend(chunk)
            if len(chunks) > max_bytes:
                raise GarminAuthError(
                    f"OAuth consumer response exceeds maximum allowed size ({max_bytes} bytes)"
                )
        return bytes(chunks)

    data = response.content
    if len(data) > max_bytes:
        raise GarminAuthError(
            f"OAuth consumer response exceeds maximum allowed size ({max_bytes} bytes)"
        )
    return data


def _validate_oauth_consumer_field(value: Any, *, field_name: str, min_len: int) -> str:
    """Validate an OAuth consumer key/secret string for length, charset, and no whitespace."""
    if not isinstance(value, str) or not value:
        raise GarminAuthError(f"OAuth consumer payload missing {field_name}")
    if any(ch.isspace() for ch in value):
        raise GarminAuthError(f"OAuth consumer {field_name} must not contain whitespace")
    if not (min_len <= len(value) <= OAUTH_CONSUMER_MAX_LEN):
        raise GarminAuthError(
            f"OAuth consumer {field_name} length out of allowed range "
            f"({min_len}..{OAUTH_CONSUMER_MAX_LEN})"
        )
    if not _OAUTH_CONSUMER_VALUE_RE.fullmatch(value):
        raise GarminAuthError(f"OAuth consumer {field_name} contains disallowed characters")
    return value


def get_oauth_consumer(
    *,
    session: requests.Session | None = None,
    timeout: int | float | tuple[float, float] = 30,
) -> tuple[str, str]:
    """Load and cache the Garmin OAuth1 consumer key/secret for the current process.

    If GARMIN_OAUTH_CONSUMER_KEY and GARMIN_OAUTH_CONSUMER_SECRET are set in the
    environment, they take precedence over fetching OAUTH_CONSUMER_URL.
    """
    global _CACHED_OAUTH_CONSUMER

    with _CONSUMER_CACHE_LOCK:
        if _CACHED_OAUTH_CONSUMER is not None:
            return _CACHED_OAUTH_CONSUMER

    env_key = os.environ.get(GARMIN_OAUTH_CONSUMER_KEY_ENV, "").strip()
    env_secret = os.environ.get(GARMIN_OAUTH_CONSUMER_SECRET_ENV, "").strip()
    if env_key or env_secret:
        if not env_key or not env_secret:
            raise GarminAuthError(
                f"Both {GARMIN_OAUTH_CONSUMER_KEY_ENV} and {GARMIN_OAUTH_CONSUMER_SECRET_ENV} "
                "must be set together"
            )
        validated_key = _validate_oauth_consumer_field(
            env_key,
            field_name="consumer_key",
            min_len=OAUTH_CONSUMER_ENV_MIN_LEN,
        )
        validated_secret = _validate_oauth_consumer_field(
            env_secret,
            field_name="consumer_secret",
            min_len=OAUTH_CONSUMER_ENV_MIN_LEN,
        )
        pair = (validated_key, validated_secret)
        register_runtime_secret(pair[1], emit_ci_mask=True)
        with _CONSUMER_CACHE_LOCK:
            _CACHED_OAUTH_CONSUMER = pair
        return pair

    def _fetch_consumer() -> dict[str, Any]:
        with contextlib.ExitStack() as stack:
            http = session if session is not None else stack.enter_context(requests.Session())
            response = http.get(
                OAUTH_CONSUMER_URL,
                timeout=timeout,
                allow_redirects=False,
                stream=True,
            )
            try:
                response.raise_for_status()
                if response.status_code != 200:
                    raise GarminAuthError(
                        f"Unexpected HTTP {response.status_code} response fetching OAuth consumer"
                    )
                raw_bytes = _read_bounded_response_bytes(
                    response, max_bytes=OAUTH_CONSUMER_MAX_BYTES
                )
            finally:
                if getattr(response, "raw", None) is not None:
                    response.close()
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GarminAuthError("Invalid UTF-8 JSON in OAuth consumer payload") from exc
        if not isinstance(payload, dict):
            raise GarminAuthError("Unexpected OAuth consumer payload format (expected JSON object)")
        return payload

    payload = call_with_retry(_fetch_consumer, operation_name="garmin.get_oauth_consumer")

    consumer_key = _validate_oauth_consumer_field(
        payload.get("consumer_key"),
        field_name="consumer_key",
        min_len=OAUTH_CONSUMER_MIN_LEN,
    )
    consumer_secret = _validate_oauth_consumer_field(
        payload.get("consumer_secret"),
        field_name="consumer_secret",
        min_len=OAUTH_CONSUMER_MIN_LEN,
    )

    pair = (consumer_key, consumer_secret)
    register_runtime_secret(pair[1], emit_ci_mask=True)
    with _CONSUMER_CACHE_LOCK:
        _CACHED_OAUTH_CONSUMER = pair
    return pair


def _normalize_oauth1_token(
    raw: dict[str, Any], *, default_domain: str | None = None
) -> dict[str, Any]:
    oauth_token = raw.get("oauth_token")
    oauth_token_secret = raw.get("oauth_token_secret")
    if not isinstance(oauth_token, str) or not oauth_token.strip():
        raise GarminAuthError("OAuth1 token is missing non-empty 'oauth_token'")
    if not isinstance(oauth_token_secret, str) or not oauth_token_secret.strip():
        raise GarminAuthError("OAuth1 token is missing non-empty 'oauth_token_secret'")

    raw_domain = raw.get("domain")
    fallback_domain = validate_garmin_domain(default_domain)
    domain = (
        validate_garmin_domain(raw_domain)
        if raw_domain is not None and (not isinstance(raw_domain, str) or raw_domain.strip())
        else fallback_domain
    )

    normalized: dict[str, Any] = {field: raw.get(field) for field in OAUTH1_TOKEN_FIELDS}
    normalized["oauth_token"] = oauth_token.strip()
    normalized["oauth_token_secret"] = oauth_token_secret.strip()
    normalized["domain"] = domain
    for key, value in raw.items():
        if key not in normalized:
            normalized[key] = value
    return normalized


def _parse_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_oauth2_token(raw: dict[str, Any]) -> dict[str, Any]:
    raw_token_type = raw.get("token_type")
    token_type = (
        raw_token_type.strip()
        if isinstance(raw_token_type, str) and raw_token_type.strip()
        else "bearer"
    )
    normalized: dict[str, Any] = {field: raw.get(field) for field in OAUTH2_TOKEN_FIELDS}
    normalized["token_type"] = token_type
    for int_field in (
        "expires_in",
        "expires_at",
        "refresh_token_expires_in",
        "refresh_token_expires_at",
    ):
        normalized[int_field] = _parse_optional_int(raw.get(int_field))
    for key, value in raw.items():
        if key not in normalized:
            normalized[key] = value
    return normalized


def _build_oauth2_token_from_response(
    payload: Any,
    *,
    time_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise GarminAuthError("Unexpected OAuth2 exchange payload format (expected JSON object)")

    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise GarminAuthError("OAuth2 exchange response missing non-empty 'access_token'")

    now = int(time_fn())
    expires_in = _parse_optional_int(payload.get("expires_in"))
    if expires_in is None:
        raise GarminAuthError("OAuth2 exchange response missing valid 'expires_in'")

    refresh_expires_in = _parse_optional_int(payload.get("refresh_token_expires_in"))
    raw: dict[str, Any] = dict(payload)
    raw["access_token"] = access_token.strip()
    raw["expires_in"] = expires_in
    raw["expires_at"] = now + expires_in
    raw["refresh_token_expires_in"] = refresh_expires_in
    raw["refresh_token_expires_at"] = (
        now + refresh_expires_in if refresh_expires_in is not None else None
    )
    return _normalize_oauth2_token(raw)


def dumps_garmin_tokens(oauth1_token: dict[str, Any], oauth2_token: dict[str, Any]) -> str:
    """Serialize [oauth1, oauth2] tokens as a base64-encoded JSON array (garth-compatible)."""
    normalized_oauth1 = _normalize_oauth1_token(oauth1_token)
    normalized_oauth2 = _normalize_oauth2_token(oauth2_token)
    raw_json = json.dumps([normalized_oauth1, normalized_oauth2], separators=(",", ":"))
    return base64.b64encode(raw_json.encode("utf-8")).decode("ascii")


def loads_garmin_tokens(tokens_dump: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Decode a base64-encoded JSON array [oauth1, oauth2] into normalized token dicts."""
    cleaned = tokens_dump.strip()
    if not cleaned:
        raise GarminAuthError("Garmin token string is empty")

    try:
        decoded_bytes = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise GarminAuthError("Garmin token string is not valid base64") from exc

    try:
        payload = json.loads(decoded_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GarminAuthError("Garmin token string does not contain valid UTF-8 JSON") from exc

    if (
        not isinstance(payload, list)
        or len(payload) != 2
        or not isinstance(payload[0], dict)
        or not isinstance(payload[1], dict)
    ):
        raise GarminAuthError("Garmin token payload must be a JSON array of [oauth1, oauth2] dicts")

    oauth1 = _normalize_oauth1_token(payload[0])
    oauth2 = _normalize_oauth2_token(payload[1])
    return oauth1, oauth2


def get_oauth1_token_from_ticket(
    ticket: str,
    *,
    domain: str = DEFAULT_GARMIN_DOMAIN,
    login_url: str | None = None,
    session: requests.Session | None = None,
    timeout: int | float | tuple[float, float] = 30,
) -> dict[str, Any]:
    """Exchange a one-time Garmin SSO ST-... ticket for an OAuth1 token via preauthorized."""
    clean_ticket = ticket.strip()
    if not clean_ticket:
        raise GarminAuthError("Garmin SSO ticket must not be empty")
    clean_domain = validate_garmin_domain(domain)
    clean_login_url = (login_url or "").strip() or garmin_sso_embed_url(clean_domain)

    with contextlib.ExitStack() as stack:
        http = session if session is not None else stack.enter_context(requests.Session())
        consumer_key, consumer_secret = get_oauth_consumer(session=http, timeout=timeout)
        auth = OAuth1(consumer_key, consumer_secret)
        url = f"https://connectapi.{clean_domain}/oauth-service/oauth/preauthorized"
        params = {
            "ticket": clean_ticket,
            "login-url": clean_login_url,
            "accepts-mfa-tokens": "true",
        }
        headers = {"User-Agent": GARMIN_USER_AGENT}

        response = http.get(
            url,
            params=params,
            headers=headers,
            auth=auth,
            timeout=timeout,
            allow_redirects=False,
        )
        response.raise_for_status()
        if 300 <= response.status_code < 400:
            raise GarminAuthError(
                f"Unexpected HTTP {response.status_code} redirect from Garmin preauthorized"
            )

    parsed = parse_qs(response.text, keep_blank_values=False)
    oauth_token = parsed.get("oauth_token", [""])[0]
    oauth_token_secret = parsed.get("oauth_token_secret", [""])[0]
    mfa_token = parsed.get("mfa_token", [None])[0]
    mfa_expiration_timestamp = parsed.get("mfa_expiration_timestamp", [None])[0]

    return _normalize_oauth1_token(
        {
            "oauth_token": oauth_token,
            "oauth_token_secret": oauth_token_secret,
            "mfa_token": mfa_token,
            "mfa_expiration_timestamp": mfa_expiration_timestamp,
            "domain": clean_domain,
        },
        default_domain=clean_domain,
    )


def exchange_oauth1_for_oauth2(
    oauth1_token: dict[str, Any],
    *,
    session: requests.Session | None = None,
    timeout: int | float | tuple[float, float] = 30,
    time_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Exchange a long-lived OAuth1 token for a fresh OAuth2 access token."""
    normalized_oauth1 = _normalize_oauth1_token(oauth1_token)
    domain = normalized_oauth1["domain"]

    with contextlib.ExitStack() as stack:
        http = session if session is not None else stack.enter_context(requests.Session())
        consumer_key, consumer_secret = get_oauth_consumer(session=http, timeout=timeout)

        auth = OAuth1(
            consumer_key,
            consumer_secret,
            resource_owner_key=normalized_oauth1["oauth_token"],
            resource_owner_secret=normalized_oauth1["oauth_token_secret"],
        )
        url = f"https://connectapi.{domain}/oauth-service/oauth/exchange/user/2.0"
        headers = {
            "User-Agent": GARMIN_USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        mfa_token = normalized_oauth1.get("mfa_token")
        data = (
            {"mfa_token": mfa_token} if isinstance(mfa_token, str) and mfa_token.strip() else None
        )

        response = http.post(
            url,
            data=data,
            headers=headers,
            auth=auth,
            timeout=timeout,
            allow_redirects=False,
        )
        response.raise_for_status()
        if 300 <= response.status_code < 400:
            raise GarminAuthError(
                f"Unexpected HTTP {response.status_code} redirect from Garmin OAuth2 exchange"
            )
        payload = response.json()

    return _build_oauth2_token_from_response(payload, time_fn=time_fn)


def complete_ticket_exchange(
    ticket: str,
    *,
    domain: str = DEFAULT_GARMIN_DOMAIN,
    login_url: str | None = None,
    session: requests.Session | None = None,
    timeout: int | float | tuple[float, float] = 30,
    time_fn: Callable[[], float] = time.time,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run full browser ticket -> OAuth1 -> OAuth2 exchange."""
    with contextlib.ExitStack() as stack:
        http = session if session is not None else stack.enter_context(requests.Session())
        oauth1 = get_oauth1_token_from_ticket(
            ticket,
            domain=domain,
            login_url=login_url,
            session=http,
            timeout=timeout,
        )
        oauth2 = exchange_oauth1_for_oauth2(oauth1, session=http, timeout=timeout, time_fn=time_fn)
    return oauth1, oauth2


def needs_oauth2_refresh(
    oauth2_token: dict[str, Any] | None,
    *,
    now: float | None = None,
    margin_seconds: int = TOKEN_REFRESH_MARGIN_SECONDS,
) -> bool:
    """Return True if the OAuth2 access token is missing or expires within margin_seconds."""
    if not isinstance(oauth2_token, dict):
        return True
    access_token = oauth2_token.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        return True
    expires_at = _parse_optional_int(oauth2_token.get("expires_at"))
    if expires_at is None:
        return True
    current_time = time.time() if now is None else now
    return (expires_at - current_time) < margin_seconds


def resolve_token_cache_path(cache_dir: str | Path, alias: str) -> Path:
    """Return a safe, collision-free <cache_dir>/<alias>-<hash>.json cache path."""
    base_dir = Path(cache_dir).expanduser().resolve()
    alias_hash = hashlib.sha256(alias.encode("utf-8")).hexdigest()[:8]
    sanitized = (
        _SAFE_ALIAS_RE.sub("_", alias.strip()).strip("._-")[:MAX_TOKEN_CACHE_ALIAS_LEN].strip("._-")
    )
    filename = f"{sanitized}-{alias_hash}.json" if sanitized else f"{alias_hash}.json"
    if "/" in filename or "\\" in filename or filename in (".", ".."):
        raise GarminAuthError(f"Refusing unsafe token cache path for alias {alias!r}")
    candidate = base_dir / filename
    if candidate.parent != base_dir or not candidate.is_relative_to(base_dir):
        raise GarminAuthError(f"Refusing unsafe token cache path for alias {alias!r}")
    return candidate


def _hash_oauth1_token(oauth_token: str) -> str:
    return hashlib.sha256(oauth_token.encode("utf-8")).hexdigest()


def _extract_expires_at(oauth2_token: dict[str, Any] | None) -> float:
    if not isinstance(oauth2_token, dict):
        return 0.0
    parsed = _parse_optional_int(oauth2_token.get("expires_at"))
    return float(parsed) if parsed is not None else 0.0


def load_cached_oauth2_token(
    cache_path: Path,
    *,
    expected_oauth1_token: str,
    current_oauth2_token: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Load a newer cached oauth2 token if cache belongs to the same OAuth1 token."""
    try:
        st = os.lstat(cache_path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("Ignoring unreadable Garmin token cache file %s: %s", cache_path, exc)
        return None

    if stat.S_ISLNK(st.st_mode):
        logger.warning("Ignoring symlink Garmin token cache file %s", cache_path)
        return None
    if not stat.S_ISREG(st.st_mode):
        logger.warning("Ignoring non-regular Garmin token cache path %s", cache_path)
        return None
    if st.st_size > MAX_TOKEN_CACHE_FILE_BYTES:
        logger.warning(
            "Ignoring oversized Garmin token cache file %s (%d bytes > %d)",
            cache_path,
            st.st_size,
            MAX_TOKEN_CACHE_FILE_BYTES,
        )
        return None
    if os.name == "posix" and (st.st_mode & 0o077) != 0:
        logger.warning(
            "Garmin token cache file %s has overly permissive mode %04o; expected 0600",
            cache_path,
            stat.S_IMODE(st.st_mode),
        )

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(cache_path, open_flags)
        fd_owned = True
        try:
            fd_stat = os.fstat(fd)
            if not stat.S_ISREG(fd_stat.st_mode) or fd_stat.st_size > MAX_TOKEN_CACHE_FILE_BYTES:
                logger.warning(
                    "Ignoring unsafe or oversized Garmin token cache file %s", cache_path
                )
                return None
            with os.fdopen(fd, "rb") as handle:
                fd_owned = False
                raw_bytes = handle.read(MAX_TOKEN_CACHE_FILE_BYTES + 1)
        finally:
            if fd_owned:
                with contextlib.suppress(OSError):
                    os.close(fd)
        if len(raw_bytes) > MAX_TOKEN_CACHE_FILE_BYTES:
            logger.warning(
                "Ignoring oversized Garmin token cache file %s (> %d bytes)",
                cache_path,
                MAX_TOKEN_CACHE_FILE_BYTES,
            )
            return None
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring unreadable Garmin token cache file %s: %s", cache_path, exc)
        return None

    if (
        not isinstance(payload, dict)
        or payload.get("version") != TOKEN_CACHE_SCHEMA_VERSION
        or not isinstance(payload.get("oauth1_token_sha256"), str)
        or not isinstance(payload.get("oauth2_token"), dict)
    ):
        logger.warning("Ignoring invalid or legacy Garmin token cache structure in %s", cache_path)
        return None

    expected_hash = _hash_oauth1_token(expected_oauth1_token)
    if not hmac.compare_digest(payload["oauth1_token_sha256"], expected_hash):
        logger.debug("Ignoring Garmin token cache %s: oauth_token hash mismatch", cache_path)
        return None

    cached_oauth2 = _normalize_oauth2_token(payload["oauth2_token"])
    access_token = cached_oauth2.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        return None

    if _extract_expires_at(cached_oauth2) > _extract_expires_at(current_oauth2_token):
        return cached_oauth2
    return None


def save_cached_tokens_atomic(
    cache_path: Path,
    oauth1_token: dict[str, Any],
    oauth2_token: dict[str, Any],
) -> None:
    """Atomically write hashed OAuth1 id + minimal OAuth2 access token JSON with 0600 permissions.

    Long-lived OAuth1 secrets (oauth_token_secret, mfa_token) and OAuth2 refresh_token
    fields are never persisted to disk.
    """
    normalized_oauth1 = _normalize_oauth1_token(oauth1_token)
    normalized_oauth2 = _normalize_oauth2_token(oauth2_token)
    cached_oauth2 = {
        "token_type": normalized_oauth2["token_type"],
        "access_token": normalized_oauth2["access_token"],
        "expires_in": normalized_oauth2["expires_in"],
        "expires_at": normalized_oauth2["expires_at"],
    }
    cache_payload = {
        "version": TOKEN_CACHE_SCHEMA_VERSION,
        "oauth1_token_sha256": _hash_oauth1_token(normalized_oauth1["oauth_token"]),
        "oauth2_token": cached_oauth2,
    }

    cache_dir = cache_path.parent
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(cache_dir, 0o700)

    fd, tmp_path_str = tempfile.mkstemp(
        prefix=f".{cache_path.stem}.",
        suffix=".tmp",
        dir=cache_dir,
    )
    fd_closed = False
    try:
        fchmod = getattr(os, "fchmod", None)
        if os.name == "posix" and fchmod is not None:
            fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd_closed = True
            json.dump(cache_payload, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "posix":
            with contextlib.suppress(OSError):
                os.chmod(tmp_path_str, 0o600)
        os.replace(tmp_path_str, cache_path)
    except BaseException:
        if not fd_closed:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_path_str)
        raise
