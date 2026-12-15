# ASR Service — Отказоустойчивый бэкенд распознавания речи

Production-ready асинхронный бэкенд для транскрибации речи из аудио- и видеофайлов на базе **Faster-Whisper `large-v3-turbo` (FP16)**.

- **Фаза 1:** HTTP API (`FastAPI`), GPU-воркер (`FastStream` + `Faster-Whisper` / `mock`), выделенный сервис `sweeper`, миграции `Alembic`, инфраструктура (`PostgreSQL 16`, `RabbitMQ 4.4`, `SeaweedFS 4.54`, `Keycloak 26.8.2`, `Nginx 1.27`), unit/integration/chaos-тесты и скрипт бенчмаркинга.
- **Только транскрибация:** внутри движка зафиксирован `task="transcribe"`.
- **Гарантия надёжности:** доставка `at-least-once` + идемпотентная обработка с атомарной машиной состояний, lease-арендой и выделенным сервисом `sweeper`.

---

## Быстрый старт (CPU / Mock-режим для локальной разработки и CI)

1. Скопируйте файл переменных окружения и сгенерируйте lock-файл:
   ```bash
   cp .env.example .env
   uv lock