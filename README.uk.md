[English](README.md) | **Українська**

# s400-garmin-sync

Автоматична безсерверна синхронізація зважувань із ваг **Xiaomi Body Composition Scale S400 Global** (`BHR7793GL`, модель `yunmai.scales.ms104`) через **Xiaomi Home Cloud** у кілька незалежних акаунтів **Garmin Connect** із запуском за розкладом у **GitHub Actions**.

> [!CAUTION]
> **Попередження про приватність — НЕ запускайте `sync.yml` у публічному репозиторії!**
> Логи GitHub Actions у публічних репозиторіях відкриті для всіх і містять час зважувань, аліаси профілів та вагу.
> Завжди створюйте власну копію через **Use this template → Create a new repository** із типом **Private**.

---

## Можливості

- **Один акаунт Xiaomi Home → кілька акаунтів Garmin Connect:** забирає історію зважувань для `yunmai.scales.ms104` одним циклом і розкладає записи між профілями користувачів, створеними всередині ваг (`xiaomi_member_id` → `xiaomi_member_name`), з опціональним запобіжником по діапазону ваги (`weight_min_kg` / `weight_max_kg`).
- **Без вибивання мобільного додатку Xiaomi Home:** авторизація відбувається виключно в пам'яті через `XIAOMI_USER_ID` + `XIAOMI_PASS_TOKEN` (без входу за паролем).
- **Повна ізоляція Garmin-сесій на чистому Python:** легкий клієнт на `requests` + `requests-oauthlib` з окремим `requests.Session` для кожного профілю (без `garth` / Rust-залежності `pydantic-core` — без проблем ставиться на Raspberry Pi Zero W `armv6l`). Опціонально кешує оновлені OAuth2-токени через `GARMIN_TOKEN_CACHE_DIR` (без запису файлів у CI, якщо змінна не задана).
- **Stateless-дедуплікація:** перевіряє наявні зважування в Garmin Connect у межах ±60 секунд (з буфером ±1 день через різницю часових поясів) і коректно обробляє HTTP `409 Conflict` як уже синхронізований запис.
- **In-memory енкодер Garmin FIT 2.0:** формує валідні бінарні `.fit` файли (`file_id` + `weight_scale`, CRC-16, коректні FIT invalid sentinels для відсутніх полів біоімпедансу) без тимчасових файлів на диску.
- **Вибір метрики м'язової маси:** підтримує `smm` (скелетна м'язова маса, за замовчуванням, із fallback на `slm`) або `slm` (загальна м'язова маса, із fallback на `smm`) через змінну `MUSCLE_MASS_FIELD`.
- **Ізоляція помилок по профілях:** збій або протухлий токен одного користувача не блокує синхронізацію інших, але запуск завершується з ненульовим exit-кодом, щоб GitHub Actions надіслав сповіщення.
- **Захист секретів у логах:** root `SecretMaskingFilter` маскує статичні секрети, динамічні токени (`serviceToken`, `ssecurity`, OAuth1/OAuth2 токени Garmin) і стектрейси, а також вимикає DEBUG-логування HTTP-бібліотек.

---

## Покрокова інструкція налаштування

### 1. Локальне встановлення у `.venv`

Склонуйте ваш **приватний** репозиторій, створений із цього шаблону, та налаштуйте Python 3.11+ (працює також на Raspberry Pi Zero W `armv6l`).

**Windows (PowerShell):**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

> Якщо PowerShell блокує активацію скрипта, виконайте один раз `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` і повторіть `.\.venv\Scripts\Activate.ps1`.

**Linux / macOS:**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

---

### 2. Налаштування `.env` для Xiaomi Cloud

Скопіюйте [.env.example](.env.example) у `.env` (файл `.env` ігнорується git) і заповніть облікові дані Xiaomi Home:

```env
XIAOMI_USER_ID=1000000000
XIAOMI_PASS_TOKEN='your_xiaomi_pass_token'
XIAOMI_REGION=de
LOOKBACK_DAYS=7
MUSCLE_MASS_FIELD=smm
PROFILES_FILE=profiles.json
# Опціонально для Raspberry Pi / локального сервера:
# GARMIN_TOKEN_CACHE_DIR=~/.cache/s400-garmin-sync
```

> Отримати `XIAOMI_USER_ID` і `XIAOMI_PASS_TOKEN` можна локально за допомогою утиліт витягування токенів Xiaomi Cloud (наприклад, *Xiaomi Cloud Tokens Extractor*). Обов'язково огортайте значення токенів (`XIAOMI_PASS_TOKEN`, `GARMIN_TOKENS_*`) в **одинарні лапки** `'...'`, щоб спецсимволи Base64 (`+`, `/`, `=`, `$`, `#`) не ламали парсинг `python-dotenv`. На Linux / Raspberry Pi редагуйте `.env` командою `nano -w .env`, щоб редактор не розривав довгі рядки переносом. Ніколи не комітьте `.env`, `profiles.json`, рядки токенів чи дампи JSON у репозиторій.

---

### 3. Перегляд профілів у вагах і метрик (`fetch`)

Завантажте зважування за останні 14 днів, щоб побачити реальні `member_id` та імена користувачів у вагах і звірити `smm_kg` та `slm_kg` із додатком Xiaomi Home:

```bash
s400-garmin-sync fetch --days 14
```

Команда виведе:
1. Таблицю всіх знайдених у вагах профілів користувачів (`member_id`, `name`).
2. Таблицю останніх зважувань з усіма метриками, включно з обома полями `slm_kg` та `smm_kg` поруч.

За потреби можна зберегти сирий JSON **поза межами репозиторію**, щоб звірити вихідні поля:

```bash
s400-garmin-sync fetch --days 14 --dump-json ../s400_raw_dump.json
```

---

### 4. Заповнення локального `profiles.json`

Скопіюйте [profiles.example.json](profiles.example.json) у `profiles.json` (`profiles.json` ігнорується git) і підставте отримані на кроці 3 `member_id` та імена:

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

**Як працює маршрутизація (`router.py`):**
1. **Пріоритет 1 (`xiaomi_member_id`):** якщо задано, виконується точний збіг за нормалізованим `accountId` (включно з `"0"`). Якщо `xiaomi_member_id` вказано і він не збігся, перехід до перевірки за іменем **не відбувається**.
2. **Пріоритет 2 (`xiaomi_member_name`):** використовується, коли `xiaomi_member_id` не задано; без урахування регістру та зайвих пробілів.
3. **Запобіжник по вазі (`weight_min_kg` / `weight_max_kg`):** опціональні межі захищають від відправки випадкового зважування під чужим профілем у не той акаунт Garmin.
4. Записи гостей (0 збігів) і неоднозначні збіги (>1 профіль) пропускаються з попередженням у лог.

---

### 5. Отримання токенів Garmin Connect (`auth-garmin`)

Garmin SSO часто блокує прямий вхід із CLI через Cloudflare помилкою **`HTTP 429 Too Many Requests`**. **Рекомендований спосіб** — вхід через одноразовий браузерний квиток (`--ticket`):

1. Відкрийте **нове вікно Інкогніто / Приватний режим** у браузері та перейдіть за посиланням:
   ```text
   https://sso.garmin.com/portal/sso/en-US/sign-in?clientId=GCM_ANDROID_DARK&service=https%3A%2F%2Fmobile.integration.garmin.com%2Fgcm%2Fandroid
   ```
2. Увійдіть у перший акаунт Garmin Connect (наприклад, `user@example.com`, із проходженням 2FA за потреби).
3. Після входу скопіюйте повний URL редіректу з `?ticket=ST-...` з адресного рядка браузера (якщо сторінка порожня або показує помилку, відкрийте **DevTools → Network** перед входом і скопіюйте URL `https://mobile.integration.garmin.com/gcm/android?ticket=ST-...` або саме значення `ST-...`).
4. **Протягом 1 хвилини** (квитки одноразові й швидко протухають) запустіть:
   ```bash
   s400-garmin-sync auth-garmin --ticket
   ```
   Вставте **повний URL редіректу** з `?ticket=ST-...` (не лише голий `ST-...` — CLI автоматично витягує `login-url` із URL, щоб він точно збігався з параметром `service`; для голого `ST-...` використовується `https://sso.garmin.com/sso/embed`, що може повернути `401 Unauthorized`). Серіалізований рядок токенів Garmin (100% сумісний із форматом `[oauth1, oauth2]` у base64-JSON) скопіюється в буфер обміну (або виведеться в консоль із прапорцем `--stdout`). Вставте його у `GARMIN_TOKENS_USER1='...'` у `.env` (в одинарних лапках, через `nano -w .env` на Linux) і очистіть буфер обміну.
5. **Для другого користувача:** закрийте перше вікно Інкогніто, відкрийте **нове вікно Інкогніто** (щоб не залишитися в сесії першого акаунта), повторіть кроки 1–4 і збережіть рядок токенів у `GARMIN_TOKENS_USER2`.

---

### 6. Локальна перевірка перед деплоєм

1. **Пробний запуск (`--dry-run`)** — виконує завантаження з Xiaomi, роутинг, перевірку дублікатів у Garmin і генерацію `.fit` у пам'яті, але **нічого не завантажує**:
   ```bash
   s400-garmin-sync sync --dry-run --days 14
   ```
2. **Жива синхронізація:**
   ```bash
   s400-garmin-sync sync --days 14
   ```
3. **Перевірка дедуплікації:** одразу повторіть команду — усі щойно завантажені записи мають потрапити в `duplicates` з `uploaded=0`:
   ```bash
   s400-garmin-sync sync --days 14
   ```

---

### 7. Запуск на Raspberry Pi / Linux (`systemd.timer`)

Працює навіть на **Raspberry Pi Zero W (`armv6l`, 512 МБ RAM, Python 3.11)** завдяки чистим Python-залежностям (`requests` + `requests-oauthlib`).

1. **Створіть `.venv` і встановіть готові бінарні пакети** (без компіляції на ARMv6):
   ```bash
   python3 -m venv .venv
   .venv/bin/python -m pip install --upgrade pip
   .venv/bin/pip install --only-binary=:all: .
   ```
   > Якщо `pip` повідомить про відсутність готового wheel для самого пакета репозиторію, встановіть спершу залежності з `--only-binary=:all:`, а потім локальний пакет із `--no-deps`:
   > ```bash
   > .venv/bin/pip install --only-binary=:all: python-dotenv requests requests-oauthlib
   > .venv/bin/pip install --no-deps .
   > ```

2. **Увімкніть кеш токенів у `.env`** (відкривайте через `nano -w .env`, щоб довгі токени не переносилися на новий рядок, і огортайте їх в одинарні лапки `'...'`):
   ```env
   GARMIN_TOKEN_CACHE_DIR=/home/<user>/.cache/s400-garmin-sync
   ```
   Файл кешу перезаписується атомарно з правами `0600` лише коли OAuth2-токен реально оновився (~раз на 24 години), що береже SD-карту.

3. **Створіть `/etc/systemd/system/s400-garmin-sync.service`:**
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

4. **Створіть `/etc/systemd/system/s400-garmin-sync.timer`:**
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

5. **Увімкніть таймер і перевірте логи:**
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now s400-garmin-sync.timer
   sudo systemctl start s400-garmin-sync.service
   journalctl -u s400-garmin-sync.service -n 50 --no-pager
   ```

---

### 8. Деплой у приватний репозиторій GitHub

> [!WARNING]
> **Обмеження IP GitHub Actions (`HTTP 429`):** стандартні хмарні раннери GitHub працюють на IP датацентрів Azure, які часто отримують `429 Too Many Requests` від Garmin / Cloudflare на ендпоїнті `/oauth-service/oauth/exchange/user/2.0` після протухання первинного OAuth2-токена (~24 години). Для стабільної роботи рекомендується локальний запуск із домашнього IP (див. **розділ 7** вище) або **self-hosted runner**.

У вашому **приватному** репозиторії відкрийте **Settings → Secrets and variables → Actions** і додайте:

#### Repository Secrets

| Назва секрету | Опис |
|---|---|
| `XIAOMI_USER_ID` | Числовий ID акаунту Xiaomi (`userId`) |
| `XIAOMI_PASS_TOKEN` | Довгоживучий `passToken` акаунту Xiaomi |
| `PROFILES_JSON` | Мініфікований однорядковий JSON-масив профілів (`[{...}]`) |
| `GARMIN_TOKENS_USER1` | Серіалізований рядок токенів Garmin для `person_1` |
| `GARMIN_TOKENS_USER2` | Серіалізований рядок токенів Garmin для `person_2` |

#### Repository Variables (опціональні)

| Назва змінної | За замовчуванням | Опис |
|---|---|---|
| `XIAOMI_REGION` | `de` | Регіон Xiaomi Cloud (`de`, `cn`, `i2`, `ru`, `sg`, `us`) |
| `LOOKBACK_DAYS` | `7` | Період вибірки в днях для планових запусків (`1..365`) |
| `MUSCLE_MASS_FIELD` | `smm` | Поле м'язової маси для запису у FIT (`smm` або `slm`) |
| `GARMIN_TOKEN_CACHE_DIR` | *(не задано)* | Опціональна локальна тека (для Raspberry Pi / сервера) для кешування оновлених OAuth2-токенів (`<dir>/<alias>.json`, права `0600`). Записується атомарно лише після реального оновлення токена. |

#### Безпечна мініфікація `profiles.json` для `PROFILES_JSON`

Виконайте цю кросплатформну однорядкову Python-команду, щоб отримати валідний JSON-масив в один рядок:

```bash
python -c "import json, pathlib; print(json.dumps(json.loads(pathlib.Path('profiles.json').read_text(encoding='utf-8')), separators=(',', ':'), ensure_ascii=False))"
```

> [!WARNING]
> **Для користувачів Windows PowerShell 5.1:** не використовуйте конвеєр `Get-Content profiles.json | ConvertFrom-Json | ConvertTo-Json -Compress` — PowerShell 5.1 може розгортати одноелементний масив у звичайний об'єкт (`{...}` замість `[{...}]`), через що валідація `PROFILES_JSON` завершиться помилкою. Використовуйте Python-команду вище, вставляйте результат у GitHub Secret **без зовнішніх лапок** і після цього очищайте буфер обміну.

#### Перший тестовий запуск у GitHub Actions

1. Перейдіть у **Actions → Sync Xiaomi S400 to Garmin Connect → Run workflow**.
2. Спочатку запустіть із `dry_run: true` та `days: 7`, а після перевірки — із `dry_run: false`.
3. Надалі синхронізація працюватиме автоматично кожні 2 години (`17 */2 * * *`).

#### Масштабування на 1, 2 або 3+ користувачів

- **1 користувач:** залиште один об'єкт у `PROFILES_JSON` із `"garmin_tokens_env": "GARMIN_TOKENS_USER1"` (`GARMIN_TOKENS_USER2` можна не задавати).
- **3+ користувачів:**
  1. Додайте новий профіль у `PROFILES_JSON` із `"garmin_tokens_env": "GARMIN_TOKENS_USER3"`.
  2. Створіть Repository Secret `GARMIN_TOKENS_USER3`.
  3. Додайте рядок `GARMIN_TOKENS_USER3: ${{ secrets.GARMIN_TOKENS_USER3 }}` у блок `env:` кроку синхронізації у [.github/workflows/sync.yml](.github/workflows/sync.yml).

---

## Обслуговування та вирішення проблем

- **`429 Too Many Requests` на Garmin SSO і термін дії токенів:**
  - Помилка `429` стосується лише первинного інтерактивного входу в Garmin SSO — для обходу використовуйте `s400-garmin-sync auth-garmin --ticket` у новому вікні Інкогніто.
  - Отримані **OAuth1-токени Garmin зазвичай діють близько 1 року**, а короткоживучі **OAuth2-токени** клієнт автоматично оновлює, коли до завершення строку дії лишається менше 60 секунд (або один раз при відповіді HTTP `401`). На Raspberry Pi / локальному сервері задайте `GARMIN_TOKEN_CACHE_DIR` (поза межами репозиторію), щоб зберігати оновлені OAuth2-токени з правами `0600` і не зношувати SD-карту зайвими записами. Коли OAuth1-токен зрештою закінчиться, помилка зачепить лише відповідний профіль (інші користувачі продовжать синхронізуватися) — достатньо перегенерувати токен через `auth-garmin --ticket` і оновити секрет.
- **Автопауза `schedule`-воркфлоу через 60 днів без комітів:**
  - GitHub автоматично призупиняє планові workflow у репозиторіях, де 60 днів не було комітів. Щоб відновити роботу, відкрийте **Actions → Sync Xiaomi S400 to Garmin Connect** і натисніть **Enable workflow**.
- **Помилка `PROFILES_JSON must contain a non-empty JSON array of profiles (got dict / str / ...)`:**
  - `got dict`: загубилися зовнішні квадратні дужки `[` `]` (типова проблема `ConvertTo-Json` у PowerShell 5.1 або вставка одного об'єкта замість масиву).
  - `got str`: JSON-рядок був обгорнутий у зайві зовнішні лапки при вставці в секрет.
  - Згенеруйте рядок заново Python-командою вище та переконайтеся, що він починається з `[` і закінчується `]`.
- **Вибір `smm` vs `slm` (`MUSCLE_MASS_FIELD`):**
  - У Xiaomi Home показується загальна м'язова маса (`slm`), тоді як показник *Muscle Mass* у Garmin Connect ближчий до скелетної м'язової маси (`smm`). Порівняйте обидві колонки (`slm_kg` і `smm_kg`) через `fetch` і виберіть потрібне значення в `MUSCLE_MASS_FIELD`.
- **Затримки cron у GitHub Actions:**
  - Планові запуски `schedule` на GitHub-hosted ранерах можуть стартувати із затримкою 5–30 хвилин під час пікового навантаження. Це нормально й не впливає на повноту синхронізації чи дедуплікацію.

---

## Розробка та перевірки

```bash
ruff check .
ruff format --check .
pytest -v
```

## Ліцензія

Проєкт поширюється за ліцензією [MIT License](LICENSE).
