from __future__ import annotations

import json
import time
from datetime import datetime
from datetime import timezone
from types import SimpleNamespace

import pytest

from pipeline_mcp.run_recovery import _resume_one
from pipeline_mcp.run_recovery import close_abandoned_runs
from pipeline_mcp.run_recovery import find_resumable_runs
from pipeline_mcp.run_recovery import start_run_recovery
from pipeline_mcp.tools import ToolDispatcher


def _mk_run(root, run_id, *, state, updated_ts, request=True, cancelled=False):
    d = root / run_id
    d.mkdir(parents=True)
    updated = datetime.fromtimestamp(updated_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    (d / "status.json").write_text(
        json.dumps({"run_id": run_id, "stage": "af2", "state": state, "updated_at": updated}),
        encoding="utf-8",
    )
    if request:
        (d / "request.json").write_text(json.dumps({"run_id": run_id, "target_fasta": ">a\nAAAA"}), encoding="utf-8")
    if cancelled:
        (d / "cancel.requested.json").write_text("{}", encoding="utf-8")


def test_resumes_only_recent_running_runs(tmp_path):
    now = 1_000_000.0
    _mk_run(tmp_path, "recent_running", state="running", updated_ts=now - 60)
    _mk_run(tmp_path, "old_running", state="running", updated_ts=now - 999_999)
    _mk_run(tmp_path, "completed", state="completed", updated_ts=now - 60)
    _mk_run(tmp_path, "failed", state="failed", updated_ts=now - 60)

    out = find_resumable_runs(tmp_path, now_ts=now, max_age_s=7200, max_runs=20)
    assert out == ["recent_running"]


def test_excludes_cancelled_and_missing_request(tmp_path):
    now = 1_000_000.0
    _mk_run(tmp_path, "cancelled_run", state="running", updated_ts=now - 60, cancelled=True)
    _mk_run(tmp_path, "no_request", state="running", updated_ts=now - 60, request=False)
    _mk_run(tmp_path, "good", state="running", updated_ts=now - 60)

    out = find_resumable_runs(tmp_path, now_ts=now, max_age_s=7200, max_runs=20)
    assert out == ["good"]


def test_sorted_recent_first_and_capped(tmp_path):
    now = 1_000_000.0
    for i in range(5):
        _mk_run(tmp_path, f"r{i}", state="running", updated_ts=now - i * 10)
    out = find_resumable_runs(tmp_path, now_ts=now, max_age_s=7200, max_runs=3)
    assert out == ["r0", "r1", "r2"]  # most recent first, capped to 3


def test_empty_or_missing_root(tmp_path):
    assert find_resumable_runs(tmp_path / "nope", now_ts=1.0, max_age_s=10, max_runs=5) == []
    assert find_resumable_runs(tmp_path, now_ts=1.0, max_age_s=10, max_runs=5) == []


# --- what a resumed run is replayed as ---------------------------------------

AF2_RESULT = {"ranked_0_pdb": "ATOM\n", "best_plddt": 91.0, "best_model": "m1"}


class _Killed(BaseException):
    """Stands in for the server process dying: no handler gets to run."""


class _DyingAf2:
    def predict(self, sequences, *, on_job_id=None, **_):
        on_job_id(sequences[0].id, "job-1")
        raise _Killed


class _Af2:
    def __init__(self):
        self.calls = []

    def predict(self, sequences, *, on_job_id=None, resume_job_ids=None, **_):
        self.calls.append(
            {"sequences": [s.sequence for s in sequences], "resume_job_ids": resume_job_ids}
        )
        return {s.id: dict(AF2_RESULT) for s in sequences}


class _DyingDock:
    def dock(self, *, on_job_id=None, **_):
        on_job_id("dock-1")
        raise _Killed


class _Dock:
    def __init__(self):
        self.calls = []

    def dock(self, **kwargs):
        self.calls.append(kwargs)
        return {"output": {"ok": True}, "zip_bytes": b"", "sdf_text": ""}


def _dispatcher(root, **clients):
    # No run(): reaching for the full pipeline fails loudly.
    return ToolDispatcher(SimpleNamespace(output_root=str(root), **clients))


def _status(root, run_id):
    return json.loads((root / run_id / "status.json").read_text(encoding="utf-8"))


def _interrupt_af2(root, run_id, **arguments):
    client = _DyingAf2()
    with pytest.raises(_Killed):
        _dispatcher(root, colabfold=client, af2=client).call_tool(
            "pipeline.af2_predict",
            {"run_id": run_id, "target_fasta": ">seq1\nACDE\n", **arguments},
        )
    assert _status(root, run_id)["state"] == "running"


def test_standalone_af2_run_resumes_as_af2_on_the_same_job(tmp_path):
    _interrupt_af2(tmp_path, "alice_af2")
    client = _Af2()

    _resume_one(_dispatcher(tmp_path, colabfold=client, af2=client), tmp_path, "alice_af2")

    assert _status(tmp_path, "alice_af2")["state"] == "completed"
    assert client.calls == [{"sequences": ["ACDE"], "resume_job_ids": {"seq1": "job-1"}}]


def test_resumed_af2_run_keeps_its_batching(tmp_path):
    _interrupt_af2(
        tmp_path, "alice_batch", target_fasta=">seq1\nACDE\n>seq2\nFGHI\n", af2_batch_size=2
    )
    client = _Af2()

    _resume_one(_dispatcher(tmp_path, colabfold=client, af2=client), tmp_path, "alice_batch")

    assert [call["sequences"] for call in client.calls] == [["ACDE", "FGHI"]]


def test_recorded_jobs_are_not_reused_for_another_sequence(tmp_path):
    _interrupt_af2(tmp_path, "alice_af2")
    client = _Af2()

    _dispatcher(tmp_path, colabfold=client, af2=client).call_tool(
        "pipeline.af2_predict",
        {"run_id": "alice_af2", "target_fasta": ">seq1\nWWWW\n", "resume_jobs": True},
    )

    assert client.calls == [{"sequences": ["WWWW"], "resume_job_ids": None}]


def test_standalone_diffdock_run_resumes_as_diffdock(tmp_path):
    with pytest.raises(_Killed):
        _dispatcher(tmp_path, diffdock=_DyingDock()).call_tool(
            "pipeline.diffdock",
            {"run_id": "alice_dock", "protein_pdb": "ATOM\n", "ligand_smiles": "CCO"},
        )
    client = _Dock()

    _resume_one(_dispatcher(tmp_path, diffdock=client), tmp_path, "alice_dock")

    assert _status(tmp_path, "alice_dock")["state"] == "completed"
    assert [call["ligand_smiles"] for call in client.calls] == ["CCO"]


def test_full_pipeline_run_still_resumes_as_a_pipeline(tmp_path):
    _mk_run(tmp_path, "alice_full", state="running", updated_ts=1.0)
    saved = {"target_fasta": ">a\nAAAA", "num_seq_per_tier": 4, "af2_provider": "colabfold",
             "diffdock_ligand_smiles": "CCO"}
    (tmp_path / "alice_full" / "request.json").write_text(json.dumps(saved), encoding="utf-8")
    calls = []

    _resume_one(
        SimpleNamespace(call_tool=lambda name, args: calls.append((name, args))),
        tmp_path, "alice_full",
    )

    assert calls == [("pipeline.run", {**saved, "run_id": "alice_full"})]


# --- runs that will not be resumed -------------------------------------------

def test_run_too_old_to_resume_is_reported_as_failed(tmp_path):
    now = 1_000_000.0
    _mk_run(tmp_path, "old", state="running", updated_ts=now - 999_999)

    assert close_abandoned_runs(tmp_path, started_ts=now, resuming=[]) == ["old"]

    status = _status(tmp_path, "old")
    assert (status["state"], status["stage"]) == ("failed", "af2")
    assert "restart" in status["detail"]


def test_cancelled_run_is_closed_as_cancelled(tmp_path):
    now = 1_000_000.0
    _mk_run(tmp_path, "stopped", state="running", updated_ts=now - 60, cancelled=True)

    close_abandoned_runs(tmp_path, started_ts=now, resuming=[])

    assert _status(tmp_path, "stopped")["state"] == "cancelled"


def test_closing_leaves_every_other_run_alone(tmp_path):
    now = 1_000_000.0
    _mk_run(tmp_path, "being_resumed", state="running", updated_ts=now - 60)
    _mk_run(tmp_path, "started_after_boot", state="running", updated_ts=now + 1)
    _mk_run(tmp_path, "done", state="completed", updated_ts=now - 60)
    # CATH batches run in their own process and outlive the server.
    _mk_run(tmp_path, "cath_test_1abc", state="running", updated_ts=now - 999_999)

    assert close_abandoned_runs(tmp_path, started_ts=now, resuming=["being_resumed"]) == []

    assert _status(tmp_path, "done")["state"] == "completed"
    for name in ("being_resumed", "started_after_boot", "cath_test_1abc"):
        assert _status(tmp_path, name)["state"] == "running"


def test_run_that_cannot_be_replayed_is_reported_as_failed(tmp_path):
    _mk_run(tmp_path, "broken", state="running", updated_ts=1.0)

    def refuse(_name, _args):
        raise ValueError("target_fasta is invalid")

    _resume_one(SimpleNamespace(call_tool=refuse), tmp_path, "broken")

    status = _status(tmp_path, "broken")
    assert status["state"] == "failed"
    assert "target_fasta is invalid" in status["detail"]


def test_startup_closes_old_runs_even_when_nothing_is_resumed(tmp_path, monkeypatch):
    monkeypatch.delenv("PIPELINE_AUTO_RESUME_ON_STARTUP", raising=False)
    _mk_run(tmp_path, "old", state="running", updated_ts=time.time() - 999_999)

    assert start_run_recovery(SimpleNamespace(call_tool=None), tmp_path)

    deadline = time.time() + 5
    while time.time() < deadline and _status(tmp_path, "old")["state"] == "running":
        time.sleep(0.02)
    assert _status(tmp_path, "old")["state"] == "failed"
