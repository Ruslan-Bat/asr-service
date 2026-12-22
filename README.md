# ASR Service — Отказоустойчивый сервис распознавания речи (Backend + Web UI)

Production-ready асинхронный сервис транскрибации речи из аудио- и видеофайлов на базе **Faster-Whisper `large-v3-turbo`** (настроен под профиль **~6 ГБ VRAM** с квантизацией `int8_float16` и авто-фоллбэком на `int8`) и веб-интерфейса на **React 19 + TypeScript + Tailwind CSS v4**.

- **Фаза 1 (Backend):** HTTP API (`FastAPI`), GPU-воркер (`FastStream` + `Faster-Whisper` / `mock`), выделенный сервис `sweeper`, миграции `Alembic`, инфраструктура (`PostgreSQL 16`, `RabbitMQ 4.4`, `SeaweedFS 4.54`, `Keycloak 26.8.2`, `Nginx 1.27`), unit/integration/chaos-тесты и скрипт бенчмаркинга.
- **Фаза 2 (Web UI):** SPA с авторизацией через Keycloak OIDC PKCE (`S256`), мультизагрузкой с реальным прогресс-баром (`XMLHttpRequest`), списком задач с умным авто-поллингом, аудио/видеоплеером (`Range` через `:8333`), экспортом `.txt` с таймкодами абзацев (`format=txt&timestamps=true`) и разделом управления `X-API-Key`.
- **Только транскрибация:** внутри движка зафиксирован `task="transcribe"`.
- **Гарантия надёжности:** доставка `at-least-once` + идемпотентная обработка (`Idempotency-Key`, атомарная машина состояний, lease-аренда и `sweeper`).

---

## Быстрый старт (Docker Compose — Backend + Web UI)

1. Скопируйте файл переменных окружения:
   ```bash
   cp .env.example .env