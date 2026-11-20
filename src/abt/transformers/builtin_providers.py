"""Built-in workflow transformers (post-agent)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import orjson
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from langchain_core.messages import HumanMessage

from abt.evaluation.checks import Output, code_checks
from abt.evaluation.judge import check_with_model
from abt.evaluation.models import Checks
from abt.infra.stream_adapter import extract_text
from abt.log import get_logger
from abt.runtime.output_schema import parse_model_output_json
from abt.transformers.registry import TransformBlockedError, TransformSkippedError, transformer_provider

logger = get_logger(__name__)

#: Checks the ``assert`` transformer runs: the free ones that only look at the text.
_ASSERT_CHECKS = frozenset({"contains", "not_contains", "matches", "json_schema", "python"})

_PII_PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
        re.IGNORECASE,
    ),
    "credit_card": re.compile(
        r"\b(?:\d{4}[-\s]?){3}\d{4}\b",
    ),
    "ip": re.compile(
        r"\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\b",
    ),
    "phone": re.compile(
        r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b",
    ),
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
}


def _invoke_text(model: Any, messages: list[Any]) -> str:
    response = model.invoke(messages)
    return extract_text(getattr(response, "content", response), sep="\n").strip()


@transformer_provider("llm_rewrite")
class LLMRewriteTransformer:
    def transform(
        self,
        *,
        text: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        _ = project_root, credentials
        instruction = (config.get("_llm_rewrite_prompt") or "").strip()
        if not instruction:
            raise ValueError("llm_rewrite: internal error — prompt not injected")
        model = config.get("_model")
        if model is None:
            raise ValueError("llm_rewrite: internal error — model not injected")
        user_content = f"{instruction}\n\n---\n\nContent to transform:\n\n{text}"
        out = _invoke_text(model, [HumanMessage(content=user_content)])
        if not out.strip():
            logger.warning("llm_rewrite: model returned no text (reasoning only?); passing the input through")
            return text
        return out


@transformer_provider("llm_guard")
class LLMGuardTransformer:
    def transform(
        self,
        *,
        text: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        _ = project_root, credentials
        criteria = str(config.get("criteria") or "").strip()
        if not criteria:
            raise ValueError("llm_guard transformer requires config.criteria")
        on_fail = str(config.get("on_fail") or "block").strip().lower()
        if on_fail not in ("block", "warn", "skip"):
            raise ValueError("llm_guard config.on_fail must be 'block', 'warn', or 'skip'")
        model = config.get("_model")
        if model is None:
            raise ValueError("llm_guard: internal error — model not injected")

        [(passed, reason)] = check_with_model(
            model, case_input="(workflow agent output)", text=text, statements=[criteria]
        )
        if passed:
            return text
        msg = f"llm_guard failed: {criteria!r} ({reason or 'no reason given'})"
        if on_fail == "warn":
            logger.warning("%s", msg)
            return text
        if on_fail == "skip":
            logger.info("%s", msg)
            raise TransformSkippedError(msg)
        raise TransformBlockedError(msg)


@transformer_provider("pii_redact")
class PIIRedactTransformer:
    def transform(
        self,
        *,
        text: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        _ = project_root, credentials
        types_raw = config.get("types")
        if types_raw is None:
            kinds = list(_PII_PATTERNS.keys())
        elif isinstance(types_raw, list):
            kinds = [str(x).strip().lower() for x in types_raw if str(x).strip()]
        else:
            raise ValueError("pii_redact config.types must be a list of type names or omitted for all")
        strategy = str(config.get("strategy") or "redact").strip().lower()
        if strategy not in ("redact", "block"):
            raise ValueError("pii_redact config.strategy must be 'redact' or 'block'")

        out = text
        for kind in kinds:
            if kind not in _PII_PATTERNS:
                raise ValueError(f"pii_redact unknown type {kind!r}; known: {', '.join(sorted(_PII_PATTERNS))}")
            pat = _PII_PATTERNS[kind]
            if strategy == "block" and pat.search(out):
                raise TransformBlockedError(f"Blocked: detected PII type {kind!r}")
            label = f"[REDACTED_{kind.upper()}]"
            out = pat.sub(label, out)
        return out


@transformer_provider("regex_replace")
class RegexReplaceTransformer:
    def transform(
        self,
        *,
        text: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        _ = project_root, credentials
        pattern = str(config.get("pattern") or "")
        if not pattern.strip():
            raise ValueError("regex_replace requires config.pattern")
        replacement = str(config.get("replacement", ""))
        flags_str = str(config.get("flags") or "")
        flag_names = ("IGNORECASE", "MULTILINE", "DOTALL", "VERBOSE", "ASCII")
        bits = 0
        for part in flags_str.replace(",", "|").split("|"):
            name = part.strip().upper()
            if not name:
                continue
            if name not in flag_names:
                raise ValueError(f"regex_replace unknown flag {name!r}; use one or more of: {', '.join(flag_names)}")
            bits |= getattr(re, name)
        try:
            pat = re.compile(pattern, bits)
        except re.error as exc:
            raise ValueError(f"regex_replace invalid pattern: {exc}") from exc
        return pat.sub(replacement, text)


@transformer_provider("assert")
class AssertTransformer:
    def transform(
        self,
        *,
        text: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        _ = project_root, credentials
        checks_raw = config.get("checks")
        if not isinstance(checks_raw, dict) or not checks_raw:
            raise ValueError(
                f"assert transformer requires config.checks: a mapping of {', '.join(sorted(_ASSERT_CHECKS))}"
            )
        unsupported = sorted(set(checks_raw) - _ASSERT_CHECKS)
        if unsupported:
            raise ValueError(
                f"assert config.checks: {', '.join(unsupported)} not supported in transformers "
                f"(use: {', '.join(sorted(_ASSERT_CHECKS))}; use llm_guard for LLM criteria)"
            )
        on_fail = str(config.get("on_fail") or "block").strip().lower()
        if on_fail not in ("block", "warn", "skip"):
            raise ValueError("assert config.on_fail must be 'block', 'warn', or 'skip'")

        checks = Checks.model_validate(checks_raw)
        failures = [f"{r.label}: {r.detail}" for r in code_checks(Output(where="", text=text), checks) if not r.passed]

        if not failures:
            return text
        joined = "; ".join(failures)
        if on_fail == "warn":
            logger.warning("assert transformer warnings: %s", joined)
            return text
        if on_fail == "skip":
            logger.info("assert transformer skipped exposures: %s", joined)
            raise TransformSkippedError(f"assert failed: {joined}")
        raise TransformBlockedError(f"assert failed: {joined}")


@transformer_provider("json_extract")
class JsonExtractTransformer:
    def transform(
        self,
        *,
        text: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        _ = credentials
        try:
            parsed = parse_model_output_json(text)
        except json.JSONDecodeError as exc:
            raise TransformBlockedError(f"json_extract: invalid JSON in response: {exc}") from exc

        schema_file = str(config.get("schema_file") or "").strip()
        if schema_file:
            rel = schema_file
            if Path(rel).is_absolute():
                raise ValueError("json_extract schema_file must be a path relative to project root")
            root_resolved = project_root.resolve()
            path = (root_resolved / rel).resolve()
            if not path.is_relative_to(root_resolved):
                raise ValueError("json_extract schema_file must stay within project root")
            if not path.is_file():
                raise ValueError(f"json_extract schema_file not found: {rel}")
            schema_obj = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(schema_obj, dict):
                raise ValueError("json_extract schema_file must contain a JSON object")
            try:
                Draft202012Validator.check_schema(schema_obj)
            except SchemaError as exc:
                raise ValueError(f"json_extract: invalid JSON Schema in schema_file: {exc}") from exc
            try:
                Draft202012Validator(schema_obj).validate(parsed)
            except JsonSchemaValidationError as exc:
                raise TransformBlockedError(f"json_extract: schema validation failed: {exc.message}") from exc

        return orjson.dumps(parsed, default=str).decode()


llm_rewrite_transformer = LLMRewriteTransformer()
llm_guard_transformer = LLMGuardTransformer()
pii_redact_transformer = PIIRedactTransformer()
regex_replace_transformer = RegexReplaceTransformer()
assert_transformer = AssertTransformer()
json_extract_transformer = JsonExtractTransformer()
