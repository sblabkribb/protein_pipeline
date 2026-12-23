"""Checks on addresses and command arguments that come from a user."""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlparse


class UnsafeEndpointError(ValueError):
    pass


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_global and not ip.is_multicast


def require_public_https_url(url: str, *, field: str = "base_url") -> None:
    """Reject anything but an https URL whose host resolves only to public addresses.

    https is required on purpose: a name that is re-pointed at an internal
    address after this check still has to present a valid certificate for that
    name, which internal services cannot.
    """
    parsed = urlparse(str(url or "").strip())
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not host:
        raise UnsafeEndpointError(f"{field} must be an https:// URL")
    if parsed.username or parsed.password:
        raise UnsafeEndpointError(f"{field} must not contain credentials")
    try:
        port = parsed.port or 443
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError, UnicodeError) as exc:
        raise UnsafeEndpointError(f"{field} host could not be resolved") from exc
    addresses = {str(info[4][0]) for info in infos}
    if not addresses or not all(_is_public(address) for address in addresses):
        raise UnsafeEndpointError(f"{field} must point to a public address")


_CLI_ARGS_RE = re.compile(r"[A-Za-z0-9 ._=/,:+@%\[\]-]*")
_CONFIG_PATH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]*")


def require_safe_cli_args(value: object, *, field: str) -> str | None:
    """Allow plain flags and values only; no quoting or shell metacharacters.

    GPU workers may run these through a shell, so they are checked here before
    they are sent.
    """
    text = str(value or "").strip()
    if not text:
        return None
    if not _CLI_ARGS_RE.fullmatch(text) or ".." in text:
        raise ValueError(f"{field} contains characters that are not allowed")
    return text


def require_safe_config_path(value: object, *, field: str) -> str:
    text = str(value or "").strip()
    if not _CONFIG_PATH_RE.fullmatch(text) or ".." in text:
        raise ValueError(f"{field} must be a relative file path")
    return text


_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]*")
_ENV_DENIED_PREFIXES = ("LD_", "DYLD_", "PYTHON", "BASH", "NODE_", "PERL", "GIT_")
_ENV_DENIED = {"PATH", "HOME", "SHELL", "IFS", "ENV", "PS4", "PROMPT_COMMAND"}


def require_safe_env(env: dict[str, str] | None, *, field: str) -> dict[str, str] | None:
    """Settings for the model are fine; variables that load code are not."""
    for name, value in (env or {}).items():
        if (
            not _ENV_NAME_RE.fullmatch(name)
            or name in _ENV_DENIED
            or name.startswith(_ENV_DENIED_PREFIXES)
            or any(ch in value for ch in "\r\n\x00")
        ):
            raise ValueError(f"{field} contains a variable that is not allowed: {name[:64]}")
    return env


def safe_file_stem(value: object, *, default: str) -> str:
    """Reduce a display name to something usable as a file name on a worker."""
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "")).strip("._-")
    return re.sub(r"\.{2,}", ".", text)[:128] or default


def require_single_line(value: object, *, field: str) -> str:
    text = str(value or "").strip()
    if any(ch in text for ch in "\r\n,\"\x00"):
        raise ValueError(f"{field} must be a single value without commas or quotes")
    return text


_INTERNAL_URL_RE = re.compile(
    r"https?://(?:localhost|127\.\d+\.\d+\.\d+|0\.0\.0\.0|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|"
    r"172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+|\[::1\])"
    r"(?::\d+)?",
    re.IGNORECASE,
)
_HOST_PORT_RE = re.compile(r"host='[^']+', port=\d+")
_SERVER_PATH_RE = re.compile(r"(?<![\w/.:])/(?:opt|root|home|etc|var|srv|tmp|usr)/[^\s'\",:;)\]]*")


def public_error_text(exc: BaseException) -> str:
    """Error text for a client: the message without internal hosts or paths."""
    text = str(exc) or type(exc).__name__
    text = _INTERNAL_URL_RE.sub("<internal>", text)
    text = _HOST_PORT_RE.sub("host=<internal>", text)
    return _SERVER_PATH_RE.sub("<path>", text)
