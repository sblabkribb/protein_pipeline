from __future__ import annotations

import re
from pathlib import Path

import pytest

from pipeline_mcp.tools import tool_definitions

# The skill is what an agent loads and follows, and since it is served over MCP
# it is loaded verbatim. A field named here that the server does not have sends
# the agent to call something that will be rejected; a tool named here that does
# not exist does the same. This went stale once already -- PLACER, LigandMPNN
# and BioEmu2 shipped without the skill ever mentioning them.

SKILL = Path(__file__).resolve().parents[2] / "skills" / "protein-pipeline-stepper" / "SKILL.md"


@pytest.fixture(scope="module")
def skill_text() -> str:
    return SKILL.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def tools() -> dict:
    return {t["name"]: t for t in tool_definitions()}


def test_every_tool_the_skill_names_exists(skill_text, tools):
    named = set(re.findall(r"`(pipeline\.[a-z0-9_]+)`", skill_text))
    assert named, "the skill should name some tools"
    missing = sorted(n for n in named if n not in tools)
    assert missing == [], f"the skill names tools the server does not serve: {missing}"


def test_every_pipeline_run_field_the_skill_names_exists(skill_text, tools):
    known = set(tools["pipeline.run"]["inputSchema"]["properties"])
    # Only the prefixes this change introduced, so the test stays about drift
    # it can actually judge rather than every backticked word in the document.
    named = {
        field
        for field in re.findall(r"`([a-z0-9_]+)`", skill_text)
        if field.startswith(("ligandmpnn_", "bioemu_"))
    }
    assert named, "the skill should name some of these fields"
    missing = sorted(f for f in named if f not in known)
    assert missing == [], f"the skill names pipeline.run fields that do not exist: {missing}"


def test_every_placer_argument_the_skill_names_exists(skill_text, tools):
    placer = tools["pipeline.placer"]["inputSchema"]["properties"]
    # Only the entry's own line. The sub-bullets under it discuss the result
    # fields (pass_rate, trustworthy), which are not arguments.
    entry = skill_text[skill_text.index("**`pipeline.placer`**"):]
    entry = entry[: entry.index("\n  - ")]
    named = {f for f in re.findall(r"`([a-z0-9_]+)`", entry)}
    # Named in the prose as a tool or as a value, not as an argument.
    named -= {"pipeline", "prmsd", "plddt", "plddt_pde"}
    missing = sorted(f for f in named if f not in placer)
    assert missing == [], f"the PLACER section names arguments the tool does not take: {missing}"


def test_the_skill_tells_agents_the_three_newer_capabilities_exist(skill_text):
    # Each of these reached users with the skill silent about it. An agent
    # reading only this document would never offer them.
    for needle in ("pipeline.placer", "ligandmpnn_use", "bioemu_model_name"):
        assert needle in skill_text, f"the skill does not mention {needle}"


def test_the_skill_keeps_the_two_score_conventions_apart(skill_text):
    # overall_confidence is higher-is-better and ProteinMPNN's score is
    # lower-is-better. Pooled under one name they read backwards, which is a
    # silent wrong answer rather than an error.
    assert "overall_confidence" in skill_text
    section = skill_text[skill_text.index("overall_confidence"):]
    assert "lower is better" in section[:600]


def test_the_skill_states_PLACER_needs_the_ligand_in_its_own_chain(skill_text):
    # PLACER refuses a structure whose ligand shares the protein's chain. A
    # user hits this immediately; the first real run in testing hit it too.
    section = skill_text[skill_text.index("**`pipeline.placer`**"):]
    assert "chain of its own" in section[:1200]
