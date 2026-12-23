#!/usr/bin/env python3
"""BioEmu2 as an HTTP worker, speaking the BioEmu v1 worker's contract.

BioEmu2 is not a new version of the same command.  v1 is
``python -m bioemu.sample <sequence> <n> <outdir>`` and writes samples.xtc
beside topology.pdb; v2 is ``bioemu2 sample-equilibrium --system <yaml>`` and
writes samples.xtc beside topology.**cif**.  Different entry point, different
input, different topology format, different package in a different venv.

So this is a separate worker on its own port rather than a flag on the old one:
the v1 worker keeps running untouched, and nothing already depending on it
changes.  What this worker does promise is the v1 worker's *reply*: the same
``{"sample_pdbs": [{"id", "frame_index", "pdb"}], "topology_pdb": ...}``, so the
pipeline downstream cannot tell which one produced an ensemble.

Two mappings are worth stating, because they are judgement calls, not renames:

* ``filter_samples``.  v1 drops unphysical frames itself and returns only what
  survives.  v2 keeps every frame and writes its verdicts to physicality.json.
  To keep the v1 meaning, this worker reads that file and drops the frames it
  marks unphysical.  With filter_samples=false every frame is returned, as in v1.
* ``batch_size_100``.  v1 means "batch size per 100 residues"; v2's --batch-size
  is a flat count.  They are not the same number, so batch_size_100 is NOT
  translated -- it is reported back untouched in the metadata and ignored.
  Pass ``batch_size`` to set v2's.
"""
from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import tempfile
import traceback
from typing import Any

try:
    from http_worker_inputs import allowed_env
    from http_worker_jobs import worker_gpu_pool, ConcurrencyLimiter, JobManager, job_id_from_query, job_id_from_request
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_inputs import allowed_env
    from http_worker_jobs import worker_gpu_pool, ConcurrencyLimiter, JobManager, job_id_from_query, job_id_from_request


JOBS = JobManager()

#: Ensemble sampling is heavy on the card, so the same two-gate shape the v1
#: worker uses: a local cap, then the card-wide pool shared with every other
#: worker pinned to this GPU.  Tune with BIOEMU2_MAX_CONCURRENCY.
_LIMITER = ConcurrencyLimiter(
    "BIOEMU2",
    2,
    gpu_pool=worker_gpu_pool("BIOEMU2"),
    gpu_cost=2,
)

SAMPLERS = ("edm", "edm_gd", "edm_fk", "edm_fkc")
PHYSICALITY_MODES = ("high_quality", "no_filter")


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _python() -> str:
    return os.getenv("BIOEMU2_PYTHON", "/home/pipeline/models/venvs/bioemu2/bin/python")


def _cli() -> str:
    return os.getenv("BIOEMU2_CLI", "/home/pipeline/models/venvs/bioemu2/bin/bioemu2")


def _checkpoint_cache() -> Path:
    return Path(
        os.getenv("BIOEMU2_CHECKPOINT_CACHE", "/home/pipeline/models/cache/bioemu2/checkpoints")
    ).expanduser()


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _sequence_from_payload(payload: dict[str, Any]) -> str:
    """The sequence, whether it arrives bare or as a FASTA record.

    The v1 client prefixes a '>target' header before sending, so this worker has
    to accept that form too or it would read the header as residues.
    """
    raw = str(payload.get("sequence") or payload.get("query_sequence") or "").strip()
    if not raw:
        raise ValueError("'sequence' is required")
    if raw.startswith(">"):
        parts: list[str] = []
        in_record = False
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(">"):
                if in_record and parts:
                    break
                in_record = True
                continue
            if in_record:
                parts.append(stripped)
        raw = "".join(parts)
    seq = "".join(ch for ch in raw if ch.isalpha()).upper()
    if not seq:
        raise ValueError("'sequence' held no residues")
    return seq


def _write_system_yaml(tmp: Path, sequence: str, chain_id: str) -> Path:
    """A one-entity system file, the only input shape v2 sampling takes.

    Written by hand rather than with a YAML library so the worker needs no
    dependency of its own; the sequence is already stripped to letters and the
    chain id to one alphanumeric, so neither can break the quoting.
    """
    path = tmp / "system.yaml"
    path.write_text(
        "entities:\n"
        "  - entity_type: protein\n"
        "    asym_ids:\n"
        f"      - {chain_id}\n"
        f"    sequence: {sequence}\n"
        "    mods: []\n"
        "bonds: []\n",
        encoding="utf-8",
    )
    return path


def _physical_frames(output_dir: Path) -> set[int] | None:
    """Frame indices v2 judged physical, or None when it reported nothing.

    None and "every frame passed" are different answers and must not collapse:
    None means do not filter, because there is no verdict to filter on.
    """
    path = output_dir / "physicality.json"
    if not path.exists():
        return None
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    if not isinstance(rows, list):
        return None
    keep: set[int] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or "").strip().lower()
        try:
            frame = int(row.get("frame"))
        except (TypeError, ValueError):
            continue
        if status == "passed":
            keep.add(frame)
    return keep


def _frames_to_pdbs(output_dir: Path, *, max_return: int, keep: set[int] | None) -> list[dict[str, Any]]:
    """samples.xtc + topology.cif -> the per-frame PDB text v1 callers expect."""
    xtc = output_dir / "samples.xtc"
    top = output_dir / "topology.cif"
    if not xtc.exists() or not top.exists():
        raise RuntimeError(f"BioEmu2 output missing samples.xtc or topology.cif in {output_dir}")

    import mdtraj as md

    traj = md.load(str(xtc), top=str(top))
    # mdtraj's CIF reader leaves atom.serial a string, and its PDB writer then
    # evaluates `'1' % 100000` and dies with a TypeError about string
    # formatting.  Coerce before writing, or nothing can be saved at all.
    for index, atom in enumerate(traj.topology.atoms):
        try:
            atom.serial = int(atom.serial)
        except (TypeError, ValueError):
            atom.serial = index + 1

    samples: list[dict[str, Any]] = []
    for frame in range(traj.n_frames):
        if keep is not None and frame not in keep:
            continue
        if len(samples) >= int(max_return):
            break
        path = output_dir / f"sample_{frame:03d}.pdb"
        traj[frame].save_pdb(str(path))
        samples.append(
            {
                "id": f"bioemu_{len(samples):03d}",
                "frame_index": frame,
                "pdb": path.read_text(encoding="utf-8", errors="replace"),
            }
        )
    return samples


def _topology_pdb(output_dir: Path) -> str:
    top = output_dir / "topology.cif"
    if not top.exists():
        return ""
    import mdtraj as md

    traj = md.load(str(top))
    for index, atom in enumerate(traj.topology.atoms):
        try:
            atom.serial = int(atom.serial)
        except (TypeError, ValueError):
            atom.serial = index + 1
    path = output_dir / "topology.pdb"
    traj[0].save_pdb(str(path))
    return path.read_text(encoding="utf-8", errors="replace")


@_LIMITER.guard
def _run_sample(payload: dict[str, Any], *, job_id: str = "manual") -> dict[str, Any]:
    sequence = _sequence_from_payload(payload)
    num_samples = max(1, int(payload.get("num_samples") or 1))
    max_return = max(1, int(payload.get("max_return_sample_pdbs") or payload.get("max_return_structures") or num_samples))
    min_return = max(0, int(payload.get("min_return_sample_pdbs") or 0))
    filter_samples = _as_bool(payload.get("filter_samples"), True)
    timeout_s = float(payload.get("timeout_s") or os.getenv("BIOEMU2_TIMEOUT_S", "21600"))

    chain_id = str(payload.get("chain_id") or "A").strip()[:1].upper() or "A"
    if not chain_id.isalnum():
        chain_id = "A"

    sampler = str(payload.get("sampler") or "edm").strip().lower()
    if sampler not in SAMPLERS:
        raise ValueError(f"'sampler' must be one of {SAMPLERS}, got {sampler!r}")

    physicality = str(payload.get("physicality_filter") or "high_quality").strip().lower()
    if physicality not in PHYSICALITY_MODES:
        raise ValueError(f"'physicality_filter' must be one of {PHYSICALITY_MODES}, got {physicality!r}")

    with tempfile.TemporaryDirectory(prefix="bioemu2_") as tmp_name:
        tmp = Path(tmp_name)
        output_dir = tmp / "out"
        system_yaml = _write_system_yaml(tmp, sequence, chain_id)

        cmd = [
            _cli(),
            "sample-equilibrium",
            "--system",
            str(system_yaml),
            "--out",
            str(output_dir),
            "--num-samples",
            str(num_samples),
            "--sampler",
            sampler,
            "--physicality-filter",
            physicality,
            "--checkpoint-cache-dir",
            str(_checkpoint_cache()),
        ]
        batch_size = payload.get("batch_size")
        if batch_size is not None:
            cmd.extend(["--batch-size", str(max(1, int(batch_size)))])
        base_seed = payload.get("base_seed")
        if base_seed is not None:
            cmd.extend(["--seed", str(int(base_seed))])
        num_steps = payload.get("num_steps")
        if num_steps is not None:
            cmd.extend(["--num-steps", str(max(1, int(num_steps)))])
        checkpoint = str(payload.get("checkpoint") or "").strip()
        if checkpoint:
            if not re.fullmatch(r"[A-Za-z0-9][\w.-]*(/[A-Za-z0-9][\w.-]*)?", checkpoint, re.ASCII):
                raise ValueError("checkpoint must be a model name, not a path")
            cmd.extend(["--checkpoint", checkpoint])

        env = dict(os.environ)
        env.update(allowed_env(payload.get("env")))
        # Only GPU 0 on this box; the other cards belong to other people.
        env.setdefault("CUDA_VISIBLE_DEVICES", os.getenv("BIOEMU2_CUDA_VISIBLE_DEVICES", "0"))
        # The checkpoint is already on disk.  Offline by default so a typo in
        # `checkpoint` fails loudly instead of quietly pulling 2 GB from the hub.
        env.setdefault("HF_HUB_OFFLINE", os.getenv("BIOEMU2_HF_HUB_OFFLINE", "1"))

        proc = JOBS.run_command(job_id, cmd, timeout_s=timeout_s, env=env)
        if proc.returncode != 0:
            raise RuntimeError(
                f"BioEmu2 failed exit={proc.returncode}: {' '.join(cmd)}\n"
                f"{(proc.stderr or proc.stdout or '')[-4000:]}"
            )

        keep = _physical_frames(output_dir) if filter_samples else None
        samples = _frames_to_pdbs(output_dir, max_return=max_return, keep=keep)
        topology_pdb = _topology_pdb(output_dir)

        if not samples and topology_pdb:
            raise RuntimeError(
                "BioEmu2 returned no physical frames. "
                "Raise num_samples, choose a steered sampler (edm_gd/edm_fk/edm_fkc), "
                "or set filter_samples=false to see what was generated."
            )
        if not samples:
            raise RuntimeError(f"BioEmu2 output held no frames in {output_dir}")
        if min_return > 0 and len(samples) < min_return:
            raise RuntimeError(
                f"BioEmu2 returned fewer sample_pdbs than required ({len(samples)} < {min_return}). "
                "Set filter_samples=false or raise num_samples."
            )

        # No "status" key here, deliberately.  JobManager.status_response spreads
        # this dict's keys over the envelope, so a "status" of our own would
        # overwrite the envelope's "COMPLETED" and every client would decide the
        # job had not finished.  Observed, not guessed: the first run came back
        # status "ok" and would have been rejected.
        return {
            "model": "bioemu2",
            "sample_pdbs": samples,
            "topology_pdb": topology_pdb,
            "num_samples": num_samples,
            "sequence": sequence,
            "model_name": "bioemu2",
            "stdout_tail": (proc.stdout or "")[-4000:],
            "stderr_tail": (proc.stderr or "")[-4000:],
            "summary": {
                "model": "bioemu2",
                "sampler": sampler,
                "physicality_filter": physicality,
                "filter_samples": filter_samples,
                "requested_num_samples": num_samples,
                "requested_sample_pdb_count": max_return,
                "min_required_sample_pdb_count": min_return,
                "returned_sample_pdb_count": len(samples),
                "physical_frame_count": (len(keep) if keep is not None else None),
                # Reported, not translated: v1's per-100-residue batch size is a
                # different quantity from v2's flat --batch-size.
                "ignored_batch_size_100": payload.get("batch_size_100"),
                "chain_id": chain_id,
                "cuda_visible_devices": env.get("CUDA_VISIBLE_DEVICES"),
                "topology_pdb_returned": bool(topology_pdb),
            },
        }


def _health_payload() -> dict[str, Any]:
    cli = Path(_cli())
    python = Path(_python())
    cache = _checkpoint_cache()
    snapshots = cache / "models--microsoft--bioemu2" / "snapshots"
    return {
        "ok": True,
        "ready": cli.exists() and python.exists(),
        "model": "bioemu2",
        "concurrency": _LIMITER.snapshot(),
        "cli": str(cli),
        "cli_exists": cli.exists(),
        "python": str(python),
        "python_exists": python.exists(),
        "checkpoint_cache": str(cache),
        "checkpoint_cached": snapshots.exists(),
        "cuda_visible_devices": os.getenv("BIOEMU2_CUDA_VISIBLE_DEVICES", "0"),
        "hf_hub_offline": os.getenv("BIOEMU2_HF_HUB_OFFLINE", "1"),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "BioEmu2Worker/1.0"

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?")[0] in {"/healthz", "/health", "/"}:
            _json_response(self, HTTPStatus.OK, _health_payload())
            return
        if self.path.split("?")[0] == "/status":
            job_id = job_id_from_query(self.path)
            if not job_id:
                _json_response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "id is required"})
                return
            _json_response(self, HTTPStatus.OK, JOBS.status_response(job_id))
            return
        _json_response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") not in {"/run", "/cancel"}:
            _json_response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(request, dict):
                raise ValueError("request JSON must be an object")
            if self.path.rstrip("/") == "/cancel":
                _json_response(self, HTTPStatus.OK, JOBS.cancel(job_id_from_request(request)))
                return
            payload = request.get("input", request)
            if not isinstance(payload, dict):
                raise ValueError("input must be an object")
            job_id = job_id_from_request(request)
            JOBS.submit(job_id, lambda: _run_sample(payload, job_id=job_id))
            _json_response(self, HTTPStatus.OK, {"id": job_id, "status": "PENDING"})
        except Exception as exc:  # noqa: BLE001
            _json_response(
                self,
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "status": "FAILED", "error": str(exc), "traceback": traceback.format_exc(limit=8)},
            )

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="BioEmu2 HTTP worker")
    parser.add_argument("--host", default=os.getenv("BIOEMU2_WORKER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("BIOEMU2_WORKER_PORT", "18117")))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"bioemu2 worker on {args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
