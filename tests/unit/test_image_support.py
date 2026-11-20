"""Unit tests for image attachment support."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from abt.infra.llm.image_support import (
    MAX_IMAGE_BYTES,
    MAX_IMAGES_PER_MESSAGE,
    ImageAttachment,
    activate_image_buffer,
    deactivate_image_buffer,
    load_image_file,
    load_image_files,
    push_source_images,
)
from abt.infra.llm.prompt_builder import build_messages

# -- ImageAttachment -----------------------------------------------------------


def test_to_content_block_format():
    img = ImageAttachment(data=b"\x89PNG\r\n\x1a\n", media_type="image/png")
    block = img.to_content_block()
    b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
    assert block == {"type": "image", "base64": b64, "mime_type": "image/png"}


def test_to_content_block_format_for_pdf_uses_file_type():
    img = ImageAttachment(data=b"%PDF-1.4", media_type="application/pdf")
    block = img.to_content_block()
    b64 = base64.b64encode(b"%PDF-1.4").decode("ascii")
    assert block == {"type": "file", "base64": b64, "mime_type": "application/pdf"}


# -- load_image_file -----------------------------------------------------------


def test_load_image_file_reads_png(tmp_path: Path):
    p = tmp_path / "test.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
    img = load_image_file(str(p))
    assert img.media_type == "image/png"
    assert len(img.data) > 0


def test_load_image_file_rejects_unsupported_type(tmp_path: Path):
    p = tmp_path / "test.txt"
    p.write_text("not an image")
    with pytest.raises(ValueError, match="Unsupported attachment type"):
        load_image_file(str(p))


def test_load_image_file_rejects_missing_file():
    with pytest.raises(ValueError, match="not found"):
        load_image_file("/nonexistent/image.png")


def test_load_image_file_rejects_oversized(tmp_path: Path):
    p = tmp_path / "big.png"
    p.write_bytes(b"\x00" * (MAX_IMAGE_BYTES + 1))
    with pytest.raises(ValueError, match="exceeds"):
        load_image_file(str(p))


def test_load_image_file_reads_pdf(tmp_path: Path):
    p = tmp_path / "report.pdf"
    p.write_bytes(b"%PDF-1.4" + b"\x00" * 100)
    doc = load_image_file(str(p))
    assert doc.media_type == "application/pdf"
    assert len(doc.data) > 0


def test_load_image_file_pdf_content_block_carries_sanitized_name(tmp_path: Path):
    """Bedrock Converse rejects '.', '_' etc. in document names (confirmed live)."""
    p = tmp_path / "pr371_fix_summary.pdf"
    p.write_bytes(b"%PDF-1.4" + b"\x00" * 100)
    doc = load_image_file(str(p))
    block = doc.to_content_block()
    assert block["name"] == "pr371 fix summary"


def test_to_content_block_pdf_sets_both_name_and_filename():
    """OpenAI's converter reads `filename`, Bedrock reads `name` -- set both."""
    doc = ImageAttachment(data=b"%PDF-1.4", media_type="application/pdf", name="report.pdf")
    block = doc.to_content_block()
    assert block["name"] == "report"
    assert block["filename"] == "report"


def test_to_content_block_image_type_omits_name():
    img = ImageAttachment(data=b"x", media_type="image/png", name="screenshot.png")
    assert "name" not in img.to_content_block()


def test_load_image_files_loads_multiple(tmp_path: Path):
    for name in ("a.png", "b.jpeg"):
        (tmp_path / name).write_bytes(b"\x00" * 10)
    imgs = load_image_files([str(tmp_path / "a.png"), str(tmp_path / "b.jpeg")])
    assert len(imgs) == 2


# -- ContextVar buffer ---------------------------------------------------------


def test_buffer_round_trip():
    buf = activate_image_buffer()
    try:
        img = ImageAttachment(data=b"x", media_type="image/png")
        push_source_images([img])
        assert len(buf) == 1
        assert buf[0] is img
    finally:
        deactivate_image_buffer()


def test_push_without_active_buffer_is_noop():
    deactivate_image_buffer()
    push_source_images([ImageAttachment(data=b"x", media_type="image/png")])
    buf = activate_image_buffer()
    try:
        assert len(buf) == 0
    finally:
        deactivate_image_buffer()


def test_deactivate_clears_buffer():
    activate_image_buffer()
    push_source_images([ImageAttachment(data=b"a", media_type="image/png")])
    deactivate_image_buffer()
    new_buf = activate_image_buffer()
    try:
        assert len(new_buf) == 0
    finally:
        deactivate_image_buffer()


def test_buffer_isolation_between_invocations():
    """Each activate creates a fresh buffer; old one is abandoned."""
    buf1 = activate_image_buffer()
    push_source_images([ImageAttachment(data=b"a", media_type="image/png")])
    deactivate_image_buffer()

    buf2 = activate_image_buffer()
    try:
        push_source_images([ImageAttachment(data=b"b", media_type="image/jpeg")])
        assert len(buf2) == 1
        assert buf2[0].data == b"b"
        assert len(buf1) == 1  # old buffer untouched
    finally:
        deactivate_image_buffer()


def test_failure_path_cleans_up():
    """Images pushed before an exception don't leak to the next invocation."""
    activate_image_buffer()
    push_source_images([ImageAttachment(data=b"leaked?", media_type="image/png")])
    deactivate_image_buffer()  # simulates finally block

    buf2 = activate_image_buffer()
    try:
        assert len(buf2) == 0
    finally:
        deactivate_image_buffer()


# -- build_messages with images ------------------------------------------------


def test_build_messages_attaches_images_to_last_message():
    imgs = [ImageAttachment(data=b"img1", media_type="image/png")]
    messages = build_messages("describe this", images=imgs)
    assert len(messages) == 1
    content = messages[0].content
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "describe this"}
    assert content[1]["type"] == "image"


def test_build_messages_with_context_attaches_to_prompt_not_context():
    imgs = [ImageAttachment(data=b"img", media_type="image/jpeg")]
    messages = build_messages("task", thread_context="context", images=imgs)
    assert len(messages) == 2
    assert isinstance(messages[0].content, str)
    assert isinstance(messages[1].content, list)
    assert messages[1].content[0]["text"] == "task"


def test_build_messages_no_images_unchanged():
    messages = build_messages("hello")
    assert len(messages) == 1
    assert isinstance(messages[0].content, str)
    assert messages[0].content == "hello"


def test_build_messages_multiple_images():
    imgs = [
        ImageAttachment(data=b"a", media_type="image/png"),
        ImageAttachment(data=b"b", media_type="image/jpeg"),
    ]
    messages = build_messages("look", images=imgs)
    content = messages[0].content
    assert isinstance(content, list)
    assert len(content) == 3  # 1 text + 2 images


def test_build_messages_caps_at_max_images():
    imgs = [ImageAttachment(data=b"x", media_type="image/png") for _ in range(MAX_IMAGES_PER_MESSAGE + 3)]
    messages = build_messages("many", images=imgs)
    content = messages[0].content
    assert isinstance(content, list)
    assert len(content) == 1 + MAX_IMAGES_PER_MESSAGE


def test_build_messages_dedupes_duplicate_document_names():
    """Two PDFs with the same filename must not collide (Bedrock rejects duplicates)."""
    docs = [
        ImageAttachment(data=b"a", media_type="application/pdf", name="report.pdf"),
        ImageAttachment(data=b"b", media_type="application/pdf", name="report.pdf"),
    ]
    messages = build_messages("look", images=docs)
    content = messages[0].content
    file_blocks = [block for block in content if block["type"] == "file"]
    assert [b["name"] for b in file_blocks] == ["report", "report (2)"]
    assert [b["filename"] for b in file_blocks] == ["report", "report (2)"]


def test_images_option_spec_coerces_to_list_not_str():
    """Regression: kind="custom" without coerce= must coerce to a list, not fall through to str(raw)."""
    from abt.runner.option_spec import OPTION_SPECS

    spec = next(s for s in OPTION_SPECS if s.name == "images")
    imgs = [ImageAttachment(data=b"x", media_type="image/png")]
    assert spec.coerce_value(imgs) == imgs


def test_attach_images_noop_when_last_message_not_human():
    from abt.infra.llm.prompt_builder import _attach_images

    messages = [AIMessage(content="ai")]
    _attach_images(messages, [ImageAttachment(data=b"x", media_type="image/png")])
    assert messages == [AIMessage(content="ai")]
