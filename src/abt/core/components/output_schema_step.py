"""Apply structured output contract validation after a successful agent run."""

from __future__ import annotations

from dataclasses import replace

from abt.contracts.types import RunResult
from abt.infra.debug_log import log_debug_event, preview_text_for_log
from abt.infra.llm.constants import ABT_RUN_WARNING_OUTPUT_TRUNCATED
from abt.runtime import AgentConfig
from abt.runtime.output_schema import validate_model_text_against_contract


def apply_output_schema_validation(
    config: AgentConfig,
    result: RunResult,
    *,
    contract_fallback_text: str | None = None,
) -> RunResult:
    """If ``config.output_schema`` is set and the run succeeded with text, parse JSON and validate.

    When the run was forced to stop early (``result.warning`` is set — e.g.
    ``budget_exhausted``, ``timeout``, or ``loop_detected``), schema validation
    failure is downgraded to a soft warning: the text response is preserved as-is
    with ``ok=True`` because the model was interrupted before it could produce the
    structured tool call.
    """
    schema = getattr(config, "output_schema", None)
    if schema is None or not result.ok or not (result.text or "").strip():
        return result

    agent_name = getattr(config, "name", "") or ""
    instance, err = validate_model_text_against_contract(result.text, schema)
    used_fallback = False
    fallback = (contract_fallback_text or "").strip()
    if err and fallback:
        instance, err = validate_model_text_against_contract(fallback, schema)
        if err is None:
            used_fallback = True
    if err:
        # output_truncated is excluded: the model finished its reply, but the reply was cut off,
        # so it cannot satisfy the schema and must still fail validation.
        if result.warning and result.warning != ABT_RUN_WARNING_OUTPUT_TRUNCATED:
            log_debug_event(
                "[OUTPUT_SCHEMA]",
                "validation_skipped_due_to_warning",
                agent=agent_name,
                warning=result.warning,
                error_preview=preview_text_for_log(err),
            )
            return result
        log_debug_event(
            "[OUTPUT_SCHEMA]",
            "validation_failed",
            agent=agent_name,
            error_preview=preview_text_for_log(err),
        )
        return replace(result, ok=False, error=err, structured=None)
    assert instance is not None
    log_debug_event(
        "[OUTPUT_SCHEMA]",
        "validation_ok_via_fallback" if used_fallback else "validation_ok",
        agent=agent_name,
    )
    structured = instance.model_dump(mode="json")
    if used_fallback:
        return replace(result, structured=structured, text=fallback)
    return replace(result, structured=structured)
