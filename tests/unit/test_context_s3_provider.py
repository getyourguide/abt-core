"""Unit tests for S3 context provider (mocked boto3)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from abt.context.providers import s3 as s3_provider
from abt.context.providers.s3 import download_object


def test_download_object_reads_body() -> None:
    s3_provider._s3_client.cache_clear()
    mock_body = MagicMock()
    mock_body.read.return_value = b"hello utf-8 \xe2\x9c\x93"
    mock_client = MagicMock()
    mock_client.get_object.return_value = {"Body": mock_body}

    with patch("boto3.client", return_value=mock_client) as client_fn:
        out = download_object(bucket="my-bucket", key="path/to/obj.txt", region="eu-west-1")

    assert out == "hello utf-8 ✓"
    client_fn.assert_called_once_with("s3", region_name="eu-west-1")
    mock_client.get_object.assert_called_once_with(Bucket="my-bucket", Key="path/to/obj.txt")
    mock_body.close.assert_called_once()


def test_download_object_rejects_empty_bucket_or_key() -> None:
    s3_provider._s3_client.cache_clear()
    with pytest.raises(ValueError, match="bucket and key"):
        download_object(bucket="", key="k")
    with pytest.raises(ValueError, match="bucket and key"):
        download_object(bucket="b", key="  ")


def test_download_object_builds_a_new_client_when_the_aws_profile_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    s3_provider._s3_client.cache_clear()
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    body = MagicMock()
    body.read.return_value = b"x"
    client = MagicMock()
    client.get_object.return_value = {"Body": body}

    with patch("boto3.client", return_value=client) as client_fn:
        monkeypatch.setenv("AWS_PROFILE", "team-a")
        download_object(bucket="b", key="k", region="eu-west-1")
        monkeypatch.setenv("AWS_PROFILE", "team-b")
        download_object(bucket="b", key="k", region="eu-west-1")
        download_object(bucket="b", key="k", region="eu-west-1")

    assert client_fn.call_count == 2
