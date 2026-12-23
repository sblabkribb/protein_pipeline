"""Request handling in the GPU HTTP workers (deploy/gpu)."""

import base64
import importlib
import io
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from pipeline_mcp import net_guard

GPU_DIR = Path(__file__).resolve().parents[2] / "deploy" / "gpu"
PIPELINE_ENV = {
    "XLA_PYTHON_CLIENT_PREALLOCATE": "false",
    "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
}
STEERING = """\
_target_: bioemu.steering.dpm_smc.dpm_solver_smc
_partial_: true
fk_potentials:
  - _target_: bioemu.steering.UmbrellaPotential
    cv: {"_target_": "bioemu.steering.CaCaDistance"}
"""


@pytest.fixture(autouse=True)
def gpu_path(monkeypatch):
    monkeypatch.syspath_prepend(str(GPU_DIR))


def load(name):
    return importlib.import_module(name)


class Recorder:
    """Stands in for the job runner and keeps the command it was given."""

    def __init__(self, effect=None, returncode=0):
        self.cmd = None
        self.env = None
        self.effect = effect
        self.returncode = returncode

    def run_command(self, _job_id, cmd, *, env=None, **_kwargs):
        self.cmd, self.env = cmd, env
        if self.effect:
            self.effect(cmd)
        return subprocess.CompletedProcess(cmd, self.returncode, "", "")


def test_worker_and_orchestrator_lists_agree():
    inputs = load("http_worker_inputs")
    assert inputs.ALLOWED_ENV == net_guard.ALLOWED_ENV == set(PIPELINE_ENV)
    assert inputs.BIOEMU_CONFIG_TARGETS == net_guard.BIOEMU_CONFIG_TARGETS
    assert inputs._TARGET.pattern == net_guard._CONFIG_TARGET_RE.pattern


# --- env ---------------------------------------------------------------------

def test_env_the_pipeline_sends_is_accepted():
    inputs = load("http_worker_inputs")
    assert inputs.allowed_env(PIPELINE_ENV) == PIPELINE_ENV
    assert inputs.allowed_env(None) == inputs.allowed_env({}) == {}


@pytest.mark.parametrize("env", [
    {"DOCKER_HOST": "tcp://x"}, {"LD_PRELOAD": "/x.so"}, {"BIOEMU_PYTHON": "/x"},
    {"CUDA_VISIBLE_DEVICES": "3"}, {"xla_python_client_preallocate": "false"},
    {"XLA_PYTHON_CLIENT_PREALLOCATE": "a\nb"},
])
def test_other_env_is_refused(env):
    with pytest.raises(ValueError, match="env"):
        load("http_worker_inputs").allowed_env(env)
    with pytest.raises(ValueError, match="bioemu_env"):
        net_guard.require_safe_env(env, field="bioemu_env")


def bioemu(monkeypatch, tmp_path):
    worker = load("bioemu_http_worker")
    runner = Recorder(returncode=1)
    monkeypatch.setenv("BIOEMU_PYTHON", sys.executable)
    monkeypatch.setenv("BIOEMU_CACHE_ROOT", str(tmp_path))
    monkeypatch.setattr(worker, "JOBS", runner)
    return worker, runner


def test_bioemu_passes_known_settings(monkeypatch, tmp_path):
    worker, runner = bioemu(monkeypatch, tmp_path)
    with pytest.raises(RuntimeError, match="BioEmu failed"):
        worker._run_sample({"sequence": "ACD", "env": PIPELINE_ENV, "steering_config_text": STEERING})
    assert PIPELINE_ENV.items() <= runner.env.items()
    assert "--denoiser_config" in runner.cmd


@pytest.mark.parametrize("extra", [
    {"env": {"DOCKER_HOST": "x"}},
    {"steering_config_path": "/etc/hostname"}, {"denoiser_config_path": "/etc/hostname"},
    {"steering_config_text": "_target_: os.getcwd"}, {"denoiser_config_text": "_target_: os.getcwd"},
])
def test_bioemu_refuses_before_starting(monkeypatch, tmp_path, extra):
    worker, runner = bioemu(monkeypatch, tmp_path)
    with pytest.raises(ValueError):
        worker._run_sample({"sequence": "ACD", **extra})
    assert runner.cmd is None


@pytest.mark.parametrize("payload", [{"env": {"HF_HUB_OFFLINE": "0"}}, {"checkpoint": "/tmp/x.ckpt"}, {"checkpoint": "../x"}])
def test_bioemu2_refuses_before_starting(monkeypatch, payload):
    worker, runner = load("bioemu2_http_worker"), Recorder()
    monkeypatch.setattr(worker, "JOBS", runner)
    with pytest.raises(ValueError):
        worker._run_sample.__wrapped__({"sequence": "ACD", **payload})
    assert runner.cmd is None


# --- BioEmu config text ------------------------------------------------------

@pytest.mark.parametrize("text", [
    STEERING, "guiding_potential:\n  type: harmonic\n",
    "_target_: bioemu.shortcuts.dpm_solver  # default\nN: 100\n",
    "a: {_target_: bioemu.steering.RMSD, b: 1}\n",
])
def test_bioemu_config_is_accepted(text):
    assert load("http_worker_inputs").bioemu_config_text(text, field="x") == text
    assert net_guard.require_bioemu_config_text(text, field="x") == text


@pytest.mark.parametrize("text", [
    "_target_: os.getcwd", "_target_: bioemu.steering.os.getcwd", "? _target_\n: os.getcwd",
    '"_tar\\x67et_": os.getcwd', "_target_: ${a}", "_target_: *a", "_target_:\n  os.getcwd",
    "{&a _target_: bioemu.steering.RMSD, b: {*a : os.getcwd}}",
    "a: &a {_target_: bioemu.steering.RMSD}", "!!str _target_: bioemu.steering.RMSD",
    "a: ${oc.env:HOME}", "{&a _target_: 1, b: {*a : os.getcwd}}",
    "_target_: bioemu.shortcuts.dpm_solver\nx:\n  _target_: os.getcwd",
])
def test_other_config_is_refused(text):
    with pytest.raises(ValueError):
        load("http_worker_inputs").bioemu_config_text(text, field="x")
    with pytest.raises(ValueError):
        net_guard.require_bioemu_config_text(text, field="x")


# --- RFD3 --------------------------------------------------------------------

def test_rfd3_command(monkeypatch, tmp_path):
    worker = load("rfdiffusion_http_worker")
    monkeypatch.setenv("RFD3_CKPT_PATH", "/models/rfd3.ckpt")
    cmd = worker._build_foundry_docker_command(
        image="img", work=tmp_path, num_designs=8,
        payload={"env": PIPELINE_ENV, "cli_args": "diffusion_batch_size=8 n_batches=1 inference_sampler.num_timesteps=50"},
    )
    before_image = cmd[: cmd.index("img")]
    assert before_image.count("-e") == 2 and "XLA_PYTHON_CLIENT_PREALLOCATE=false" in before_image
    assert cmd[-5:] == [
        "diffusion_batch_size=8", "n_batches=1", "inference_sampler.num_timesteps=50",
        "skip_existing=False", "ckpt_path=/models/rfd3.ckpt",
    ]
    with pytest.raises(ValueError, match="env"):
        worker._build_foundry_docker_command(image="img", work=tmp_path, num_designs=1, payload={"env": {"A": "b"}})


@pytest.mark.parametrize("cli_args", [
    "ckpt_path=/tmp/x.ckpt", "out_dir=/tmp/x", "inputs=/etc/hostname", "hydra.run.dir=/tmp",
    "+a._target_=os.getcwd", "'+a={_target_: os.getcwd}'", "--config-dir=/tmp", "a=${oc.env:HOME}", "word",
])
def test_rfd3_refuses_other_overrides(cli_args):
    with pytest.raises(ValueError, match="cli_args"):
        load("rfdiffusion_http_worker")._foundry_cli_args({"cli_args": cli_args}, num_designs=1)


# --- DiffDock ----------------------------------------------------------------

def dock(monkeypatch, effect=None, **extra):
    worker = load("diffdock_http_worker")

    def run(cmd):
        work = Path(cmd[cmd.index("-v") + 1].split(":", 1)[0])
        if effect:
            effect(work)

    runner = Recorder(run)
    monkeypatch.setattr(worker, "JOBS", runner)
    monkeypatch.setattr(worker, "_health_payload", lambda: {"ready": True})
    monkeypatch.setattr(worker.subprocess, "run", lambda *a, **k: None)
    payload = {"protein_ligand_csv": {"filename": "in.csv", "text": "a,b\n"}, **extra}
    return runner, lambda: worker._run_dock(payload)


def zip_names(output):
    return zipfile.ZipFile(io.BytesIO(base64.b64decode(output["out_dir_zip_b64"]))).namelist()


@pytest.mark.parametrize("out_dir", [None, "", "results/", "results", "run_1.a"])
def test_dock_returns_regular_files_only(monkeypatch, tmp_path, out_dir):
    (tmp_path / "other.txt").write_text("x")

    def effect(work):
        root = work / ((out_dir or "results").rstrip("/"))
        (root / "c").mkdir(parents=True)
        (root / "c" / "rank1.sdf").write_text("sdf")
        (root / "link.txt").symlink_to(tmp_path / "other.txt")
        (root / "linkdir").symlink_to(tmp_path)

    runner, run = dock(monkeypatch, effect, out_dir=out_dir, extra_args="--samples_per_complex 10 --batch_size=5")
    assert zip_names(run()) == ["c/rank1.sdf"]
    assert runner.cmd[-3:] == ["--samples_per_complex", "10", "--batch_size=5"]


def test_dock_ignores_a_linked_output_directory(monkeypatch, tmp_path):
    _, run = dock(monkeypatch, lambda work: (work / "results").symlink_to(tmp_path))
    assert "out_dir_zip_b64" not in run()


@pytest.mark.parametrize("extra", [
    {"out_dir": "../x"}, {"out_dir": "/etc"}, {"out_dir": "a/b"}, {"out_dir": ".."}, {"out_dir": "."},
    {"out_dir": "-x"}, {"out_dir": "a b"},
    {"extra_args": "--model_dir /tmp"}, {"extra_args": "--a ../x"}, {"extra_args": "--out_dir x"},
    {"extra_args": "--out=x"}, {"extra_args": "--protein_ligand_csv x"}, {"extra_args": "--a $(id)"},
])
def test_dock_refuses_before_starting(monkeypatch, extra):
    runner, run = dock(monkeypatch, **extra)
    with pytest.raises(ValueError):
        run()
    assert runner.cmd is None


# --- the other workers -------------------------------------------------------

def test_folding_and_relax_flags():
    args = load("colabfold_http_worker")._extra_flags_from_payload
    assert args({}) == []
    assert args({"extra_flags": "--num-recycle 1 --max-seq=64"}) == ["--num-recycle", "1", "--max-seq=64"]
    for flags in ("--data /tmp", "--host-url http://x", "@/tmp/flags"):
        with pytest.raises(ValueError):
            args({"extra_flags": flags})
    relax = load("http_worker_inputs").tool_args
    assert relax("-relax:constrain_relax_to_start_coords -relax:ramp_constraints false", field="f")


def test_relax_input_stays_in_its_directory(monkeypatch):
    worker, runner = load("rosetta_relax_http_worker"), Recorder(returncode=1)
    monkeypatch.setattr(worker, "JOBS", runner)
    monkeypatch.setattr(worker, "_health_payload", lambda: {"ready": True})
    with pytest.raises(RuntimeError, match="relax failed"):
        worker._run_relax({"pdb_content": "ATOM\n", "target_id": "/tmp/../x"})
    path = Path(runner.cmd[runner.cmd.index("-s") + 1])
    assert path.parent.name.startswith("rosetta-relax-") and "/" not in path.name
    assert load("http_worker_inputs").file_stem("4KL5_design-1.a", default="x") == "4KL5_design-1.a"


def test_af3_json_carries_its_content():
    build = load("af3_http_worker")._build_af3_input
    ok = {"name": "a", "sequences": [{"protein": {"id": "A", "sequence": "ACD", "unpairedMsa": "", "unpairedMsaPath": None}}]}
    assert build({"af3_json": ok}) == ok
    for field in ("unpairedMsaPath", "mmcifPath"):
        with pytest.raises(ValueError, match=field):
            build({"af3_json": {"sequences": [{"protein": {"templates": [{field: "/etc/hostname"}]}}]}})


def test_proteinmpnn_model_is_a_name(monkeypatch):
    worker, runner = load("proteinmpnn_http_worker"), Recorder(returncode=1)
    monkeypatch.setattr(worker, "JOBS", runner)
    monkeypatch.setattr(worker, "_health_payload", lambda: {"ready": True})
    payload = {"pdb_text": "ATOM\n", "pdb_name": "x"}
    with pytest.raises(ValueError, match="model_name"):
        worker._run_design({**payload, "model_name": "../../tmp/x"})
    assert runner.cmd is None
    with pytest.raises(RuntimeError):
        worker._run_design(payload)
    assert "v_48_020" in runner.cmd


@pytest.mark.parametrize("path", sorted(GPU_DIR.glob("*_http_worker.py")), ids=lambda p: p.stem)
def test_workers_do_not_copy_env_unchecked(path):
    source = path.read_text(encoding="utf-8")
    assert 'payload["env"]' not in source
    assert source.count('payload.get("env")') == source.count('allowed_env(payload.get("env"))')
