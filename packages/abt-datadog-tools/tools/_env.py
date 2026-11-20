"""The environment every ``pup`` subprocess runs in: no ambient identity, session, config or output settings.

Both the command run and the schema fetch use it. The fetch needs no credentials, but with the host's real
environment pup still reads (and refreshes) a cached ``pup auth login`` session and prints notices such as
"Access token refreshed automatically." in front of the JSON, which breaks parsing.
"""

from __future__ import annotations

import atexit
import shutil
import tempfile
from functools import lru_cache

# Variables pup reads that would change which identity or response shape a call gets. run_argv starts from an
# allow-listed host environment, which already leaves these out; they are blanked as well so that an operator's
# ABT_TOOL_ENV_PASSTHROUGH cannot bring one back by accident. Each one was verified against pup 2.4.1 to treat ""
# as unset; PUP_MOCK_SERVER is absent on purpose, because pup treats an empty value as set and then sends every
# request to an empty URL.
_NEUTRALISED_PUP_ENV = {
    name: ""
    for name in (
        "DD_ACCESS_TOKEN",  # bearer token, an identity other than the configured keys
        "DD_ORG",  # selects a named org session
        "PUP_NO_ENVELOPE",  # raw bodies without the metadata the tools rely on
        "PUP_FILTER",  # ambient --jq, which can read env.DD_APP_KEY
        "PUP_OUTPUT",
        "DD_OUTPUT",
    )
}


@lru_cache(maxsize=1)
def _private_home() -> str:
    """An empty HOME for pup: its sessions, config and aliases all live under ``~/.config/pup``."""
    path = tempfile.mkdtemp(prefix="abt_datadog_home-")
    atexit.register(shutil.rmtree, path, ignore_errors=True)
    return path


def pup_env() -> dict[str, str]:
    """Overrides that leave pup nothing to find on the host except what the caller adds (the API keys).

    File storage bypasses the OS keychain and the empty HOME hides any file-backed session, so a
    ``pup auth login`` on the host can never take precedence over the configured keys. The XDG directories
    point into that HOME too: run_argv passes the host's own through, and pup looks for its config and session
    under ``XDG_CONFIG_HOME`` before ``$HOME/.config``.
    """
    home = _private_home()
    xdg = {
        "XDG_CONFIG_HOME": f"{home}/.config",
        "XDG_CACHE_HOME": f"{home}/.cache",
        "XDG_DATA_HOME": f"{home}/.local/share",
        "XDG_STATE_HOME": f"{home}/.local/state",
    }
    return {**_NEUTRALISED_PUP_ENV, **xdg, "DD_TOKEN_STORAGE": "file", "HOME": home}


__all__ = ["pup_env"]
