"""Loop-detection detector implementations (pure logic, no LangChain hooks)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from abt.infra.llm.loop_detection.config import LoopDetectionSettings
from abt.infra.llm.loop_detection.message_parsing import (
    count_ping_pong_tail,
    count_tail_consecutive,
    count_tail_same_name,
    extract_all_tool_call_names,
    extract_tail_same_name_hashes,
    extract_tool_calls,
    extract_tool_results,
    is_polling_tool_name,
    is_tool_empty,
    is_tool_error,
    total_message_chars,
)
from abt.infra.llm.loop_detection_handlers import DetectorHit, resolve_threshold_hit
from abt.log import get_logger

logger = get_logger(__name__)


@dataclass
class DetectorEngine:
    """Runs enabled detectors against message history."""

    settings: LoopDetectionSettings
    cached_thread_chars: int = -1

    def pick_hit(self, messages: list[Any]) -> DetectorHit | None:
        """Return the first critical hit, else the first warn hit (single detector pass)."""
        warn_hit: DetectorHit | None = None
        for enabled, fn in self.detector_checks_with_flags():
            if not enabled:
                continue
            hit = fn(messages)
            if hit is None:
                continue
            if hit.level == "critical":
                return hit
            if warn_hit is None:
                warn_hit = hit
        return warn_hit

    def detector_checks_with_flags(
        self,
    ) -> tuple[tuple[bool, Any], ...]:
        s = self.settings
        checks: tuple[tuple[bool, Any], ...] = (
            (s.generic_repeat, self._check_generic_repeat),
            (s.poll_no_progress, self._check_poll_no_progress),
            (s.ping_pong, self._check_ping_pong),
            (s.tool_error_repeat, self._check_tool_error_repeat),
            (s.empty_tool_output, self._check_empty_tool_output),
            (s.same_tool_repeat, self._check_same_tool_repeat),
            (s.same_tool_repeat_any_args, self._check_same_tool_repeat_any_args),
        )
        if s.thread_chars_threshold is not None:
            checks = (*checks, (True, self._check_thread_chars))
        return checks

    def _threshold_hit(
        self,
        *,
        detector: str,
        count: int,
        messages: list[Any],
        dedup_signature: str,
        critical_reason: str,
        advise_reason: str,
        tool: str = "",
    ) -> DetectorHit | None:
        warn_at, stop_at = self.settings.thresholds_for(detector)
        if count >= stop_at:
            return DetectorHit(
                level="critical",
                detector=detector,
                reason=critical_reason,
                mode=self.settings.on_critical_for(detector),
                tool=tool,
            )
        if count >= warn_at:
            resolved = resolve_threshold_hit(
                level="warn",
                detector=detector,
                advise_reason=advise_reason,
                mode=self.settings.on_warning_for(detector),
                dedup_signature=dedup_signature,
                messages=messages,
            )
            if resolved is not None:
                return DetectorHit(
                    level=resolved.level,
                    detector=resolved.detector,
                    reason=resolved.reason,
                    mode=resolved.mode,
                    dedup_key=resolved.dedup_key,
                    tool=tool,
                )
        return None

    def _check_generic_repeat(self, messages: list[Any]) -> DetectorHit | None:
        pairs = extract_tool_calls(messages)
        if not pairs:
            return None
        last_name, last_hash = pairs[-1]
        count = count_tail_consecutive(pairs, (last_name, last_hash))
        warn_at, stop_at = self.settings.thresholds_for("generic_repeat")
        if count >= stop_at:
            logger.warning(
                "[LOOP_DETECT] generic_repeat CRITICAL: tool=%r called %d times with same args",
                last_name,
                count,
            )
        elif count >= warn_at:
            logger.warning(
                "[LOOP_DETECT] generic_repeat WARNING: tool=%r count=%d/%d",
                last_name,
                count,
                warn_at,
            )
        return self._threshold_hit(
            detector="generic_repeat",
            count=count,
            messages=messages,
            dedup_signature=last_name,
            critical_reason=(
                f"Loop detected: tool '{last_name}' was called {count} times with identical "
                f"arguments without progress. Summarising findings before stopping."
            ),
            advise_reason=(
                f"'{last_name}' has been called {count} times with identical arguments. "
                f"Consider a different approach to avoid getting stuck."
            ),
            tool=last_name,
        )

    def _check_poll_no_progress(self, messages: list[Any]) -> DetectorHit | None:
        tool_results = extract_tool_results(messages)
        if not tool_results:
            return None
        last_name, last_hash = tool_results[-1]
        if not is_polling_tool_name(last_name):
            return None
        count = count_tail_consecutive(tool_results, (last_name, last_hash))
        warn_at, stop_at = self.settings.thresholds_for("poll_no_progress")
        if count >= stop_at:
            logger.warning(
                "[LOOP_DETECT] poll_no_progress CRITICAL: tool=%r returned same result %d times",
                last_name,
                count,
            )
        elif count >= warn_at:
            logger.warning(
                "[LOOP_DETECT] poll_no_progress WARNING: tool=%r count=%d/%d",
                last_name,
                count,
                warn_at,
            )
        return self._threshold_hit(
            detector="poll_no_progress",
            count=count,
            messages=messages,
            dedup_signature=last_name,
            critical_reason=(
                f"Loop detected: polling tool '{last_name}' has returned the same result "
                f"{count} times. Summarising findings before stopping."
            ),
            advise_reason=(
                f"'{last_name}' has returned the same result {count} times. "
                f"The resource may be stuck. Consider stopping or trying a different tool."
            ),
            tool=last_name,
        )

    def _check_ping_pong(self, messages: list[Any]) -> DetectorHit | None:
        pairs = extract_tool_calls(messages)
        names = [n for n, _ in pairs]
        ping_pong_len = count_ping_pong_tail(names)
        if ping_pong_len < 4:
            return None
        tool_a, tool_b = names[-2], names[-1]
        pair_key = "↔".join(sorted([tool_a, tool_b]))
        warn_at, stop_at = self.settings.thresholds_for("ping_pong")
        if ping_pong_len >= stop_at:
            logger.warning(
                "[LOOP_DETECT] ping_pong CRITICAL: tools=%r↔%r alternating %d times",
                tool_a,
                tool_b,
                ping_pong_len,
            )
        elif ping_pong_len >= warn_at:
            logger.warning(
                "[LOOP_DETECT] ping_pong WARNING: tools=%r↔%r cycles=%d",
                tool_a,
                tool_b,
                ping_pong_len // 2,
            )
        return self._threshold_hit(
            detector="ping_pong",
            count=ping_pong_len,
            messages=messages,
            dedup_signature=pair_key,
            critical_reason=(
                f"Loop detected: tools '{tool_a}' and '{tool_b}' have been alternating "
                f"{ping_pong_len} times without resolution. Summarising findings before stopping."
            ),
            advise_reason=(
                f"'{pair_key}' have alternated {ping_pong_len} times. "
                f"This pattern suggests a loop — try a different approach or gather what you have."
            ),
            tool=tool_a,
        )

    def _check_tool_error_repeat(self, messages: list[Any]) -> DetectorHit | None:
        tool_statuses: list[tuple[str, str]] = []
        for msg in messages:
            if getattr(msg, "type", "") != "tool":
                continue
            name = getattr(msg, "name", "") or ""
            tool_statuses.append((name, "err" if is_tool_error(msg) else "ok"))
        if not tool_statuses:
            return None
        last_name, last_flag = tool_statuses[-1]
        if last_flag != "err":
            return None
        target_statuses = [(n, f) for n, f in tool_statuses if n == last_name]
        count = count_tail_consecutive(target_statuses, (last_name, "err"))
        warn_at, stop_at = self.settings.thresholds_for("tool_error_repeat")
        if count >= stop_at:
            logger.warning(
                "[LOOP_DETECT] tool_error_repeat CRITICAL: tool=%r errored %d consecutive times",
                last_name,
                count,
            )
        elif count >= warn_at:
            logger.warning(
                "[LOOP_DETECT] tool_error_repeat WARNING: tool=%r count=%d/%d",
                last_name,
                count,
                warn_at,
            )
        return self._threshold_hit(
            detector="tool_error_repeat",
            count=count,
            messages=messages,
            dedup_signature=last_name,
            critical_reason=(
                f"Loop detected: tool '{last_name}' has errored {count} consecutive times. "
                f"Further retries are unlikely to succeed. Summarising findings before stopping."
            ),
            advise_reason=(
                f"'{last_name}' has errored {count} consecutive times. "
                f"Consider a different approach — retrying with similar inputs is unlikely to help."
            ),
            tool=last_name,
        )

    def _check_empty_tool_output(self, messages: list[Any]) -> DetectorHit | None:
        tool_statuses: list[tuple[str, str]] = []
        for msg in messages:
            if getattr(msg, "type", "") != "tool":
                continue
            name = getattr(msg, "name", "") or ""
            tool_statuses.append((name, "empty" if is_tool_empty(msg) else "ok"))
        if not tool_statuses:
            return None
        last_name, last_flag = tool_statuses[-1]
        if last_flag != "empty":
            return None
        target_statuses = [(n, f) for n, f in tool_statuses if n == last_name]
        count = count_tail_consecutive(target_statuses, (last_name, "empty"))
        warn_at, stop_at = self.settings.thresholds_for("empty_tool_output")
        if count >= stop_at:
            logger.warning(
                "[LOOP_DETECT] empty_tool_output CRITICAL: tool=%r returned empty %d consecutive times",
                last_name,
                count,
            )
        elif count >= warn_at:
            logger.warning(
                "[LOOP_DETECT] empty_tool_output WARNING: tool=%r count=%d/%d",
                last_name,
                count,
                warn_at,
            )
        return self._threshold_hit(
            detector="empty_tool_output",
            count=count,
            messages=messages,
            dedup_signature=last_name,
            critical_reason=(
                f"Loop detected: tool '{last_name}' returned empty results {count} consecutive times. "
                f"Stop retrying search patterns. Summarise partial findings and answer."
            ),
            advise_reason=(
                f"'{last_name}' has returned empty results {count} times. "
                f"The data may not exist — try a different path or answer from what you have."
            ),
            tool=last_name,
        )

    def _check_same_tool_repeat(self, messages: list[Any]) -> DetectorHit | None:
        names = extract_all_tool_call_names(messages)
        if not names:
            return None
        last_name = names[-1]
        count = count_tail_same_name(names)
        warn_at, stop_at = self.settings.thresholds_for("same_tool_repeat")
        if count < warn_at:
            return None

        # Fan-out detection: if all consecutive calls have unique arguments,
        # this is delegation fan-out (e.g. supervisor dispatching different subtasks),
        # not a stuck loop. Require at least one duplicate arg hash to trigger.
        tail_hashes = extract_tail_same_name_hashes(messages)
        if tail_hashes and len(set(tail_hashes)) == len(tail_hashes):
            return None

        if count >= stop_at:
            logger.warning(
                "[LOOP_DETECT] same_tool_repeat CRITICAL: tool=%r called %d consecutive times",
                last_name,
                count,
            )
        elif count >= warn_at:
            logger.warning(
                "[LOOP_DETECT] same_tool_repeat WARNING: tool=%r count=%d/%d",
                last_name,
                count,
                warn_at,
            )
        return self._threshold_hit(
            detector="same_tool_repeat",
            count=count,
            messages=messages,
            dedup_signature=last_name,
            critical_reason=(
                f"Loop detected: tool '{last_name}' was called {count} consecutive times "
                f"with repeating arguments. Summarise findings before stopping."
            ),
            advise_reason=(
                f"'{last_name}' has been called {count} times in a row with similar arguments. "
                f"Try a different tool or approach — repeated calls are not making progress."
            ),
            tool=last_name,
        )

    def _check_same_tool_repeat_any_args(self, messages: list[Any]) -> DetectorHit | None:
        """Like ``same_tool_repeat``, but does not exempt all-distinct-args tails.

        ``same_tool_repeat`` deliberately exempts fan-out/varied exploration (see its
        docstring) — that exemption is correct for the common case but leaves a real gap:
        a tool cycled many times across separate turns with genuinely varied args and no
        apparent resolution. Opt-in and tuned to a much higher threshold than
        ``same_tool_repeat`` so normal multi-search exploration isn't penalised.
        """
        names = extract_all_tool_call_names(messages)
        if not names:
            return None
        last_name = names[-1]
        count = count_tail_same_name(names)
        warn_at, stop_at = self.settings.thresholds_for("same_tool_repeat_any_args")
        if count < warn_at:
            return None

        if count >= stop_at:
            logger.warning(
                "[LOOP_DETECT] same_tool_repeat_any_args CRITICAL: tool=%r called %d consecutive times",
                last_name,
                count,
            )
        else:
            logger.warning(
                "[LOOP_DETECT] same_tool_repeat_any_args WARNING: tool=%r count=%d/%d",
                last_name,
                count,
                warn_at,
            )
        return self._threshold_hit(
            detector="same_tool_repeat_any_args",
            count=count,
            messages=messages,
            dedup_signature=last_name,
            critical_reason=(
                f"Loop detected: tool '{last_name}' was called {count} consecutive times "
                f"(varying arguments, no resolution). Summarise findings before stopping."
            ),
            advise_reason=(
                f"'{last_name}' has been called {count} times in a row. Even with varied arguments, "
                f"this many attempts without resolving suggests diminishing returns — consider a "
                f"different tool or wrapping up with what you have."
            ),
            tool=last_name,
        )

    def _check_thread_chars(self, messages: list[Any]) -> DetectorHit | None:
        base_threshold = self.settings.thread_chars_threshold
        if base_threshold is None:
            return None
        chars = self.cached_thread_chars
        if chars < 0:
            chars = total_message_chars(messages)
        self.cached_thread_chars = chars
        warn_at, critical_at = self.settings.thresholds_for("thread_chars")
        if warn_at == self.settings.warn_threshold:
            warn_at = base_threshold
        if critical_at == self.settings.critical_threshold:
            critical_at = base_threshold * 2
        if chars < warn_at:
            return None
        if chars >= critical_at:
            logger.warning(
                "[LOOP_DETECT] thread_chars CRITICAL: %d chars >= %d",
                chars,
                critical_at,
            )
            return DetectorHit(
                level="critical",
                detector="thread_chars",
                reason=(
                    f"Thread size {chars} chars exceeds critical threshold ({critical_at}). "
                    f"Summarise findings before stopping."
                ),
                mode=self.settings.on_critical_for("thread_chars"),
            )
        logger.warning(
            "[LOOP_DETECT] thread_chars WARNING: %d chars >= %d",
            chars,
            warn_at,
        )
        resolved = resolve_threshold_hit(
            level="warn",
            detector="thread_chars",
            advise_reason=(
                f"Thread size is {chars} chars (warn threshold {warn_at}). "
                f"Summarise progress and avoid adding large tool output."
            ),
            mode=self.settings.on_warning_for("thread_chars"),
            dedup_signature=f"thread_chars:{warn_at}",
            messages=messages,
        )
        if resolved is None:
            return None
        return DetectorHit(
            level=resolved.level,
            detector=resolved.detector,
            reason=resolved.reason,
            mode=resolved.mode,
            dedup_key=resolved.dedup_key,
        )
