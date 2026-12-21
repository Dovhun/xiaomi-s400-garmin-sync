**English** | [Українська](README.uk.md)

# s400-garmin-sync

[![CI](https://github.com/Dovhun/xiaomi-s400-garmin-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/Dovhun/xiaomi-s400-garmin-sync/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Lightweight pure-Python CLI utility that fetches body composition measurements from a **Xiaomi Body Composition Scale S400** (`yunmai.scales.ms104`) via **Xiaomi Home Cloud** and uploads them to one or more **Garmin Connect** accounts as Garmin FIT 2.0 files.
It has zero compiled or Rust dependencies (no `garth`, `pydantic`, or `curl-cffi` — only `requests`, `requests-oauthlib`, and `python-dotenv`), so it installs and runs reliably even on low-power hardware such as a **Raspberry Pi Zero W** (`armv6l`, 512 MB RAM).

---

## Features & Supported Metrics

### Key Capabilities

- **One Xiaomi account to multiple Garmin accounts:** Routes weigh-ins across household profiles using `xiaomi_member_id` (priority 1) or `xiaomi_member_name` (priority 2), with optional `weight_min_kg` / `weight_max_kg` safeguards.
- **Stateless deduplication:** Checks existing Garmin weigh-ins within ±60 seconds (queried with a ±1 day timezone buffer) and treats HTTP `409 Conflict` as already uploaded.
- **Pure-Python runtime:** Custom in-memory FIT 2.0 encoder, Xiaomi Cloud RC4 client, and Garmin OAuth1/OAuth2 client with no C/Rust build step.
- **Secure v2 token cache:** Optional local cache persists only the short-lived OAuth2 access token (`access_token`, `expires_in`, `expires_at`, `token_type`) and a SHA-256 hash of the OAuth1 identifier (`0600` permissions), omitting `refresh_token` and OAuth1 secrets, avoiding unnecessary token exchanges and reducing SD card wear.
- **Home-IP execution without `429` blocks:** Designed to run locally on a Raspberry Pi or home server via `systemd.timer` to avoid Cloudflare/Garmin datacenter rate limits.
- **Per-profile isolation:** Separate `requests.Session` instances per profile; a failure or expired token for one user never blocks other profiles, and partial upload counts are preserved.

### Metrics Encoded into FIT (`weight_scale`, message 30)

| Metric | Xiaomi Field | FIT Field (`fit_encoder.py`) | Unit / Scale |
|---|---|---|---|
| Timestamp (UTC) | `createTime` / `time` | `timestamp` (253) | UTC epoch (FIT epoch) |
| Weight | `weight` | `weight` (0) | kg (scale 100) |
| Body Fat | `bfp` | `percent_fat` (1) | % (scale 100) |
| Body Water | `bwp` | `percent_hydration` (2) | % (scale 100) |
| Bone Mass | `bmc` | `bone_mass` (4) | kg (scale 100) |
| Muscle Mass | `smm` or `slm` | `muscle_mass` (5) | kg (scale 100) |
| Physique Rating | `bt` | `physique_rating` (8) | integer (`uint8`) |
| Metabolic Age | `ma` | `metabolic_age` (10) | years (`uint8`) |
| Visceral Fat Rating | `vfl` | `visceral_fat_rating` (11) | integer (`uint8`) |
| BMI | `bmi` | `bmi` (13) | kg/m² (scale 10) |

- **Muscle mass selection (`MUSCLE_MASS_FIELD`):** Defaults to `smm` (skeletal muscle mass, with fallback to `slm`), or can be set to `slm` (total muscle mass, with fallback to `smm`).
- **Missing bioimpedance values:** Encoded as standard FIT invalid sentinels (`0xFF` / `0xFFFF`), never substituted with `0`.
- **Heart rate (`heartRate`):** Displayed by `s400-garmin-sync fetch`, but intentionally omitted from the `.fit` file because the Garmin FIT `weight_scale` message has no heart rate field.

---

## How Synchronization Works

```text
Xiaomi S400 (BLE) -> Xiaomi Home app or BLE Mesh gateway -> Xiaomi Home Cloud -> s400-garmin-sync -> Garmin Connect
```

> [!NOTE]
> **Important note about the Xiaomi S400:** The scale communicates exclusively over **Bluetooth Low Energy (BLE)** and has **no Wi-Fi**. New weigh-ins appear in Xiaomi Home Cloud only after the scale syncs with either a **Xiaomi BLE Mesh gateway** or the **Xiaomi Home mobile app** opened near the scale.

---

## Installation

**Requirements:** Python **3.11+** (tested on Python 3.11 and 3.12).

### Standard installation (Linux / macOS)

```bash
git clone https://github.com/Dovhun/xiaomi-s400-garmin-sync.git
cd xiaomi-s400-garmin-sync
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install .
```

### Raspberry Pi / ARMv6 (`armv6l`) installation without compilation

Use `--only-binary=:all:` for runtime dependencies so `pip` never attempts to compile wheels on slow or memory-constrained boards:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/pip install --only-binary=:all: python-dotenv==1.2.4 requests==2.34.2 requests-oauthlib==2.0.0
.venv/bin/pip install --no-deps .
```

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install .
```

---

## Configuration

### 1. Xiaomi Home Cloud credentials (`.env`)

1. Copy `.env.example` to `.env` (`.env` is gitignored) and restrict permissions on Linux/macOS:
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```
2. Extract your Xiaomi account `XIAOMI_USER_ID` (numeric user ID) and long-lived `XIAOMI_PASS_TOKEN` locally using a Xiaomi Cloud token extractor (for example, *Xiaomi Cloud Tokens Extractor*). Using `passToken` authenticates in memory and does not log out the Xiaomi Home mobile app.
3. Set `XIAOMI_REGION` to match your Xiaomi Home app region: `de` (default, Europe), `us`, `sg`, `ru`, `i2`, or `cn` (Mainland China; requires numeric `XIAOMI_USER_ID`).

> [!WARNING]
> **Editing `.env` safely:** Always wrap `XIAOMI_PASS_TOKEN` and `GARMIN_TOKENS_*` values in **single quotes** (`'...'`) so Base64 and special characters (`+`, `/`, `=`, `$`, `#`) do not break `python-dotenv` parsing. On Linux / Raspberry Pi, always open `.env` with `nano -w .env` (`-w` disables soft line-wrapping) so long Base64 token lines are never split across multiple lines.

Verify Xiaomi connectivity and inspect scale members and recent weigh-ins:

```bash
s400-garmin-sync fetch --days 14
```

### 2. Garmin Connect authentication (`auth-garmin`)

Direct username/password CLI logins to Garmin SSO are frequently blocked by Cloudflare (`429 Too Many Requests`). Authenticate via a browser-issued one-time SSO ticket instead:

1. Run (interactive prompt is recommended over passing `--ticket VALUE` on the command line so the ticket is not recorded in shell history or `ps`; use `--ticket -` to read from stdin):
   ```bash
   s400-garmin-sync auth-garmin
   ```
2. Open the printed Garmin SSO URL in a **fresh Incognito / Private browser window** and sign in (including 2FA if enabled).
3. Copy the **full redirect URL** containing `?ticket=ST-...` from the browser address bar (or from **DevTools → Network** if the browser shows a blank/error page on `mobile.integration.garmin.com`).
4. Paste the full redirect URL into the CLI prompt **within ~1 minute** (Garmin `ST-...` tickets are single-use and expire rapidly).
   - The CLI automatically extracts `login-url` from the full redirect URL (`https://mobile.integration.garmin.com/gcm/android` or `https://sso.garmin.com/sso/embed`) so it matches the SSO `service` parameter. Pasting only a bare `ST-...` defaults to `https://sso.garmin.com/sso/embed` and will fail with `401 Unauthorized` if the ticket was issued for another service URL.
   - The resulting serialized token string is copied to your clipboard (or printed when `--stdout` is passed). Paste it into `GARMIN_TOKENS_USER1='...'` in `.env` and clear your clipboard (and clipboard history/sync such as Win+V if enabled, or pass `--stdout` to skip the clipboard).
5. For a second household member, close the Incognito window, open a **new** Incognito window, repeat steps 1–4, and save the token into `GARMIN_TOKENS_USER2='...'`.

### 3. Household profiles (`profiles.json`)

Copy `profiles.example.json` to `profiles.json` (`profiles.json` and `profiles.*.json` are gitignored; restrict with `chmod 600 profiles.json` on Linux/macOS) and fill in the `xiaomi_member_id` values discovered via `fetch`:

```json
[
  {
    "alias": "alice",
    "xiaomi_member_id": "1000001",
    "xiaomi_member_name": "Alice",
    "weight_min_kg": 45.0,
    "weight_max_kg": 68.0,
    "garmin_tokens_env": "GARMIN_TOKENS_USER1"
  },
  {
    "alias": "bob",
    "xiaomi_member_id": "1000002",
    "xiaomi_member_name": "Bob",
    "weight_min_kg": 68.1,
    "weight_max_kg": 100.0,
    "garmin_tokens_env": "GARMIN_TOKENS_USER2"
  }
]
```

**Routing rules:**
- **Priority 1 (`xiaomi_member_id`):** Exact match against normalized `accountId` (including `"0"`). When configured on a profile, a non-matching ID never falls back to name matching.
- **Priority 2 (`xiaomi_member_name`):** Case- and whitespace-insensitive match when `xiaomi_member_id` is omitted.
- **Weight bounds (`weight_min_kg`, `weight_max_kg`):** Optional positive finite numbers; out-of-range measurements are rejected to prevent cross-profile pollution.
- Measurements matching 0 profiles (guests) or more than 1 profile (ambiguous) are skipped with a warning.

### 4. Environment variables reference

| Variable | Required | Default | Description |
|---|---|---|---|
| `XIAOMI_USER_ID` | Yes | — | Xiaomi account ID (`userId`; must be numeric for `cn`) |
| `XIAOMI_PASS_TOKEN` | Yes | — | Long-lived Xiaomi `passToken` (wrap in `'...'`) |
| `XIAOMI_REGION` | No | `de` | Xiaomi Cloud region: `cn`, `de`, `i2`, `ru`, `sg`, `us` |
| `LOOKBACK_DAYS` | No | `7` | Lookback window in days (`1..365`) |
| `MUSCLE_MASS_FIELD` | No | `smm` | FIT muscle mass source: `smm` (skeletal) or `slm` (total) |
| `PROFILES_FILE` | No | `profiles.json` | Path to local JSON profiles file (used if `PROFILES_JSON` is unset) |
| `PROFILES_JSON` | No | *(unset)* | Minified JSON array of profiles; takes priority over `PROFILES_FILE` |
| `GARMIN_TOKENS_*` | Yes (per profile) | — | Serialized Garmin tokens for the env name set in `garmin_tokens_env` (e.g., `GARMIN_TOKENS_USER1`, `GARMIN_TOKENS_USER2`) |
| `GARMIN_TOKEN_CACHE_DIR` | No | *(unset)* | Local directory for v2 OAuth2 token cache (recommended on Raspberry Pi / servers; leave unset in CI) |
| `GARMIN_OAUTH_CONSUMER_KEY` | No | *(unset)* | Optional local override for Garmin OAuth1 consumer key (avoids runtime fetch from S3; requires `GARMIN_OAUTH_CONSUMER_SECRET`) |
| `GARMIN_OAUTH_CONSUMER_SECRET` | No | *(unset)* | Optional local override for Garmin OAuth1 consumer secret (requires `GARMIN_OAUTH_CONSUMER_KEY`) |

---

## CLI Usage

The entry point is `s400-garmin-sync` (or `python -m s400_garmin_sync`).

| Command | Flags | Description |
|---|---|---|
| `fetch` | `--days N` (`1..365`), `--dump-json PATH` | Lists scale members and recent measurements from Xiaomi Cloud; optionally writes raw JSON atomically (`0600` on POSIX, refusing symlinks) |
| `auth-garmin` | `[--ticket [VALUE\|-]]`, `--domain garmin.com\|garmin.cn`, `--stdout` | Exchanges a one-time Garmin SSO redirect URL / `ST-...` ticket (interactive prompt recommended, or `-` via stdin) for serialized tokens |
| `sync` | `--dry-run`, `--days N` (`1..365`) | Fetches weigh-ins, routes across profiles, deduplicates, encodes FIT in memory, and uploads to Garmin Connect |

### Common examples

```bash
# Inspect Xiaomi scale members and measurements from the last 14 days
s400-garmin-sync fetch --days 14

# Save raw Xiaomi JSON outside the repository for debugging (written with mode 0600)
s400-garmin-sync fetch --days 14 --dump-json /tmp/s400_dump.json

# Generate Garmin tokens interactively and print to stdout (useful over SSH / avoids clipboard history)
s400-garmin-sync auth-garmin --stdout

# Generate tokens for a Mainland China Garmin account
s400-garmin-sync auth-garmin --domain garmin.cn --stdout

# Full dry-run (no uploads to Garmin Connect)
s400-garmin-sync sync --dry-run --days 14

# Live sync using LOOKBACK_DAYS from .env (or override with --days)
s400-garmin-sync sync
```

---

## Automation

### Recommended: Raspberry Pi / Linux (`systemd.timer`)

Running on a home server or Raspberry Pi uses your residential IP and local v2 token cache, avoiding datacenter `429` blocks.

1. **Prepare the installation directory, permissions, and token cache** (replace `youruser` with your Linux username):
   ```bash
   sudo mkdir -p /srv/s400-garmin-sync/token_cache
   sudo chown -R youruser:youruser /srv/s400-garmin-sync
   chmod 700 /srv/s400-garmin-sync/token_cache
   ```
   Clone the repository into `/srv/s400-garmin-sync`, create `.venv`, configure `.env` (`nano -w /srv/s400-garmin-sync/.env`) and `profiles.json`, restrict file permissions so secrets are readable only by `youruser`, and enable the cache (plus optional local OAuth consumer credentials to avoid fetching from external S3) in `.env`:
   ```bash
   chmod 600 /srv/s400-garmin-sync/.env /srv/s400-garmin-sync/profiles.json
   ```
   ```env
   GARMIN_TOKEN_CACHE_DIR=/srv/s400-garmin-sync/token_cache
   # Optional: avoid fetching OAuth consumer credentials from external S3 at runtime
   # GARMIN_OAUTH_CONSUMER_KEY='...'
   # GARMIN_OAUTH_CONSUMER_SECRET='...'
   ```

2. **Create `/etc/systemd/system/s400-garmin-sync.service`:**
   ```ini
   [Unit]
   Description=Sync Xiaomi S400 weigh-ins to Garmin Connect
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=oneshot
   User=youruser
   WorkingDirectory=/srv/s400-garmin-sync
   ExecStart=/srv/s400-garmin-sync/.venv/bin/s400-garmin-sync sync
   Nice=15
   IOSchedulingClass=idle
   UMask=0077
   NoNewPrivileges=true
   PrivateTmp=true
   ProtectSystem=strict
   ProtectHome=true
   ReadWritePaths=/srv/s400-garmin-sync/token_cache
   ```

   > [!NOTE]
   > If your installation or `.venv` lives under `/home/...` instead of `/srv/s400-garmin-sync`, replace `ProtectHome=true` with `ProtectHome=read-only` (keeping `ReadWritePaths` pointing to your `token_cache` directory) so systemd allows reading the project and `.venv`.

3. **Create `/etc/systemd/system/s400-garmin-sync.timer`:**
   ```ini
   [Unit]
   Description=Run Xiaomi S400 to Garmin Connect sync every 2 hours

   [Timer]
   OnBootSec=5min
   OnUnitActiveSec=2h
   RandomizedDelaySec=10min
   Persistent=true

   [Install]
   WantedBy=timers.target
   ```

4. **Enable the timer, trigger a test run, and inspect logs:**
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now s400-garmin-sync.timer
   sudo systemctl start s400-garmin-sync.service
   systemctl list-timers s400-garmin-sync.timer
   journalctl -u s400-garmin-sync.service -n 50 --no-pager
   ```

### Alternative: GitHub Actions

> [!CAUTION]
> **Privacy:** Never run `.github/workflows/sync.yml` in a **public** repository — workflow logs contain weigh-in timestamps, profile aliases, and weights. Always use a **private** repository (`sync.yml` also checks repository visibility via the GitHub REST API before loading secrets or checking out code, and uses `persist-credentials: false`).

> [!WARNING]
> **Garmin `429 Too Many Requests` on GitHub-hosted runners:** Standard GitHub Actions runners use Azure datacenter IPs that are frequently rate-limited by Garmin / Cloudflare with `429 Too Many Requests` when refreshing the ~24-hour OAuth2 access token (`POST /oauth-service/oauth/exchange/user/2.0`). For reliable unattended syncing, run on a home server / Raspberry Pi (`systemd.timer` above) or attach a **self-hosted runner**.

If you still want to use `.github/workflows/sync.yml` (runs every 2 hours via `17 */2 * * *` and supports manual `workflow_dispatch` with `dry_run` and `days` inputs), configure these in **Settings → Secrets and variables → Actions** of your private repository:

- **Secrets:** `XIAOMI_USER_ID`, `XIAOMI_PASS_TOKEN`, `PROFILES_JSON`, `GARMIN_TOKENS_USER1`, `GARMIN_TOKENS_USER2` (leave `GARMIN_TOKENS_USER2` empty if syncing 1 user; add extra secrets to `sync.yml` `env:` for 3+ users). Optional secrets `GARMIN_OAUTH_CONSUMER_KEY` and `GARMIN_OAUTH_CONSUMER_SECRET` can also be set to avoid runtime fetches from external S3.
- **Variables (optional):** `XIAOMI_REGION` (default `de`), `LOOKBACK_DAYS` (default `7`), `MUSCLE_MASS_FIELD` (default `smm`). Do **not** set `GARMIN_TOKEN_CACHE_DIR` on ephemeral CI runners.

Generate a single-line minified `PROFILES_JSON` safely on any OS (avoids PowerShell 5.1 unwrapping single-item JSON arrays):

```bash
python -c "import json, pathlib; print(json.dumps(json.loads(pathlib.Path('profiles.json').read_text(encoding='utf-8')), separators=(',', ':'), ensure_ascii=False))"
```

---

## Security & Token Cache

- **Disk token cache v2 (`GARMIN_TOKEN_CACHE_DIR`):** Stores only `{"version": 2, "oauth1_token_sha256": "...", "oauth2_token": {"token_type": ..., "access_token": ..., "expires_in": ..., "expires_at": ...}}`. Long-lived OAuth1 secrets (`oauth_token`, `oauth_token_secret`, `mfa_token`) and OAuth2 `refresh_token` fields are **never** written to disk. Cache ownership is verified using constant-time `hmac.compare_digest` against the SHA-256 digest of the active OAuth1 token; cache reads validate `os.lstat` (rejecting symlinks and files > 64 KiB) and warn on permissive POSIX modes, while legacy or corrupt cache files are ignored and safely overwritten on the next refresh.
- **Atomic writes & filesystem permissions:** Both token cache files and `fetch --dump-json` outputs are written atomically via `tempfile.mkstemp` + `os.fchmod(..., 0o600)` + `fsync` + `os.replace`, refusing symlinks. Cache filenames truncate sanitized aliases to 64 characters, append an 8-character SHA-256 hash (`<alias>-<hash>.json`), and enforce `is_relative_to(base_dir)` to prevent path traversal, `ENAMETOOLONG`, and alias collisions. On POSIX, `config.py` loads `.env` strictly from the current working directory (without traversing parent directories) and warns if `.env` or `PROFILES_FILE` is readable by group/others (`mode & 0o077 != 0`).
- **Domain, redirect, & payload allowlists:** Garmin API/OAuth domains are strictly restricted to `garmin.com` and `garmin.cn`, and Xiaomi API regions are validated against `SUPPORTED_XIAOMI_REGIONS` in `xiaomi_home_base_url()`. All API and OAuth HTTP requests pass `allow_redirects=False` and reject `3xx` redirects. Xiaomi `serviceLogin` redirects must use `https://` on `mi.com` or `xiaomi.com` before `clientSign` is sent. Runtime `OAUTH_CONSUMER_URL` fetches stream at most 16 KiB and validate key/secret length and character set.
- **Secret redaction:** Root `SecretMaskingFilter` redacts registered secrets (raw, whitespace-trimmed, and URL-encoded forms, including CI `::add-mask::`), sensitive key/value patterns (`passToken`, `serviceToken`, `ssecurity`, `oauth_token`, `oauth_token_secret`, `oauth_signature`, `mfa_token`, `access_token`, `refresh_token`, `consumer_secret`, `clientSign`, `ticket`, `Authorization`, `Cookie`, `Bearer`), sensitive Xiaomi session cookies (`serviceToken`, `*_slh`, `*_ph`), exception tracebacks, and error strings printed to `stdout` in the sync summary. Verbose HTTP library loggers are pinned to `WARNING`.
- **Rate-limit safety:** HTTP `401`, `403`, and `429` are never retried (except a single non-nested OAuth2 token refresh on `401`). Bounded exponential backoff applies strictly to transient network and `5xx` errors.

---

## Troubleshooting

1. **Xiaomi authentication fails with `登录验证失败` or `code 70016`:**
   - Ensure `XIAOMI_PASS_TOKEN` in `.env` is wrapped in single quotes (`'...'`) so `+`, `/`, `=`, `$`, `#` are preserved verbatim.
   - Check that the token was not split across two lines by a text editor (always edit `.env` with `nano -w .env`).
   - Verify `XIAOMI_USER_ID` matches the numeric account ID and `XIAOMI_REGION` matches your Xiaomi Home app server.
   - If you logged out of the Xiaomi web/app session or changed 2FA/password, extract a fresh `passToken`.

2. **Garmin `401 Unauthorized` during `s400-garmin-sync auth-garmin --ticket`:**
   - Garmin `ST-...` tickets are **single-use** and expire in roughly **1 minute**. Open a fresh Incognito window and exchange the ticket immediately.
   - Paste the **full redirect URL** (e.g. `https://mobile.integration.garmin.com/gcm/android?ticket=ST-...`), not just the bare `ST-...` token. A bare ticket defaults `login-url` to `https://sso.garmin.com/sso/embed`, which causes `401` if the ticket was issued for `gcm/android`.
   - For China accounts, pass `--domain garmin.cn`.

3. **Garmin `429 Too Many Requests` in GitHub Actions:**
   - Azure datacenter IPs used by GitHub-hosted runners are frequently throttled by Garmin/Cloudflare when refreshing expired OAuth2 tokens (`oauth/exchange/user/2.0`).
   - Move scheduled syncs to a Raspberry Pi / home Linux host with `systemd.timer` and `GARMIN_TOKEN_CACHE_DIR` enabled, or use a self-hosted GitHub Actions runner on your home network.

4. **Sync reports `OK` (`uploaded=0`), but new weigh-ins do not appear in Garmin Connect:**
   - Because the Xiaomi S400 has no Wi-Fi, offline weigh-ins remain on the scale until a Xiaomi BLE Mesh gateway or the Xiaomi Home mobile app syncs them to Xiaomi Home Cloud.
   - Open the Xiaomi Home app near the scale to flush pending weigh-ins, confirm they appear in `s400-garmin-sync fetch --days 7`, and verify the `member_id` and weight fall inside the profile's configured `weight_min_kg` / `weight_max_kg` range.

---

## Development & Testing

Install development dependencies (`mypy`, `pytest`, `ruff` are in `[project.optional-dependencies] dev` only and are never installed on normal `pip install .`):

```bash
pip install -e ".[dev]"
```

For hash-verified installs (matching `.github/workflows/ci.yml` and `.github/workflows/sync.yml`), use `requirements-build.lock` with `requirements-dev.lock` or `requirements.lock`:

```bash
python -m pip install --require-hashes -r requirements-build.lock -r requirements-dev.lock
python -m pip install --no-deps --no-build-isolation -e .
```

Run the full local verification suite (matching `.github/workflows/ci.yml` across Python 3.11 and 3.12):

```bash
ruff check .
ruff format --check .
mypy src tests
pytest -v
```

## License

Released under the [MIT License](LICENSE).
