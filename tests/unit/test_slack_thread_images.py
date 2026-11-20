"""Unit tests for Slack thread image extraction."""

from __future__ import annotations

import pytest

from abt.infra.llm.image_support import MAX_IMAGE_BYTES, MAX_IMAGES_PER_MESSAGE
from abt.integrations.slack.thread import extract_image_files


def test_extract_image_files_from_messages():
    messages = [
        {
            "text": "check this out",
            "files": [
                {"mimetype": "image/png", "url_private": "https://files.slack.com/img.png", "size": 1000},
                {"mimetype": "text/plain", "url_private": "https://files.slack.com/log.txt"},
            ],
        },
        {"text": "no files here"},
    ]
    files = extract_image_files(messages)
    assert len(files) == 1
    assert files[0]["mimetype"] == "image/png"


def test_extract_skips_oversized_images():
    messages = [
        {
            "files": [
                {"mimetype": "image/jpeg", "url_private": "https://x", "size": MAX_IMAGE_BYTES + 1},
            ],
        },
    ]
    assert extract_image_files(messages) == []


def test_extract_accepts_file_id_without_url():
    messages = [
        {
            "files": [
                {"mimetype": "image/png", "id": "F123"},
            ],
        },
    ]
    files = extract_image_files(messages)
    assert len(files) == 1
    assert files[0]["id"] == "F123"


def test_extract_skips_no_url_no_id():
    messages = [
        {
            "files": [
                {"mimetype": "image/png", "name": "orphan.png"},
            ],
        },
    ]
    assert extract_image_files(messages) == []


def test_extract_handles_missing_files_key():
    messages = [{"text": "hello"}]
    assert extract_image_files(messages) == []


def test_extract_handles_webp_and_gif():
    messages = [
        {
            "files": [
                {"mimetype": "image/webp", "url_private": "https://x"},
                {"mimetype": "image/gif", "url_private": "https://y"},
            ],
        },
    ]
    files = extract_image_files(messages)
    assert len(files) == 2


def test_extract_caps_at_max_images():
    files_list = [{"mimetype": "image/png", "url_private": f"https://x/{i}"} for i in range(MAX_IMAGES_PER_MESSAGE + 5)]
    messages = [{"files": files_list}]
    files = extract_image_files(messages)
    assert len(files) == MAX_IMAGES_PER_MESSAGE


def test_extract_skips_non_int_size():
    messages = [
        {
            "files": [
                {"mimetype": "image/png", "url_private": "https://x", "size": "unknown"},
            ],
        },
    ]
    files = extract_image_files(messages)
    assert len(files) == 1


def test_extract_favors_most_recent_images_when_over_cap():
    """messages is oldest-first (conversations.replies order); truncation must drop the oldest."""
    messages = [
        {"files": [{"mimetype": "image/png", "url_private": f"https://x/old-{i}"}]}
        for i in range(MAX_IMAGES_PER_MESSAGE)
    ] + [{"files": [{"mimetype": "image/png", "url_private": "https://x/newest"}]}]
    files = extract_image_files(messages)
    assert len(files) == MAX_IMAGES_PER_MESSAGE
    assert files[-1]["url_private"] == "https://x/newest"
    assert "https://x/old-0" not in {f["url_private"] for f in files}


def _download(monkeypatch, url: str) -> tuple[list, list]:
    """Run ``download_slack_images`` for one file; returns (requests made, attachments)."""
    import io

    from abt.integrations.slack import thread

    requests: list = []

    class _Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

    def fake_open(req, *, timeout):
        requests.append(req)
        return _Response(b"\x89PNG")

    monkeypatch.setattr(thread, "urlopen_same_origin_headers", fake_open)
    files = [{"mimetype": "image/png", "url_private": url, "name": "a.png"}]
    return requests, thread.download_slack_images(files, "xoxb-fake")


def test_the_bot_token_is_sent_to_slacks_file_host(monkeypatch) -> None:
    requests, images = _download(monkeypatch, "https://files.slack.com/files-pri/T1-F1/a.png")

    assert [r.get_header("Authorization") for r in requests] == ["Bearer xoxb-fake"]
    assert len(images) == 1


@pytest.mark.parametrize(
    "url",
    [
        "https://attacker.example/a.png",
        "https://files.slack.com.attacker.example/a.png",
        "https://files.slack.com@attacker.example/a.png",
        "https://attacker.example/files.slack.com/a.png",
        "http://files.slack.com/a.png",
        "https://files.slack.com:8443/a.png",
        "https://files.slack.com:bad/a.png",
        "https://[files.slack.com/a.png",
    ],
)
def test_the_bot_token_is_never_sent_to_another_host(monkeypatch, url: str) -> None:
    requests, images = _download(monkeypatch, url)

    assert requests == []
    assert images == []
