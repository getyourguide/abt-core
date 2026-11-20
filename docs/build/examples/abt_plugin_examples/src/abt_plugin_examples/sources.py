"""``abt.source_providers`` example: a source with no external system at all.

Real sources call out to Slack/Jira/whatever; this one just returns
``config["text"]`` verbatim, resolved through the normal ``{{ var(...) }}``
templating in the source YAML. Useful for local development and CI runs
where wiring up a real integration isn't worth it yet.
"""

from __future__ import annotations

from typing import Any


class StaticTextSource:
    def fetch(self, *, credentials: dict[str, str], config: dict[str, Any]) -> str:
        return str(config.get("text", ""))


static_text_source = StaticTextSource()

__all__ = ["StaticTextSource", "static_text_source"]
