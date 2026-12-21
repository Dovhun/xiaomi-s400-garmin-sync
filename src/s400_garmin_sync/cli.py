"""Command-line interface for s400-garmin-sync."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit, urlunsplit

import requests

from s400_garmin_sync.config import (
    MAX_LOOKBACK_DAYS,
    MIN_LOOKBACK_DAYS,
    ConfigError,
    collect_env_secrets,
    load_app_config,
    load_xiaomi_config,
)
from s400_garmin_sync.garmin_auth import (
    DEFAULT_GARMIN_DOMAIN,
    GarminAuthError,
    complete_ticket_exchange,
    dumps_garmin_tokens,
    garmin_sso_embed_url,
    validate_garmin_domain,
)
from s400_garmin_sync.garmin_client import GARMIN_HTTP_TIMEOUT_SECONDS
from s400_garmin_sync.models import ScaleMeasurement, SyncSummary, XiaomiMember
from s400_garmin_sync.security import (
    configure_logging,
    get_active_masking_filter,
    register_garmin_client_secrets,
    register_runtime_secret,
)
from s400_garmin_sync.sync import run_sync
from s400_garmin_sync.xiaomi_client import XiaomiCloudClient

logger = logging.getLogger(__name__)


def garmin_browser_sso_url(domain: str = DEFAULT_GARMIN_DOMAIN) -> str:
    """Return the interactive Garmin browser SSO sign-in URL for the validated domain."""
    clean_domain = validate_garmin_domain(domain)
    service = quote(f"https://mobile.integration.{clean_domain}/gcm/android", safe="")
    return (
        f"https://sso.{clean_domain}/portal/sso/en-US/sign-in"
        f"?clientId=GCM_ANDROID_DARK&service={service}"
    )


GARMIN_BROWSER_SSO_URL = garmin_browser_sso_url(DEFAULT_GARMIN_DOMAIN)
GARMIN_TICKET_PREFIX = "ST-"
CLIPBOARD_COPY_TIMEOUT_SECONDS = 5


def extract_garmin_ticket_and_login_url(
    raw_input: str,
    *,
    domain: str = DEFAULT_GARMIN_DOMAIN,
) -> tuple[str, str]:
    """Extract a one-time Garmin SSO ticket (ST-...) and matching login-url.

    When a full redirect URL (e.g. https://mobile.integration.garmin.com/gcm/android?ticket=ST-...)
    is supplied, login-url is derived as ``scheme://netloc/path`` without query or fragment.
    When only a bare ``ST-...`` ticket is supplied, login-url defaults to
    ``https://sso.<domain>/sso/embed``.
    """
    cleaned = raw_input.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        raise ValueError("Garmin ticket input cannot be empty")

    candidate = cleaned
    login_url = garmin_sso_embed_url(domain)
    if "ticket=" in cleaned:
        parsed = urlsplit(cleaned)
        query_source = parsed.query if parsed.query else cleaned.lstrip("?")
        tickets = parse_qs(query_source).get("ticket", [])
        if not tickets or not tickets[0].strip():
            raise ValueError("Redirect URL does not contain a non-empty 'ticket' query parameter")
        candidate = tickets[0].strip()
        if parsed.scheme and parsed.netloc:
            login_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))

    if (
        not candidate.startswith(GARMIN_TICKET_PREFIX)
        or len(candidate) <= len(GARMIN_TICKET_PREFIX)
        or any(ch.isspace() for ch in candidate)
    ):
        raise ValueError(
            "Invalid Garmin ticket format: expected a single-use 'ST-...' ticket "
            "or a redirect URL containing '?ticket=ST-...'"
        )
    return candidate, login_url


def extract_garmin_ticket(raw_input: str) -> str:
    """Extract a one-time Garmin SSO ticket (ST-...) from a raw ticket or redirect URL."""
    ticket, _login_url = extract_garmin_ticket_and_login_url(raw_input)
    return ticket


def complete_ticket_login(
    ticket_input: str,
    *,
    domain: str = DEFAULT_GARMIN_DOMAIN,
    session: requests.Session | None = None,
    timeout_seconds: int = GARMIN_HTTP_TIMEOUT_SECONDS,
) -> str:
    """Exchange a one-time browser ST-... ticket and return serialized Garmin tokens."""
    register_runtime_secret(ticket_input, emit_ci_mask=False)
    ticket, login_url = extract_garmin_ticket_and_login_url(ticket_input, domain=domain)
    register_runtime_secret(ticket, emit_ci_mask=False)

    oauth1_token, oauth2_token = complete_ticket_exchange(
        ticket,
        domain=domain,
        login_url=login_url,
        session=session,
        timeout=timeout_seconds,
    )
    register_garmin_client_secrets({"oauth1_token": oauth1_token, "oauth2_token": oauth2_token})
    dumped = dumps_garmin_tokens(oauth1_token, oauth2_token)
    register_runtime_secret(dumped, emit_ci_mask=False)
    return dumped


def _try_copy_to_clipboard(text: str) -> bool:
    """Best-effort clipboard copy without requiring third-party packages."""
    commands: list[list[str]] = []
    if sys.platform == "win32":
        system_root = os.environ.get("SYSTEMROOT") or r"C:\Windows"
        clip_path = Path(system_root) / "System32" / "clip.exe"
        if clip_path.is_absolute() and clip_path.is_file():
            commands.append([str(clip_path)])
    elif sys.platform == "darwin":
        commands.append(["pbcopy"])
    else:
        commands.extend([["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-b"]])

    for cmd in commands:
        executable = cmd[0]
        if os.path.isabs(executable):
            resolved_cmd = cmd
        else:
            resolved = shutil.which(executable)
            if resolved is None:
                continue
            resolved_cmd = [resolved, *cmd[1:]]
        try:
            subprocess.run(
                resolved_cmd,
                input=text.encode("utf-8"),
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=CLIPBOARD_COPY_TIMEOUT_SECONDS,
            )
            return True
        except Exception:
            continue
    return False


def _write_private_json_atomic(target: Path, payload: object) -> None:
    """Atomically write JSON with 0600 permissions on POSIX, refusing symlinks."""
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(st.st_mode):
            raise OSError(f"Refusing to write JSON dump to symlink: {target}")
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(f"Refusing to write JSON dump to directory: {target}")

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{target.stem}.",
        suffix=".tmp",
        dir=target.parent,
    )
    fd_closed = False
    try:
        fchmod = getattr(os, "fchmod", None)
        if os.name == "posix" and fchmod is not None:
            fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd_closed = True
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        if not fd_closed:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def _format_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))

    def _fmt_row(values: Sequence[str]) -> str:
        return " | ".join(val.ljust(widths[idx]) for idx, val in enumerate(values))

    separator = "-+-".join("-" * width for width in widths)
    lines = [_fmt_row(headers), separator]
    lines.extend(_fmt_row(row) for row in rows)
    return "\n".join(lines)


def _fmt_opt_float(value: float | None, decimals: int = 1) -> str:
    return "-" if value is None else f"{value:.{decimals}f}"


def _fmt_opt_int(value: int | None) -> str:
    return "-" if value is None else str(value)


def _render_members_table(members: Sequence[XiaomiMember]) -> str:
    if not members:
        return "(no Xiaomi scale members found)"
    rows = [(m.member_id, m.name or "-") for m in members]
    return _format_table(("member_id", "name"), rows)


def _render_measurements_table(measurements: Sequence[ScaleMeasurement]) -> str:
    if not measurements:
        return "(no measurements found in lookback window)"
    headers = (
        "timestamp_utc",
        "member_id",
        "member_name",
        "wt_kg",
        "bmi",
        "fat%",
        "h2o%",
        "slm_kg",
        "smm_kg",
        "musc_kg",
        "bone_kg",
        "visc",
        "age",
        "phys",
        "hr",
    )
    rows = [
        (
            m.timestamp_utc.strftime("%Y-%m-%d %H:%M:%S"),
            m.member_id if m.member_id is not None else "-",
            m.member_name or "-",
            f"{m.weight_kg:.2f}",
            _fmt_opt_float(m.bmi, 1),
            _fmt_opt_float(m.fat_pct, 1),
            _fmt_opt_float(m.water_pct, 1),
            _fmt_opt_float(m.slm_kg, 2),
            _fmt_opt_float(m.smm_kg, 2),
            _fmt_opt_float(m.muscle_mass_kg, 2),
            _fmt_opt_float(m.bone_mass_kg, 2),
            _fmt_opt_int(m.visceral_fat),
            _fmt_opt_int(m.metabolic_age),
            _fmt_opt_int(m.physique_rating),
            _fmt_opt_int(m.heart_rate),
        )
        for m in measurements
    ]
    return _format_table(headers, rows)


def _render_sync_summary(summary: SyncSummary, *, dry_run: bool) -> str:
    mode = "DRY-RUN" if dry_run else "LIVE"
    masker = get_active_masking_filter()
    lines = [
        f"Sync Summary ({mode}): fetched={summary.total_fetched}, "
        f"routed={summary.routed_total}, unmatched={summary.unmatched_count}, "
        f"ambiguous={summary.ambiguous_count}"
    ]
    headers = ("alias", "status", "matched", "uploaded", "duplicates", "dry_run", "error")
    rows = [
        (
            r.alias,
            "OK" if r.ok else "ERROR",
            str(r.matched),
            str(r.uploaded),
            str(r.skipped_duplicate),
            str(r.skipped_dry_run),
            masker.mask_text(r.error) if r.error else "-",
        )
        for r in summary.results
    ]
    lines.append(_format_table(headers, rows))
    return "\n".join(lines)


def _cmd_auth_garmin(args: argparse.Namespace) -> int:
    configure_logging()

    try:
        validated_domain = validate_garmin_domain(args.domain)
    except GarminAuthError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    raw_ticket = (args.ticket or "").strip()
    if raw_ticket == "-":
        raw_ticket = sys.stdin.read().strip()
    elif raw_ticket:
        logger.warning(
            "Passing --ticket VALUE on the command line may expose it in shell history "
            "and process listings; prefer the interactive prompt or '--ticket -' via stdin."
        )
    else:
        sso_url = garmin_browser_sso_url(validated_domain)
        print(
            "Open the following URL in a fresh Incognito/Private browser window, "
            "sign in to Garmin Connect, and copy the FULL redirect URL containing "
            "'?ticket=ST-...' (required so login-url matches the SSO service URL):\n"
            f"  {sso_url}\n"
        )
        raw_ticket = input("Full redirect URL (or bare ST-... for sso/embed): ").strip()

    try:
        dumped = complete_ticket_login(raw_ticket, domain=validated_domain)
    except ValueError as exc:
        print(f"Error: {get_active_masking_filter().mask_text(str(exc))}", file=sys.stderr)
        return 1
    except Exception as exc:
        logger.error("Garmin ticket exchange failed: %s", exc)
        print(
            "Hint: Garmin ST-... tickets are single-use and expire in ~1 minute. "
            "Paste the FULL redirect URL (including https://.../gcm/android?ticket=ST-...) "
            "from a fresh Incognito window so login-url matches.",
            file=sys.stderr,
        )
        return 1

    if not args.stdout and _try_copy_to_clipboard(dumped):
        print(
            "Garmin token string copied to clipboard (no files written to disk). "
            "Paste it into GARMIN_TOKENS_USER1 or GARMIN_TOKENS_USER2, then clear your "
            "clipboard (and clipboard history/sync if enabled, e.g. Win+V; use --stdout to "
            "avoid the clipboard)."
        )
        return 0

    print("\nCopy the line below into your GitHub Secret (GARMIN_TOKENS_USER1 / USER2):\n")
    print(dumped)
    return 0


def _cmd_fetch(args: argparse.Namespace) -> int:
    configure_logging()
    try:
        xiaomi_cfg = load_xiaomi_config()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    configure_logging(secrets=[xiaomi_cfg.pass_token])
    days = args.days if args.days is not None else xiaomi_cfg.lookback_days
    if not (MIN_LOOKBACK_DAYS <= days <= MAX_LOOKBACK_DAYS):
        logger.error("--days must be between %d and %d", MIN_LOOKBACK_DAYS, MAX_LOOKBACK_DAYS)
        return 2

    try:
        with XiaomiCloudClient(xiaomi_cfg) as client:
            result = client.fetch_data(lookback_days=days, include_account_list=True)
    except Exception as exc:
        logger.error("Failed to fetch data from Xiaomi Cloud: %s", exc)
        return 1

    print(f"\n=== Xiaomi Scale Members ({len(result.members)}) ===")
    print(_render_members_table(result.members))

    print(
        f"\n=== Measurements (last {days} day(s), "
        f"muscle_mass_field={xiaomi_cfg.muscle_mass_field}, count={len(result.measurements)}) ==="
    )
    print(_render_measurements_table(result.measurements))

    if args.dump_json:
        raw_dump_path = Path(args.dump_json).expanduser()
        if raw_dump_path.name in ("", ".", ".."):
            logger.error("Invalid --dump-json target path: %s", args.dump_json)
            return 2
        dump_path = raw_dump_path.parent.resolve() / raw_dump_path.name
        cwd = Path.cwd().resolve()
        if dump_path.is_relative_to(cwd):
            logger.warning(
                "Dump path %s is inside the working directory; keep personal dumps outside git",
                dump_path,
            )
        try:
            _write_private_json_atomic(dump_path, list(result.raw_items))
        except OSError as exc:
            logger.error("Failed to save JSON dump to %s: %s", dump_path, exc)
            return 1
        print(f"\nRaw JSON dump saved to: {dump_path}")

    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    configure_logging()
    try:
        app_cfg = load_app_config()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    configure_logging(secrets=collect_env_secrets(os.environ, app_cfg.profiles))

    days = args.days if args.days is not None else app_cfg.xiaomi.lookback_days
    if not (MIN_LOOKBACK_DAYS <= days <= MAX_LOOKBACK_DAYS):
        logger.error("--days must be between %d and %d", MIN_LOOKBACK_DAYS, MAX_LOOKBACK_DAYS)
        return 2

    try:
        summary = run_sync(app_cfg, dry_run=args.dry_run, days=days)
    except Exception as exc:
        logger.exception("Sync failed before profile processing: %s", exc)
        return 1

    print(_render_sync_summary(summary, dry_run=args.dry_run))
    return 1 if summary.has_errors else 0


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="s400-garmin-sync",
        description="Sync Xiaomi S400 (yunmai.scales.ms104) weigh-ins to multiple Garmin accounts.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    auth_parser = subparsers.add_parser(
        "auth-garmin",
        help="Exchange a browser Garmin SSO ticket interactively for serialized Garmin tokens.",
    )
    auth_parser.add_argument(
        "--domain",
        default="garmin.com",
        help="Garmin domain (default: garmin.com; use garmin.cn for China accounts).",
    )
    auth_parser.add_argument(
        "--ticket",
        nargs="?",
        const="",
        default=None,
        help=(
            "One-time browser ST-... ticket or full redirect URL. Prefer omitting VALUE "
            "to prompt interactively or pass '-' to read from stdin (avoids shell history/ps)."
        ),
    )
    auth_parser.add_argument(
        "--stdout",
        action="store_true",
        help="Print token string directly to stdout instead of copying to clipboard.",
    )
    auth_parser.set_defaults(handler=_cmd_auth_garmin)

    fetch_parser = subparsers.add_parser(
        "fetch",
        help="Diagnostic command: list Xiaomi scale members and recent measurements.",
    )
    fetch_parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Lookback period in days (defaults to LOOKBACK_DAYS or 7).",
    )
    fetch_parser.add_argument(
        "--dump-json",
        type=str,
        default=None,
        help="Optional path outside the repository to save raw Xiaomi JSON records.",
    )
    fetch_parser.set_defaults(handler=_cmd_fetch)

    sync_parser = subparsers.add_parser(
        "sync",
        help="Fetch Xiaomi S400 weigh-ins, route across profiles, and upload to Garmin Connect.",
    )
    sync_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run fetch, routing, deduplication, and FIT encoding without uploading.",
    )
    sync_parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Override LOOKBACK_DAYS for this run.",
    )
    sync_parser.set_defaults(handler=_cmd_sync)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
