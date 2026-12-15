"""Async S3 / SeaweedFS storage wrapper using aioboto3 with path-style addressing."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aioboto3
from botocore.config import Config
from botocore.exceptions import ClientError

from backend.shared.config import Settings

_S3_KEY_PATTERN = re.compile(
    r"^raw/(?P<year>\d{4})/(?P<month>\d{2})/(?P<day>\d{2})/(?P<job_id>[0-9a-fA-F-]{36})/source$",
)


def build_s3_input_key(job_id: uuid.UUID, created_at: datetime | None = None) -> str:
    """Build date-partitioned S3 object key: raw/YYYY/MM/DD/{job_id}/source."""
    ts = datetime.now(tz=UTC) if created_at is None else created_at.astimezone(UTC)
    return f"raw/{ts:%Y/%m/%d}/{job_id}/source"


def extract_job_id_from_s3_key(key: str) -> uuid.UUID | None:
    """Extract job UUID from a raw/YYYY/MM/DD/{job_id}/source key, or None if invalid."""
    match = _S3_KEY_PATTERN.match(key)
    if match is None:
        return None
    try:
        return uuid.UUID(match.group("job_id"))
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class S3ObjectInfo:
    """Minimal object metadata returned when listing daily prefixes."""

    key: str
    last_modified: datetime
    size: int


@dataclass(frozen=True, slots=True)
class MultipartUploadInfo:
    """Incomplete multipart upload metadata."""

    key: str
    upload_id: str
    initiated: datetime | None


class S3Storage:
    """Async S3 client facade supporting separate internal and public presign endpoints."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._session = aioboto3.Session()
        self._config = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"max_attempts": 3, "mode": "standard"},
        )

    @property
    def bucket(self) -> str:
        """Configured S3 bucket name."""
        return self._settings.s3_bucket

    @asynccontextmanager
    async def _client(self, *, public: bool = False) -> AsyncIterator[Any]:
        endpoint_url = (
            self._settings.s3_public_endpoint_url if public else self._settings.s3_endpoint_url
        )
        async with self._session.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=self._settings.s3_access_key,
            aws_secret_access_key=self._settings.s3_secret_key,
            region_name=self._settings.s3_region,
            config=self._config,
        ) as client:
            yield client

    async def head_bucket(self) -> None:
        """Verify that the target S3 bucket exists and is reachable."""
        async with self._client() as client:
            await client.head_bucket(Bucket=self.bucket)

    async def ensure_bucket_exists(self) -> bool:
        """Create the configured bucket if it does not already exist. Returns True if created."""
        async with self._client() as client:
            try:
                await client.head_bucket(Bucket=self.bucket)
                return False
            except ClientError as exc:
                error_code = str(exc.response.get("Error", {}).get("Code", ""))
                if error_code not in {"404", "NoSuchBucket", "NotFound"}:
                    raise
            await client.create_bucket(Bucket=self.bucket)
            return True

    async def create_multipart_upload(self, key: str, content_type: str) -> str:
        """Initiate a multipart upload and return its UploadId."""
        async with self._client() as client:
            response = await client.create_multipart_upload(
                Bucket=self.bucket,
                Key=key,
                ContentType=content_type,
            )
            return str(response["UploadId"])

    async def upload_part(
        self,
        *,
        key: str,
        upload_id: str,
        part_number: int,
        body: bytes,
    ) -> str:
        """Upload a single multipart chunk and return its ETag."""
        async with self._client() as client:
            response = await client.upload_part(
                Bucket=self.bucket,
                Key=key,
                UploadId=upload_id,
                PartNumber=part_number,
                Body=body,
            )
            return str(response["ETag"])

    async def complete_multipart_upload(
        self,
        *,
        key: str,
        upload_id: str,
        parts: list[dict[str, object]],
    ) -> None:
        """Finalize a multipart upload with ordered PartNumber/ETag records."""
        async with self._client() as client:
            await client.complete_multipart_upload(
                Bucket=self.bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
            )

    async def abort_multipart_upload(self, *, key: str, upload_id: str) -> None:
        """Abort an in-progress multipart upload (idempotent on NoSuchUpload)."""
        async with self._client() as client:
            try:
                await client.abort_multipart_upload(
                    Bucket=self.bucket,
                    Key=key,
                    UploadId=upload_id,
                )
            except ClientError as exc:
                error_code = str(exc.response.get("Error", {}).get("Code", ""))
                if error_code not in {"404", "NoSuchUpload", "NotFound"}:
                    raise

    async def delete_object(self, key: str) -> None:
        """Delete an object from S3 (idempotent on missing keys)."""
        async with self._client() as client:
            try:
                await client.delete_object(Bucket=self.bucket, Key=key)
            except ClientError as exc:
                error_code = str(exc.response.get("Error", {}).get("Code", ""))
                if error_code not in {"404", "NoSuchKey", "NotFound"}:
                    raise

    async def download_file(self, key: str, destination: Path) -> None:
        """Stream an S3 object to a local file path."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        async with self._client() as client:
            await client.download_file(self.bucket, key, str(destination))

    async def generate_presigned_get_url(self, key: str, ttl_sec: int | None = None) -> str:
        """Generate a SigV4 presigned GET URL bound to S3_PUBLIC_ENDPOINT_URL."""
        expires_in = self._settings.presigned_url_ttl_sec if ttl_sec is None else ttl_sec
        async with self._client(public=True) as client:
            url: str = await client.generate_presigned_url(
                ClientMethod="get_object",
                Params={"Bucket": self.bucket, "Key": key},
                ExpiresIn=expires_in,
            )
            return url

    async def list_objects_by_prefix(self, prefix: str) -> list[S3ObjectInfo]:
        """List all objects under a given prefix using pagination."""
        results: list[S3ObjectInfo] = []
        async with self._client() as client:
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
                for item in page.get("Contents", []):
                    last_modified = item["LastModified"]
                    if isinstance(last_modified, datetime):
                        dt = (
                            last_modified.replace(tzinfo=UTC)
                            if last_modified.tzinfo is None
                            else last_modified.astimezone(UTC)
                        )
                    else:
                        dt = datetime.now(tz=UTC)
                    results.append(
                        S3ObjectInfo(
                            key=str(item["Key"]),
                            last_modified=dt,
                            size=int(item.get("Size", 0)),
                        ),
                    )
        return results

    async def list_multipart_uploads(self, prefix: str = "raw/") -> list[MultipartUploadInfo]:
        """List in-progress multipart uploads under prefix."""
        uploads: list[MultipartUploadInfo] = []
        async with self._client() as client:
            paginator = client.get_paginator("list_multipart_uploads")
            async for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
                for item in page.get("Uploads", []):
                    raw_initiated = item.get("Initiated")
                    initiated: datetime | None = None
                    if isinstance(raw_initiated, datetime):
                        initiated = (
                            raw_initiated.replace(tzinfo=UTC)
                            if raw_initiated.tzinfo is None
                            else raw_initiated.astimezone(UTC)
                        )
                    uploads.append(
                        MultipartUploadInfo(
                            key=str(item["Key"]),
                            upload_id=str(item["UploadId"]),
                            initiated=initiated,
                        ),
                    )
        return uploads