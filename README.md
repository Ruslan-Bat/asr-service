# ASR Service — Отказоустойчивый сервис распознавания речи (Backend + Web UI)

Production-ready асинхронный сервис транскрибации речи из аудио- и видеофайлов на базе **Faster-Whisper `large-v3-turbo`** (профиль по умолчанию настроен под **~6 ГБ VRAM** с квантизацией `int8_float16` и авто-фоллбэком на `int8`) и веб-интерфейса на **React 19 + TypeScript + Tailwind CSS v4**.

- **Backend:** HTTP API (`FastAPI`), GPU-воркер (`FastStream` + `Faster-Whisper` / `mock`), выделенный сервис `sweeper`, автомиграции `Alembic`, инфраструктура (`PostgreSQL 16`, `RabbitMQ 4.4`, `SeaweedFS 4.54`, `Keycloak 26.8.2`, `Nginx 1.27`).
- **Web UI:** SPA с авторизацией через Keycloak OIDC PKCE (`S256`), мультизагрузкой с реальным прогресс-баром (`XMLHttpRequest`), списком задач с авто-поллингом, аудио/видеоплеером (`Range` через `:8333`), экспортом `.txt` с таймкодами абзацев (`format=txt&timestamps=true`), `.srt`, `.vtt`, `.json` и разделом управления `X-API-Key`.
- **Надёжность:** доставка `at-least-once` + идемпотентность (`Idempotency-Key`), атомарная машина состояний, lease-аренда и восстановление зависших задач через `sweeper`. Внутри движка зафиксирован `task="transcribe"`.

---

## Требования

- **Docker** и **Docker Compose v2** (`docker compose version`)
- Для GPU-режима: **NVIDIA GPU** (от 6 ГБ VRAM) + **NVIDIA Container Toolkit**
- Для локальной разработки и запуска тестов вне Docker (опционально): `uv` (Python 3.12) и `Node.js 22+`

---

## 1. Быстрый старт (локально, `mock`-движок без GPU)

Подходит для быстрой проверки всего стека (Web UI, Keycloak, загрузка файлов, очередь, экспорт, API-ключи) на обычном ПК без видеокарты.

1. Клонируйте репозиторий и создайте `.env`:
   ```bash
   git clone <URL-репозитория>
   cd asr-service
   cp .env.example .env
   ```
2. Соберите и запустите все сервисы:
   ```bash
   docker compose up -d --build
   ```
   При первом запуске контейнер `migrations` автоматически применит миграции БД (`alembic upgrade head`), `seaweedfs-init` создаст S3-бакет, а `keycloak` импортирует реалм `asr` с тестовым пользователем.
3. Дождитесь статуса `healthy` у сервисов (первый старт Keycloak занимает ~30–40 секунд):
   ```bash
   docker compose ps
   ```
4. Откройте в браузере:
   - **Web UI:** `http://localhost/`
     - Тестовый аккаунт Keycloak: логин **`devuser`**, пароль **`devpassword`**
   - **Swagger / OpenAPI:** `http://localhost/docs`
   - **OIDC Discovery:** `http://localhost/auth/realms/asr/.well-known/openid-configuration`

Остановка стека:
```bash
docker compose down          # остановить с сохранением данных
docker compose down -v       # остановить и полностью очистить тома БД/S3/Keycloak
```

---

## 2. Запуск с GPU (NVIDIA CUDA + Faster-Whisper)

По умолчанию воркер настроен под профиль **~6 ГБ VRAM**: `ASR_COMPUTE_TYPE=int8_float16`, `ASR_BATCH_SIZE=4`, `ASR_BEAM_SIZE=2`, `ASR_CONDITION_ON_PREVIOUS_TEXT=false`, `WORKER_MEM_LIMIT=6g`, `WORKER_TMP_SIZE=2g`.

1. Создайте `.env` (если ещё не создан):
   ```bash
   cp .env.example .env
   ```
2. Один раз скачайте веса модели `large-v3-turbo` в Docker-том `hf_cache`:
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.gpu.yml --profile init run --rm model-downloader
   ```
3. Запустите стек с GPU-оверлеем (`ASR_ENGINE=faster_whisper`, `HF_HUB_OFFLINE=1`):
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build
   ```
4. Проверьте статус контейнеров:
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.gpu.yml ps
   ```

> **Для карт с большим объёмом VRAM (например, V100 / A100 / RTX 3090–4090):** в `.env` можно увеличить `ASR_BATCH_SIZE=16` (или `32`), переключить `ASR_COMPUTE_TYPE=float16` и при необходимости поднять `ASR_BEAM_SIZE=5`.
>
> **Для RTX 50xx (Blackwell / sm_120):** соберите воркер на CUDA 12.8:
> ```bash
> docker compose -f docker-compose.yml -f docker-compose.gpu.yml build \
>   --build-arg CUDA_IMAGE=nvidia/cuda:12.8.1-cudnn-runtime-ubuntu24.04 worker
> ```

---

## 3. Доступ к Web UI на удалённом сервере (PKCE `S256`)

> **Важно:** браузеры отключают `window.crypto.subtle` (требуется для OIDC PKCE `S256`) вне **Secure Context** (`https://...` или `http://localhost`). Открывать Web UI напрямую по `http://<IP-сервера>` нельзя — браузер заблокирует авторизацию.

### Вариант A — Быстрый доступ без домена через SSH-туннель (рекомендуется для тестов)

Пробросьте порты `80` (Web UI + API + Keycloak) и `8333` (S3 Presigned URL для плеера) с сервера на свой ПК:
```bash
ssh -L 80:127.0.0.1:80 -L 8333:127.0.0.1:8333 user@<server-ip>
```
После этого открывайте `http://localhost/` в локальном браузере — менять `.env` и настройки Keycloak не требуется.

### Вариант B — Полноценный HTTPS-домен (production)

Поставьте TLS-терминирующий прокси (Nginx / Caddy / Traefik с Let's Encrypt) перед стеком для домена, например `https://asr.example.com` (и отдельный HTTPS-домен для S3-прокси `:8333`, например `https://media.asr.example.com`, чтобы браузер не блокировал плеер из-за Mixed Content):

1. Обновите `.env` и `docker-compose.infra.yml`:
   ```dotenv
   KC_HOSTNAME=[https://asr.example.com/auth](https://asr.example.com/auth)
   KEYCLOAK_ISSUER=[https://asr.example.com/auth/realms/asr](https://asr.example.com/auth/realms/asr)
   CORS_ORIGINS=[https://asr.example.com](https://asr.example.com)
   S3_PUBLIC_ENDPOINT_URL=[https://media.asr.example.com](https://media.asr.example.com)
   # Экранируйте точки (\.) в регулярном выражении Nginx map:
   S3_CORS_ORIGIN_REGEX=https://asr\.example\.com
   ```
2. Обновите клиента `asr-web` в Keycloak (`redirectUris`: `["https://asr.example.com/callback"]`, `webOrigins`: `["https://asr.example.com"]`, `post.logout.redirect.uris`: `"https://asr.example.com/*"`).
3. Смените все пароли и `WEBHOOK_SIGNING_SECRET`, удалите `asr-cli-dev` и `devuser`.

---

## 4. Локальная разработка фронтенда (`Vite` `:5173`)

Поверх уже запущенного в Docker бэкенда (`http://localhost`):
```bash
cd frontend
npm install
npm run dev
```
Откройте `http://localhost:5173/`. `vite.config.ts` проксирует только `/v1/*` на `http://localhost`, а OIDC-авторизация идёт напрямую в `http://localhost/auth/realms/asr` с возвратом на `http://localhost:5173/callback`.

---

## 5. Работа с API через `curl`

Рекомендуемый способ — выпустить `X-API-Key` в Web UI (вкладка **«API-ключи»**).

```bash
# Отправка аудио/видео на транскрибацию
JOB_ID=\$(curl -s -X POST "http://localhost/v1/transcriptions" \
  -H "X-API-Key: <ВАШ_API_КЛЮЧ>" \
  -H "Idempotency-Key: demo-upload-001" \
  -F "file=@sample.wav" \
  -F "language=ru" | jq -r .job_id)

# Проверка статуса и получение результата (+ ссылка на медиа)
curl -s "http://localhost/v1/transcriptions/\${JOB_ID}?include_media_url=true" \
  -H "X-API-Key: <ВАШ_API_КЛЮЧ>" | jq .

# Скачивание .txt с таймкодами абзацев (также доступны: txt без timestamps, srt, vtt, json)
curl -s -OJ "http://localhost/v1/transcriptions/\${JOB_ID}/export?format=txt&timestamps=true" \
  -H "X-API-Key: <ВАШ_API_КЛЮЧ>"

# Удаление задачи (soft-delete + очистка PII и медиа)
curl -i -X DELETE "http://localhost/v1/transcriptions/\${JOB_ID}" \
  -H "X-API-Key: <ВАШ_API_КЛЮЧ>"
```

---

## 6. Тестирование и проверки

### Backend
```bash
uv run ruff check backend scripts
uv run mypy --strict backend scripts/benchmark_asr.py
uv run pytest backend/tests/unit -v
```

### Frontend
```bash
cd frontend
npm run typecheck
npm run lint
npm test
npm run build
```

### Интеграционные и Chaos-тесты
```bash
docker compose -f docker-compose.yml -f docker-compose.test.yml up -d --build
uv run pytest backend/tests/integration -m integration -v
```

### Бенчмаркинг RTF, Peak VRAM и WER
```bash
uv run python scripts/benchmark_asr.py \
  --manifest ./bench/manifest.jsonl \
  --engine faster_whisper \
  --model large-v3-turbo \
  --compute-type int8_float16 \
  --batch-size 4 \
  --beam-size 2 \
  --warmup \
  --output-json ./bench/report.json
```