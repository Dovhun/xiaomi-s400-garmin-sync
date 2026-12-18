"""Command-line interface for s400-garmin-sync."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import garth.sso
from garth.http import Client as GarthClient

from s400_garmin_sync.config import (
    ConfigError,
    collect_env_secrets,
    load_app_config,
    load_xiaomi_config,
)
from s400_garmin_sync.garmin_client import (
    GARMIN_HTTP_TIMEOUT_SECONDS,
    GARMIN_RETRY_STATUS_FORCELIST,
)
from s400_garmin_sync.http_utils import extract_http_status
from s400_garmin_sync.models import ScaleMeasurement, SyncSummary, XiaomiMember
from s400_garmin_sync.security import (
    configure_logging,
    register_garth_client_secrets,
    register_runtime_secret,
)
from s400_garmin_sync.sync import run_sync
from s400_garmin_sync.xiaomi_client import XiaomiCloudClient

logger = logging.getLogger(__name__)

GARMIN_BROWSER_SSO_URL = (
    "https://sso.garmin.com/portal/sso/en-US/sign-in"
    "?clientId=GCM_ANDROID_DARK"
    "&service=https%3A%2F%2Fmobile.integration.garmin.com%2Fgcm%2Fandroid"
)
GARMIN_TICKET_PREFIX = "ST-"


def extract_garmin_ticket(raw_input: str) -> str:
    """Extract a one-time Garmin SSO ticket (ST-...) from a raw ticket or redirect URL."""
    cleaned = raw_input.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        raise ValueError("Garmin ticket input cannot be empty")

    candidate = cleaned
    if "ticket=" in cleaned:
        parsed = urlsplit(cleaned)
        query_source = parsed.query if parsed.query else cleaned.lstrip("?")
        tickets = parse_qs(query_source).get("ticket", [])
        if not tickets or not tickets[0].strip():
            raise ValueError("Redirect URL does not contain a non-empty 'ticket' query parameter")
        candidate = tickets[0].strip()

    if (
        not candidate.startswith(GARMIN_TICKET_PREFIX)
        or len(candidate) <= len(GARMIN_TICKET_PREFIX)
        or any(ch.isspace() for ch in candidate)
    ):
        raise ValueError(
            "Invalid Garmin ticket format: expected a single-use 'ST-...' ticket "
            "or a redirect URL containing '?ticket=ST-...'"
        )
    return candidate


def complete_ticket_login(ticket_input: str, client: GarthClient) -> str:
    """Exchange a one-time browser ST-... ticket for OAuth1/OAuth2 tokens on an isolated client."""
    register_runtime_secret(ticket_input, emit_ci_mask=False)
    ticket = extract_garmin_ticket(ticket_input)
    register_runtime_secret(ticket, emit_ci_mask=False)

    client.last_resp = None
    oauth1_token, oauth2_token = garth.sso._complete_login(ticket, client)
    client.oauth1_token = oauth1_token
    client.oauth2_token = oauth2_token
    register_garth_client_secrets(client)
    return ticket


def _is_rate_limit_error(exc: BaseException) -> bool:
    if extract_http_status(exc) == 429:
        return True
    return "429" in str(exc)


def _try_copy_to_clipboard(text: str) -> bool:
    """Best-effort clipboard copy without requiring third-party packages."""
    commands: list[list[str]] = []
    if sys.platform == "win32":
        commands.append(["clip"])
    elif sys.platform == "darwin":
        commands.append(["pbcopy"])
    else:
        commands.extend([["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-b"]])

    for cmd in commands:
        if shutil.which(cmd[0]) is None:
            continue
        try:
            subprocess.run(
                cmd,
                input=text.encode("utf-8"),
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:
            continue
    return False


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
            r.error or "-",
        )
        for r in summary.results
    ]
    lines.append(_format_table(headers, rows))
    return "\n".join(lines)


def _cmd_auth_garmin(args: argparse.Namespace) -> int:
    configure_logging()

    client = GarthClient()
    client.configure(
        domain=args.domain,
        timeout=GARMIN_HTTP_TIMEOUT_SECONDS,
        retries=0,
        status_forcelist=GARMIN_RETRY_STATUS_FORCELIST,
        telemetry_enabled=False,
    )

    if args.ticket is not None:
        raw_ticket = args.ticket.strip()
        if not raw_ticket:
            print(
                "Open the following URL in a fresh Incognito/Private browser window, "
                "sign in to Garmin Connect, and copy the redirect URL with '?ticket=ST-...':\n"
                f"  {GARMIN_BROWSER_SSO_URL}\n"
            )
            raw_ticket = input("Garmin ST-... ticket or full redirect URL: ").strip()

        try:
            complete_ticket_login(raw_ticket, client)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            logger.error("Garmin ticket exchange failed: %s", exc)
            print(
                "Hint: Garmin ST-... tickets are single-use and expire in ~1 minute. "
                "Open a fresh Incognito window and generate a new ticket.",
                file=sys.stderr,
            )
            return 1
    else:
        email = input("Garmin Connect email: ").strip()
        if not email:
            print("Error: email cannot be empty.", file=sys.stderr)
            return 1
        password = getpass.getpass("Garmin Connect password: ")
        if not password:
            print("Error: password cannot be empty.", file=sys.stderr)
            return 1
        register_runtime_secret(password, emit_ci_mask=False)

        def _prompt_mfa() -> str:
            return input("Garmin MFA / 2FA code: ").strip()

        try:
            client.login(email, password, prompt_mfa=_prompt_mfa)
        except Exception as exc:
            logger.error("Garmin login failed: %s", exc)
            if _is_rate_limit_error(exc):
                print(
                    "\nGarmin SSO returned HTTP 429 Too Many Requests (Cloudflare rate limit).\n"
                    "Use browser-assisted ticket login instead:\n"
                    "  1. Open a fresh Incognito/Private window:\n"
                    f"     {GARMIN_BROWSER_SSO_URL}\n"
                    "  2. Sign in and copy the redirect URL containing '?ticket=ST-...'.\n"
                    "  3. Within 1 minute, run:\n"
                    "     s400-garmin-sync auth-garmin --ticket",
                    file=sys.stderr,
                )
            return 1

    register_garth_client_secrets(client)
    dumped = client.dumps()
    register_runtime_secret(dumped, emit_ci_mask=False)

    if not args.stdout and _try_copy_to_clipboard(dumped):
        print(
            "Garmin token string copied to clipboard (no files written to disk). "
            "Paste it into GARMIN_TOKENS_USER1 or GARMIN_TOKENS_USER2, then clear your clipboard."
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
    if days < 1:
        logger.error("--days must be >= 1")
        return 2

    client = XiaomiCloudClient(xiaomi_cfg)
    try:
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
        dump_path = Path(args.dump_json).expanduser().resolve()
        cwd = Path.cwd().resolve()
        if dump_path.is_relative_to(cwd):
            logger.warning(
                "Dump path %s is inside the working directory; keep personal dumps outside git",
                dump_path,
            )
        dump_path.parent.mkdir(parents=True, exist_ok=True)
        dump_path.write_text(
            json.dumps(list(result.raw_items), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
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
    if days < 1:
        logger.error("--days must be >= 1")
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
        help="Log into Garmin Connect (2FA or --ticket) and output serialized garth tokens.",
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
            "Bypass Garmin SSO HTTP 429 using a one-time browser ST-... ticket "
            "or full redirect URL (omit value to prompt interactively)."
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
