"""Optional-dependency extras: the install command users see and the model provider -> package map."""

from __future__ import annotations

import sys
from importlib.util import find_spec

_INSTALL_SOURCE = "git+https://github.com/getyourguide/abt-core.git"

#: ``provider:`` prefix of a model id -> (importable package, extra that installs it).
MODEL_PROVIDER_PACKAGES: dict[str, tuple[str, str]] = {
    "anthropic": ("langchain_anthropic", "anthropic"),
    "openai": ("langchain_openai", "openai"),
    "azure_openai": ("langchain_openai", "openai"),
    "bedrock_converse": ("langchain_aws", "bedrock"),
}


def install_command(extra: str) -> str:
    return f"uv pip install 'abt-core[{extra}] @ {_INSTALL_SOURCE}'"


def _is_installed(package: str) -> bool:
    if package in sys.modules:
        # ``sys.modules[name] = None`` is how an import is blocked, so a present key is not enough.
        return sys.modules[package] is not None
    try:
        return find_spec(package) is not None
    except (ImportError, ValueError):
        return False


def missing_provider_package(provider: str | None) -> tuple[str, str] | None:
    """``(package, extra)`` when *provider*'s package cannot be imported, else ``None``."""
    entry = MODEL_PROVIDER_PACKAGES.get((provider or "").strip().lower())
    if entry is None or _is_installed(entry[0]):
        return None
    return entry


def missing_provider_message(provider: str, package: str, extra: str) -> str:
    return (
        f"The {provider!r} model provider needs the '{extra}' extra (package {package!r}), which is not "
        f"installed. Install it with: {install_command(extra)}"
    )
