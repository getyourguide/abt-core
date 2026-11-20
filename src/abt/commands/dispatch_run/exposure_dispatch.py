"""Ad-hoc ``--expose`` exposure dispatch for a workflow's terminal result."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from abt.log import get_logger

if TYPE_CHECKING:
    from abt.context import VarCallable
    from abt.exposures import ExposureResource
    from abt.profiles.models import ProfileTarget

logger = get_logger(__name__)


def resolve_exposure_list(expose_raw: str | None, *, var_callable: VarCallable | None = None) -> list[ExposureResource]:
    """``--expose type:value`` (an ad-hoc exposure route) — catalog ``exposures:`` dispatch only
    through workflow exposure nodes (see :mod:`abt.core.orchestrator.workflow_executor`)."""
    if expose_raw and expose_raw.strip():
        from abt.exposures.dispatcher import build_ad_hoc_exposure

        return [build_ad_hoc_exposure(expose_raw, var_callable=var_callable)]
    return []


async def dispatch_exposures(
    exposures: list[ExposureResource],
    result: Any,
    *,
    active_profile: ProfileTarget | None,
    var_callable: Any,
    providers_dir: Any,
) -> int:
    """Dispatch all exposures, isolating failures. Returns count of failed dispatches."""
    from abt.exposures.dispatcher import dispatch_exposure

    failed = 0
    for exposure in exposures:
        try:
            await dispatch_exposure(
                exposure,
                result=result,
                profile=active_profile,
                var_callable=var_callable,
                providers_dir=providers_dir,
            )
        except Exception:
            logger.error("Exposure '%s' dispatch failed", exposure.name, exc_info=True)
            failed += 1
    if failed:
        logger.warning("Failed to dispatch %d/%d exposure(s)", failed, len(exposures))
    return failed
