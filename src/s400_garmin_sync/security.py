"""Log redaction, CI secret masking, and noisy HTTP logger suppression."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import traceback
from collections.abc import Iterable
from typing import Any, TextIO
from urllib.parse import quote

REDACTED = "***"
MIN_LITERAL_SECRET_LEN = 4

NOISY_HTTP_LOGGERS: tuple[str, ...] = (
    "urllib3",
    "requests",
    "httpx",
    "httpcore",
    "requests_oauthlib",
    "oauthlib",
)

_SENSITIVE_TOKEN_KEYS = (
    "passToken",
    "serviceToken",
    "ssecurity",
    "oauth_token_secret",
    "oauth_token",
    "oauth_signature",
    "mfa_token",
    "access_token",
    "refresh_token",
    "consumer_secret",
    "clientSign",
    "ticket",
)

_KEY_GROUP = "|".join(_SENSITIVE_TOKEN_KEYS)

_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # JSON / Python dict quoted Authorization or Cookie values
    (
        re.compile(r'(?i)(["\'](?:Authorization|Cookie)["\']\s*:\s*["\'])([^"\']+)(["\'])'),
        rf"\1{REDACTED}\3",
    ),
    # HTTP header lines for Authorization or Cookie
    (
        re.compile(r"(?im)(\b(?:Authorization|Cookie)\s*:\s*)([^\r\n]+)"),
        rf"\1{REDACTED}",
    ),
    # JSON / dict quoted token values
    (
        re.compile(rf'(?i)(["\']?(?:{_KEY_GROUP})["\']?\s*[:=]\s*["\'])([^"\']+)(["\'])'),
        rf"\1{REDACTED}\3",
    ),
    # Unquoted token values in cookies, query strings, or key=value logs
    (
        re.compile(rf"(?i)(\b(?:{_KEY_GROUP})\s*[:=]\s*)([^\s,;'\"&}}\]]+)"),
        rf"\1{REDACTED}",
    ),
    # Bearer token values anywhere
    (
        re.compile(r"(?i)(\bBearer\s+)([A-Za-z0-9\-._~+/]+=*)"),
        rf"\1{REDACTED}",
    ),
)

_ACTIVE_FILTER_LOCK = threading.Lock()
_ACTIVE_MASKING_FILTER: SecretMaskingFilter | None = None


def mask_in_ci(value: str | None, *, stream: TextIO | None = None) -> bool:
    """Emit a GitHub Actions ::add-mask:: command for safe single-line values.

    Multiline strings (such as formatted PROFILES_JSON) and empty strings are
    intentionally skipped so raw lines are never leaked to stdout.
    """
    if os.environ.get("GITHUB_ACTIONS", "").lower() != "true":
        return False
    if not value or not value.strip():
        return False
    if "\n" in value or "\r" in value:
        return False
    target = stream if stream is not None else sys.stdout
    print(f"::add-mask::{value}", file=target, flush=True)
    return True


class SecretMaskingFilter(logging.Filter):
    """Logging filter that redacts registered secrets and sensitive keys.

    Sanitizes log messages, formatted tracebacks (exc_info / exc_text), and
    stack_info so secrets cannot leak even on unhandled exceptions.
    """

    def __init__(self, initial_secrets: Iterable[str | None] = ()) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._secrets: set[str] = set()
        self.register_secrets(initial_secrets, emit_ci_mask=False)

    def register_secret(self, value: str | None, *, emit_ci_mask: bool = True) -> None:
        """Register a literal secret value (plus stripped and URL-encoded forms) to redact."""
        if not value:
            return
        stripped = value.strip()
        if len(stripped) < MIN_LITERAL_SECRET_LEN:
            return

        base_forms: list[str] = [value]
        if stripped != value:
            base_forms.append(stripped)

        forms_to_register: list[str] = []
        ci_mask_candidates: list[str] = []
        seen: set[str] = set()
        seen_ci: set[str] = set()

        for form in base_forms:
            if form not in seen and len(form) >= MIN_LITERAL_SECRET_LEN:
                seen.add(form)
                forms_to_register.append(form)
            is_single_line = "\n" not in form and "\r" not in form
            if is_single_line and form not in seen_ci:
                seen_ci.add(form)
                ci_mask_candidates.append(form)

            encoded = quote(form, safe="")
            if encoded != form and len(encoded) >= MIN_LITERAL_SECRET_LEN:
                if encoded not in seen:
                    seen.add(encoded)
                    forms_to_register.append(encoded)
                if is_single_line and encoded not in seen_ci:
                    seen_ci.add(encoded)
                    ci_mask_candidates.append(encoded)

        with self._lock:
            self._secrets.update(forms_to_register)
        if emit_ci_mask:
            for item in ci_mask_candidates:
                mask_in_ci(item)

    def register_secrets(
        self,
        values: Iterable[str | None],
        *,
        emit_ci_mask: bool = True,
    ) -> None:
        """Register multiple literal secret values."""
        for value in values:
            self.register_secret(value, emit_ci_mask=emit_ci_mask)

    def mask_text(self, text: str) -> str:
        """Return text with all registered secrets and sensitive key values redacted."""
        if not text:
            return text
        with self._lock:
            ordered_secrets = sorted(self._secrets, key=len, reverse=True)
        masked = text
        for secret in ordered_secrets:
            if secret in masked:
                masked = masked.replace(secret, REDACTED)
        for pattern, replacement in _REDACTION_PATTERNS:
            masked = pattern.sub(replacement, masked)
        return masked

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact secrets from message, exception tracebacks, and stack info."""
        try:
            rendered_msg = record.getMessage()
        except Exception:
            rendered_msg = str(record.msg)
        record.msg = self.mask_text(rendered_msg)
        record.args = None

        if record.exc_info and record.exc_info != (None, None, None):
            formatted_tb = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
            record.exc_text = self.mask_text(formatted_tb)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self.mask_text(record.exc_text)

        if record.stack_info:
            record.stack_info = self.mask_text(record.stack_info)

        return True


def suppress_noisy_http_loggers() -> None:
    """Force HTTP client libraries to WARNING to avoid leaking request details."""
    for logger_name in NOISY_HTTP_LOGGERS:
        logging.getLogger(logger_name).setLevel(logging.WARNING)


def configure_logging(
    *,
    level: int = logging.INFO,
    secrets: Iterable[str | None] = (),
) -> SecretMaskingFilter:
    """Configure root logging with global secret redaction and HTTP log suppression."""
    global _ACTIVE_MASKING_FILTER

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    with _ACTIVE_FILTER_LOCK:
        masking_filter = _ACTIVE_MASKING_FILTER
        if masking_filter is None:
            masking_filter = SecretMaskingFilter()
            _ACTIVE_MASKING_FILTER = masking_filter

    masking_filter.register_secrets(secrets, emit_ci_mask=True)

    if not root_logger.handlers:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
        root_logger.addHandler(stream_handler)

    if masking_filter not in root_logger.filters:
        root_logger.addFilter(masking_filter)
    for handler in root_logger.handlers:
        if masking_filter not in handler.filters:
            handler.addFilter(masking_filter)

    suppress_noisy_http_loggers()
    return masking_filter


def get_active_masking_filter() -> SecretMaskingFilter:
    """Return the active root SecretMaskingFilter, creating one if needed."""
    global _ACTIVE_MASKING_FILTER
    with _ACTIVE_FILTER_LOCK:
        if _ACTIVE_MASKING_FILTER is None:
            _ACTIVE_MASKING_FILTER = SecretMaskingFilter()
            root_logger = logging.getLogger()
            root_logger.addFilter(_ACTIVE_MASKING_FILTER)
            for handler in root_logger.handlers:
                if _ACTIVE_MASKING_FILTER not in handler.filters:
                    handler.addFilter(_ACTIVE_MASKING_FILTER)
        return _ACTIVE_MASKING_FILTER


def register_runtime_secret(value: str | None, *, emit_ci_mask: bool = True) -> None:
    """Register a dynamically obtained token with the active masking filter."""
    get_active_masking_filter().register_secret(value, emit_ci_mask=emit_ci_mask)


def _extract_token_attr(obj: Any, attr: str) -> str | None:
    """Safely extract a non-empty string attribute or dict key from a token object."""
    if obj is None:
        return None
    raw = obj.get(attr) if isinstance(obj, dict) else getattr(obj, attr, None)
    if isinstance(raw, str) and raw.strip():
        return raw
    return None


def register_garmin_client_secrets(
    client: Any,
    *,
    masking_filter: SecretMaskingFilter | None = None,
) -> None:
    """Register internal OAuth1/OAuth2 tokens from a GarminClient instance or token dict."""
    target_filter = masking_filter if masking_filter is not None else get_active_masking_filter()
    if isinstance(client, dict):
        oauth1 = client.get("oauth1_token")
        oauth2 = client.get("oauth2_token")
    else:
        oauth1 = getattr(client, "oauth1_token", None)
        oauth2 = getattr(client, "oauth2_token", None)

    candidates = (
        _extract_token_attr(oauth1, "oauth_token"),
        _extract_token_attr(oauth1, "oauth_token_secret"),
        _extract_token_attr(oauth1, "mfa_token"),
        _extract_token_attr(oauth2, "access_token"),
        _extract_token_attr(oauth2, "refresh_token"),
    )
    target_filter.register_secrets(candidates, emit_ci_mask=True)
