[English](README.md) | **Українська**

# s400-garmin-sync

[![CI](https://github.com/Dovhun/xiaomi-s400-garmin-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/Dovhun/xiaomi-s400-garmin-sync/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Легка CLI-утиліта на чистому Python, яка забирає вимірювання складу тіла з ваг **Xiaomi Body Composition Scale S400** (`yunmai.scales.ms104`) із **Xiaomi Home Cloud** і завантажує їх в один або кілька акаунтів **Garmin Connect** у форматі Garmin FIT 2.0.
Проєкт не має жодних скомпільованих чи Rust-залежностей (без `garth`, `pydantic` і `curl-cffi` — лише `requests`, `requests-oauthlib` і `python-dotenv`), тому стабільно встановлюється та працює навіть на слабких пристроях на кшталт **Raspberry Pi Zero W** (`armv6l`, 512 МБ RAM).

---

## Можливості та підтримувані метрики

### Ключові переваги

- **Один акаунт Xiaomi — кілька акаунтів Garmin:** маршрутизація зважувань між профілями членів родини за `xiaomi_member_id` (пріоритет 1) або `xiaomi_member_name` (пріоритет 2) з опціональними межами ваги `weight_min_kg` / `weight_max_kg`.
- **Пропуск дублікатів без локальної БД:** перевіряє наявні записи в Garmin Connect у межах ±60 секунд (із буфером ±1 день для часових поясів) і трактує HTTP `409 Conflict` як уже завантажене вимірювання.
- **Чистий Python:** власний in-memory кодувальник FIT 2.0, RC4-клієнт Xiaomi Home Cloud і клієнт Garmin OAuth1/OAuth2 без компіляції C/Rust.
- **Безпечний кеш токенів v2:** опціональний локальний кеш зберігає лише короткоживучий OAuth2-токен і SHA-256 хеш OAuth1-ідентифікатора (права `0600`), зменшуючи кількість обмінів токенів і записів на SD-карту.
- **Локальний запуск без `429`:** розрахована на роботу з домашнього сервера або Raspberry Pi через `systemd.timer` без блокувань IP датацентрів з боку Cloudflare/Garmin.
- **Ізоляція профілів:** окремий `requests.Session` для кожного користувача; збій або прострочений токен одного профілю не блокує інші, а лічильники частково завантажених записів зберігаються.

### Метрики, що кодуються у FIT (`weight_scale`, повідомлення 30)

| Метрика | Поле Xiaomi | Поле FIT (`fit_encoder.py`) | Одиниці / масштаб |
|---|---|---|---|
| Мітка часу (UTC) | `createTime` / `time` | `timestamp` (253) | UTC epoch (FIT epoch) |
| Вага | `weight` | `weight` (0) | кг (scale 100) |
| Відсоток жиру | `bfp` | `percent_fat` (1) | % (scale 100) |
| Відсоток води | `bwp` | `percent_hydration` (2) | % (scale 100) |
| Кісткова маса | `bmc` | `bone_mass` (4) | кг (scale 100) |
| М'язова маса | `smm` або `slm` | `muscle_mass` (5) | кг (scale 100) |
| Тип статури | `bt` | `physique_rating` (8) | ціле число (`uint8`) |
| Метаболічний вік | `ma` | `metabolic_age` (10) | роки (`uint8`) |
| Вісцеральний жир | `vfl` | `visceral_fat_rating` (11) | ціле число (`uint8`) |
| ІМТ (BMI) | `bmi` | `bmi` (13) | кг/м² (scale 10) |

- **Вибір м'язової маси (`MUSCLE_MASS_FIELD`):** за замовчуванням `smm` (скелетна м'язова маса з фолбеком на `slm`), або `slm` (загальна м'язова маса з фолбеком на `smm`).
- **Відсутні біоімпедансні показники:** записуються як стандартні FIT invalid sentinels (`0xFF` / `0xFFFF`), ніколи не підміняються нулями (`0`).
- **Пульс (`heartRate`):** показується в таблиці команди `s400-garmin-sync fetch`, але навмисно не кодується у `.fit`, оскільки специфікація FIT `weight_scale` не містить поля пульсу.

---

## Як працює синхронізація

```text
Xiaomi S400 (BLE) -> застосунок Xiaomi Home або BLE Mesh-шлюз -> Xiaomi Home Cloud -> s400-garmin-sync -> Garmin Connect
```

> [!NOTE]
> **Важлива особливість ваг Xiaomi S400:** ваги працюють виключно через **Bluetooth Low Energy (BLE)** і **не мають Wi-Fi**. Нові зважування потрапляють у Xiaomi Home Cloud лише після того, як їх забере **BLE Mesh-шлюз Xiaomi** або ви періодично відкриєте **застосунок Xiaomi Home** поруч із вагами.

---

## Встановлення

**Вимоги:** Python **3.11+** (перевіряється в CI на Python 3.11 і 3.12).

### Стандартне встановлення (Linux / macOS)

```bash
git clone https://github.com/Dovhun/xiaomi-s400-garmin-sync.git
cd xiaomi-s400-garmin-sync
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install .
```

### Встановлення на Raspberry Pi / ARMv6 (`armv6l`) без компіляції

Використовуйте `--only-binary=:all:` для runtime-залежностей, щоб `pip` гарантовано ставив готові wheel-пакети і нічого не намагався компілювати на слабкій платі:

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

## Налаштування

### 1. Облікові дані Xiaomi Home Cloud (`.env`)

1. Скопіюйте `.env.example` у `.env` (файл `.env` у `.gitignore`):
   ```bash
   cp .env.example .env
   ```
2. Локально отримайте числовий `XIAOMI_USER_ID` (`userId`) та довгоживучий `XIAOMI_PASS_TOKEN` за допомогою утиліти витягання токенів Xiaomi Cloud (наприклад, *Xiaomi Cloud Tokens Extractor*). Авторизація через `passToken` відбувається в пам'яті й не розлогінює мобільний застосунок Xiaomi Home.
3. Вкажіть `XIAOMI_REGION` відповідно до регіону вашого акаунта Xiaomi Home: `de` (за замовчуванням, Європа), `us`, `sg`, `ru`, `i2` або `cn` (Китай; для `cn` обов'язковий числовий `XIAOMI_USER_ID`).

> [!WARNING]
> **Безпечне редагування `.env`:** Завжди беріть значення `XIAOMI_PASS_TOKEN` і `GARMIN_TOKENS_*` в **одинарні лапки** (`'...'`), щоб символи Base64 і спецсимволи (`+`, `/`, `=`, `$`, `#`) не ламали парсинг `python-dotenv`. На Linux / Raspberry Pi завжди редагуйте файл командою `nano -w .env` (прапорець `-w` вимикає автоперенесення рядків), щоб редактор не розривав довгі Base64-токени.

Перевірте підключення до Xiaomi та дізнайтеся `member_id` членів родини:

```bash
s400-garmin-sync fetch --days 14
```

### 2. Авторизація Garmin Connect (`auth-garmin`)

Прямий вхід за логіном/паролем із CLI до Garmin SSO часто блокується Cloudflare (`429 Too Many Requests`). Використовуйте браузерну авторизацію через одноразовий квиток:

1. Запустіть:
   ```bash
   s400-garmin-sync auth-garmin --ticket
   ```
2. Відкрийте виведений URL Garmin SSO у **новому вікні Incognito / Приватного перегляду** та увійдіть в акаунт (включно з 2FA, якщо увімкнена).
3. Після входу скопіюйте **повний URL редиректу**, що містить `?ticket=ST-...`, з адресного рядка браузера (або з **DevTools → Network**, якщо сторінка `mobile.integration.garmin.com` показує порожній екран чи помилку).
4. Вставте повний URL редиректу в консоль **протягом ~1 хвилини** (квитки `ST-...` одноразові й дуже швидко прострочуються).
   - CLI автоматично визначає `login-url` із повного URL редиректу (`https://mobile.integration.garmin.com/gcm/android` або `https://sso.garmin.com/sso/embed`), щоб він збігався із `service`-URL. Якщо вставити лише «голий» `ST-...`, за замовчуванням підставиться `https://sso.garmin.com/sso/embed`, що призведе до `401 Unauthorized` для квитка з іншого сервісу.
   - Серіалізований рядок токена копіюється в буфер обміну (або друкується в консоль із прапорцем `--stdout`). Вставте його в `GARMIN_TOKENS_USER1='...'` у `.env` і очистіть буфер обміну.
5. Для другого користувача закрийте вікно Incognito, відкрийте **нове** вікно Incognito, повторіть кроки 1–4 і збережіть токен у `GARMIN_TOKENS_USER2='...'`.

### 3. Профілі користувачів (`profiles.json`)

Скопіюйте `profiles.example.json` у `profiles.json` (файл у `.gitignore`) і підставте реальні `xiaomi_member_id`, отримані командою `fetch`:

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

**Правила маршрутизації:**
- **Пріоритет 1 (`xiaomi_member_id`):** точний збіг із нормалізованим `accountId` (включно з `"0"`). Якщо `xiaomi_member_id` задано, при розбіжності ID переходу на пошук за іменем немає.
- **Пріоритет 2 (`xiaomi_member_name`):** збіг без урахування регістру й зайвих пробілів, якщо `xiaomi_member_id` не вказано.
- **Межі ваги (`weight_min_kg`, `weight_max_kg`):** опціональні додатні скінченні числа; зважування поза межами відхиляються, щоб захистити чужий акаунт Garmin від випадкових записів.
- Зважування, які підійшли під 0 профілів (гості) або >1 профіль (неоднозначні), пропускаються з попередженням у лог.

### 4. Таблиця змінних середовища

| Змінна | Обов'язкова | За замовчуванням | Опис |
|---|---|---|---|
| `XIAOMI_USER_ID` | Так | — | ID акаунта Xiaomi (`userId`; для регіону `cn` обов'язково числовий) |
| `XIAOMI_PASS_TOKEN` | Так | — | Довгоживучий `passToken` Xiaomi (брати в `'...'`) |
| `XIAOMI_REGION` | Ні | `de` | Регіон Xiaomi Cloud: `cn`, `de`, `i2`, `ru`, `sg`, `us` |
| `LOOKBACK_DAYS` | Ні | `7` | Глибина вибірки у днях (`1..365`) |
| `MUSCLE_MASS_FIELD` | Ні | `smm` | Джерело м'язової маси для FIT: `smm` (скелетна) або `slm` (загальна) |
| `PROFILES_FILE` | Ні | `profiles.json` | Шлях до локального файлу профілів (якщо не задано `PROFILES_JSON`) |
| `PROFILES_JSON` | Ні | *(не задано)* | Мініфікований JSON-масив профілів; має пріоритет над `PROFILES_FILE` |
| `GARMIN_TOKENS_*` | Так (на профіль) | — | Серіалізовані токени Garmin для змінної з поля `garmin_tokens_env` (наприклад, `GARMIN_TOKENS_USER1`, `GARMIN_TOKENS_USER2`) |
| `GARMIN_TOKEN_CACHE_DIR` | Ні | *(не задано)* | Локальна директорія кешу OAuth2-токенів v2 (рекомендовано на Raspberry Pi / сервері; не задавати в CI) |
| `GARMIN_OAUTH_CONSUMER_KEY` | Ні | *(не задано)* | Опціональне локальне перевизначення OAuth1 consumer key Garmin (прибирає звернення до зовнішнього S3; задається разом із `GARMIN_OAUTH_CONSUMER_SECRET`) |
| `GARMIN_OAUTH_CONSUMER_SECRET` | Ні | *(не задано)* | Опціональне локальне перевизначення OAuth1 consumer secret Garmin (задається разом із `GARMIN_OAUTH_CONSUMER_KEY`) |

---

## Використання CLI

Точка входу — `s400-garmin-sync` (або `python -m s400_garmin_sync`).

| Підкоманда | Прапорці | Опис |
|---|---|---|
| `fetch` | `--days N` (`1..365`), `--dump-json PATH` | Виводить профілі ваг і останні зважування з Xiaomi Cloud; опціонально зберігає сирий JSON (`0600` на POSIX) |
| `auth-garmin` | `--ticket [VALUE]`, `--domain garmin.com\|garmin.cn`, `--stdout` | Обмінює одноразовий URL редиректу / квиток `ST-...` Garmin SSO на серіалізовані токени |
| `sync` | `--dry-run`, `--days N` (`1..365`) | Завантажує зважування, маршрутизує по профілях, пропускає дублікати, кодує FIT у пам'яті та відправляє в Garmin Connect |

### Основні приклади

```bash
# Переглянути профілі ваг і вимірювання за останні 14 днів
s400-garmin-sync fetch --days 14

# Зберегти сирий JSON поза репозиторієм для діагностики (права 0600)
s400-garmin-sync fetch --days 14 --dump-json /tmp/s400_dump.json

# Отримати токени Garmin інтерактивно з виводом у stdout (зручно по SSH)
s400-garmin-sync auth-garmin --ticket --stdout

# Отримати токени для китайського акаунта Garmin
s400-garmin-sync auth-garmin --domain garmin.cn --ticket --stdout

# Пробний запуск без завантаження у Garmin Connect
s400-garmin-sync sync --dry-run --days 14

# Бойова синхронізація (глибина береться з LOOKBACK_DAYS або --days)
s400-garmin-sync sync
```

---

## Автоматизація

### Рекомендований спосіб: Raspberry Pi / Linux (`systemd.timer`)

Запуск із домашнього сервера або Raspberry Pi працює з домашньої IP-адреси й використовує локальний кеш токенів v2, уникаючи блокувань `429` для датацентрів.

1. **Підготуйте директорію проєкту та кеш токенів** (замініть `youruser` на вашого користувача Linux):
   ```bash
   sudo mkdir -p /srv/s400-garmin-sync/token_cache
   sudo chown -R youruser:youruser /srv/s400-garmin-sync
   chmod 700 /srv/s400-garmin-sync/token_cache
   ```
   Клонуйте репозиторій у `/srv/s400-garmin-sync`, створіть `.venv`, налаштуйте `.env` (`nano -w /srv/s400-garmin-sync/.env`) і `profiles.json`, а в `.env` увімкніть кеш:
   ```env
   GARMIN_TOKEN_CACHE_DIR=/srv/s400-garmin-sync/token_cache
   ```

2. **Створіть `/etc/systemd/system/s400-garmin-sync.service`:**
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
   ```

3. **Створіть `/etc/systemd/system/s400-garmin-sync.timer`:**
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

4. **Активуйте таймер, виконайте тестовий запуск і перевірте логи:**
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now s400-garmin-sync.timer
   sudo systemctl start s400-garmin-sync.service
   systemctl list-timers s400-garmin-sync.timer
   journalctl -u s400-garmin-sync.service -n 50 --no-pager
   ```

### Альтернатива: GitHub Actions

> [!CAUTION]
> **Приватність:** Ніколи не запускайте `.github/workflows/sync.yml` у **публічному** репозиторії — логи Actions містять дати зважувань, аліаси профілів і вагу. Завжди використовуйте **приватний** репозиторій.

> [!WARNING]
> **Обмеження Garmin `429 Too Many Requests` на хмарних раннерах GitHub:** Стандартні раннери GitHub Actions працюють з IP-адрес датацентрів Azure, які Garmin / Cloudflare часто обмежують відповіддю `429 Too Many Requests` при оновленні 24-годинного OAuth2-токена (`POST /oauth-service/oauth/exchange/user/2.0`). Для стабільної роботи використовуйте домашній сервер / Raspberry Pi (`systemd.timer` вище) або **self-hosted runner**.

Якщо все ж використовуєте `.github/workflows/sync.yml` (запускається кожні 2 години за `17 */2 * * *` та підтримує ручний `workflow_dispatch` із параметрами `dry_run` і `days`), задайте в **Settings → Secrets and variables → Actions** вашого приватного репозиторію:

- **Secrets:** `XIAOMI_USER_ID`, `XIAOMI_PASS_TOKEN`, `PROFILES_JSON`, `GARMIN_TOKENS_USER1`, `GARMIN_TOKENS_USER2` (для 1 користувача залиште `GARMIN_TOKENS_USER2` порожнім; для 3+ користувачів додайте відповідні секрети в блок `env:` у `sync.yml`).
- **Variables (опціонально):** `XIAOMI_REGION` (за замовчуванням `de`), `LOOKBACK_DAYS` (за замовчуванням `7`), `MUSCLE_MASS_FIELD` (за замовчуванням `smm`). Не задавайте `GARMIN_TOKEN_CACHE_DIR` на ефемерних раннерах CI.

Однорядкова мініфікація `profiles.json` для `PROFILES_JSON` на будь-якій ОС (уникає багу PowerShell 5.1, який розгортає масив з 1 елемента в об'єкт):

```bash
python -c "import json, pathlib; print(json.dumps(json.loads(pathlib.Path('profiles.json').read_text(encoding='utf-8')), separators=(',', ':'), ensure_ascii=False))"
```

---

## Безпека та кеш токенів

- **Дисковий кеш формату v2 (`GARMIN_TOKEN_CACHE_DIR`):** зберігає лише `{"version": 2, "oauth1_token_sha256": "...", "oauth2_token": {...}}`. Довгоживучі секрети OAuth1 (`oauth_token`, `oauth_token_secret`, `mfa_token`) **ніколи** не записуються на диск. Належність кешу перевіряється за SHA-256 хешем через `hmac.compare_digest`; старі або пошкоджені файли кешу ігноруються й безпечно перезаписуються при наступному оновленні.
- **Атомарний запис і права доступу:** запис відбувається через `tempfile.mkstemp` + `fsync` + `os.replace` із правами `0700` на директорію та `0600` на файли кешу. Імена файлів мають 8-символьний SHA-256 суфікс аліасу (`<alias>-<hash>.json`) і проходять перевірку `is_relative_to(base_dir)` для захисту від колізій та path traversal.
- **Allowlist доменів і редиректів:** домени Garmin обмежено виключно `garmin.com` і `garmin.cn`. Редиректи Xiaomi `serviceLogin` перед надсиланням `clientSign` перевіряються на `https://` та домени `mi.com` / `xiaomi.com`.
- **Маскування секретів:** глобальний `SecretMaskingFilter` маскує зареєстровані секрети (включно з URL-encoded варіантами), чутливі поля (`passToken`, `serviceToken`, `ssecurity`, `oauth_token`, `oauth_token_secret`, `mfa_token`, `access_token`, `refresh_token`, `consumer_secret`, `clientSign`, `ticket`, `Authorization`, `Cookie`, `Bearer`), трейсбеки винятків та повідомлення про помилки у зведеній таблиці в `stdout`. Детальні логи HTTP-бібліотек приглушено до рівня `WARNING`.
- **Захист від блокувань API:** статуси HTTP `401`, `403` і `429` ніколи не повторюються автоматично (крім одного не-вкладеного оновлення OAuth2-токена при `401`). Експоненційна затримка застосовується лише до тимчасових мережевих збоїв і помилок `5xx`.

---

## Типові проблеми (Troubleshooting)

1. **Помилка Xiaomi `登录验证失败` або `code 70016`:**
   - Переконайтеся, що `XIAOMI_PASS_TOKEN` у `.env` взято в одинарні лапки (`'...'`), щоб не втратились символи `+`, `/`, `=`, `$`, `#`.
   - Перевірте, чи не розірвав текстовий редактор довгий рядок токена на два рядки (завжди редагуйте `.env` через `nano -w .env`).
   - Перевірте числовий `XIAOMI_USER_ID` і правильність `XIAOMI_REGION`.
   - Якщо ви виходили з веб-сесії / застосунку Xiaomi або змінювали пароль чи 2FA, отримайте новий `passToken`.

2. **Помилка Garmin `401 Unauthorized` на `s400-garmin-sync auth-garmin --ticket`:**
   - Квитки Garmin `ST-...` **одноразові** і діють приблизно **1 хвилину**. Відкрийте нове вікно Incognito й обміняйте квиток одразу після входу.
   - Вставляйте **повний URL редиректу** (наприклад, `https://mobile.integration.garmin.com/gcm/android?ticket=ST-...`), а не лише `ST-...`. Голий квиток підставляє `login-url=https://sso.garmin.com/sso/embed`, що спричиняє `401`, якщо квиток видано для `gcm/android`.
   - Для китайського акаунта додайте `--domain garmin.cn`.

3. **Помилка Garmin `429 Too Many Requests` у GitHub Actions:**
   - IP-адреси датацентрів Azure, з яких працюють хмарні раннери GitHub, часто потрапляють під ліміти Garmin/Cloudflare при оновленні OAuth2-токена (`oauth/exchange/user/2.0`).
   - Перенесіть регулярну синхронізацію на Raspberry Pi / домашній Linux-сервер із `systemd.timer` і `GARMIN_TOKEN_CACHE_DIR` або підключіть self-hosted runner у домашній мережі.

4. **У Garmin не з'являються нові зважування, хоча статус синхронізації `OK` (`uploaded=0`):**
   - Ваги Xiaomi S400 не мають Wi-Fi: офлайн-зважування лишаються в пам'яті ваг, доки їх не синхронізує BLE Mesh-шлюз Xiaomi або застосунок Xiaomi Home.
   - Відкрийте Xiaomi Home поруч із вагами, переконайтеся, що нові записи з'явилися в `s400-garmin-sync fetch --days 7`, і перевірте, чи потрапляють `member_id` та вага в межі `weight_min_kg` / `weight_max_kg` вашого профілю.

---

## Розробка та тестування

Встановіть інструменти розробки (`mypy`, `pytest`, `ruff` винесені в `[project.optional-dependencies] dev` і не встановлюються при звичайному `pip install .`):

```bash
pip install -e ".[dev]"
```

Запустіть повний набір перевірок (ідентичний `.github/workflows/ci.yml` для Python 3.11 і 3.12):

```bash
ruff check .
ruff format --check .
mypy src tests
pytest -v
```

## Ліцензія

Поширюється за ліцензією [MIT](LICENSE).
