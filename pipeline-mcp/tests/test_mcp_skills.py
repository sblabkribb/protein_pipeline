from __future__ import annotations

import hashlib
import json

import pytest

from pipeline_mcp import mcp_skills
from pipeline_mcp.http_server import Handler

SKILL = """---
name: demo-skill
description: A skill used by these tests.
license: MIT
---

# Demo

Body text.
"""


@pytest.fixture()
def skills_root(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    (root / "demo-skill").mkdir(parents=True)
    (root / "demo-skill" / "SKILL.md").write_text(SKILL, encoding="utf-8")
    (root / "demo-skill" / "reference.md").write_text("# More\n", encoding="utf-8")
    monkeypatch.setenv("PIPELINE_SKILLS_DIR", str(root))
    return root


def rpc(method, params=None):
    handler = Handler.__new__(Handler)
    return handler._handle_mcp_rpc(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, None
    )


def test_a_client_on_the_old_revision_sees_no_change(skills_root):
    # The whole point of negotiating rather than bumping: a client that speaks
    # the old revision must not be told about methods it does not know.
    result = rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"] == {"tools": {"listChanged": False}}


def test_a_client_that_names_no_version_gets_the_old_one(skills_root):
    result = rpc("initialize", {})["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert "extensions" not in result["capabilities"]


def test_the_newer_revision_is_offered_skills_and_resources(skills_root):
    # Skills rest on the Resources primitive, so declaring one without the
    # other would leave the client unable to read a skill it can see.
    result = rpc("initialize", {"protocolVersion": "2026-07-28"})["result"]
    assert result["protocolVersion"] == "2026-07-28"
    assert result["capabilities"]["resources"] == {}
    assert result["capabilities"]["extensions"] == {mcp_skills.SKILLS_EXTENSION: {}}


def test_an_unknown_version_falls_back_rather_than_failing(skills_root):
    result = rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]
    assert result["protocolVersion"] == "2025-06-18"


def test_skills_list_describes_every_file_truthfully(skills_root):
    result = rpc("skills/list")["result"]
    assert result["resultType"] == "complete"
    assert result["cacheScope"] == "public"
    assert result["ttlMs"] > 0

    skill = result["skills"][0]
    assert skill["uri"] == "skill://demo-skill/SKILL.md"
    # Frontmatter passes through whole, not just name and description.
    assert skill["frontmatter"]["license"] == "MIT"

    # A digest that does not match the bytes is worse than none: a client
    # caching on it would keep serving a skill that has since changed.
    by_uri = {item["uri"]: item for item in skill["resources"]}
    assert set(by_uri) == {
        "skill://demo-skill/SKILL.md",
        "skill://demo-skill/reference.md",
    }
    for uri, item in by_uri.items():
        raw = (skills_root / "demo-skill" / uri.rsplit("/", 1)[1]).read_bytes()
        assert item["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
        assert item["size"] == len(raw)


def test_the_uri_is_built_from_the_declared_name(tmp_path, monkeypatch):
    # The spec ties the last path segment to frontmatter.name, not to the
    # directory, so a directory renamed out of step must not move the skill.
    root = tmp_path / "skills"
    (root / "a-folder-by-another-name").mkdir(parents=True)
    (root / "a-folder-by-another-name" / "SKILL.md").write_text(SKILL, encoding="utf-8")
    monkeypatch.setenv("PIPELINE_SKILLS_DIR", str(root))
    assert rpc("skills/list")["result"]["skills"][0]["uri"] == "skill://demo-skill/SKILL.md"


def test_skills_get_answers_for_a_known_uri_and_refuses_others(skills_root):
    listed = rpc("skills/list")["result"]["skills"][0]
    got = rpc("skills/get", {"uri": listed["uri"]})["result"]
    assert got["resultType"] == "complete"
    assert got["skill"] == listed

    assert rpc("skills/get", {"uri": "skill://absent/SKILL.md"})["error"]["code"] == -32602
    assert rpc("skills/get", {})["error"]["code"] == -32602


def test_resources_read_returns_the_file_the_digest_promised(skills_root):
    listed = rpc("skills/list")["result"]["skills"][0]
    body = rpc("resources/read", {"uri": listed["uri"]})["result"]["contents"][0]
    assert body["mimeType"] == "text/markdown"
    assert body["text"] == SKILL
    assert "sha256:" + hashlib.sha256(body["text"].encode("utf-8")).hexdigest() == (
        next(i for i in listed["resources"] if i["uri"] == listed["uri"])["digest"]
    )


@pytest.mark.parametrize(
    "uri",
    [
        "skill://demo-skill/../../../etc/passwd",
        "skill://demo-skill/",
        "skill://demo-skill",
        "file:///etc/passwd",
        "skill://other-skill/SKILL.md",
    ],
)
def test_resources_read_refuses_anything_outside_a_skill(skills_root, uri):
    # These URIs reach the server from whatever is driving the client, so the
    # traversal guard is the only thing between them and the filesystem.
    assert rpc("resources/read", {"uri": uri})["error"]["code"] == -32602


def test_a_malformed_skill_is_skipped_rather_than_breaking_the_listing(skills_root):
    (skills_root / "broken").mkdir()
    (skills_root / "broken" / "SKILL.md").write_text("no frontmatter here\n", encoding="utf-8")
    names = [s["frontmatter"]["name"] for s in rpc("skills/list")["result"]["skills"]]
    assert names == ["demo-skill"]


def test_an_empty_skills_directory_lists_nothing_without_failing(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_SKILLS_DIR", str(tmp_path / "nothing-here"))
    assert rpc("skills/list")["result"]["skills"] == []


def test_the_listing_follows_the_file_on_disk(skills_root):
    before = rpc("skills/list")["result"]["skills"][0]["resources"]
    (skills_root / "demo-skill" / "reference.md").write_text("# Changed\n", encoding="utf-8")
    after = rpc("skills/list")["result"]["skills"][0]["resources"]
    assert before != after


def test_every_result_is_json(skills_root):
    for method, params in (
        ("skills/list", {}),
        ("skills/get", {"uri": "skill://demo-skill/SKILL.md"}),
        ("resources/list", {}),
        ("resources/read", {"uri": "skill://demo-skill/SKILL.md"}),
    ):
        json.dumps(rpc(method, params))


def test_frontmatter_is_read_without_PyYAML(skills_root, monkeypatch):
    # The service venv has no PyYAML -- importing it unguarded took the dev
    # server down once. This is the path that actually runs in production.
    monkeypatch.setattr(mcp_skills, "yaml", None)
    skill = rpc("skills/list")["result"]["skills"][0]
    assert skill["frontmatter"]["name"] == "demo-skill"
    assert skill["frontmatter"]["description"] == "A skill used by these tests."
    assert skill["frontmatter"]["license"] == "MIT"


def test_without_PyYAML_a_frontmatter_too_rich_to_read_is_skipped(tmp_path, monkeypatch):
    # Guessing at nested YAML would publish a frontmatter that does not match
    # the file, which the spec forbids. Leaving the skill out is the honest
    # failure.
    root = tmp_path / "skills"
    (root / "nested").mkdir(parents=True)
    (root / "nested" / "SKILL.md").write_text(
        "---\nname: nested\ndescription: Has structure.\nmetadata:\n  key: value\n---\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PIPELINE_SKILLS_DIR", str(root))
    monkeypatch.setattr(mcp_skills, "yaml", None)
    assert rpc("skills/list")["result"]["skills"] == []
