"""Serve this repository's Agent Skills over MCP.

The skills extension (io.modelcontextprotocol/skills, SEP-2640) does not put a
skill's text in the listing.  A listing entry carries the skill's frontmatter
and, for each file, a URI, a sha256 digest and a byte count; the client then
reads each file through the base protocol's resources/read.  So this module's
job is to walk the skills directory and describe it, and to hand back one
file's bytes when asked.

The digests are of the raw bytes on disk and are recomputed on every listing.
A stale digest is worse than none: a client that caches by digest would keep
serving an old skill after the file changed.
"""

from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path
from typing import Any

try:  # The service venv does not carry PyYAML, and a skill listing is not
    import yaml  # worth a new dependency on the server that runs the pipeline.
except ModuleNotFoundError:  # pragma: no cover - depends on the environment
    yaml = None

SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
SKILL_URI_SCHEME = "skill://"

# The spec caps a skill at 512 files and 16 MiB in total, and says a server
# SHOULD NOT serve one that is over either limit.
MAX_RESOURCES_PER_SKILL = 512
MAX_SKILL_BYTES = 16 * 1024 * 1024


class SkillError(ValueError):
    """A skill on disk cannot be served as it stands."""


def _parse_scalar_frontmatter(raw: str) -> dict[str, Any]:
    """Frontmatter as plain `key: value` lines, for when PyYAML is absent.

    Deliberately narrow: anything it cannot read plainly -- nesting, lists,
    block scalars -- raises rather than guessing, because a frontmatter the
    server reports wrongly is worse than a skill it leaves out.
    """
    parsed: dict[str, Any] = {}
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[:1].isspace() or line.lstrip().startswith("- ") or ":" not in line:
            raise SkillError("frontmatter needs PyYAML to be read correctly")
        key, _, value = line.partition(":")
        value = value.strip()
        if value in ("", "|", ">", "{", "["):
            raise SkillError("frontmatter needs PyYAML to be read correctly")
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        parsed[key.strip()] = value
    return parsed


def _read_frontmatter(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise SkillError(f"{path} has no YAML frontmatter")
    end = text.find("\n---", 3)
    if end == -1:
        raise SkillError(f"{path} has an unterminated frontmatter block")
    raw = text[3:end]
    if yaml is not None:
        parsed = yaml.safe_load(raw) or {}
    else:
        parsed = _parse_scalar_frontmatter(raw)
    if not isinstance(parsed, dict):
        raise SkillError(f"{path} frontmatter is not a mapping")
    for required in ("name", "description"):
        if not str(parsed.get(required) or "").strip():
            raise SkillError(f"{path} frontmatter is missing {required}")
    return parsed


def _describe_file(path: Path, uri: str) -> dict[str, Any]:
    data = path.read_bytes()
    return {
        "uri": uri,
        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        "size": len(data),
    }


def mime_type_for(path: Path) -> str:
    # The spec says SKILL.md SHOULD be text/markdown, and other files the type
    # that fits their content.
    if path.name == "SKILL.md" or path.suffix == ".md":
        return "text/markdown"
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _skill_directories(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())


def build_skill(skill_dir: Path) -> dict[str, Any]:
    """Describe one skill directory as a Skill entry."""
    frontmatter = _read_frontmatter(skill_dir / "SKILL.md")
    name = str(frontmatter["name"]).strip()
    # The last segment of the skill path MUST equal frontmatter.name, so the
    # directory name is not what addresses the skill -- the declared name is.
    base = f"{SKILL_URI_SCHEME}{name}"

    files = sorted(p for p in skill_dir.rglob("*") if p.is_file())
    if len(files) > MAX_RESOURCES_PER_SKILL:
        raise SkillError(f"{skill_dir} holds {len(files)} files, over the {MAX_RESOURCES_PER_SKILL} the spec allows")

    resources = [
        _describe_file(path, f"{base}/{path.relative_to(skill_dir).as_posix()}")
        for path in files
    ]
    total = sum(item["size"] for item in resources)
    if total > MAX_SKILL_BYTES:
        raise SkillError(f"{skill_dir} is {total} bytes, over the {MAX_SKILL_BYTES} the spec allows")

    return {
        "uri": f"{base}/SKILL.md",
        "frontmatter": frontmatter,
        "resources": resources,
    }


def list_skills(root: Path) -> list[dict[str, Any]]:
    """Every skill under root that can be served. One bad skill is skipped."""
    skills: list[dict[str, Any]] = []
    for skill_dir in _skill_directories(root):
        try:
            skills.append(build_skill(skill_dir))
        except SkillError:
            # Serving a malformed skill would fail the client in a way it
            # cannot act on; leaving it out keeps the rest usable.
            continue
    return skills


def resource_path_for(root: Path, uri: str) -> Path | None:
    """The file a skill:// URI names, or None if it names nothing we serve."""
    if not uri.startswith(SKILL_URI_SCHEME):
        return None
    remainder = uri[len(SKILL_URI_SCHEME):]
    if "/" not in remainder:
        return None
    name, _, relative = remainder.partition("/")
    if not name or not relative or ".." in relative.split("/"):
        return None
    for skill_dir in _skill_directories(root):
        try:
            frontmatter = _read_frontmatter(skill_dir / "SKILL.md")
        except SkillError:
            continue
        if str(frontmatter.get("name") or "").strip() != name:
            continue
        candidate = (skill_dir / relative).resolve()
        # Resolve both sides before comparing: a symlink inside the skill
        # directory could otherwise point anywhere on the disk.
        if not candidate.is_file():
            return None
        try:
            candidate.relative_to(skill_dir.resolve())
        except ValueError:
            return None
        return candidate
    return None
