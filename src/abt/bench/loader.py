"""Find ``benchmarks/*.yaml`` files and validate them against a compiled manifest."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import ValidationError

from abt.bench.models import Benchmark
from abt.exceptions import AbtError

if TYPE_CHECKING:
    from abt.artifacts.models import WritableManifest

BENCHMARKS_DIR = "benchmarks"


def slug(text: str) -> str:
    """File-system-safe form of a case/node name."""
    return "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in text).strip("-") or "case"


def _error(message: str) -> AbtError:
    return AbtError(message, code="E_BENCH_INVALID")


def _describe(exc: ValidationError, raw: dict[str, Any]) -> str:
    """One readable line per problem, e.g. ``case 'late refund' › agents › triage › say: unknown key``."""
    cases = raw.get("cases") if isinstance(raw.get("cases"), list) else []
    lines = []
    for err in exc.errors():
        loc = list(err["loc"])
        parts: list[str] = []
        if len(loc) >= 2 and loc[0] == "cases" and isinstance(loc[1], int):
            row = cases[loc[1]] if loc[1] < len(cases) else {}
            name = row.get("name") if isinstance(row, dict) else None
            parts.append(f"case '{name}'" if name else f"case #{loc[1] + 1}")
            loc = loc[2:]
        parts += [str(p) for p in loc]
        where = " › ".join(parts) or "file"
        if err["type"] == "extra_forbidden":
            lines.append(f"{where}: unknown key")
        elif err["type"] == "missing":
            lines.append(f"{where}: required")
        else:
            lines.append(f"{where}: {err['msg'].removeprefix('Value error, ')}")
    return "\n  ".join(lines)


def load_benchmark(path: Path) -> Benchmark:
    """Parse and check one benchmark file."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise _error(f"{path}: not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise _error(f"{path}: expected keys like `workflow:` and `cases:` at the top level")
    if "name" in raw:
        raise _error(f"{path}: `name:` isn't a benchmark key (a benchmark is named after its file)")
    if not isinstance(raw.get("stub_tools", []), list):
        raise _error(f'{path}: stub_tools must be a list, e.g. `- push` or `- create_issue: "Created OPS-1"`')
    if not isinstance(raw.get("cases", []), list):
        raise _error(f"{path}: `cases:` must be a list of cases")
    try:
        bench = Benchmark.model_validate(raw)
    except ValidationError as exc:
        raise _error(f"{path}:\n  {_describe(exc, raw)}") from exc
    if not bench.cases:
        raise _error(f"{path}: `cases:` is empty; add at least one case")
    # Case names become output folder names, so they must stay distinct once slugged.
    slugs = [slug(c.name) for c in bench.cases]
    duplicates = sorted({c.name for c, s in zip(bench.cases, slugs, strict=True) if slugs.count(s) > 1})
    if duplicates:
        raise _error(f"{path}: case names too similar (they'd share an output folder): {', '.join(duplicates)}")
    return bench.model_copy(update={"name": path.stem})


def collect_project_benchmarks(project_root: Path, manifest: WritableManifest) -> dict[str, Benchmark]:
    """Compile phase: every ``benchmarks/*.yaml``, checked against *manifest*, as stored in the manifest."""
    folder = project_root / BENCHMARKS_DIR
    if not folder.is_dir():
        return {}
    out: dict[str, Benchmark] = {}
    for path in sorted([*folder.rglob("*.yaml"), *folder.rglob("*.yml")]):
        bench = load_benchmark(path)
        if bench.name in out:
            raise _error(f"{path}: another benchmark is already named '{bench.name}'")
        validate_benchmark(bench, manifest)
        out[bench.name] = bench
    return out


def select_benchmarks(
    benchmarks: dict[str, Benchmark], select: str | None, test_name: str | None = None
) -> list[Benchmark]:
    """``-s`` picks one benchmark by name (its file name without `.yaml`); ``-n`` keeps one case by name."""
    if select and select not in benchmarks:
        known = ", ".join(sorted(benchmarks)) or "(none)"
        raise _error(f"no benchmark matches {select!r}. Known benchmarks: {known}")
    picked = [benchmarks[select]] if select else list(benchmarks.values())
    if not test_name:
        return picked
    narrowed = [b.model_copy(update={"cases": [c for c in b.cases if c.name == test_name]}) for b in picked]
    narrowed = [b for b in narrowed if b.cases]
    if not narrowed:
        known = ", ".join(sorted({c.name for b in picked for c in b.cases})) or "(none)"
        raise _error(f"no case is named {test_name!r}. Known cases: {known}")
    return narrowed


def workflow_node_kinds(manifest: WritableManifest, workflow_name: str) -> dict[str, str]:
    from abt.workflows import resolve_workflow_node_kinds

    workflow = manifest.workflows[workflow_name]
    return resolve_workflow_node_kinds(
        workflow,
        known_agents=set(manifest.agents),
        known_sources=set(manifest.sources),
        known_prompts=set(manifest.prompts),
        known_exposures=set(manifest.exposures),
    )


def missing_references(bench: Benchmark, manifest: WritableManifest) -> list[str]:
    """Names the benchmark uses that *manifest* doesn't have (``[]`` = compatible)."""
    if bench.workflow not in manifest.workflows:
        return [f"workflow '{bench.workflow}'"]
    kinds = workflow_node_kinds(manifest, bench.workflow)
    wanted = [("agent", n) for c in bench.cases for n in c.agents]
    wanted += [("source", n) for c in bench.cases for n in c.sources]
    return [f"{kind} '{name}'" for kind, name in dict.fromkeys(wanted) if kinds.get(name) != kind]


def validate_benchmark(bench: Benchmark, manifest: WritableManifest) -> None:
    if bench.workflow not in manifest.workflows:
        hint = (
            " — it's an agent: benchmark workflows, test agents with `abt test`"
            if bench.workflow in manifest.agents
            else ""
        )
        raise _error(f"benchmark '{bench.name}': there is no workflow '{bench.workflow}'{hint}")
    missing = missing_references(bench, manifest)
    if missing:
        raise _error(f"benchmark '{bench.name}': workflow '{bench.workflow}' has no {', '.join(missing)}")
    sources = sorted(n for n, k in workflow_node_kinds(manifest, bench.workflow).items() if k == "source")
    for case in bench.cases:
        absent = [s for s in sources if s not in case.sources]
        if absent:
            raise _error(
                f"benchmark '{bench.name}', case '{case.name}': no input for source "
                f"{', '.join(repr(s) for s in absent)}. Add it under sources:."
            )


__all__ = [
    "BENCHMARKS_DIR",
    "collect_project_benchmarks",
    "load_benchmark",
    "missing_references",
    "select_benchmarks",
    "slug",
    "validate_benchmark",
    "workflow_node_kinds",
]
