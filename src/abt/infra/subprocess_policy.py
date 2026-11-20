"""What a child process of abt may inherit and how much of its output abt keeps.

One place for both, shared by the CLI-backed tools (``git``, ``gh``, ``rg``, ``pup``) and the ``@isolated_tool``
workers, so the two cannot drift apart.
"""

from __future__ import annotations

import os
import re

#: Bounds the host's memory: output is read while it arrives and the child is stopped past this, whatever
#: ``ABT_TOOL_MAX_OUTPUT_BYTES`` is (a larger value raises the CLI tools' cap, never lowers it).
MAX_CAPTURE_BYTES = 10 * 1024 * 1024

#: Host variables every child gets: program lookup, home, locale, temp, XDG, proxy and TLS settings. An
#: ``@isolated_tool`` worker gets exactly these plus what it declares.
BASE_ENV: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_CONFIG_HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)

# What the CLI tools get on top of BASE_ENV. Anything else in the host environment (model-provider keys, cloud
# credentials, other services' tokens) stays with abt: a git hook, a gh extension or a misbehaving binary could
# otherwise read it. These are locations, identities and switches, never secrets, and none of them points git at
# another repository (``GIT_DIR``, ``GIT_WORK_TREE``, ``GIT_INDEX_FILE`` are left out on purpose).
_CLI_ENV = frozenset(
    [
        "USER",
        "LOGNAME",
        "LANGUAGE",
        "TERM",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",  # the user bus socket gh's keyring login goes through
        "DBUS_SESSION_BUS_ADDRESS",
        "ALL_PROXY",
        "all_proxy",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "SSH_ASKPASS",
        "GNUPGHOME",
        "GPG_TTY",
        "KRB5CCNAME",
        "LD_LIBRARY_PATH",
        "GH_HOST",
        "GH_CONFIG_DIR",
        "GH_PROMPT_DISABLED",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_ASKPASS",
        "GIT_TERMINAL_PROMPT",
        "GIT_ALLOW_PROTOCOL",
        "GIT_SSL_CAINFO",
        "GIT_SSL_CAPATH",
        "GIT_SSL_CERT",
        "GIT_SSL_KEY",
        "GIT_SSL_NO_VERIFY",
        "GIT_HTTP_LOW_SPEED_LIMIT",
        "GIT_HTTP_LOW_SPEED_TIME",
        "GIT_HTTP_MAX_REQUESTS",
        "GIT_HTTP_PROXY_AUTHMETHOD",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        # Windows cannot start most programs, or resolve a home directory, without these.
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
        "ALLUSERSPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        "HOMEDRIVE",
        "HOMEPATH",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS",
    ]
)

#: Extra variable names (comma-separated) an operator lets through for setups the lists above do not cover, such as
#: ``GH_ENTERPRISE_TOKEN`` for GitHub Enterprise Server or a cloud credential helper's variables. Never a default.
PASSTHROUGH_VARIABLE = "ABT_TOOL_ENV_PASSTHROUGH"
# LC_* is the locale. The numbered GIT_CONFIG_* settings an operator exports are kept (abt appends its own entry
# after them); no other GIT_* variable is, in particular none that names a repository or holds a token.
_CLI_ENV_PREFIXES = ("LC_",)
_GIT_CONFIG_ENTRY = re.compile(r"GIT_CONFIG_(COUNT|KEY_\d+|VALUE_\d+)")


def scrubbed_env() -> dict[str, str]:
    """The host environment reduced to what a CLI child needs to run and reach the network, plus what
    ``ABT_TOOL_ENV_PASSTHROUGH`` names."""
    extra = {name.strip() for name in os.environ.get(PASSTHROUGH_VARIABLE, "").split(",") if name.strip()}
    return {
        k: v
        for k, v in os.environ.items()
        if k in BASE_ENV
        or k in _CLI_ENV
        or k in extra
        or k.startswith(_CLI_ENV_PREFIXES)
        or _GIT_CONFIG_ENTRY.fullmatch(k)
    }


__all__ = ["BASE_ENV", "MAX_CAPTURE_BYTES", "PASSTHROUGH_VARIABLE", "scrubbed_env"]
