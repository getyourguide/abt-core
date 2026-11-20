"""Publish compiled manifest to configured remote targets."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import TYPE_CHECKING, Any

import orjson

from abt.exceptions import AbtError
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.project import ProjectContext

logger = get_logger(__name__)

LOCAL_PUBLISH_DIR = Path("~/.abt/published").expanduser()


@dataclass
class PublishResult:
    """Result of a publish operation."""

    agents_published: int
    targets_written: list[str] = field(default_factory=list)
    version: str | None = None
    dry_run: bool = False


def _missing_remote_skills(ctx: ProjectContext, agent_names: set[str]) -> list[str]:
    """Remote ``github(...)`` skills declared by *agent_names* with no materialized ``SKILL.md``.

    A compile that is not live logs a failed fetch and leaves the skill out of the manifest, so the manifest
    cannot show the gap. Checking the workspace copy catches it. An existing copy from an earlier
    compile also passes, which is why this check cannot prove the skill is current.
    """
    from abt.artifacts.discovery import AgentDiscovery
    from abt.skills.refs import RemoteSkillRef, parse_skill_entry, slug_from_ref

    nodes = AgentDiscovery(agents_dir=ctx.agents_dir, base_dir=ctx.project_root).discover()
    missing: list[str] = []
    for name in sorted(agent_names):
        node = nodes.get(name)
        if node is None:
            continue
        for entry in node.skills:
            parsed = parse_skill_entry(entry)
            if not isinstance(parsed, RemoteSkillRef):
                continue
            skill_file = ctx.workspace / "target" / "skills" / parsed.provider / slug_from_ref(parsed) / "SKILL.md"
            if not skill_file.is_file():
                missing.append(f"{name}: {entry}")
    return missing


def publish_project(
    project_root: str | Path,
    *,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    local_only: bool = False,
    dry_run: bool = False,
    version_override: str | None = None,
) -> PublishResult:
    """Publish the compiled manifest to configured targets.

    Auto-compiles if ``target/manifest.json`` is missing or came from a selective (``-s``)
    compile.
    """
    from abt.artifacts.io import load_manifest
    from abt.commands.compile import compile_project as _compile_project
    from abt.commands.compile import workspace_manifest_path
    from abt.project import ProjectContext
    from abt.publish.strip import strip_manifest_for_publish
    from abt.publish.uploaders import UPLOADER_REGISTRY
    from abt.secrets import deep_resolve

    root = Path(project_root).resolve()
    ctx = ProjectContext.from_root(root)
    manifest_path = workspace_manifest_path(ctx)

    manifest = load_manifest(manifest_path) if manifest_path.is_file() else None
    needs_compile = manifest is None
    if manifest is not None and not manifest.fully_compiled:
        # A manifest left behind by `abt compile -s x` describes the whole project but has
        # prompts rendered only for x's closure. Publishing it would ship hollow agents to
        # every downstream consumer, so recompile the project in full first.
        logger.info("Manifest is from a selective compile — recompiling the full project.")
        needs_compile = True
    if needs_compile:
        if manifest is None:
            logger.info("No manifest found — compiling project first.")
        _compile_project(root, target=target, profiles_dir=profiles_dir)
        if not manifest_path.is_file():
            raise AbtError(
                "Compilation did not produce a manifest.",
                code="E_PUBLISH_COMPILE_NEEDED",
            )
        manifest = load_manifest(manifest_path)
    assert manifest is not None
    project_name = manifest.metadata.project_name

    publish_config = _load_publish_config(root)
    if not local_only and publish_config is None:
        raise AbtError(
            "No 'publish:' section in abt.yaml. Add publish targets or use --local.",
            code="E_PUBLISH_NO_CONFIG",
            hint="Add a 'publish:' key to abt.yaml with at least one target.",
        )

    strip_prompts = publish_config.strip_prompts if publish_config else False
    stripped = strip_manifest_for_publish(manifest, strip_prompts=strip_prompts)

    public_count = len(stripped["agents"])
    if public_count == 0:
        raise AbtError(
            "No agents with 'access: public' found. Nothing to publish.",
            code="E_PUBLISH_NO_PUBLIC_AGENTS",
            hint="Add 'access: public' to agent frontmatter for agents you want to share.",
        )

    missing_skills = _missing_remote_skills(ctx, set(stripped["agents"]))
    if missing_skills:
        raise AbtError(
            f"{len(missing_skills)} remote skill(s) of published agents did not resolve, "
            "so the manifest would ship without them:\n" + "\n".join(f"  - {m}" for m in missing_skills),
            code="E_PUBLISH_REMOTE_SKILL_MISSING",
            hint="Make the skill provider's credentials available (github: credentials.github.token or "
            "GITHUB_TOKEN), then publish again.",
        )

    version = _resolve_version(publish_config, version_override)
    if version:
        stripped["metadata"]["publish_version"] = version

    payload = orjson.dumps(stripped, option=orjson.OPT_INDENT_2)

    targets_to_publish = _build_target_list(
        publish_config=publish_config,
        local_only=local_only,
        project_name=project_name,
        version=version,
    )

    if not targets_to_publish:
        raise AbtError(
            "No publish targets configured. Add targets to 'publish:' in abt.yaml or use --local.",
            code="E_PUBLISH_NO_CONFIG",
        )

    result = PublishResult(
        agents_published=public_count,
        version=version,
        dry_run=dry_run,
    )

    for tgt_type, tgt_config in targets_to_publish:
        resolved_config = _inject_project_name(tgt_config, project_name)
        resolved_config = deep_resolve(resolved_config)

        if dry_run:
            dest = _describe_target(tgt_type, resolved_config)
            logger.info("[dry-run] Would publish %d agents to %s: %s", public_count, tgt_type, dest)
            result.targets_written.append(f"[dry-run] {tgt_type}: {dest}")
            continue

        uploader_cls = UPLOADER_REGISTRY.get(tgt_type)
        if uploader_cls is None:
            raise AbtError(
                f"Unknown publish target type '{tgt_type}'. Available: {sorted(UPLOADER_REGISTRY.keys())}",
                code="E_PUBLISH_INVALID_TARGET",
            )
        uploader = uploader_cls()
        try:
            dest = uploader.upload(payload, resolved_config)
        except Exception as exc:
            raise AbtError(
                f"Failed to publish to {tgt_type}: {exc}",
                code="E_PUBLISH_UPLOAD_FAILED",
                exit_code=1,
            ) from exc
        result.targets_written.append(dest)

    return result


def _load_publish_config(root: Path) -> Any | None:
    """Load publish config from abt.yaml."""
    from abt.infra.yaml.yaml_helpers import safe_load_unique_keys
    from abt.publish.config import PublishConfig

    abt_yaml = root / "abt.yaml"
    if not abt_yaml.is_file():
        return None
    data = safe_load_unique_keys(abt_yaml.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return None
    publish_raw = data.get("publish")
    if publish_raw is None:
        return None
    return PublishConfig.model_validate(publish_raw)


def _resolve_version(
    config: Any | None,
    override: str | None,
) -> str | None:
    """Resolve version string from config or CLI override."""
    from datetime import datetime

    if override:
        return override
    if config is None or config.version is None:
        return None
    if config.version == "auto":
        return datetime.now(tz=UTC).strftime("%Y.%m.%dT%H%MZ")
    return config.version


def _build_target_list(
    *,
    publish_config: Any | None,
    local_only: bool,
    project_name: str,
    version: str | None,
) -> list[tuple[str, dict[str, Any]]]:
    """Build flat list of (type, config) tuples to publish to."""
    targets: list[tuple[str, dict[str, Any]]] = []

    if local_only:
        base = LOCAL_PUBLISH_DIR / project_name
        if version:
            targets.append(("local", {"path": str(base / version / "manifest.json")}))
            targets.append(("local", {"path": str(base / "latest" / "manifest.json")}))
        else:
            targets.append(("local", {"path": str(base / "manifest.json")}))
        return targets

    if publish_config and publish_config.targets:
        for tgt in publish_config.targets:
            config = dict(tgt.config)
            if version:
                targets.append((tgt.type, _inject_version(tgt.type, config, version)))
                targets.append((tgt.type, _inject_latest(tgt.type, dict(config))))
            else:
                targets.append((tgt.type, config))

    return targets


def _inject_version(tgt_type: str, config: dict[str, Any], version: str) -> dict[str, Any]:
    """Insert version segment into target path/key."""
    config = dict(config)
    match tgt_type:
        case "s3" if "key" in config:
            key = config["key"]
            if key.endswith("/manifest.json"):
                config["key"] = key.replace("/manifest.json", f"/{version}/manifest.json")
            elif key.endswith("manifest.json"):
                config["key"] = key.replace("manifest.json", f"{version}/manifest.json")
        case "local" if "path" in config:
            path = config["path"]
            if path.endswith("/manifest.json"):
                config["path"] = path.replace("/manifest.json", f"/{version}/manifest.json")
            elif path.endswith("manifest.json"):
                config["path"] = path.replace("manifest.json", f"{version}/manifest.json")
        case "http" if "url" in config:
            url = config["url"]
            if not url.endswith("/"):
                url += "/"
            config["url"] = f"{url}{version}"
    return config


def _inject_latest(tgt_type: str, config: dict[str, Any]) -> dict[str, Any]:
    """Replace manifest.json with latest/manifest.json for versioned targets."""
    config = dict(config)
    match tgt_type:
        case "s3" if "key" in config:
            key = config["key"]
            if key.endswith("/manifest.json"):
                config["key"] = key.replace("/manifest.json", "/latest/manifest.json")
            elif key.endswith("manifest.json"):
                config["key"] = key.replace("manifest.json", "latest/manifest.json")
        case "local" if "path" in config:
            path = config["path"]
            if path.endswith("/manifest.json"):
                config["path"] = path.replace("/manifest.json", "/latest/manifest.json")
            elif path.endswith("manifest.json"):
                config["path"] = path.replace("manifest.json", "latest/manifest.json")
        case "http" if "url" in config:
            url = config["url"]
            if not url.endswith("/"):
                url += "/"
            config["url"] = f"{url}latest"
    return config


def _inject_project_name_value(value: Any, project_name: str) -> Any:
    """Replace ``{{ project_name }}`` placeholders in a single config value (recursing into dicts/lists)."""
    if isinstance(value, str):
        return value.replace("{{ project_name }}", project_name)
    if isinstance(value, dict):
        return _inject_project_name(value, project_name)
    if isinstance(value, list):
        return [_inject_project_name_value(v, project_name) for v in value]
    return value


def _inject_project_name(config: dict[str, Any], project_name: str) -> dict[str, Any]:
    """Replace ``{{ project_name }}`` placeholders in config values."""
    return {k: _inject_project_name_value(v, project_name) for k, v in config.items()}


def _describe_target(tgt_type: str, config: dict[str, Any]) -> str:
    """Human-readable description of a target for dry-run output."""
    if tgt_type == "s3":
        return f"s3://{config.get('bucket', '?')}/{config.get('key', '?')}"
    if tgt_type == "local":
        return config.get("path", "?")
    if tgt_type == "http":
        return config.get("url", "?")
    return str(config)
