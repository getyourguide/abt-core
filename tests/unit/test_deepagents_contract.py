"""Pins the deepagents surface abt reaches into, so a bump that moves it fails here and not at run time."""

from __future__ import annotations

import importlib
import os
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from deepagents.middleware.filesystem import FilesystemMiddleware, _permission_error
from deepagents.middleware.subagents import _EXCLUDED_STATE_KEYS
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.runnables import RunnableLambda

from abt.packages.workspace_routes import WorkspaceRoute
from abt.project.config import ProjectConfig
from abt.runtime import AgentConfig, agent_factory, create_agent_from_config
from abt.runtime_context import project_config_scope

#: ``module -> names`` abt imports from deepagents' non-public API.
_PRIVATE_SURFACE = {
    "deepagents._models": ["resolve_model"],
    "deepagents.middleware._state": ["private_state_field_names"],
    "deepagents.middleware._utils": ["append_to_system_message"],
    "deepagents.middleware._prompt_caching": ["append_prompt_caching_middleware"],
    "deepagents.middleware.subagents": ["_EXCLUDED_STATE_KEYS", "CompiledSubAgent", "GENERAL_PURPOSE_SUBAGENT"],
    "deepagents.graph": ["_harness_profile_for_model"],
}


@pytest.mark.parametrize(("module", "names"), list(_PRIVATE_SURFACE.items()))
def test_private_deepagents_names_abt_imports_still_exist(module, names):
    mod = importlib.import_module(module)
    missing = [n for n in names if not hasattr(mod, n)]
    assert not missing, f"{module} no longer exposes {missing}"


def test_excluded_state_keys_cover_what_a_background_subagent_must_not_inherit():
    """Background dispatch reuses this set (``background_subagent_middleware``): parent-owned state stays home."""
    assert {"messages", "todos", "structured_response"} <= set(_EXCLUDED_STATE_KEYS)


def test_filesystem_middleware_accepts_the_permissions_kwarg():
    """abt passes ``permissions`` to enforce read-only routes on supervisors and leaf agents."""
    assert "permissions" in FilesystemMiddleware.__init__.__code__.co_varnames


def test_supervisor_filesystem_middleware_does_not_use_the_deprecated_permissions_kwarg(tmp_path: Path):
    """deepagents 0.9 removes ``FilesystemMiddleware(_permissions=...)``; the supervisor override must avoid it."""
    package_root = tmp_path / "package"
    (package_root / ".agents").mkdir(parents=True)
    (tmp_path / "external").mkdir()
    run_dir = tmp_path / "ws" / "target" / "run_results" / "r1"
    run_dir.mkdir(parents=True)
    child = {"name": "child", "description": "child", "runnable": RunnableLambda(lambda _s: {"messages": []})}
    cfg = AgentConfig(name="agent", system_prompt="sys", subagents=[child])

    with (
        patch("abt.runtime.agent_backend.get_package_root", return_value=package_root),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
        patch("abt.runtime.agent_factory.get_model", return_value=GenericFakeChatModel(messages=iter([]))),
        warnings.catch_warnings(),
    ):
        warnings.filterwarnings("error", message=r".*_permissions.*")
        create_agent_from_config(cfg, run_results_dir=run_dir)


def test_leaf_filesystem_middleware_does_not_use_the_deprecated_permissions_kwarg(tmp_path: Path):
    """The leaf-agent mount takes the same ``permissions`` kwarg as the supervisor override."""
    route = WorkspaceRoute(
        virtual_prefix="/workspace/repos/", disk_path=tmp_path, promoting_tools=frozenset({"clone_repo"})
    )
    with project_config_scope(ProjectConfig()), warnings.catch_warnings():
        warnings.filterwarnings("error", message=r".*_permissions.*")
        middleware = agent_factory._leaf_skill_and_fs_middleware(
            AgentConfig(name="leaf", system_prompt="sys"),
            run_results_dir=tmp_path,
            workspace_routes=[route],
            context_root=tmp_path,
            effective_tools=[SimpleNamespace(name="clone_repo")],
        )

    assert any(isinstance(mw, FilesystemMiddleware) for mw in middleware)


def test_filesystem_middleware_accepts_offload_binary_content_and_tool_descriptions():
    """abt replaces deepagents' own instance to turn on ``flags.offload_binary_content``."""
    params = FilesystemMiddleware.__init__.__code__.co_varnames
    assert {"offload_binary_content", "custom_tool_descriptions"} <= set(params)


def test_offloaded_media_reference_key_is_the_one_abt_neutralises():
    """``ToolMessageRepairMiddleware`` strips this key when the filesystem middleware did not swap the bytes back."""
    from deepagents.middleware._blob_offload import _BLOB_REF_KEY

    from abt.infra.llm.tool_message_repair import OFFLOADED_MEDIA_KEY

    assert OFFLOADED_MEDIA_KEY == _BLOB_REF_KEY


def test_read_only_routes_stay_denied_under_symlinked_roots(tmp_path: Path, monkeypatch):
    """deepagents checks the symlink-resolved path too: abt's logical (symlinked) roots must still behave."""
    real = tmp_path.resolve()
    (real / "proj" / "context").mkdir(parents=True)
    (real / "run_results").mkdir()
    proj_link, rr_link = real / "proj_link", real / "rr_link"
    proj_link.symlink_to(real / "proj")
    rr_link.symlink_to(real / "run_results")
    # A symlink *inside* a read-only route that points at the writable area must not become a write path.
    (real / "proj" / "context" / "escape").symlink_to(real / "run_results")
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(proj_link))

    with project_config_scope(ProjectConfig()):
        backend = agent_factory._backend(
            None, run_results_dir=rr_link, extra_routes=[], context_root=proj_link / "context", skill_allowmap=None
        )
    rules = agent_factory._default_supervisor_permissions([])

    def verdict(path: str) -> str | None:
        return _permission_error(rules, "write", backend, path)

    assert verdict("/workspace/out.md") is None
    for denied in ("/workspace/context/x.md", "/workspace/context/escape/leak.md", "/external/x", "/.agents/x"):
        assert verdict(denied) is not None, denied
    assert os.environ["ABT_PROJECT_ROOT"] == str(proj_link)
