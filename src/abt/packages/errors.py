"""Package tooling errors."""

from __future__ import annotations


class PackageWriteViolation(ValueError):
    """Agent or workflow requested write tools blocked by ``config.packages``."""

    def __init__(self, *, agent_name: str, blocked_specs: list[str]) -> None:
        self.agent_name = agent_name
        self.blocked_specs = list(blocked_specs)
        blocked = ", ".join(blocked_specs)
        super().__init__(
            f"Agent {agent_name!r} lists write package tool spec(s) blocked by config.packages: {blocked}. "
            "Enable allow_writes on the package or component in abt.yaml, or remove the write spec."
        )


class IncompatibleAbtCoreVersion(ValueError):
    """Installed package declares a ``requires-abt-core`` range the running abt-core doesn't satisfy."""

    def __init__(self, *, package_id: str, requires: str, installed: str, message: str) -> None:
        self.package_id = package_id
        self.requires = requires
        self.installed = installed
        super().__init__(message)


class InvalidPackageToolSpec(ValueError):
    """Agent or workflow listed a bundle, malformed, or unknown package tool spec."""

    def __init__(self, *, agent_name: str, invalid_specs: list[str]) -> None:
        self.agent_name = agent_name
        self.invalid_specs = list(invalid_specs)
        details = "; ".join(invalid_specs)
        super().__init__(
            f"Agent {agent_name!r} lists invalid package tool spec(s): {details}. "
            "Use provider__tool_name or provider__* for package tools (bare package tool names are not allowed)."
        )


class IsolatedToolError(RuntimeError):
    """An ``@isolated_tool`` could not run: uv is missing, its environment could not be built, or it crashed.

    A ``ToolException`` the tool raised on purpose is passed through as is.
    """


__all__ = [
    "IncompatibleAbtCoreVersion",
    "InvalidPackageToolSpec",
    "IsolatedToolError",
    "PackageWriteViolation",
]
