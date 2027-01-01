"""Which runs a signed-in user may touch.

Runs carry their owner in the directory name (``<prefix>_...``), so ownership
is decided from the name. The HTTP layer and the chat assistant both use these
helpers, so a tool reached through the assistant follows the same rules as one
called directly.
"""

from __future__ import annotations

from collections.abc import Iterable
import hashlib
from typing import Any

from .auth import AuthError
from .auth import safe_run_prefix

# Arguments that name an existing run. A new tool that takes one of these is
# covered without having to be listed anywhere.
RUN_ID_ARGUMENTS = (
    "run_id",
    "baseline_run_id",
    "head_run_id",
    "source_run_id",
    "parent_run_id",
)
RUN_ID_LIST_ARGUMENTS = ("run_ids", "linked_run_ids")


def is_admin(user: dict[str, Any] | None) -> bool:
    return bool(user and str(user.get("role") or "") == "admin")


def can_manage_models(user: dict[str, Any] | None) -> bool:
    return str((user or {}).get("role") or "") in {"admin", "model_manager"}


def nested_prefixes(username: str, usernames: Iterable[str]) -> list[str]:
    """Prefixes of other users that start with this user's own ``prefix_``."""
    own = safe_run_prefix(username) + "_"
    return sorted(
        {
            prefix
            for prefix in (safe_run_prefix(name) for name in usernames)
            if prefix.startswith(own)
        }
    )


def run_visible(user: dict[str, Any] | None, run_id: object) -> bool:
    if user is None or is_admin(user):
        return True
    rid = str(run_id or "")
    if "/" in rid or "\\" in rid:
        # Ownership is read from the start of the name, so "mine/../theirs"
        # would pass as mine.
        return False
    if not rid.startswith(safe_run_prefix(str(user.get("username") or "user")) + "_"):
        return False
    return not any(rid.startswith(f"{prefix}_") for prefix in user.get("nested_run_prefixes") or ())


def require_run_access(user: dict[str, Any] | None, run_id: object) -> None:
    if not run_visible(user, run_id):
        raise AuthError("run_id not allowed for this user")


def require_run_arguments(user: dict[str, Any] | None, arguments: dict[str, Any]) -> None:
    """Refuse a call that names any run the user does not own."""
    if user is None or is_admin(user):
        return
    for key in RUN_ID_ARGUMENTS:
        value = arguments.get(key)
        if value is not None and str(value).strip():
            require_run_access(user, str(value).strip())
    for key in RUN_ID_LIST_ARGUMENTS:
        value = arguments.get(key)
        if value is None:
            continue
        items = value if isinstance(value, (list, tuple)) else str(value).split(",")
        for item in items:
            if str(item).strip():
                require_run_access(user, str(item).strip())


def require_feature_access(user: dict[str, Any] | None, arguments: dict[str, Any]) -> None:
    """Evolution is not finished, so only administrators may start it.

    Runs that already exist stay readable; this only looks at the request to
    start one. Anything that is not plainly "off" counts as asking for it.
    """
    if user is None or is_admin(user):
        return
    value = arguments.get("evolution_mode")
    if value is None or str(value).strip().lower() in {"", "0", "0.0", "false", "no", "n", "off", "none"}:
        return
    raise AuthError("Evolution is available to administrators only")


def user_storage_key(user: dict[str, Any] | None) -> str:
    """Directory-safe key that is distinct for every username."""
    username = str((user or {}).get("username") or "")
    if not username:
        return ""
    return hashlib.sha256(username.encode("utf-8")).hexdigest()[:20]
