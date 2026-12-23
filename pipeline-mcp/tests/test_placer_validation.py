"""The PLACER stage that scores the designs a run selected."""

import json
from pathlib import Path

import pytest

from pipeline_mcp.models import PipelineRequest, TierResult
from pipeline_mcp.pipeline import _run_placer_validation
from pipeline_mcp.tools import pipeline_request_from_args


def _atom(serial, name, resname, chain, resseq, xyz, record="ATOM"):
    x, y, z = xyz
    return (
        f"{record:<6}{serial:>5}  {name:<3}{resname:>4} {chain}{resseq:>4}    "
        f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00           C"
    )


_BACKBONE = [
    (1, (0.0, 0.0, 0.0)),
    (2, (3.8, 0.0, 0.0)),
    (3, (7.6, 1.0, 0.0)),
    (4, (11.4, 1.0, 4.0)),
    (5, (15.2, 5.0, 4.0)),
]


def _protein_pdb():
    return (
        "\n".join(
            _atom(i, "CA", "ALA", "A", resseq, xyz)
            for i, (resseq, xyz) in enumerate(_BACKBONE, 1)
        )
        + "\nEND\n"
    )


def _holo_pdb():
    return (
        _protein_pdb().replace("END\n", "")
        + _atom(90, "C1", "LDP", "B", 501, (5.0, 5.0, 0.0), record="HETATM")
        + "\nEND\n"
    )


class _FakePlacer:
    """Stands in for the GPU worker; records what it was asked to place."""

    def __init__(self, prmsd=(0.8, 1.2, 3.0), fail_with=None):
        self.calls = []
        self._prmsd = prmsd
        self._fail_with = fail_with

    def place(self, *, pdb_text, pdb_name, ligand, n_samples, rerank, include_models):
        self.calls.append(
            {
                "pdb_text": pdb_text,
                "pdb_name": pdb_name,
                "ligand": ligand,
                "n_samples": n_samples,
                "rerank": rerank,
            }
        )
        if self._fail_with:
            raise RuntimeError(self._fail_with)
        return {"scores": [{"prmsd": value} for value in self._prmsd]}


class _Paths:
    def __init__(self, root):
        self.root = root


def _tier(tmp_path, *, selected, tier=0.5, relax=None):
    af2_dir = tmp_path / "tiers" / str(tier) / "af2"
    for seq_id in selected:
        seq_dir = af2_dir / seq_id
        seq_dir.mkdir(parents=True, exist_ok=True)
        (seq_dir / "ranked_0.pdb").write_text(_protein_pdb(), encoding="utf-8")
    return TierResult(
        tier=tier,
        fixed_positions={},
        proteinmpnn_native=None,
        proteinmpnn_samples=[],
        af2_selected_ids=list(selected),
        relax_selected_ids=relax,
        af2_dir=str(af2_dir),
    )


def _request(**kwargs):
    base = {
        "target_fasta": "AAAAA",
        "target_pdb": "",
        "placer_validate": True,
        "design_chains": ["A"],
    }
    base.update(kwargs)
    return PipelineRequest(**base)


def _run(tmp_path, tiers, *, client, request=None, target=None):
    return _run_placer_validation(
        placer_client=client,
        paths=_Paths(tmp_path),
        tier_results=tiers,
        request=request or _request(),
        target_pdb_text=_holo_pdb() if target is None else target,
        design_chains=["A"],
    )


def test_selected_designs_are_scored(tmp_path):
    client = _FakePlacer()
    tiers, error = _run(tmp_path, [_tier(tmp_path, selected=["s1", "s2"])], client=client)

    assert error is None
    payload = tiers[0].placer
    assert payload["scored_count"] == 2
    assert payload["trustworthy_count"] == 2
    summary = payload["candidates"][0]["summary"]
    assert summary["prmsd_best"] == pytest.approx(0.8)
    assert summary["trustworthy"] is True


def test_the_ligand_rides_along_into_the_model(tmp_path):
    client = _FakePlacer()
    _run(tmp_path, [_tier(tmp_path, selected=["s1"])], client=client)

    sent = client.calls[0]["pdb_text"]
    ligand_lines = [raw for raw in sent.splitlines() if raw[:6].strip() == "HETATM"]
    assert len(ligand_lines) == 1
    # Its own chain, which is what PLACER requires of the file it is given.
    assert ligand_lines[0][21:22] != "A"
    assert client.calls[0]["ligand"] == "LDP"


def test_relax_selection_wins_over_the_af2_one(tmp_path):
    client = _FakePlacer()
    tier = _tier(tmp_path, selected=["s1", "s2"], relax=["s2"])
    _run(tmp_path, [tier], client=client)

    assert [call["pdb_name"] for call in client.calls] == ["s2"]


def test_the_candidate_budget_is_honoured(tmp_path):
    client = _FakePlacer()
    tier = _tier(tmp_path, selected=["s1", "s2", "s3"])
    _run(tmp_path, [tier], client=client, request=_request(placer_max_candidates=2))

    assert len(client.calls) == 2


def test_a_target_without_a_ligand_says_so(tmp_path):
    client = _FakePlacer()
    tiers, error = _run(
        tmp_path,
        [_tier(tmp_path, selected=["s1"])],
        client=client,
        target=_protein_pdb(),
    )

    assert client.calls == []
    assert error is not None
    reason = tiers[0].placer["candidates"][0]["error"]
    assert "ligand" in reason


def test_one_failing_candidate_does_not_stop_the_rest(tmp_path):
    class _FailsOnce(_FakePlacer):
        def place(self, **kwargs):
            if kwargs["pdb_name"] == "s1":
                raise RuntimeError("worker is busy")
            return super().place(**kwargs)

    client = _FailsOnce()
    tiers, error = _run(tmp_path, [_tier(tmp_path, selected=["s1", "s2"])], client=client)

    assert error is None
    candidates = tiers[0].placer["candidates"]
    assert candidates[0]["error"] == "worker is busy"
    assert candidates[1]["summary"]["model_count"] == 3


def test_results_are_written_next_to_the_run(tmp_path):
    _run(tmp_path, [_tier(tmp_path, selected=["s1"])], client=_FakePlacer())

    written = list((tmp_path / "placer").glob("tier_*.json"))
    assert len(written) == 1
    assert json.loads(written[0].read_text(encoding="utf-8"))["scored_count"] == 1


def test_without_a_configured_worker_the_stage_explains_itself(tmp_path):
    tiers, error = _run(tmp_path, [_tier(tmp_path, selected=["s1"])], client=None)

    assert "not configured" in error
    assert tiers[0].placer is None


def test_the_run_tool_carries_the_settings(tmp_path):
    request = pipeline_request_from_args(
        {
            "target_fasta": "MKT",
            "placer_validate": True,
            "placer_ligand": "LDP",
            "placer_n_samples": 80,
            "placer_prmsd_cutoff": 1.5,
            "placer_max_candidates": 3,
        }
    )
    assert request.placer_validate is True
    assert request.placer_ligand == "LDP"
    assert request.placer_n_samples == 80
    assert request.placer_prmsd_cutoff == pytest.approx(1.5)
    assert request.placer_max_candidates == 3


def test_an_unknown_rerank_is_refused():
    with pytest.raises(ValueError):
        pipeline_request_from_args({"target_fasta": "MKT", "placer_rerank": "made_up"})


def test_a_run_that_stopped_before_af2_says_so(tmp_path):
    # Workflow Studio runs one stage at a time, so an early stage has no
    # AF2 models for PLACER to score.
    early = TierResult(
        tier=0.5,
        fixed_positions={},
        proteinmpnn_native=None,
        proteinmpnn_samples=[],
        af2_selected_ids=[],
        af2_dir=None,
    )
    tiers, error = _run(tmp_path, [early], client=_FakePlacer())
    assert error is not None
    assert "before AF2" in error
    assert tiers[0].placer is None


def test_the_workflow_mode_carries_the_settings(tmp_path):
    # Studio submits each stage through pipeline.run, so the same arguments
    # have to survive a run that stops at af2.
    request = pipeline_request_from_args(
        {
            "target_fasta": "AAAA",
            "stop_after": "af2",
            "placer_validate": True,
            "placer_max_candidates": 3,
            "bioemu_v2": True,
            "ligandmpnn_use": True,
        }
    )
    assert request.placer_validate is True
    assert request.placer_max_candidates == 3
    assert request.bioemu_model_name == "bioemu2"
    assert request.ligandmpnn_use is True
