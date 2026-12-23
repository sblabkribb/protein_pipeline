"""Boltz-2 co-folds a ligand when a run gives it one.

The worker takes a single SMILES string under "ligand_smiles". A list, or a
PDB chemical component code such as "BTN", is ignored by the worker: the job
still succeeds and quietly returns a protein-only structure, which would read
as a successful ligand run. So the code is refused before the job is sent.
"""

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from pipeline_mcp.clients.local_http import LocalHTTPBoltz2Client
from pipeline_mcp.models import SequenceRecord
from pipeline_mcp.tools import _as_boltz_ligand_smiles, pipeline_request_from_args

BIOTIN = "OC(=O)CCCC[C@@H]1SC[C@@H]2NC(=O)N[C@H]12"


class _Worker:
    def __init__(self, answers):
        self.answers = list(answers)
        self.payloads = []

    def run(self, payload):
        self.payloads.append(payload)
        return self.answers.pop(0)


def _patch(monkeypatch, worker):
    monkeypatch.setattr(
        "pipeline_mcp.clients.local_http.LocalHttpRunClient", lambda *a, **k: worker
    )


def test_a_smiles_string_is_accepted():
    assert _as_boltz_ligand_smiles(BIOTIN) == BIOTIN
    assert _as_boltz_ligand_smiles("  CC(C)CC  ") == "CC(C)CC"
    assert _as_boltz_ligand_smiles("") == ""
    assert _as_boltz_ligand_smiles(None) == ""


@pytest.mark.parametrize("code", ["BTN", "BEN", "CA", "MTX", "HEM"])
def test_a_pdb_chemical_code_is_refused_rather_than_silently_dropped(code):
    with pytest.raises(ValueError) as err:
        _as_boltz_ligand_smiles(code)
    assert "SMILES" in str(err.value)


def test_a_value_with_spaces_is_refused():
    with pytest.raises(ValueError):
        _as_boltz_ligand_smiles("CC(C)CC CCO")


def test_the_ligand_rides_along_with_every_sequence(monkeypatch):
    worker = _Worker(
        [
            {"ranked_0_pdb": "ATOM  1", "best_plddt": 70.0},
            {"ranked_0_pdb": "ATOM  2", "best_plddt": 71.0},
        ]
    )
    _patch(monkeypatch, worker)
    client = replace(LocalHTTPBoltz2Client(base_url="http://x"), ligand_smiles=BIOTIN)
    client.predict(
        [SequenceRecord(id="d1", sequence="AAAA"), SequenceRecord(id="d2", sequence="CCCC")]
    )
    assert [p["ligand_smiles"] for p in worker.payloads] == [BIOTIN, BIOTIN]


def test_without_a_ligand_the_key_is_left_out(monkeypatch):
    worker = _Worker([{"ranked_0_pdb": "ATOM  1", "best_plddt": 70.0}])
    _patch(monkeypatch, worker)
    LocalHTTPBoltz2Client(base_url="http://x").predict(
        [SequenceRecord(id="d1", sequence="AAAA")]
    )
    assert "ligand_smiles" not in worker.payloads[0]


def test_a_run_carries_the_ligand_into_its_request():
    request = pipeline_request_from_args(
        {
            "target_fasta": ">t\nAAAA\n",
            "target_pdb": "",
            "af2_provider": "boltz2",
            "boltz_ligand_smiles": BIOTIN,
        }
    )
    assert request.af2_provider == "boltz2"
    assert request.boltz_ligand_smiles == BIOTIN


def test_a_run_that_names_a_chemical_code_is_refused():
    with pytest.raises(ValueError):
        pipeline_request_from_args(
            {
                "target_fasta": ">t\nAAAA\n",
                "target_pdb": "",
                "af2_provider": "boltz2",
                "boltz_ligand_smiles": "BTN",
            }
        )
