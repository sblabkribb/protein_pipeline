"""A stuck BioEmu retry loop can be steered instead of only watched.

The target RMSD gate can reject every structure, and the loop then keeps
sampling until the whole budget is gone while the run shows nothing but
"bioemu/running". The progress file says how it is going, and a decision
lets the user stop the loop or relax the cutoff; relaxing re-scores the
structures already sampled, so it costs no GPU time.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from pipeline_mcp.storage import (
    init_run,
    mark_retry_decision,
    take_retry_decision,
)


def test_a_decision_is_read_once_and_then_gone(tmp_path):
    init_run(str(tmp_path), "run1")
    mark_retry_decision(str(tmp_path), "run1", "bioemu", action="stop")
    first = take_retry_decision(str(tmp_path), "run1", "bioemu")
    assert first is not None and first["action"] == "stop"
    # An attempt that already acted on it must not act again.
    assert take_retry_decision(str(tmp_path), "run1", "bioemu") is None


def test_no_decision_reads_as_none(tmp_path):
    init_run(str(tmp_path), "run2")
    assert take_retry_decision(str(tmp_path), "run2", "bioemu") is None


def test_a_relax_decision_carries_its_cutoff(tmp_path):
    init_run(str(tmp_path), "run3")
    mark_retry_decision(str(tmp_path), "run3", "bioemu", action="relax", cutoff=16.0)
    taken = take_retry_decision(str(tmp_path), "run3", "bioemu")
    assert taken["action"] == "relax"
    assert taken["cutoff"] == pytest.approx(16.0)


def test_the_decision_sits_under_the_stage_not_the_run_root(tmp_path):
    init_run(str(tmp_path), "run4")
    mark_retry_decision(str(tmp_path), "run4", "bioemu", action="stop")
    assert (tmp_path / "run4" / "bioemu" / "retry_decision.json").exists()
    assert not (tmp_path / "run4" / "retry_decision.json").exists()


def test_damaged_json_does_not_stop_the_loop(tmp_path):
    init_run(str(tmp_path), "run5")
    path = tmp_path / "run5" / "bioemu" / "retry_decision.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ not json", encoding="utf-8")
    assert take_retry_decision(str(tmp_path), "run5", "bioemu") is None


def test_the_loop_reads_decisions_between_attempts_only():
    source = (
        Path(__file__).resolve().parents[1] / "src/pipeline_mcp/pipeline.py"
    ).read_text(encoding="utf-8")
    loop = source[source.index("retry_stopped_by_user = False") :]
    loop = loop[: loop.index("_persist_bioemu_sample_sets")]
    # The read sits above the sampling call, so a decision never cuts into an
    # attempt already on the GPU.
    assert loop.index("take_retry_decision") < loop.index("_call_bioemu_sample")
    assert "retry_stopped_by_user = True" in loop
    assert "bioemu_target_rmsd_cutoff = new_cutoff" in loop


def test_relaxing_re_gates_without_sampling_again():
    source = (
        Path(__file__).resolve().parents[1] / "src/pipeline_mcp/pipeline.py"
    ).read_text(encoding="utf-8")
    block = source[source.index('if action == "relax":') :]
    block = block[: block.index("remaining_budget = max(")]
    assert "_refresh_bioemu_final_backbones()" in block
    assert "_call_bioemu_sample" not in block
    assert "continue" in block


def test_progress_is_written_before_any_retry_runs():
    source = (
        Path(__file__).resolve().parents[1] / "src/pipeline_mcp/pipeline.py"
    ).read_text(encoding="utf-8")
    block = source[source.index("retry_stopped_by_user = False") :]
    block = block[: block.index("while (")]
    assert "_write_bioemu_retry_progress(" in block
