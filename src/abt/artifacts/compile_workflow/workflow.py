"""Orchestrate compile phases in order (typed choke layer for manifest compilation)."""

from __future__ import annotations

from abt.artifacts.compile_workflow.phase_agents import run_agent_resources_phase
from abt.artifacts.compile_workflow.phase_context import run_context_phase
from abt.artifacts.compile_workflow.phase_discovery import run_discovery_phase
from abt.artifacts.compile_workflow.phase_finalize import run_finalize_phase
from abt.artifacts.compile_workflow.phase_mcp_validation import run_mcp_validation_phase
from abt.artifacts.compile_workflow.phase_selective import run_selective_phase
from abt.artifacts.compile_workflow.phase_template_vars import run_template_vars_phase
from abt.artifacts.compile_workflow.phase_wire import run_wire_phase
from abt.artifacts.compile_workflow.template_sources import raise_located_template_error
from abt.artifacts.compile_workflow.types import CompileContext, CompileRequest
from abt.artifacts.models import WritableManifest
from abt.exceptions import ManifestError
from abt.infra.suggest import did_you_mean

__all__ = ["run_compile_workflow", "run_compile_workflow_with_context"]


def run_compile_workflow_with_context(request: CompileRequest) -> CompileContext:
    """Run all phases and return the populated :class:`CompileContext` (includes ``manifest``)."""
    ctx = CompileContext(request=request)
    try:
        return _run_phases(ctx)
    except Exception as exc:
        raise_located_template_error(exc, ctx.discovery, request.project_root.absolute())
        raise


def _run_phases(ctx: CompileContext) -> CompileContext:
    from abt.infra.observability.hooks import run_compile_phase

    request = ctx.request
    ctx.discovery = run_compile_phase("discovery", lambda: run_discovery_phase(request))
    ctx.selective = run_compile_phase(
        "selective",
        lambda: run_selective_phase(
            ctx.discovery,
            compile_selector=request.compile_selector,
            compile_prompt_stem=request.compile_prompt_stem,
        ),
    )
    run_compile_phase(
        "mcp_validation",
        lambda: run_mcp_validation_phase(ctx.discovery, ctx.selective, live=request.live),
    )
    ctx.template_vars = run_compile_phase(
        "template_vars",
        lambda: run_template_vars_phase(request, ctx.discovery, ctx.selective),
    )
    ctx.context_phase = run_compile_phase(
        "context",
        lambda: run_context_phase(request, ctx.discovery, ctx.selective, ctx.template_vars),
    )
    ctx.agents = run_compile_phase(
        "agents",
        lambda: run_agent_resources_phase(
            request,
            ctx.discovery,
            ctx.selective,
            ctx.template_vars,
            ctx.context_phase,
        ),
    )
    ctx.wired = run_compile_phase(
        "wire",
        lambda: run_wire_phase(
            ctx.discovery,
            ctx.template_vars,
            ctx.context_phase,
            ctx.agents,
            ctx.selective,
        ),
    )
    ctx.manifest = run_compile_phase(
        "finalize",
        lambda: run_finalize_phase(
            request.project_root,
            ctx.discovery,
            ctx.selective,
            ctx.context_phase,
            ctx.wired,
            ctx.template_vars,
            discovered_tools=ctx.discovery.discovered_tools,
            live=request.live,
        ),
    )
    # Benchmarks need the finished workflow graph; a selective compile (`-s`) has only a slice of it.
    selective = request.compile_selector is not None or request.compile_prompt_stem is not None
    if not selective:
        from abt.bench.loader import collect_project_benchmarks

        manifest = ctx.manifest
        benchmarks = run_compile_phase("benchmarks", lambda: collect_project_benchmarks(request.project_root, manifest))
        ctx.manifest = manifest.model_copy(update={"benchmarks": benchmarks})
        run_compile_phase("tests", lambda: _validate_tests(ctx))
    return ctx


def _validate_tests(ctx: CompileContext) -> None:
    """A bad ``tests/`` file (e.g. a ``name`` with spaces) fails compile, not the ``abt test`` run.

    A suite or singular test that names an agent missing from the manifest fails here as well,
    because ``abt test --dry-run`` would otherwise list it as runnable.
    """
    from abt.testing.loader import load_singular_tests, load_test_suites

    assert ctx.discovery is not None and ctx.manifest is not None
    project_ctx = ctx.discovery.project_ctx
    suites = load_test_suites(project_ctx.tests_dir, agents_dir=project_ctx.agents_dir)
    singular = load_singular_tests(project_ctx.tests_dir)

    known = set(ctx.manifest.agents)
    named = [("a test suite", suite.agent) for suite in suites]
    named += [(f"{test.source_path.name}", agent) for test in singular for agent in sorted(test.related_agents)]
    for where, agent in named:
        if agent not in known:
            raise _unknown_test_agent_error(where, agent, known)


def _unknown_test_agent_error(where: str, agent: str, known: set[str]) -> ManifestError:
    return ManifestError(
        f"{where} names unknown agent {agent!r}.{did_you_mean(agent, known)} Known agents: {', '.join(sorted(known)) or 'none'}",
        code="E_TEST_UNKNOWN_AGENT",
    )


def run_compile_workflow(request: CompileRequest) -> WritableManifest:
    """Run all phases and return :class:`~abt.artifacts.models.WritableManifest`.

    Every ``env_var()`` read rendered during the compile is recorded on
    ``metadata.env_vars`` so the partial-parse cache can invalidate when one changes.
    """
    from abt.secrets import record_env_reads

    with record_env_reads() as env_reads:
        out = run_compile_workflow_with_context(request).manifest
    assert out is not None
    metadata = out.metadata.model_copy(update={"env_vars": sorted(env_reads)})
    return out.model_copy(update={"metadata": metadata})
