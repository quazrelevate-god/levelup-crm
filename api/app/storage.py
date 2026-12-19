"""S3-compatible object storage client.

MinIO locally, any S3-compatible service in deployed environments — the only
difference is the endpoint. Used from M5 for action file attachments; M0 only
probes reachability of the configured bucket.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import boto3
from botocore.config import Config as BotoConfig

from app.config import Settings

if TYPE_CHECKING:  # boto3-stubs is a dev dependency, absent at runtime
    from mypy_boto3_s3.client import S3Client


def create_s3_client(settings: Settings) -> S3Client:
    """Build the shared S3 client.

    **Addressing style is per-deployment, not a constant.** It used to be
    hardcoded to `path`, because MinIO does not serve virtual-host style
    buckets on a bare endpoint — true, and still the right default for the
    local docker-compose stack. It is wrong for a managed provider: Railway's
    buckets report `urlStyle: virtual-host`, and a provider that expects the
    bucket in the hostname is not obliged to accept it in the path.

    So `s3_addressing_style` carries it, defaulting to `path` so nothing about
    a local or MinIO-backed deployment changes.
    """
    timeout = int(settings.health_check_timeout_seconds)
    config = BotoConfig(
        signature_version="s3v4",
        s3={"addressing_style": settings.s3_addressing_style},
        connect_timeout=timeout,
        read_timeout=timeout,
        retries={"max_attempts": 2, "mode": "standard"},
    )
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        region_name=settings.s3_region,
        config=config,
    )
