"""End-to-end and chaos integration tests (pytest -m integrations)."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta

import aio_pika
import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.config import Settings
from backend.shared.models import Job, WebhookDelivery
from backend.shared.rabbitmq import ASR_JOBS_QUEUE, RabbitMQClient
from backend.shared.s3 import S3Storage, build_s3_input_key
from backend.tests.integrations.conftest import (
    fetch_dev_jwt,
    make_valid_wav_bytes,
    poll_job_until,
    run_compose,
)

pytestmark = pytest.mark.integration


async def test_e2e_full_lifecycle_jwt_apikey_range_export_delete_and_sweeper_cleanup(
    http_client: httpx.AsyncClient,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Full E2E: JWT -> API key -> streaming upload -> mock worker -> Range -> export -> delete."""
    jwt_token = await fetch_dev_jwt(http_client)
    jwt_headers = {"Authorization": f"Bearer {jwt_token}"}

    # 1. Issue X-API-Key using Keycloak JWT.
    key_resp = await http_client.post(
        "/v1/api-keys",
        json={"name": f"e2e-key-{uuid.uuid4().hex[:6]}"},
        headers=jwt_headers,
    )
    assert key_resp.status_code == 201, key_resp.text
    api_key_data = key_resp.json()
    api_key_headers = {"X-API-Key": api_key_data["api_key"]}

    # 2. Stream a valid WAV file through Nginx into SeaweedFS -> RabbitMQ -> mock worker.
    wav_bytes = make_valid_wav_bytes(duration_sec=1.5)
    upload_resp = await http_client.post(
        "/v1/transcriptions",
        files={"file": ("e2e_sample.wav", wav_bytes, "audio/wav")},
        data={"language": "en", "word_timestamps": "true"},
        headers={**api_key_headers, "Idempotency-Key": f"e2e-{uuid.uuid4().hex}"},
    )
    assert upload_resp.status_code == 202, upload_resp.text
    job_id = upload_resp.json()["job_id"]

    # 3. Wait for completion.
    completed = await poll_job_until(
        http_client,
        headers=api_key_headers,
        job_id=job_id,
        target_statuses={"completed"},
        timeout_sec=30.0,
    )
    assert completed["detected_language"] == "en"
    assert completed["text"]

    # 4. Request Presigned GET URL and verify HTTP Range streaming through Nginx :8333.
    detail_resp = await http_client.get(
        f"/v1/transcriptions/{job_id}?include_media_url=true",
        headers=api_key_headers,
    )
    assert detail_resp.status_code == 200
    media_url = detail_resp.json()["media_url"]
    assert isinstance(media_url, str) and media_url.startswith("http://localhost:8333/")

    async with httpx.AsyncClient(timeout=15.0) as raw_client:
        range_resp = await raw_client.get(
            media_url,
            headers={"Range": "bytes=0-15", "Origin": "http://localhost:5173"},
        )
        assert range_resp.status_code == 206
        assert len(range_resp.content) == 16
        assert range_resp.content[:4] == b"RIFF"
        assert range_resp.headers.get("access-control-allow-origin") == "http://localhost:5173"

    # 5. Export SRT and VTT with RFC 8187 Content-Disposition.
    srt_resp = await http_client.get(
        f"/v1/transcriptions/{job_id}/export?format=srt",
        headers=api_key_headers,
    )
    assert srt_resp.status_code == 200
    assert "-->" in srt_resp.text
    assert 'filename="transcript.srt"' in srt_resp.headers["content-disposition"]

    vtt_resp = await http_client.get(
        f"/v1/transcriptions/{job_id}/export?format=vtt",
        headers=api_key_headers,
    )
    assert vtt_resp.status_code == 200
    assert vtt_resp.text.startswith("WEBVTT")

    # 6. Insert a pending webhook row to verify DELETE atomically scrubs PII and cancels webhooks.
    job_uuid = uuid.UUID(job_id)
    async with db_session_factory() as session:
        session.add(
            WebhookDelivery(
                id=uuid.uuid4(),
                job_id=job_uuid,
                url="https://hooks.example.com/e2e-cancel",
                payload_json={"event": "job.completed", "job_id": job_id},
                status="pending",
                attempts=0,
                next_attempt_at=datetime.now(tz=UTC) + timedelta(minutes=10),
            ),
        )
        await session.commit()

    del_resp = await http_client.delete(f"/v1/transcriptions/{job_id}", headers=api_key_headers)
    assert del_resp.status_code == 204

    async with db_session_factory() as session:
        job_row = (await session.execute(select(Job).where(Job.id == job_uuid))).scalar_one()
        assert job_row.deleted_at is not None
        assert job_row.result_text is None
        assert job_row.result_segments is None
        assert job_row.original_filename == "[deleted]"

        wh_rows = (
            await session.execute(
                select(WebhookDelivery).where(WebhookDelivery.job_id == job_uuid),
            )
        ).scalars().all()
        assert all(wh.status == "failed" and wh.last_error == "job_deleted" for wh in wh_rows)

    # 7. Cleanup API key.
    revoke_resp = await http_client.delete(
        f"/v1/api-keys/{api_key_data['id']}",
        headers=jwt_headers,
    )
    assert revoke_resp.status_code == 204


async def test_chaos_1_sigkill_worker_lease_recovery(
    http_client: httpx.AsyncClient,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Chaos 1: SIGKILL worker mid-inference -> Sweeper recovers after lease expiry -> completed."""
    jwt_token = await fetch_dev_jwt(http_client)
    headers = {"Authorization": f"Bearer {jwt_token}"}

    wav_bytes = make_valid_wav_bytes(duration_sec=1.0)
    upload_resp = await http_client.post(
        "/v1/transcriptions",
        files={"file": ("chaos_sigkill.wav", wav_bytes, "audio/wav")},
        data={"language": "en", "initial_prompt": "mock:sleep=6"},
        headers=headers,
    )
    assert upload_resp.status_code == 202, upload_resp.text
    job_id = upload_resp.json()["job_id"]

    # Wait until worker acquires lease and enters 'processing'.
    await poll_job_until(
        http_client,
        headers=headers,
        job_id=job_id,
        target_statuses={"processing"},
        timeout_sec=20.0,
        poll_interval_sec=0.3,
    )

    # Hard-kill worker mid-job, then bring it back up.
    run_compose("kill", "-s", "SIGKILL", "worker")
    run_compose("up", "-d", "worker")

    # Wait for LEASE_DURATION_SEC (10s) expiry + Sweeper recovery + second worker completion.
    final = await poll_job_until(
        http_client,
        headers=headers,
        job_id=job_id,
        target_statuses={"completed"},
        timeout_sec=45.0,
    )
    assert final["status"] == "completed"

    async with db_session_factory() as session:
        job_row = (
            await session.execute(select(Job).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one()
        assert job_row.lease_recoveries >= 1
        assert job_row.delivery_attempts >= 2


async def test_chaos_2_queue_purge_sweeper_recovery(
    http_client: httpx.AsyncClient,
    integration_settings: Settings,
) -> None:
    """Chaos 2: Purge asr.jobs while job is queued -> Sweeper sees queue_depth==0 and recovers."""
    jwt_token = await fetch_dev_jwt(http_client)
    headers = {"Authorization": f"Bearer {jwt_token}"}

    # Stop worker so the uploaded job stays in 'queued' inside RabbitMQ.
    run_compose("stop", "worker")
    try:
        wav_bytes = make_valid_wav_bytes(duration_sec=1.0)
        upload_resp = await http_client.post(
            "/v1/transcriptions",
            files={"file": ("chaos_purge.wav", wav_bytes, "audio/wav")},
            data={"language": "en"},
            headers=headers,
        )
        assert upload_resp.status_code == 202, upload_resp.text
        job_id = upload_resp.json()["job_id"]

        # Purge asr.jobs to simulate broker queue loss.
        conn = await aio_pika.connect_robust(integration_settings.rabbitmq_url)
        try:
            async with conn.channel() as channel:
                queue = await channel.declare_queue(ASR_JOBS_QUEUE, passive=True)
                await queue.purge()
        finally:
            await conn.close()
    finally:
        run_compose("up", "-d", "worker")

    # Sweeper (QUEUED_STALE_SEC=5, SWEEPER_RECOVERY_INTERVAL_SEC=2) republishes -> completed.
    final = await poll_job_until(
        http_client,
        headers=headers,
        job_id=job_id,
        target_statuses={"completed"},
        timeout_sec=45.0,
    )
    assert final["status"] == "completed"


async def test_chaos_3_cuda_oom_retry_dlq_and_stale_dlq_guard(
    http_client: httpx.AsyncClient,
    db_session_factory: async_sessionmaker[AsyncSession],
    rmq_client: RabbitMQClient,
) -> None:
    """Chaos 3: mock:oom -> retry TTL queues -> failed(gpu_oom) + webhook; stale DLQ ignored."""
    jwt_token = await fetch_dev_jwt(http_client)
    headers = {"Authorization": f"Bearer {jwt_token}"}

    wav_bytes = make_valid_wav_bytes(duration_sec=1.0)
    upload_resp = await http_client.post(
        "/v1/transcriptions",
        files={"file": ("chaos_oom.wav", wav_bytes, "audio/wav")},
        data={
            "language": "en",
            "initial_prompt": "mock:oom",
            "webhook_url": "https://93.184.216.34/asr-oom-hook",
        },
        headers=headers,
    )
    assert upload_resp.status_code == 202, upload_resp.text
    oom_job_id = upload_resp.json()["job_id"]

    # Retry delays in test compose are 1s, 2s, 3s -> reaches terminal failed('gpu_oom').
    failed = await poll_job_until(
        http_client,
        headers=headers,
        job_id=oom_job_id,
        target_statuses={"failed"},
        timeout_sec=45.0,
    )
    assert failed["error_code"] == "gpu_oom"

    async with db_session_factory() as session:
        oom_job = (
            await session.execute(select(Job).where(Job.id == uuid.UUID(oom_job_id)))
        ).scalar_one()
        assert oom_job.retry_count == 3
        wh_rows = (
            await session.execute(
                select(WebhookDelivery).where(WebhookDelivery.job_id == oom_job.id),
            )
        ).scalars().all()
        assert len(wh_rows) >= 1
        assert wh_rows[0].payload_json["error_code"] == "gpu_oom"

    # Separate stale DLQ guard check: create a live job with publish_seq=3 and send publish_seq=1
    # directly into asr.dlx -> Sweeper DLQ consumer MUST ignore it without killing the job.
    live_job_id = uuid.uuid4()
    now = datetime.now(tz=UTC)
    async with db_session_factory() as session:
        session.add(
            Job(
                id=live_job_id,
                user_id="stale-dlq-test",
                status="processing",
                original_filename="live.wav",
                content_type="audio/wav",
                file_size_bytes=100,
                s3_input_key=build_s3_input_key(live_job_id, created_at=now),
                language="en",
                options_json={},
                publish_seq=3,
                locked_by="live-worker:1:aaaa",
                lease_expires_at=now + timedelta(minutes=5),
            ),
        )
        await session.commit()

    await rmq_client.publish_dlq(live_job_id, publish_seq=1)
    await asyncio.sleep(3.0)

    async with db_session_factory() as session:
        live_row = (await session.execute(select(Job).where(Job.id == live_job_id))).scalar_one()
        assert live_row.status == "processing"
        assert live_row.error_code is None
        # Clean up synthetic row
        await session.execute(
            update(Job).where(Job.id == live_job_id).values(deleted_at=datetime.now(tz=UTC)),
        )
        await session.commit()


async def test_chaos_4_orphan_s3_and_abort_multipart(
    s3_storage: S3Storage,
) -> None:
    """Chaos 4: Sweeper deletes date-bounded orphan S3 object and aborts stale multipart upload."""
    orphan_job_id = uuid.uuid4()
    orphan_key = build_s3_input_key(orphan_job_id)

    # 1. Create a completed S3 object with no matching DB row.
    up_id = await s3_storage.create_multipart_upload(orphan_key, "audio/wav")
    etag = await s3_storage.upload_part(
        key=orphan_key,
        upload_id=up_id,
        part_number=1,
        body=b"orphan-audio-payload",
    )
    await s3_storage.complete_multipart_upload(
        key=orphan_key,
        upload_id=up_id,
        parts=[{"PartNumber": 1, "ETag": etag}],
    )

    # 2. Start an incomplete multipart upload that should be aborted by Sweeper.
    stale_mp_key = build_s3_input_key(uuid.uuid4())
    stale_upload_id = await s3_storage.create_multipart_upload(stale_mp_key, "audio/wav")

    today_prefix = f"raw/{datetime.now(tz=UTC):%Y/%m/%d}/"
    deadline = time.monotonic() + 25.0
    orphan_gone = False
    multipart_gone = False

    while time.monotonic() < deadline:
        objs = await s3_storage.list_objects_by_prefix(today_prefix)
        orphan_gone = all(obj.key != orphan_key for obj in objs)

        uploads = await s3_storage.list_multipart_uploads(prefix="raw/")
        multipart_gone = all(u.upload_id != stale_upload_id for u in uploads)

        if orphan_gone and multipart_gone:
            break
        await asyncio.sleep(1.0)

    assert orphan_gone, f"Orphan S3 object {orphan_key} was not deleted by Sweeper"
    assert multipart_gone, f"Stale multipart upload {stale_upload_id} was not aborted by Sweeper"