from __future__ import annotations

import asyncio
import html
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from abt.context import VarCallable
from abt.core.orchestrator import RunResult
from abt.exposures import ExposureResource
from abt.exposures.dispatcher import build_ad_hoc_exposure, dispatch_exposure
from abt.profiles import ProfileTarget

_CREDS = {"url": "https://x.atlassian.net", "username": "u@x.com", "api_token": "tok"}


def _profile_with_atlassian() -> ProfileTarget:
    return ProfileTarget(
        type="openai",
        model_id="gpt-4.1-mini",
        credentials={"atlassian": _CREDS},
    )


def _profile_empty() -> ProfileTarget:
    return ProfileTarget(type="openai", model_id="gpt-4.1-mini", credentials={})


def _make_page(version: int = 3, title: str = "Existing Title", page_id: str = "99") -> dict[str, Any]:
    return {"id": page_id, "version": {"number": version}, "title": title}


def _confluence_exposure(
    *,
    page_id: str = "12345",
    title: str = "",
    representation: str = "wiki",
    minor_edit: bool = False,
) -> ExposureResource:
    cfg: dict[str, Any] = {"page_id": page_id}
    if title:
        cfg["title"] = title
    cfg["representation"] = representation
    cfg["minor_edit"] = minor_edit
    return ExposureResource(
        unique_id="exposure.p.publish",
        name="publish",
        type="confluence",
        credentials_ns="atlassian",
        config=cfg,
        source_path="exposures/publish.yaml",
    )


def _mock_client_for_mode_a(page: dict[str, Any]) -> MagicMock:
    client = MagicMock()
    client.get_page_by_id.return_value = page
    # put must return non-None (truthy dict) to pass the None-check in _update_page_direct
    client.put.return_value = {"id": page["id"], "version": {"number": page["version"]["number"] + 1}}
    return client


# ---------------------------------------------------------------------------
# Ad-hoc exposure parsing
# ---------------------------------------------------------------------------


def test_build_ad_hoc_exposure_confluence_sets_page_id_and_atlassian_ns() -> None:
    ex = build_ad_hoc_exposure("confluence:12345")
    assert ex.type == "confluence"
    assert ex.credentials_ns == "atlassian"
    assert ex.config["page_id"] == "12345"


# ---------------------------------------------------------------------------
# _prepare_body helper
# ---------------------------------------------------------------------------


def test_prepare_body_storage_wraps_and_escapes() -> None:
    from abt.adapters.confluence import _prepare_body

    raw = "hello <world> & 'stuff'"
    result = _prepare_body(raw, "storage")
    assert result == f"<pre>{html.escape(raw)}</pre>"


def test_prepare_body_wiki_passes_through() -> None:
    from abt.adapters.confluence import _prepare_body

    raw = "hello <world>"
    assert _prepare_body(raw, "wiki") == raw


def test_truncation_after_storage_prepare_keeps_final_body_under_limit() -> None:
    """HTML escaping expands ``<``; truncating only the raw payload can still exceed the API limit."""
    from abt.adapters.confluence import _CONFLUENCE_BODY_LIMIT, _prepare_body, _truncate_if_needed

    raw = "<" * 300_000
    prepared = _prepare_body(raw, "storage")
    assert len(prepared) > _CONFLUENCE_BODY_LIMIT
    final = _truncate_if_needed(prepared)
    assert len(final) <= _CONFLUENCE_BODY_LIMIT


# ---------------------------------------------------------------------------
# Mode A: update by page_id — now uses client.put directly
# ---------------------------------------------------------------------------


def test_mode_a_calls_put_not_update_page() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    page = _make_page(version=2, title="My Page")
    client = _mock_client_for_mode_a(page)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="Hello Confluence"),
            config={"page_id": "42", "representation": "wiki", "minor_edit": False},
            credentials=_CREDS,
        )

    client.get_page_by_id.assert_called_once_with(page_id="42", expand="version,title,space")
    # _update_page_direct uses client.put, NOT client.update_page
    client.put.assert_called_once()
    client.update_page.assert_not_called()
    # Verify REST path and payload
    call_path = client.put.call_args.args[0]
    assert "rest/api/content/42" in call_path
    data = client.put.call_args.kwargs["data"]
    assert data["id"] == "42"
    assert data["title"] == "My Page"
    assert data["version"]["number"] == 3  # current(2) + 1
    assert data["version"]["minorEdit"] is False
    assert data["body"]["wiki"]["value"] == "Hello Confluence"


def test_mode_a_preserves_existing_title_when_omitted() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    page = _make_page(version=1, title="Original Title")
    client = _mock_client_for_mode_a(page)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"page_id": "99", "representation": "wiki"},
            credentials=_CREDS,
        )

    assert client.put.call_args.kwargs["data"]["title"] == "Original Title"


def test_mode_a_overrides_title_when_provided() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    page = _make_page(version=1, title="Old Title")
    client = _mock_client_for_mode_a(page)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"page_id": "99", "title": "New Title", "representation": "wiki"},
            credentials=_CREDS,
        )

    assert client.put.call_args.kwargs["data"]["title"] == "New Title"


def test_mode_a_passes_minor_edit_true() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    page = _make_page(version=1)
    client = _mock_client_for_mode_a(page)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"page_id": "1", "minor_edit": True, "representation": "wiki"},
            credentials=_CREDS,
        )

    assert client.put.call_args.kwargs["data"]["version"]["minorEdit"] is True


def test_mode_a_parses_string_false_for_minor_edit() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    page = _make_page(version=1)
    client = _mock_client_for_mode_a(page)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"page_id": "1", "minor_edit": "false", "representation": "wiki"},
            credentials=_CREDS,
        )

    assert client.put.call_args.kwargs["data"]["version"]["minorEdit"] is False


def test_mode_a_raises_on_invalid_minor_edit_value() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    page = _make_page(version=1)
    client = _mock_client_for_mode_a(page)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        with pytest.raises(ValueError, match="minor_edit"):
            confluence_dispatcher(
                result=RunResult(ok=True, text="body"),
                config={"page_id": "1", "minor_edit": "maybe"},
                credentials=_CREDS,
            )


def test_mode_a_raises_when_page_not_found() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    client = MagicMock()
    client.get_page_by_id.return_value = None

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        with pytest.raises(ValueError, match="not found"):
            confluence_dispatcher(
                result=RunResult(ok=True, text="body"),
                config={"page_id": "999"},
                credentials=_CREDS,
            )


def test_mode_a_raises_when_put_returns_none() -> None:
    """_update_page_direct must raise RuntimeError when client.put returns None (silent failure)."""
    from abt.adapters.confluence import confluence_dispatcher

    page = _make_page(version=1)
    client = _mock_client_for_mode_a(page)
    client.put.return_value = None  # simulate silent SDK failure

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        with pytest.raises(RuntimeError, match="returned None"):
            confluence_dispatcher(
                result=RunResult(ok=True, text="body"),
                config={"page_id": "1", "representation": "wiki"},
                credentials=_CREDS,
            )


def test_raises_on_missing_credentials() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    with pytest.raises(ValueError, match="credentials.atlassian"):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"page_id": "123"},
            credentials={},
        )


def test_raises_on_invalid_representation() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    page = _make_page()
    client = _mock_client_for_mode_a(page)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        with pytest.raises(ValueError, match="representation"):
            confluence_dispatcher(
                result=RunResult(ok=True, text="body"),
                config={"page_id": "1", "representation": "html"},
                credentials=_CREDS,
            )


def test_raises_when_neither_page_id_nor_space_title_given() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    client = MagicMock()

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        with pytest.raises(ValueError, match="space_key"):
            confluence_dispatcher(
                result=RunResult(ok=True, text="body"),
                config={},
                credentials=_CREDS,
            )


def test_truncates_large_content() -> None:
    from abt.adapters.confluence import _CONFLUENCE_BODY_LIMIT, confluence_dispatcher

    page = _make_page(version=1)
    client = _mock_client_for_mode_a(page)
    large_body = "x" * (_CONFLUENCE_BODY_LIMIT + 5000)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text=large_body),
            # Use wiki to avoid <pre> wrapping inflating the length
            config={"page_id": "1", "representation": "wiki"},
            credentials=_CREDS,
        )

    sent_body: str = client.put.call_args.kwargs["data"]["body"]["wiki"]["value"]
    assert len(sent_body) <= _CONFLUENCE_BODY_LIMIT
    assert "[TRUNCATED" in sent_body


def test_mode_a_append_prepends_existing_storage_body() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    page = _make_page(version=1)
    page["body"] = {"storage": {"value": "<p>old content</p>"}}
    client = _mock_client_for_mode_a(page)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="new content"),
            config={"page_id": "1", "representation": "storage", "write_mode": "append"},
            credentials=_CREDS,
        )

    client.get_page_by_id.assert_called_once_with(page_id="1", expand="version,title,space,body.storage")
    sent_body: str = client.put.call_args.kwargs["data"]["body"]["storage"]["value"]
    assert sent_body.startswith("<p>old content</p>")
    assert "<pre>new content</pre>" in sent_body


def test_append_with_wiki_representation_raises() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    with pytest.raises(ValueError, match="write_mode: append requires representation: storage"):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"page_id": "1", "representation": "wiki", "write_mode": "append"},
            credentials=_CREDS,
        )


def test_invalid_write_mode_raises() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    with pytest.raises(ValueError, match="write_mode"):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"page_id": "1", "write_mode": "recreate"},
            credentials=_CREDS,
        )


def test_invalid_on_existing_raises() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    with pytest.raises(ValueError, match="on_existing"):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"space_key": "MOCK", "title": "testing", "on_existing": "explode"},
            credentials=_CREDS,
        )


def test_mode_b_on_existing_fail_raises_when_page_already_exists() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    existing = _make_page(version=2, title="testing", page_id="9001")
    client = _mock_client_mode_b(existing_page=existing)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        with pytest.raises(ValueError, match="already exists"):
            confluence_dispatcher(
                result=RunResult(ok=True, text="body"),
                config={"space_key": "MOCK", "title": "testing", "on_existing": "fail"},
                credentials=_CREDS,
            )

    client.put.assert_not_called()
    client.create_page.assert_not_called()


def test_mode_b_on_existing_fail_skips_parent_creation_side_effect() -> None:
    """on_existing: fail must short-circuit before touching parent_path — a failing dispatch
    should never create placeholder parent pages as a side effect."""
    from abt.adapters.confluence import confluence_dispatcher

    existing = _make_page(version=2, title="testing", page_id="9001")
    client = MagicMock()
    client.get_page_by_title.return_value = existing  # both target and parent_path lookups "exist"

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        with pytest.raises(ValueError, match="already exists"):
            confluence_dispatcher(
                result=RunResult(ok=True, text="body"),
                config={
                    "space_key": "MOCK",
                    "title": "testing",
                    "on_existing": "fail",
                    "parent_path": "Missing Parent",
                    "create_parents": True,
                },
                credentials=_CREDS,
            )

    client.create_page.assert_not_called()


def test_mode_b_on_existing_fail_allows_creation_when_absent() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    client = _mock_client_mode_b(existing_page=None)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="new content"),
            config={"space_key": "MOCK", "title": "testing", "on_existing": "fail"},
            credentials=_CREDS,
        )

    client.create_page.assert_called_once()


def test_mode_b_append_prepends_existing_storage_body() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    existing = _make_page(version=2, title="testing", page_id="9001")
    existing["body"] = {"storage": {"value": "<p>old</p>"}}
    client = _mock_client_mode_b(existing_page=existing)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="new"),
            config={"space_key": "MOCK", "title": "testing", "representation": "storage", "write_mode": "append"},
            credentials=_CREDS,
        )

    sent_body: str = client.put.call_args.kwargs["data"]["body"]["storage"]["value"]
    assert sent_body.startswith("<p>old</p>")
    assert "<pre>new</pre>" in sent_body


def test_mode_a_storage_representation_escapes_html() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    page = _make_page(version=1)
    client = _mock_client_for_mode_a(page)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="<b>bold</b> & stuff"),
            config={"page_id": "1", "representation": "storage"},
            credentials=_CREDS,
        )

    sent_body: str = client.put.call_args.kwargs["data"]["body"]["storage"]["value"]
    assert "<b>" not in sent_body
    assert "&lt;b&gt;" in sent_body
    assert sent_body.startswith("<pre>")
    assert sent_body.endswith("</pre>")


# ---------------------------------------------------------------------------
# Mode B: upsert by space_key + title
# ---------------------------------------------------------------------------


def _mock_client_mode_b(*, existing_page: dict[str, Any] | None = None) -> MagicMock:
    """Client where get_page_by_title returns existing_page (or None for create path)."""
    client = MagicMock()
    client.get_page_by_title.return_value = existing_page
    client.create_page.return_value = {"id": "NEW123"}
    if existing_page:
        client.put.return_value = {
            "id": existing_page["id"],
            "version": {"number": existing_page["version"]["number"] + 1},
        }
    return client


def test_mode_b_updates_existing_page() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    existing = _make_page(version=2, title="testing", page_id="9001")
    client = _mock_client_mode_b(existing_page=existing)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="report body"),
            config={"space_key": "MOCK", "title": "testing", "representation": "wiki"},
            credentials=_CREDS,
        )

    client.put.assert_called_once()
    data = client.put.call_args.kwargs["data"]
    assert data["id"] == "9001"
    assert data["title"] == "testing"
    assert data["body"]["wiki"]["value"] == "report body"
    assert data["version"]["number"] == 3  # 2 + 1
    client.create_page.assert_not_called()


def test_mode_b_creates_new_page_when_not_found() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    client = _mock_client_mode_b(existing_page=None)

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="new content"),
            config={"space_key": "MOCK", "title": "testing", "representation": "wiki"},
            credentials=_CREDS,
        )

    client.create_page.assert_called_once()
    kw = client.create_page.call_args.kwargs
    assert kw["space"] == "MOCK"
    assert kw["title"] == "testing"
    assert kw["body"] == "new content"
    assert kw["parent_id"] is None
    client.put.assert_not_called()


def test_mode_b_raises_when_create_returns_none() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    client = _mock_client_mode_b(existing_page=None)
    client.create_page.return_value = None  # simulate silent SDK failure

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        with pytest.raises(RuntimeError, match="unexpected result"):
            confluence_dispatcher(
                result=RunResult(ok=True, text="body"),
                config={"space_key": "MOCK", "title": "testing"},
                credentials=_CREDS,
            )


def test_mode_b_resolves_single_parent_path() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    parent_page = _make_page(version=1, title="Data Platform", page_id="111")
    client = MagicMock()
    # Keyed on title rather than call order — the target-page existence check and the
    # parent_path resolution can run in either order.
    client.get_page_by_title.side_effect = lambda space_key, title, expand: (
        parent_page if title == "Data Platform" else None
    )
    client.create_page.return_value = {"id": "NEW123"}

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"space_key": "MOCK", "title": "testing", "parent_path": "Data Platform"},
            credentials=_CREDS,
        )

    # create_page called once for the target page, with parent_id="111"
    client.create_page.assert_called_once()
    kw = client.create_page.call_args.kwargs
    assert kw["parent_id"] == "111"
    assert kw["title"] == "testing"


def test_mode_b_creates_missing_parent_when_create_parents_true() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    client = MagicMock()
    # First call: parent "A" → not found → create
    # Second call: target "testing" → not found → create
    client.get_page_by_title.return_value = None
    client.create_page.side_effect = [{"id": "PARENT1"}, {"id": "NEW999"}]

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={
                "space_key": "MOCK",
                "title": "testing",
                "parent_path": "A",
                "create_parents": True,
            },
            credentials=_CREDS,
        )

    assert client.create_page.call_count == 2
    # First create is the parent placeholder
    assert client.create_page.call_args_list[0].kwargs["title"] == "A"
    # Second create is the target
    assert client.create_page.call_args_list[1].kwargs["title"] == "testing"
    assert client.create_page.call_args_list[1].kwargs["parent_id"] == "PARENT1"


def test_mode_b_raises_when_parent_missing_and_create_parents_false() -> None:
    from abt.adapters.confluence import confluence_dispatcher

    client = MagicMock()
    client.get_page_by_title.return_value = None

    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        with pytest.raises(ValueError, match="not found in space"):
            confluence_dispatcher(
                result=RunResult(ok=True, text="body"),
                config={
                    "space_key": "MOCK",
                    "title": "testing",
                    "parent_path": "Missing Parent",
                    "create_parents": False,
                },
                credentials=_CREDS,
            )


def test_mode_b_resolves_slash_parent_path() -> None:
    """parent_path: 'A/B' resolves two segments in order."""
    from abt.adapters.confluence import _parse_parent_path

    assert _parse_parent_path("A/B/C") == ["A", "B", "C"]
    assert _parse_parent_path(["A", "B"]) == ["A", "B"]
    assert _parse_parent_path("") == []
    assert _parse_parent_path(None) == []


# ---------------------------------------------------------------------------
# Full workflow tests via dispatch_exposure
# ---------------------------------------------------------------------------


def test_dispatch_exposure_confluence_requires_atlassian_credentials() -> None:
    exposure = _confluence_exposure()
    result = RunResult(ok=True, text="hello")

    with pytest.raises(ValueError, match="no usable credentials"):
        asyncio.run(
            dispatch_exposure(
                exposure,
                result=result,
                profile=_profile_empty(),
                var_callable=VarCallable({}),
                providers_dir=None,
            )
        )


def test_dispatch_exposure_confluence_mode_a_invokes_dispatcher() -> None:
    page = _make_page(version=1, title="T")
    mock_client = _mock_client_for_mode_a(page)

    exposure = _confluence_exposure(page_id="42", representation="wiki")
    result = RunResult(ok=True, text="report")

    with patch("abt.adapters.confluence.confluence_client", return_value=(mock_client, "")):
        asyncio.run(
            dispatch_exposure(
                exposure,
                result=result,
                profile=_profile_with_atlassian(),
                var_callable=VarCallable({}),
                providers_dir=None,
            )
        )

    mock_client.put.assert_called_once()
    assert mock_client.put.call_args.kwargs["data"]["body"]["wiki"]["value"] == "report"
