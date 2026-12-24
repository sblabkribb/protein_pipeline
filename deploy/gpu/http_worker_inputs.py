"""Checks on request fields before a GPU worker acts on them.

Standard library only. Copy this file next to the workers that import it.
"""

from __future__ import annotations

from pathlib import Path
import re
import shlex
from typing import Any

#: The settings callers send. Paths, interpreters and device selection belong
#: to the worker's own environment. pipeline_mcp.net_guard keeps the same list.
ALLOWED_ENV = frozenset({"PYTORCH_CUDA_ALLOC_CONF", "XLA_PYTHON_CLIENT_PREALLOCATE"})

#: What a BioEmu config may name as `_target_`: the denoisers and steering terms
#: the package ships. pipeline_mcp.net_guard keeps the same list.
BIOEMU_CONFIG_TARGETS = frozenset(
    {
        "bioemu.denoiser.dpm_solver",
        "bioemu.denoiser.heun_denoiser",
        "bioemu.shortcuts.dpm_solver",
        "bioemu.shortcuts.heun_denoiser",
        "bioemu.steering.CaCaDistance",
        "bioemu.steering.ChainBreakPotential",
        "bioemu.steering.ChainClashPotential",
        "bioemu.steering.FractionNativeContacts",
        "bioemu.steering.LinearPotential",
        "bioemu.steering.PairwiseClash",
        "bioemu.steering.RMSD",
        "bioemu.steering.UmbrellaPotential",
        "bioemu.steering.dpm_fkc.dpm_solver_fkc",
        "bioemu.steering.dpm_smc.dpm_solver_smc",
    }
)

_ENV_VALUE = re.compile(r"[A-Za-z0-9_.,:=-]{0,256}")
_DIR_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
_TOOL_ARG = re.compile(r"[A-Za-z0-9_.,:=+%\[\]-]+")
_OVERRIDE = re.compile(r"\+{0,2}([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9][A-Za-z0-9_]*)*)=([^\x00-\x1f{}$\\]*)")
_TARGET = re.compile(r"""_target_["']?[ \t]*:[ \t]*["']?([A-Za-z0-9_.]+)["']?[ \t]*(?=$|[\r\n,}#])""")


def allowed_env(value: Any) -> dict[str, str]:
    """The request's `env`, or an error naming the first setting not accepted."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, str] = {}
    for raw_name, raw_value in value.items():
        name, text = str(raw_name), str(raw_value)
        if name not in ALLOWED_ENV:
            raise ValueError(f"env: {name[:64]!r} is not accepted")
        if not _ENV_VALUE.fullmatch(text):
            raise ValueError(f"env: the value of {name} is not accepted")
        out[name] = text
    return out


def simple_dir_name(value: Any, *, field: str, default: str) -> str:
    """One directory name, with an optional trailing slash."""
    text = str(value or "").strip() or default
    text = text[:-1] if text.endswith("/") else text
    if not _DIR_NAME.fullmatch(text):
        raise ValueError(f"{field} must be a single directory name")
    return text


def is_inside(path: Path, root: Path) -> bool:
    """Whether `path`, once links are followed, is still below `root`."""
    return path.resolve().is_relative_to(root.resolve())


def file_stem(value: Any, *, default: str) -> str:
    """Reduce a label to something usable in a file name."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "")).lstrip(".")[:128] or default


def tool_args(value: Any, *, field: str, reserved: tuple[str, ...] = ()) -> list[str]:
    """Split extra command-line flags. Values are plain words, not paths.

    `reserved` are the long options the worker sets; argparse also accepts any
    prefix of one, so those are refused too.
    """
    args = shlex.split(str(value or ""))
    for arg in args:
        option = arg.split("=", 1)[0]
        taken = len(option) > 2 and option.startswith("--") and any(r.startswith(option) for r in reserved)
        if taken or not _TOOL_ARG.fullmatch(arg) or ".." in arg:
            raise ValueError(f"{field}: {arg[:64]!r} is not accepted")
    return args


def override_args(value: Any, *, field: str, reserved: frozenset[str]) -> list[str]:
    """Split `key=value` overrides, leaving out the keys the worker sets."""
    args = shlex.split(str(value or ""))
    for arg in args:
        match = _OVERRIDE.fullmatch(arg)
        if match is None or match[1].split(".", 1)[0] in reserved:
            raise ValueError(f"{field}: {arg[:64]!r} is not accepted")
    return args


def bioemu_config_text(value: Any, *, field: str) -> str | None:
    """A denoiser or steering config that only names BioEmu's own components."""
    text = str(value or "")
    if not text.strip():
        return None
    if any(ch in text for ch in "\\&*!") or "${" in text:
        raise ValueError(f"{field} must not contain escapes, anchors, aliases, tags or interpolation")
    targets = _TARGET.findall(text)
    if len(targets) != text.count("_target_") or not BIOEMU_CONFIG_TARGETS.issuperset(targets):
        raise ValueError(f"{field}: every _target_ must be a BioEmu denoiser or steering component")
    return text


def without_file_paths(value: Any, *, field: str) -> None:
    """Refuse AF3 input that points at files on the worker instead of carrying them."""
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).endswith("Path") and item:
                raise ValueError(f"{field}: {str(key)[:64]!r} is not accepted; send the content instead")
            without_file_paths(item, field=field)
    elif isinstance(value, list):
        for item in value:
            without_file_paths(item, field=field)
