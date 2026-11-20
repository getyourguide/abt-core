"""Project-level doctor check: a ``type:`` in sources/, exposures/ or retrievers/ that no provider answers to.

Done here and not at compile because resolving a type loads entry points and runs the project's own
``providers/*.py``, which compile never does. It also must not fail a compile: a source can opt into
``on_missing_credentials: skip`` so an optional integration that is not installed degrades quietly.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from abt.doctor.models import PROJECT_SCOPE, UNKNOWN_RESOURCE_TYPE_RULE, DoctorFinding
from abt.infra.suggest import did_you_mean

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest
    from abt.exposures import ExposureResource
    from abt.sources import SourceResource


def _finding(
    kind: str, name: str, type_name: str, source_path: str, registered: Iterable[str], *, tolerated: bool
) -> DoctorFinding:
    known = sorted(registered)
    return DoctorFinding(
        agent=PROJECT_SCOPE,
        rule=UNKNOWN_RESOURCE_TYPE_RULE,
        # Runtime skips or warns for a missing provider when the resource opted into on_missing_credentials.
        severity="warning" if tolerated else "error",
        subject=f"{kind}:{name}",
        message=(
            f"{kind} {name!r} ({source_path}) has type {type_name!r}, which no provider handles.{did_you_mean(type_name, known)} "
            f"Available {kind} types: {', '.join(known) or '(none)'}."
        ),
        tip="The type is only looked up when the workflow runs, so a typo compiles. Fix `type:` or install the provider.",
    )


def _unavailable_finding(kind: str, exc: Exception) -> DoctorFinding:
    return DoctorFinding(
        agent=PROJECT_SCOPE,
        rule=UNKNOWN_RESOURCE_TYPE_RULE,
        severity="warning",
        subject=f"{kind}:registry",
        message=f"Could not load the {kind} providers, so {kind} types were not checked: {type(exc).__name__}: {exc}",
        tip="A provider under providers/ or an installed package failed to import. Fix it, then re-run `abt doctor`.",
    )


def _tolerated(resource: SourceResource | ExposureResource) -> bool:
    return resource.freshness.on_missing_credentials != "error"


def unknown_type_findings(manifest: WritableManifest, project_root: Path) -> tuple[DoctorFinding, ...]:
    from abt.exposures.dispatcher import list_exposure_dispatcher_types
    from abt.project import ProjectContext
    from abt.retrievers.registry import all_registered_retriever_provider_names
    from abt.sources.registry import list_source_provider_types

    providers_dir = ProjectContext.from_root(project_root).providers_dir
    lookup = {"providers_dir": providers_dir, "project_root": project_root}
    declared = {
        "source": [(n, r.type, r.source_path, _tolerated(r)) for n, r in manifest.sources.items()],
        "exposure": [(n, r.type, r.source_path, _tolerated(r)) for n, r in manifest.exposures.items()],
        "retriever": [(n, r.type, r.source_path, False) for n, r in manifest.retrievers.items()],
    }
    listers = {
        "source": list_source_provider_types,
        "exposure": list_exposure_dispatcher_types,
        "retriever": all_registered_retriever_provider_names,
    }
    registered: dict[str, set[str]] = {}
    failures: list[DoctorFinding] = []
    for kind, lister in listers.items():
        try:
            registered[kind] = set(lister(**lookup))
        except Exception as exc:
            # A project provider can fail to import in any way. An unreadable registry is not an empty one:
            # skip that kind rather than call every type unknown.
            failures.append(_unavailable_finding(kind, exc))
    return tuple(failures) + tuple(
        _finding(kind, name, type_name, path, registered[kind], tolerated=tolerated)
        for kind, rows in declared.items()
        if kind in registered
        for name, type_name, path, tolerated in sorted(rows)
        if type_name not in registered[kind]
    )
