"""The structure predictor a run asks for is the one it gets.

ESMFold and Boltz-2 fold without an MSA, so they stand in for the AlphaFold
clients. Neither has a stand-in of its own: asking for one that is not
configured must fail loudly instead of quietly folding with AlphaFold, which
would put a different model's numbers under the name the user chose.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from pipeline_mcp.clients.local_http import (
    LocalHTTPBoltz2Client,
    LocalHTTPESMFoldClient,
)
from pipeline_mcp.models import SequenceRecord
from pipeline_mcp.pipeline import (
    PipelineRunner,
    _af2_provider_config_hint,
    _af2_provider_display_name,
    _af2_provider_needs_msa,
    _normalize_af2_provider,
)
from pipeline_mcp.tools import _as_af2_provider, _select_af2_client


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("esmfold", "esmfold"),
        ("ESMFold", "esmfold"),
        ("esm", "esmfold"),
        ("esmfold2", "esmfold"),
        ("boltz2", "boltz2"),
        ("Boltz-2", "boltz2"),
        ("boltz", "boltz2"),
        ("colabfold", "colabfold"),
        ("alphafold2", "af2"),
    ],
)
def test_the_predictor_name_is_understood(raw, expected):
    assert _normalize_af2_provider(raw) == expected
    assert _as_af2_provider(raw) == expected


def test_an_unknown_predictor_is_refused_at_the_tool_boundary():
    with pytest.raises(ValueError) as err:
        _as_af2_provider("rosettafold")
    assert "esmfold" in str(err.value)


def test_each_predictor_has_a_name_and_a_hint():
    for provider in ("colabfold", "af2", "esmfold", "boltz2"):
        assert _af2_provider_display_name(provider) not in ("", None)
        assert _af2_provider_config_hint(provider)
    assert _af2_provider_display_name("esmfold") == "ESMFold2"
    assert _af2_provider_display_name("boltz2") == "Boltz-2"


def test_only_the_alphafold_predictors_need_an_msa():
    assert _af2_provider_needs_msa("colabfold")
    assert _af2_provider_needs_msa("af2")
    assert not _af2_provider_needs_msa("esmfold")
    assert not _af2_provider_needs_msa("boltz2")


def _runner(**clients):
    return PipelineRunner(output_root="/tmp/does-not-matter", **clients)


def test_a_run_gets_the_predictor_it_asked_for():
    esm, boltz, af2, cf = object(), object(), object(), object()
    runner = _runner(esmfold=esm, boltz2=boltz, af2=af2, colabfold=cf)
    assert _select_af2_client(runner, "esmfold") == (esm, "esmfold")
    assert _select_af2_client(runner, "boltz2") == (boltz, "boltz2")
    assert _select_af2_client(runner, "colabfold") == (cf, "colabfold")
    assert _select_af2_client(runner, "af2") == (af2, "af2")


def test_an_unconfigured_new_predictor_does_not_fall_back_to_alphafold():
    # Falling back would label AlphaFold's numbers as ESMFold's.
    runner = _runner(af2=object(), colabfold=object())
    assert _select_af2_client(runner, "esmfold") == (None, "esmfold")
    assert _select_af2_client(runner, "boltz2") == (None, "boltz2")


class _Worker:
    def __init__(self, answers):
        self.answers = list(answers)
        self.payloads = []

    def run(self, payload):
        self.payloads.append(payload)
        return self.answers.pop(0)


def _patch(monkeypatch, worker):
    monkeypatch.setattr(
        "pipeline_mcp.clients.local_http.LocalHttpRunClient",
        lambda *a, **k: worker,
    )


def test_esmfold_reads_the_records_the_worker_keys_by_id(monkeypatch):
    worker = _Worker([
        {
            "job_id": "j1",
            "records": {
                "d1": {"ranked_0_pdb": "ATOM  1", "best_plddt": 80.0},
                "d2": {"ranked_0_pdb": "ATOM  2", "best_plddt": 70.0},
            },
        }
    ])
    _patch(monkeypatch, worker)
    seen = []
    out = LocalHTTPESMFoldClient(base_url="http://x").predict(
        [SequenceRecord(id="d1", sequence="AAAA"), SequenceRecord(id="d2", sequence="CCCC")],
        on_job_id=lambda sid, jid: seen.append((sid, jid)),
    )
    assert set(out) == {"d1", "d2"}
    assert out["d1"]["best_plddt"] == 80.0
    assert seen == [("d1", "j1"), ("d2", "j1")]
    # ESMFold needs no MSA, so no AlphaFold preset is sent on.
    assert "model_preset" not in worker.payloads[0]
    assert worker.payloads[0]["sequences"][0] == {"id": "d1", "sequence": "AAAA"}


def test_esmfold_accepts_the_flattened_single_sequence_answer(monkeypatch):
    _patch(monkeypatch, _Worker([{"ranked_0_pdb": "ATOM  1", "best_plddt": 61.0}]))
    out = LocalHTTPESMFoldClient(base_url="http://x").predict(
        [SequenceRecord(id="only", sequence="AAAA")]
    )
    assert out["only"]["best_plddt"] == 61.0


def test_esmfold_refuses_an_answer_that_misses_a_sequence(monkeypatch):
    _patch(monkeypatch, _Worker([{"records": {"d1": {"ranked_0_pdb": "ATOM  1"}}}]))
    with pytest.raises(RuntimeError):
        LocalHTTPESMFoldClient(base_url="http://x").predict(
            [SequenceRecord(id="d1", sequence="A"), SequenceRecord(id="d2", sequence="C")]
        )


def test_boltz2_folds_one_sequence_per_job(monkeypatch):
    worker = _Worker([
        {"job_id": "b1", "ranked_0_pdb": "ATOM  1", "best_plddt": 55.0},
        {"job_id": "b2", "ranked_0_pdb": "ATOM  2", "best_plddt": 66.0},
    ])
    _patch(monkeypatch, worker)
    seen = []
    out = LocalHTTPBoltz2Client(base_url="http://x").predict(
        [SequenceRecord(id="d1", sequence="AAAA"), SequenceRecord(id="d2", sequence="CC:DD")],
        on_job_id=lambda sid, jid: seen.append((sid, jid)),
    )
    assert out["d1"]["best_plddt"] == 55.0
    assert out["d2"]["best_plddt"] == 66.0
    assert seen == [("d1", "b1"), ("d2", "b2")]
    # The worker takes one chain set per job, joined with ':' for a complex.
    assert worker.payloads[0]["sequence"] == "AAAA"
    assert worker.payloads[1]["sequence"] == "CC:DD"


def test_boltz2_refuses_an_answer_without_a_structure(monkeypatch):
    _patch(monkeypatch, _Worker([{"job_id": "b1", "stdout_tail": "..."}]))
    with pytest.raises(RuntimeError) as err:
        LocalHTTPBoltz2Client(base_url="http://x").predict(
            [SequenceRecord(id="d1", sequence="AAAA")]
        )
    assert "d1" in str(err.value)


def test_boltz2_is_a_model_a_provider_can_be_set_for():
    from pipeline_mcp.model_providers import MODEL_SPECS

    keys = {spec.key for spec in MODEL_SPECS}
    assert "boltz2" in keys
    assert "esmfold" in keys
