"""The results table carries which model designed each sequence, and its PLACER score.

A run may pool ProteinMPNN and LigandMPNN designs under one list, and PLACER
may have scored the ones the run selected. Both were computed and then left
out of the rows the results table reads, so neither was visible anywhere.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pipeline_mcp.tools import _build_hit_list_rows


def _run(tmp_path, *, placer=None):
    (tmp_path / "tiers" / "50").mkdir(parents=True)
    (tmp_path / "tiers" / "50" / "soluprot.json").write_text(
        json.dumps({"scores": {}, "passed_ids": []}), encoding="utf-8"
    )
    if placer is not None:
        (tmp_path / "placer").mkdir()
        (tmp_path / "placer" / "tier_0.5.json").write_text(
            json.dumps(placer), encoding="utf-8"
        )
    summary = {
        "tiers": [
            {
                "tier": 0.5,
                "proteinmpnn_samples": [
                    {
                        "id": "target:sample_1",
                        "sequence": "AAAA",
                        "meta": {"backbone_source": "target"},
                    },
                    {
                        "id": "target:lm1",
                        "sequence": "CCCC",
                        "meta": {
                            "backbone_source": "target",
                            "design_source": "ligandmpnn",
                        },
                    },
                ],
            }
        ]
    }
    return _build_hit_list_rows(
        run_root=tmp_path,
        request={},
        summary=summary,
        weights={"soluprot": 1.0, "plddt": 1.0, "rmsd": 1.0},
        rmsd_ref=2.0,
    )


def test_each_row_says_which_model_designed_it(tmp_path):
    rows = {row["seq_id"]: row for row in _run(tmp_path)}
    assert rows["target:sample_1"]["design_model"] == "proteinmpnn"
    assert rows["target:lm1"]["design_model"] == "ligandmpnn"


def test_a_row_without_a_placer_score_says_nothing_rather_than_zero(tmp_path):
    rows = {row["seq_id"]: row for row in _run(tmp_path)}
    assert rows["target:sample_1"]["placer_prmsd"] is None
    assert rows["target:sample_1"]["placer_pass"] is None


def test_the_placer_score_reaches_the_row(tmp_path):
    placer = {
        "prmsd_cutoff": 2.0,
        "candidates": [
            {
                "id": "target:sample_1",
                "summary": {"prmsd_best": 1.25, "trustworthy": True},
            },
            {
                "id": "target:lm1",
                "summary": {"prmsd_best": 4.5, "trustworthy": False},
            },
        ],
    }
    rows = {row["seq_id"]: row for row in _run(tmp_path, placer=placer)}
    assert rows["target:sample_1"]["placer_prmsd"] == 1.25
    assert rows["target:sample_1"]["placer_pass"] is True
    assert rows["target:lm1"]["placer_prmsd"] == 4.5
    assert rows["target:lm1"]["placer_pass"] is False


def test_a_candidate_placer_could_not_score_leaves_the_row_empty(tmp_path):
    placer = {
        "prmsd_cutoff": 2.0,
        "candidates": [
            {"id": "target:sample_1", "error": "no AF2 model for this candidate"},
        ],
    }
    rows = {row["seq_id"]: row for row in _run(tmp_path, placer=placer)}
    assert rows["target:sample_1"]["placer_prmsd"] is None
