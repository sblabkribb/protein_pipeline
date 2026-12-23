"""The setup form's BioEmu2 switch has to reach the pipeline."""

from pipeline_mcp.pipeline import _wants_bioemu2
from pipeline_mcp.tools import pipeline_request_from_args


def test_switch_selects_bioemu2():
    request = pipeline_request_from_args(
        {"target_fasta": "MKT", "bioemu_use": True, "bioemu_v2": True}
    )
    assert _wants_bioemu2(request.bioemu_model_name)


def test_default_stays_on_v1():
    request = pipeline_request_from_args({"target_fasta": "MKT", "bioemu_use": True})
    assert request.bioemu_model_name == "bioemu-v1.1"
    assert not _wants_bioemu2(request.bioemu_model_name)


def test_explicit_name_wins_over_the_switch():
    request = pipeline_request_from_args(
        {
            "target_fasta": "MKT",
            "bioemu_use": True,
            "bioemu_v2": True,
            "bioemu_model_name": "bioemu-v1.1",
        }
    )
    assert request.bioemu_model_name == "bioemu-v1.1"
