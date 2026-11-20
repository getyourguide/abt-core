"""Tests for ``abt.integrations.databricks.permissions``."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from abt.integrations.databricks.permissions import _VALID_OBJECT_TYPES, get_permissions_markdown


def test_types_are_the_hyphenated_spellings_the_api_accepts() -> None:
    """Regression: the allowlist used ``sql_warehouses``, ``registered_models``, ``serving_endpoints`` and
    ``workspace_files``, which the Permissions API rejects as unsupported object types."""
    assert {"warehouses", "registered-models", "serving-endpoints", "files", "notebooks"} <= _VALID_OBJECT_TYPES
    assert not {"sql_warehouses", "registered_models", "serving_endpoints", "workspace_files"} & _VALID_OBJECT_TYPES


def test_type_is_sent_to_the_api_unchanged() -> None:
    mock_client = MagicMock()
    mock_client.permissions.get.return_value = MagicMock(access_control_list=[])
    with patch("abt.integrations.databricks.permissions.get_databricks_client", return_value=mock_client):
        get_permissions_markdown("registered-models", "main.sales.model")

    mock_client.permissions.get.assert_called_once_with(
        request_object_type="registered-models", request_object_id="main.sales.model"
    )


def test_unsupported_type_lists_the_valid_ones() -> None:
    with pytest.raises(ValueError, match="warehouses"):
        get_permissions_markdown("sql_warehouses", "abc")


def test_acl_entries_show_permission_levels_not_sdk_reprs() -> None:
    """Regression: entries printed ``[Permission(inherited=False, ..., permission_level=<PermissionLevel...>)]``."""
    from databricks.sdk.service import iam

    acl = iam.ObjectPermissions(
        access_control_list=[
            iam.AccessControlResponse(
                group_name="data-eng",
                all_permissions=[iam.Permission(permission_level=iam.PermissionLevel.CAN_MONITOR)],
            ),
            iam.AccessControlResponse(
                service_principal_name="sp-uuid",
                display_name="etl-runner",
                all_permissions=[
                    iam.Permission(
                        permission_level=iam.PermissionLevel.CAN_MANAGE,
                        inherited=True,
                        inherited_from_object=["/jobs/"],
                    )
                ],
            ),
        ]
    )
    mock_client = MagicMock()
    mock_client.permissions.get.return_value = acl
    with patch("abt.integrations.databricks.permissions.get_databricks_client", return_value=mock_client):
        md = get_permissions_markdown("jobs", "1")

    assert "- **data-eng**: CAN_MONITOR" in md
    assert "- **etl-runner (sp-uuid)**: CAN_MANAGE (inherited from /jobs/)" in md
    assert "Permission(" not in md
