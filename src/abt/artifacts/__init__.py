"""Compilation artifacts for abt projects (manifest models + compile workflow)."""

from __future__ import annotations

from abt.artifacts.compile import (
    compile_manifest,
    enrich_manifest_for_docs,
)
from abt.artifacts.compile_workflow import (
    CompileContext,
    CompileRequest,
    resource_to_node,
    run_compile_workflow,
    run_compile_workflow_with_context,
)
from abt.artifacts.context_workflow import effective_lazy_context, materialize_context_from_manifest
from abt.artifacts.io import load_manifest, write_manifest
from abt.artifacts.models import (
    SCHEMA_VERSION,
    ActivatesRef,
    AgentResource,
    AgentTestSuiteManifest,
    CompiledProjectConfig,
    ContextResource,
    JudgeAssertionRecord,
    ManifestMetadata,
    McpResource,
    McpToolInfo,
    PromptResource,
    PromptSchemaEntry,
    SkillResource,
    SuiteCaseRecord,
    WritableManifest,
)
from abt.artifacts.prompts import (
    discover_prompt_markdown_files,
    expand_prompt_entry_to_text,
    resolve_user_prompt_argument,
)
from abt.context.resolver import resolve_context_content

__all__ = [
    "SCHEMA_VERSION",
    "ActivatesRef",
    "AgentResource",
    "AgentTestSuiteManifest",
    "CompileContext",
    "CompileRequest",
    "CompiledProjectConfig",
    "ContextResource",
    "JudgeAssertionRecord",
    "ManifestMetadata",
    "McpResource",
    "McpToolInfo",
    "PromptResource",
    "PromptSchemaEntry",
    "SkillResource",
    "SuiteCaseRecord",
    "WritableManifest",
    "compile_manifest",
    "discover_prompt_markdown_files",
    "effective_lazy_context",
    "enrich_manifest_for_docs",
    "expand_prompt_entry_to_text",
    "load_manifest",
    "materialize_context_from_manifest",
    "resolve_context_content",
    "resolve_user_prompt_argument",
    "resource_to_node",
    "run_compile_workflow",
    "run_compile_workflow_with_context",
    "write_manifest",
]
