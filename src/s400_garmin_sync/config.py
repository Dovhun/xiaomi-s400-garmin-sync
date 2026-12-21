"""Configuration loading and fail-fast validation from environment and profiles."""

from __future__ import annotations

import json
import logging
import math
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from dotenv import load_dotenv

from s400_garmin_sync.garmin_auth import (
    GARMIN_OAUTH_CONSUMER_SECRET_ENV,
    GARMIN_TOKEN_CACHE_ENV,
)
from s400_garmin_sync.models import MuscleMassField, UserProfile, normalize_member_id

logger = logging.getLogger(__name__)

SUPPORTED_XIAOMI_REGIONS: frozenset[str] = frozenset({"cn", "de", "i2", "ru", "sg", "us"})
SUPPORTED_MUSCLE_MASS_FIELDS: frozenset[str] = frozenset({"smm", "slm"})

DEFAULT_XIAOMI_REGION = "de"
DEFAULT_LOOKBACK_DAYS = 7
MIN_LOOKBACK_DAYS = 1
MAX_LOOKBACK_DAYS = 365
DEFAULT_PROFILES_FILE = "profiles.json"
DEFAULT_MUSCLE_MASS_FIELD: MuscleMassField = "smm"


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class XiaomiConfig:
    """Validated Xiaomi Home Cloud configuration."""

    user_id: str
    pass_token: str
    region: str = DEFAULT_XIAOMI_REGION
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    muscle_mass_field: MuscleMassField = DEFAULT_MUSCLE_MASS_FIELD


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Complete validated application configuration for sync."""

    xiaomi: XiaomiConfig
    profiles: tuple[UserProfile, ...]
    garmin_token_cache_dir: Path | None = None


def _require_non_empty(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise ConfigError(f"Missing required environment variable: {key}")
    return value


def _parse_lookback_days(raw: str | None) -> int:
    if raw is None or not raw.strip():
        return DEFAULT_LOOKBACK_DAYS
    try:
        days = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"LOOKBACK_DAYS must be an integer, got: {raw!r}") from exc
    if not (MIN_LOOKBACK_DAYS <= days <= MAX_LOOKBACK_DAYS):
        raise ConfigError(
            f"LOOKBACK_DAYS must be between {MIN_LOOKBACK_DAYS} and {MAX_LOOKBACK_DAYS}, "
            f"got: {days}"
        )
    return days


def _parse_region(raw: str | None) -> str:
    region = (raw or DEFAULT_XIAOMI_REGION).strip().lower()
    if region not in SUPPORTED_XIAOMI_REGIONS:
        supported = ", ".join(sorted(SUPPORTED_XIAOMI_REGIONS))
        raise ConfigError(f"Unsupported XIAOMI_REGION={region!r}. Supported: {supported}")
    return region


def _parse_muscle_mass_field(raw: str | None) -> MuscleMassField:
    field_name = (raw or DEFAULT_MUSCLE_MASS_FIELD).strip().lower()
    if field_name not in SUPPORTED_MUSCLE_MASS_FIELDS:
        raise ConfigError(f"Unsupported MUSCLE_MASS_FIELD={field_name!r}. Supported: smm, slm")
    return cast(MuscleMassField, field_name)


def _normalize_optional_member_id(raw: Any, alias: str) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ConfigError(f"Profile {alias!r}: xiaomi_member_id must be a string or integer")
    return normalize_member_id(raw)


def _normalize_optional_name(raw: Any, alias: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ConfigError(f"Profile {alias!r}: xiaomi_member_name must be a string")
    cleaned = raw.strip()
    return cleaned if cleaned else None


def _parse_optional_weight(raw: Any, field_name: str, alias: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(f"Profile {alias!r}: {field_name} must be a positive number")
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"Profile {alias!r}: {field_name} must be a finite number > 0")
    return value


def parse_profiles_json(
    raw_json: str, *, source_label: str = "PROFILES_JSON"
) -> tuple[UserProfile, ...]:
    """Parse and strictly validate a JSON array of UserProfile definitions."""
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {source_label}: {exc.msg}") from exc

    if not isinstance(parsed, list):
        raise ConfigError(
            f"{source_label} must contain a non-empty JSON array of profiles "
            f"(got {type(parsed).__name__})"
        )
    if not parsed:
        raise ConfigError(
            f"{source_label} must contain a non-empty JSON array of profiles (got empty list)"
        )

    profiles: list[UserProfile] = []
    seen_aliases: set[str] = set()

    for idx, item in enumerate(parsed):
        if not isinstance(item, dict):
            raise ConfigError(f"{source_label}[{idx}] must be a JSON object")

        raw_alias = item.get("alias")
        if not isinstance(raw_alias, str) or not raw_alias.strip():
            raise ConfigError(f"{source_label}[{idx}]: 'alias' must be a non-empty string")
        alias = raw_alias.strip()
        if alias in seen_aliases:
            raise ConfigError(f"Duplicate profile alias: {alias!r}")
        seen_aliases.add(alias)

        raw_env = item.get("garmin_tokens_env")
        if not isinstance(raw_env, str) or not raw_env.strip():
            raise ConfigError(f"Profile {alias!r}: 'garmin_tokens_env' must be a non-empty string")
        garmin_tokens_env = raw_env.strip()

        member_id = _normalize_optional_member_id(item.get("xiaomi_member_id"), alias)
        member_name = _normalize_optional_name(item.get("xiaomi_member_name"), alias)

        if member_id is None and member_name is None:
            raise ConfigError(
                f"Profile {alias!r} must specify at least one matching criterion: "
                "'xiaomi_member_id' or 'xiaomi_member_name'"
            )

        weight_min = _parse_optional_weight(item.get("weight_min_kg"), "weight_min_kg", alias)
        weight_max = _parse_optional_weight(item.get("weight_max_kg"), "weight_max_kg", alias)
        if weight_min is not None and weight_max is not None and weight_min > weight_max:
            raise ConfigError(
                f"Profile {alias!r}: weight_min_kg ({weight_min}) cannot exceed "
                f"weight_max_kg ({weight_max})"
            )

        profiles.append(
            UserProfile(
                alias=alias,
                garmin_tokens_env=garmin_tokens_env,
                xiaomi_member_id=member_id,
                xiaomi_member_name=member_name,
                weight_min_kg=weight_min,
                weight_max_kg=weight_max,
            )
        )

    return tuple(profiles)


def _warn_if_insecure_permissions(path: Path, *, label: str) -> None:
    """Warn on POSIX if a sensitive config file is accessible by group or others."""
    if os.name != "posix":
        return
    try:
        st = os.stat(path)
    except OSError:
        return
    if stat.S_ISREG(st.st_mode) and (st.st_mode & 0o077) != 0:
        logger.warning(
            "%s (%s) has overly permissive permissions (%04o); restrict with `chmod 600 %s`",
            label,
            path,
            stat.S_IMODE(st.st_mode),
            path,
        )


def _load_local_dotenv() -> None:
    """Load .env strictly from the current working directory without traversing parents."""
    dotenv_path = Path.cwd() / ".env"
    if dotenv_path.is_file():
        _warn_if_insecure_permissions(dotenv_path, label=".env")
    load_dotenv(dotenv_path=dotenv_path, override=False)


def load_profiles(env: Mapping[str, str]) -> tuple[UserProfile, ...]:
    """Load user profiles from PROFILES_JSON (priority) or PROFILES_FILE."""
    profiles_json = env.get("PROFILES_JSON", "").strip()
    if profiles_json:
        return parse_profiles_json(profiles_json, source_label="PROFILES_JSON")

    profiles_file_raw = env.get("PROFILES_FILE", DEFAULT_PROFILES_FILE).strip()
    profiles_path = Path(profiles_file_raw or DEFAULT_PROFILES_FILE)
    if not profiles_path.is_file():
        raise ConfigError(
            f"Profiles configuration not found: neither PROFILES_JSON is set nor "
            f"PROFILES_FILE ({profiles_path}) exists"
        )

    _warn_if_insecure_permissions(profiles_path, label="PROFILES_FILE")

    try:
        file_content = profiles_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Failed to read PROFILES_FILE ({profiles_path}): {exc}") from exc

    return parse_profiles_json(file_content, source_label=f"PROFILES_FILE ({profiles_path})")


def load_xiaomi_config(
    env: Mapping[str, str] | None = None,
    *,
    load_env_file: bool = True,
) -> XiaomiConfig:
    """Load and validate Xiaomi Cloud configuration without requiring profiles."""
    if env is None:
        if load_env_file:
            _load_local_dotenv()
        env = os.environ

    return XiaomiConfig(
        user_id=_require_non_empty(env, "XIAOMI_USER_ID"),
        pass_token=_require_non_empty(env, "XIAOMI_PASS_TOKEN"),
        region=_parse_region(env.get("XIAOMI_REGION")),
        lookback_days=_parse_lookback_days(env.get("LOOKBACK_DAYS")),
        muscle_mass_field=_parse_muscle_mass_field(env.get("MUSCLE_MASS_FIELD")),
    )


def load_app_config(
    env: Mapping[str, str] | None = None,
    *,
    load_env_file: bool = True,
) -> AppConfig:
    """Load and fail-fast validate complete sync configuration."""
    if env is None:
        if load_env_file:
            _load_local_dotenv()
        env = os.environ

    xiaomi_cfg = load_xiaomi_config(env, load_env_file=False)
    profiles = load_profiles(env)
    raw_cache_dir = env.get(GARMIN_TOKEN_CACHE_ENV, "").strip()
    cache_dir = Path(raw_cache_dir) if raw_cache_dir else None
    return AppConfig(
        xiaomi=xiaomi_cfg,
        profiles=profiles,
        garmin_token_cache_dir=cache_dir,
    )


def _append_env_secret(secrets: list[str], raw: str | None) -> None:
    if not raw:
        return
    stripped = raw.strip()
    if not stripped:
        return
    secrets.append(stripped)
    if raw != stripped:
        secrets.append(raw)


def collect_env_secrets(
    env: Mapping[str, str],
    profiles: tuple[UserProfile, ...] = (),
) -> list[str]:
    """Collect sensitive values from environment variables for log redaction."""
    secrets: list[str] = []
    for key in ("XIAOMI_PASS_TOKEN", "PROFILES_JSON", GARMIN_OAUTH_CONSUMER_SECRET_ENV):
        _append_env_secret(secrets, env.get(key))
    for profile in profiles:
        _append_env_secret(secrets, env.get(profile.garmin_tokens_env))
    return secrets
