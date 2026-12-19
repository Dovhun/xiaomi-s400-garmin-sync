**English** | [Українська](README.uk.md)

# s400-garmin-sync

Automated, serverless synchronization of weigh-ins from a **Xiaomi Body Composition Scale S400 Global** (`BHR7793GL`, model `yunmai.scales.ms104`) in **Xiaomi Home Cloud** to multiple independent **Garmin Connect** accounts via **GitHub Actions**.

> [!CAUTION]
> **Privacy Warning — Do NOT run `sync.yml` in a public repository!**
> GitHub Actions logs in public repositories are visible to everyone and contain weigh-in timestamps, profile aliases, and weights.
> Always create your own personal copy by clicking **Use this template → Create a new repository** and choosing **Private**.

---

## Features

- **One Xiaomi Home account → multiple Garmin Connect accounts:** Fetches scale history for `yunmai.scales.ms104` in a single cycle and routes measurements across household profiles created inside the scale (`xiaomi_member_id` → `xiaomi_member_name`) with optional weight-range safeguards (`weight_min_kg` / `weight_max_kg`).
- **No Xiaomi Home app logouts:** Authenticates strictly in memory with `XIAOMI_USER_ID` + `XIAOMI_PASS_TOKEN` (no password login).
- **Isolated pure-Python Garmin sessions:** Uses a lightweight `requests` + `requests-oauthlib` client with a dedicated `requests.Session` per profile (no `garth` / `pydantic-core` Rust dependency, runs cleanly on Raspberry Pi Zero W `armv6l`). Optionally caches refreshed OAuth2 tokens via `GARMIN_TOKEN_CACHE_DIR` (zero files written in CI when unset).
- **Stateless deduplication:** Checks existing Garmin Connect weigh-ins within ±60 seconds (using a ±1 day query buffer for timezone differences) and treats HTTP `409 Conflict` as already synced.
- **In-memory Garmin FIT 2.0 encoder:** Generates valid binary `.fit` payloads (`file_id` + `weight_scale`, CRC-16, proper FIT invalid sentinels for missing bioimpedance fields) without temporary files.
- **Configurable muscle mass metric:** Supports selecting `smm` (Skeletal Muscle Mass, default, with fallback to `slm`) or `slm` (total Muscle Mass, with fallback to `smm`) via `MUSCLE_MASS_FIELD`.
- **Per-profile error isolation:** A failure or expired token for one user never blocks other users; the run still exits with a non-zero code so GitHub Actions notifies you.
- **Built-in secret redaction:** Root `SecretMaskingFilter` masks static secrets, dynamic runtime tokens (`serviceToken`, `ssecurity`, Garmin OAuth1/OAuth2 tokens), and exception tracebacks, and silences verbose HTTP library loggers.

---

## Step-by-Step Setup

### 1. Local installation in `.venv`

Clone your **private** repository created from this template and set up Python 3.11+ (including Raspberry Pi Zero W `armv6l`).

**Windows (PowerShell):**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

> If PowerShell blocks script activation, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once and re-run `.\.venv\Scripts\Activate.ps1`.

**Linux / macOS:**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

---

### 2. Configure `.env` for Xiaomi Cloud

Copy [.env.example](.env.example) to `.env` (`.env` is gitignored) and fill in your Xiaomi Home credentials:

```env
XIAOMI_USER_ID=1000000000
XIAOMI_PASS_TOKEN='your_xiaomi_pass_token'
XIAOMI_REGION=de
LOOKBACK_DAYS=7
MUSCLE_MASS_FIELD=smm
PROFILES_FILE=profiles.json
# Optional on Raspberry Pi / local server:
# GARMIN_TOKEN_CACHE_DIR=~/.cache/s400-garmin-sync
```

> Obtain `XIAOMI_USER_ID` and `XIAOMI_PASS_TOKEN` locally using a Xiaomi Cloud token extraction tool (for example, *Xiaomi Cloud Tokens Extractor*). Wrap token values (`XIAOMI_PASS_TOKEN`, `GARMIN_TOKENS_*`) in **single quotes** `'...'` so Base64/special characters (`+`, `/`, `=`, `$`, `#`) do not break `python-dotenv` parsing. On Linux/Raspberry Pi, edit `.env` with `nano -w .env` so long token lines are not line-wrapped. Never commit `.env`, `profiles.json`, token strings, or JSON dumps.

---

### 3. Inspect scale profiles and metrics (`fetch`)

Fetch the last 14 days of weigh-ins to discover each household member's `member_id` and `name`, and compare `smm_kg` vs `slm_kg` against the Xiaomi Home app:

```bash
s400-garmin-sync fetch --days 14
```

The command prints:
1. A table of all detected Xiaomi scale user profiles (`member_id`, `name`).
2. A table of recent measurements with all metrics, including both `slm_kg` and `smm_kg` side by side.

Optionally, save the raw Xiaomi JSON **outside** the repository to inspect raw fields:

```bash
s400-garmin-sync fetch --days 14 --dump-json ../s400_raw_dump.json
```

---

### 4. Create local `profiles.json`

Copy [profiles.example.json](profiles.example.json) to `profiles.json` (`profiles.json` is gitignored) and fill in the IDs/names from step 3:

```json
[
  {
    "alias": "person_1",
    "xiaomi_member_id": "1000001",
    "xiaomi_member_name": "Person One",
    "weight_min_kg": 65.0,
    "weight_max_kg": 95.0,
    "garmin_tokens_env": "GARMIN_TOKENS_USER1"
  },
  {
    "alias": "person_2",
    "xiaomi_member_id": "1000002",
    "xiaomi_member_name": "Person Two",
    "weight_min_kg": 45.0,
    "weight_max_kg": 64.9,
    "garmin_tokens_env": "GARMIN_TOKENS_USER2"
  }
]
```

**How routing works (`router.py`):**
1. **Priority 1 (`xiaomi_member_id`):** When set, requires an exact match against the normalized `accountId` (including `"0"`). If `xiaomi_member_id` is configured and does not match, the profile will **not** fall back to name matching.
2. **Priority 2 (`xiaomi_member_name`):** Used when `xiaomi_member_id` is omitted; case- and whitespace-insensitive.
3. **Weight safeguard (`weight_min_kg` / `weight_max_kg`):** Optional min/max bounds prevent accidental weigh-ins under the wrong profile from being synced to the wrong Garmin account.
4. Guest measurements (0 matches) and ambiguous measurements (>1 match) are skipped with a warning.

---

### 5. Obtain Garmin Connect tokens (`auth-garmin`)

Garmin SSO frequently blocks direct CLI logins with Cloudflare **`HTTP 429 Too Many Requests`**. The **recommended** method is browser-assisted ticket login (`--ticket`):

1. Open a **fresh Incognito / Private browser window** and navigate to:
   ```text
   https://sso.garmin.com/portal/sso/en-US/sign-in?clientId=GCM_ANDROID_DARK&service=https%3A%2F%2Fmobile.integration.garmin.com%2Fgcm%2Fandroid
   ```
2. Sign in to the first user's Garmin Connect account (e.g. `user@example.com`, including 2FA if enabled).
3. After sign-in, copy the full redirect URL containing `?ticket=ST-...` from the address bar (if the page shows an error or blank screen, open **DevTools → Network** before submitting and copy the `https://mobile.integration.garmin.com/gcm/android?ticket=ST-...` URL or the `ST-...` ticket value).
4. **Within 1 minute** (tickets are single-use and short-lived), run:
   ```bash
   s400-garmin-sync auth-garmin --ticket
   ```
   Paste the **full redirect URL** containing `?ticket=ST-...` when prompted (not just the bare `ST-...` value — the CLI extracts `login-url` from the URL so it matches the SSO `service` URL; a bare `ST-...` defaults to `https://sso.garmin.com/sso/embed` and may fail with `401 Unauthorized`). The serialized Garmin token string (compatible with the legacy `garth` `[oauth1, oauth2]` base64-JSON format) is copied to your clipboard (or printed if you pass `--stdout`). Paste it into `GARMIN_TOKENS_USER1='...'` in `.env` (in single quotes, using `nano -w .env` on Linux) and clear your clipboard.
5. **For the second user:** Close the Incognito window, open a **brand-new Incognito / Private window** (so browser cookies do not stay logged into the first account), repeat steps 1–4, and save the token string into `GARMIN_TOKENS_USER2`.

---

### 6. Verify locally before deploying

1. **Dry run** (fetches, routes, checks Garmin duplicates, encodes `.fit` in memory, does **not** upload):
   ```bash
   s400-garmin-sync sync --dry-run --days 14
   ```
2. **Live sync:**
   ```bash
   s400-garmin-sync sync --days 14
   ```
3. **Deduplication check:** Re-run the exact same command immediately — all previously uploaded weigh-ins must report as `duplicates` with `uploaded=0`:
   ```bash
   s400-garmin-sync sync --days 14
   ```

---

### 7. Running on Raspberry Pi / Linux (`systemd.timer`)

Works even on a **Raspberry Pi Zero W (`armv6l`, 512 MB RAM, Python 3.11)** thanks to pure-Python dependencies (`requests` + `requests-oauthlib`).

1. **Create `.venv` and install wheels only** (avoids compiling anything on ARMv6):
   ```bash
   python3 -m venv .venv
   .venv/bin/python -m pip install --upgrade pip
   .venv/bin/pip install --only-binary=:all: .
   ```
   > If `pip` says no wheel is available for the local package itself, install runtime dependencies first with `--only-binary=:all:` and then install the repo with `--no-deps`:
   > ```bash
   > .venv/bin/pip install --only-binary=:all: python-dotenv requests requests-oauthlib
   > .venv/bin/pip install --no-deps .
   > ```

2. **Enable the token cache in `.env`** (edit with `nano -w .env` so long tokens stay on one line, wrapped in single quotes `'...'`):
   ```env
   GARMIN_TOKEN_CACHE_DIR=/home/<user>/.cache/s400-garmin-sync
   ```
   Tokens are saved atomically with mode `0600` only when the OAuth2 token actually refreshes (~once every 24h), minimizing SD card writes.

3. **Create `/etc/systemd/system/s400-garmin-sync.service`:**
   ```ini
   [Unit]
   Description=Sync Xiaomi S400 weigh-ins to Garmin Connect
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=oneshot
   User=<user>
   WorkingDirectory=/path/to/xiaomi-s400-garmin-sync
   ExecStart=/path/to/xiaomi-s400-garmin-sync/.venv/bin/s400-garmin-sync sync
   Nice=15
   IOSchedulingClass=idle
   ```

4. **Create `/etc/systemd/system/s400-garmin-sync.timer`:**
   ```ini
   [Unit]
   Description=Run Xiaomi S400 to Garmin sync every 2 hours

   [Timer]
   OnBootSec=5min
   OnUnitActiveSec=2h
   Persistent=true

   [Install]
   WantedBy=timers.target
   ```

5. **Enable the timer and inspect logs:**
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now s400-garmin-sync.timer
   sudo systemctl start s400-garmin-sync.service
   journalctl -u s400-garmin-sync.service -n 50 --no-pager
   ```

---

### 8. Deploy to your private GitHub repository

> [!WARNING]
> **GitHub Actions IP Rate Limiting (`HTTP 429`):** Standard GitHub-hosted runners run on Azure datacenter IPs that are frequently rate-limited by Garmin / Cloudflare with `429 Too Many Requests` on `/oauth-service/oauth/exchange/user/2.0` once the initial ~24-hour OAuth2 token expires. For reliable long-term syncing, prefer running locally from a home IP (see **Section 7** above) or use a **self-hosted runner**.

In your **Private** repository, go to **Settings → Secrets and variables → Actions** and configure:

#### Repository Secrets

| Secret name | Description |
|---|---|
| `XIAOMI_USER_ID` | Numeric Xiaomi account ID (`userId`) |
| `XIAOMI_PASS_TOKEN` | Long-lived Xiaomi `passToken` |
| `PROFILES_JSON` | Single-line minified JSON array of profiles (`[{...}]`) |
| `GARMIN_TOKENS_USER1` | Serialized Garmin token string for `person_1` |
| `GARMIN_TOKENS_USER2` | Serialized Garmin token string for `person_2` |

#### Repository Variables (optional)

| Variable name | Default | Description |
|---|---|---|
| `XIAOMI_REGION` | `de` | Xiaomi Cloud region (`de`, `cn`, `i2`, `ru`, `sg`, `us`) |
| `LOOKBACK_DAYS` | `7` | Number of days to sync on each scheduled run (`1..365`) |
| `MUSCLE_MASS_FIELD` | `smm` | Muscle mass field written to FIT (`smm` or `slm`) |
| `GARMIN_TOKEN_CACHE_DIR` | *(unset)* | Optional local directory (for Raspberry Pi / servers) to cache refreshed OAuth2 tokens (`<dir>/<alias>.json`, mode `0600`). Written atomically only when a token actually refreshes. |

#### Minifying `profiles.json` safely for `PROFILES_JSON`

Use this cross-platform Python one-liner to produce a clean, single-line JSON array:

```bash
python -c "import json, pathlib; print(json.dumps(json.loads(pathlib.Path('profiles.json').read_text(encoding='utf-8')), separators=(',', ':'), ensure_ascii=False))"
```

> [!WARNING]
> **Windows PowerShell 5.1 users:** Do **not** pipe `Get-Content profiles.json | ConvertFrom-Json | ConvertTo-Json -Compress` — PowerShell 5.1 unwraps single-element arrays into a JSON object (`{...}` instead of `[{...}]`), causing `PROFILES_JSON` validation to fail. Always use the Python one-liner above, paste the output into GitHub Secrets **without** outer quotes, and clear your clipboard afterwards.

#### First cloud test run

1. Open **Actions → Sync Xiaomi S400 to Garmin Connect → Run workflow**.
2. First run with `dry_run: true` and `days: 7`, then with `dry_run: false`.
3. Subsequent runs execute automatically every 2 hours (`17 */2 * * *`).

#### Scaling to 1, 2, or 3+ users

- **1 user:** Put a single object in `PROFILES_JSON` referencing `GARMIN_TOKENS_USER1` (you can leave `GARMIN_TOKENS_USER2` unset).
- **3+ users:**
  1. Add a new profile object in `PROFILES_JSON` with `"garmin_tokens_env": "GARMIN_TOKENS_USER3"`.
  2. Add the `GARMIN_TOKENS_USER3` repository secret.
  3. Add `GARMIN_TOKENS_USER3: ${{ secrets.GARMIN_TOKENS_USER3 }}` to the `env:` block of the sync step in [.github/workflows/sync.yml](.github/workflows/sync.yml).

---

## Maintenance & Troubleshooting

- **Garmin SSO `429 Too Many Requests` & token lifetime:**
  - `429` only affects initial interactive login via Garmin SSO; use `s400-garmin-sync auth-garmin --ticket` in a fresh Incognito window to bypass it.
  - Once created, Garmin **OAuth1 tokens typically stay valid for ~1 year**, and the client automatically refreshes short-lived **OAuth2 access tokens** when less than 60 seconds remain (or once on HTTP `401`). On a Raspberry Pi or local server, set `GARMIN_TOKEN_CACHE_DIR` (outside the git repository) to persist refreshed OAuth2 tokens with `0600` permissions and avoid redundant token exchanges. When an OAuth1 token eventually expires, one profile will fail with an auth error (without blocking other users) — simply re-run `auth-garmin --ticket` for that user and update their secret.
- **GitHub Actions 60-day schedule auto-pause:**
  - GitHub automatically disables `schedule`-triggered workflows in repositories with no commits for 60 days. When that happens, open **Actions → Sync Xiaomi S400 to Garmin Connect** and click **Enable workflow**.
- **`PROFILES_JSON must contain a non-empty JSON array of profiles (got dict / str / ...)`:**
  - `got dict`: the outer `[` `]` brackets were stripped (often caused by PowerShell 5.1 `ConvertTo-Json` or pasting a single profile object instead of an array).
  - `got str`: the JSON was wrapped in extra outer quotes when pasted into the GitHub Secret.
  - Re-generate using the Python one-liner above and verify it starts with `[` and ends with `]`.
- **Choosing `smm` vs `slm` (`MUSCLE_MASS_FIELD`):**
  - Xiaomi Home displays total muscle mass (`slm`), whereas Garmin Connect's *Muscle Mass* is closer to skeletal muscle mass (`smm`). Run `fetch` to compare both columns (`slm_kg` and `smm_kg`) and set `MUSCLE_MASS_FIELD` to whichever matches your preference.
- **GitHub Actions cron delays:**
  - Scheduled `cron` workflows on GitHub-hosted runners may start 5–30 minutes after the nominal minute during peak load; this is normal and does not affect deduplication or lookback coverage.

---

## Development & Checks

```bash
ruff check .
ruff format --check .
pytest -v
```

## License

Released under the [MIT License](LICENSE).
