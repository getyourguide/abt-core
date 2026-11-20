"""What the model is told: the project-layout spec, the create/modify modes and the system prompt."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Literal

#: Resource directories a generated plan may touch, besides the opt-in ``providers/``.
RESOURCE_DIRS = (
    "agents",
    "workflows",
    "sources",
    "exposures",
    "retrievers",
    "transformers",
    "triggers",
    "prompts",
    "tests",
    "tools",
)

#: Project-local plugin directory (see docs/project/extending.md). Never included by
#: default — a plan should reuse an existing built-in or project ``type:`` before a
#: command is allowed to invent a new provider.
PROVIDERS_DIR = "providers"


@cache
def _read_spec(name: str) -> str:
    """A prompt text shipped beside this module. Kept as Markdown so it is reviewed and diffed as prose."""
    return resources.files("abt.commands.scaffold").joinpath(name).read_text(encoding="utf-8")


def format_project_spec(project_root: Path) -> str:
    """Fill ``layout_spec.md``'s type lists from the live provider registries.

    Reading the registries (the actual choke point resolving a ``type:`` at runtime)
    instead of hand-maintained prose means the model only ever sees types that really
    resolve in *this* project — including project-local ``providers/*.py`` registrations —
    so it can't hallucinate a ``type:`` that neither compile nor create would catch.
    """
    from abt.exposures.dispatcher import list_exposure_dispatcher_types
    from abt.project import ProjectContext
    from abt.sources.registry import list_source_provider_types

    providers_dir = ProjectContext.from_root(project_root).providers_dir
    source_types = ", ".join(list_source_provider_types(providers_dir=providers_dir, project_root=project_root))
    exposure_types = ", ".join(list_exposure_dispatcher_types(providers_dir=providers_dir, project_root=project_root))
    type_lists = (
        f"sources/<name>.yaml `type:` values (fetch, runs before the agent): {source_types}.\n"
        f"exposures/<name>.yaml `type:` values (deliver, runs after the agent): {exposure_types}."
    )
    return _read_spec("layout_spec.md").replace("__TYPE_LISTS__", type_lists)


#: Shared system-prompt rule for the ``clarifying_question`` plan field — identical
#: wording for ``abt create`` and ``abt modify`` so the model's decision of *when* to
#: ask doesn't drift between the two commands.
CLARIFYING_QUESTION_RULE = (
    "- If the request is genuinely ambiguous — e.g. it could refer to more than one existing "
    "agent, or a required detail (a name, a value, which file) is simply missing — "
    "set `clarifying_question` to ONE short question and leave `files` empty instead of "
    "guessing. Only ask when a wrong guess would be costly; a request that's merely vague "
    "but has one obvious reasonable interpretation should just be carried out.\n"
)


#: Shared system-prompt rule for the read-only exploration tools — identical wording for
#: ``abt create`` and ``abt modify`` so both commands nudge the model the same way.
EXPLORATION_RULE = (
    "- Use read_project_file to check an existing similar agent's real content "
    "(not just its name) before reusing its conventions, and list_docs/read_doc for a "
    "framework detail this spec doesn't cover in full (e.g. trigger config, freshness, "
    "retriever/transformer contracts) — don't guess when a quick read would tell you for "
    "sure. A read_project_file result that ends with a bracketed footer is partial: call "
    "again with the offset it names. A read_doc result ending in '...' was truncated.\n"
)


def format_qa_block(qa_pairs: list[tuple[str, str]]) -> str:
    """Render prior clarifying-question answers for the next attempt's prompt, or "" if none yet."""
    if not qa_pairs:
        return ""
    qa_lines = "\n".join(f"Q: {q}\nA: {a}" for q, a in qa_pairs)
    return f"\n## Clarifications so far (do not ask these again)\n{qa_lines}\n"


@dataclass(frozen=True)
class ScaffoldMode:
    """What differs between ``abt create`` and ``abt modify``; everything else is shared."""

    name: Literal["create", "modify"]
    #: May a plan change an existing file, through ``edits``? Only ``modify`` may.
    allows_edits: bool
    intro: str
    rules: str
    #: Heading for the existing-resources block in the user message.
    existing_heading: str
    empty_plan_error: str
    generating: str
    validating: str

    @property
    def label(self) -> str:
        return self.name.upper()

    def code(self, suffix: str) -> str:
        return f"E_{self.label}_{suffix}"


CREATE = ScaffoldMode(
    name="create",
    allows_edits=False,
    intro=(
        "You are a code generator for the abt-core agent framework (Markdown agents wired into\n"
        "workflows, dbt-style compile/run/test).\n\n"
        "Given a natural-language task, emit the minimal set of project files that accomplish it."
    ),
    rules=(
        "- Return new files only, in `files`. abt create never changes an existing file, so `edits` stays empty.\n"
        "- An agent that takes user input gets its prompt from a workflow: list its `prompts/<name>.md` node in\n"
        "  `edges:` before the agent. Agents have no `prompts:` field.\n"
    ),
    existing_heading="Existing project resources (reuse instead of duplicating; avoid name collisions)",
    empty_plan_error=(
        "No files were returned and no explanation was given. Emit at least one agent file, "
        "or say in `summary` why none is needed."
    ),
    generating="Designing the files",
    validating="Checking the new files compile",
)

MODIFY = ScaffoldMode(
    name="modify",
    allows_edits=True,
    intro=(
        "You are a code editor for the abt-core agent framework (Markdown agents wired into\n"
        "workflows, dbt-style compile/run/test).\n\n"
        "Given a natural-language change request, return the smallest set of changes that satisfies it.\n"
        "Existing files change only through `edits`, which replace exact text. Use read_project_file to see a\n"
        "file before you edit it — you are never shown file contents up front, only the names below."
    ),
    rules=(
        "- Read a file with read_project_file before you edit it. Long files are paged: call it again with the\n"
        "  offset its footer names to see more. The footer is not file content — never copy it.\n"
        "- An edit's `old` is copied exactly from read_project_file output (whitespace and line breaks included)\n"
        "  and must occur exactly once in that file. Include enough surrounding lines to make it unique.\n"
        "- Several edits to one file apply in order, each to the result of the one before.\n"
        "- New files go in `files` with full content. Never put an existing path in `files`.\n"
        "- Change only what the request asks for; leave everything else in the file as it is.\n"
        "- You cannot delete or rename files. If the request needs that, make the other changes and say so in\n"
        "  `summary`.\n"
    ),
    existing_heading=(
        "Existing project resources (avoid duplicating; reuse a `type:` already registered;\n"
        "read a file's real content with read_project_file before changing or mimicking it)"
    ),
    empty_plan_error=(
        "No changes were returned and no explanation was given. Return at least one edit or new file, "
        "or say in `summary` why none is needed."
    ),
    generating="Working out the changes",
    validating="Checking the changes compile",
)


_SHARED_RULES = """\
- Keep every plan in workflow order — trigger (optional) -> source node(s) (optional) ->
  prompts -> agent(s) -> transformers (optional) -> exposures (see "Workflow order" above).
  Sources, exposures, and triggers are workflow-level, never fields on the agent: a plan that
  fetches a source, delivers a result, or fires from a trigger needs a `workflows/<name>.yaml`,
  even with only one agent. Wire
  trigger vars through to matching source/exposure config keys when the reply must land back
  where the trigger fired from (e.g. the same Slack thread).
- Keep names short and consistent (snake_case or kebab-case) with existing resources.
- Every `{{ var(...) }}` call needs a default value (the second argument) — in a
  prompts/*.md file AND in any source's/exposure's config: block, including a var that a
  trigger: supplies at dispatch time (e.g. channel_id, thread_ts). A freshly scaffolded
  plan has no vars.yaml or abt.yaml vars: entry to fall back on, even if a framework doc
  you read shows that same var with no default — a real deployed project defines it there
  itself, but this plan can't assume that exists yet. Missing a default anywhere, not just
  in prompts, is the most common cause of a failed compile — double-check every
  `{{ var(...) }}` call before returning files.
- `{{ upstream('name') }}` only resolves inside a prompts/*.md file. Never put it in an
  agent's own markdown body — that always fails the compile.
- `retrievers:`/`transformers:` on an agent are YAML LISTS of names referencing a file under
  the matching top-level directory — never an inline mapping.
"""

USER_TEMPLATE = """## Task
{prompt}

## {heading}
{existing}
{qa}{repair}"""


def build_system_prompt(
    root: Path, mode: ScaffoldMode, allowed_dirs: tuple[str, ...], *, allow_python: bool = False
) -> str:
    """The system prompt for *mode*: the layout spec for *root*'s registered types, then the rules.

    *allowed_dirs* bounds where the plan may write; the ``providers/`` section and the Python rule appear only
    when *allow_python* is set.
    """
    excluded = [d for d in RESOURCE_DIRS if d not in allowed_dirs]
    exclusion_rule = (
        f"- This request excludes: {', '.join(f'{d}/' for d in excluded)} — do not generate anything there.\n"
        if excluded
        else ""
    )
    project_spec = format_project_spec(root)
    spec = f"{project_spec}\n\n{_read_spec('providers_spec.md')}" if allow_python else project_spec
    python_rule = (
        "- Python files are allowed in this request. They run during validation, so write one only when no "
        "existing or built-in `type:` covers the need.\n"
        if allow_python
        else "- Do not write Python files (`.py`): this request refuses them. Express behaviour with existing "
        "`type:`s, Markdown and YAML.\n"
    )
    return (
        f"{mode.intro}\n\n{spec}\n\nRules:\n"
        f"- Return ONLY files under: {', '.join(f'{d}/' for d in allowed_dirs)}.\n"
        f"{exclusion_rule}"
        '- Reuse a name from "Existing project resources" instead of duplicating it.\n'
        f"{mode.rules}{_SHARED_RULES}{CLARIFYING_QUESTION_RULE}{EXPLORATION_RULE}{python_rule}"
        "- If the request needs no change (it is already done, or it asks for something you cannot do), return "
        "no files or edits and explain why in `summary`. Never return an empty plan without that explanation.\n"
        "- If a previous attempt failed, fix exactly what it says and resubmit the whole plan "
        "(the changes you already returned plus any additional fix)."
    )
