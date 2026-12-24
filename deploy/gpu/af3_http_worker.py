#!/usr/bin/env python3
"""HTTP worker exposing AlphaFold 3 structure prediction.

Same RunPod-compatible protocol as the other workers in this directory:
``GET /healthz``, ``POST /run``, ``POST /cancel``.

AF3 runs inside the official ``alphafold3`` Docker image (built from
google-deepmind/alphafold3, ``docker build -t alphafold3 -f docker/Dockerfile .``).
This worker's job is just to translate a simple sequences-in JSON request into
AF3's native fold-input JSON, invoke ``docker run``, and translate AF3's output
directory back into the same shape the other fold workers return
(``ranked_0_pdb``/``ranked_0_cif``, ``pae_scores``, ``archive_base64``) so callers
do not need to special-case AF3.

This host's GPUs are 2x L40S 48GB, not the officially "extensively tested"
A100/H100 80GB. 48GB sits in the same bracket as the documented "A100 40GB"
case, so unified memory is enabled by default (XLA spills to host RAM instead
of OOMing) - see docs/performance.md in the AF3 repo. This trades some speed
for headroom; it can be turned off with AF3_UNIFIED_MEMORY=0 once real job
sizes show it is not needed.

Run:
    python af3_http_worker.py --host 0.0.0.0 --port 18110
"""

from __future__ import annotations

import argparse
import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import string
import sys
import tarfile
import tempfile
import traceback
from typing import Any

try:
    from http_worker_inputs import file_stem, without_file_paths
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request
except ModuleNotFoundError:  # pragma: no cover - depends on deployment layout
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_inputs import file_stem, without_file_paths
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request


JOBS = JobManager()

DOCKER_IMAGE = os.getenv("AF3_DOCKER_IMAGE", "alphafold3")
MODEL_DIR = Path(os.getenv("AF3_MODEL_DIR", "/home/pipeline/models/af3_weights"))
DB_DIR = Path(os.getenv("AF3_DB_DIR", "/home/pipeline/models/af3_databases"))
WORK_ROOT = Path(os.getenv("AF3_WORK_ROOT", "/home/pipeline/models/cache/af3"))
UNIFIED_MEMORY = os.getenv("AF3_UNIFIED_MEMORY", "1").strip().lower() not in {"0", "false", "no"}
MAX_TEMPLATE_DATE = os.getenv("AF3_MAX_TEMPLATE_DATE", "2021-09-30")


def _chain_id_stream():
    """A, B, ..., Z, AA, AB, ... - AF3 chain ids are plain strings, not just A-Z."""
    letters = string.ascii_uppercase
    length = 1
    while True:
        for combo in _combinations(letters, length):
            yield combo
        length += 1


def _combinations(letters: str, length: int):
    if length == 1:
        for ch in letters:
            yield ch
        return
    for prefix in _combinations(letters, length - 1):
        for ch in letters:
            yield prefix + ch


def _sequences_to_af3_entities(sequences: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each record's sequence may be ':'-joined chains, same convention the
    ColabFold worker uses for multimers. Every fragment becomes its own AF3
    protein entity with a freshly assigned chain id, in submission order."""
    chain_ids = _chain_id_stream()
    entities: list[dict[str, Any]] = []
    for record in sequences:
        entity_type = str(record.get("entity_type") or "protein").strip().lower()
        raw = str(record.get("sequence") or "").strip()
        if not raw:
            raise ValueError(f"sequence {record.get('id')!r} is empty")
        fragments = [frag.strip().upper() for frag in raw.split(":") if frag.strip()]
        if not fragments:
            raise ValueError(f"sequence {record.get('id')!r} is empty")
        for fragment in fragments:
            cid = next(chain_ids)
            entities.append(
                {
                    entity_type: {
                        "id": cid,
                        "sequence": fragment,
                        "description": str(record.get("id") or cid),
                    }
                }
            )
    return entities


def _build_af3_input(payload: dict[str, Any]) -> dict[str, Any]:
    if isinstance(payload.get("af3_json"), dict):
        # Full control for callers that need ligands, bonds, modifications,
        # etc. - passed straight through to AF3.
        without_file_paths(payload["af3_json"], field="af3_json")
        return payload["af3_json"]

    raw_sequences = payload.get("sequences")
    if not isinstance(raw_sequences, list) or not raw_sequences:
        # Same flat convention as the other folding workers (ColabFold/ESMFold):
        # a single ':'-joined string for one record, rather than a list of
        # {id, sequence} objects. Support both so the portal's shared
        # sequence.build_folding_input() adapter needs no AF3-specific case.
        flat = str(payload.get("sequence") or "").strip()
        if not flat:
            raise ValueError(
                "'sequence' (string), 'sequences' (list of {id, sequence}), "
                "or 'af3_json' is required"
            )
        raw_sequences = [{"id": "query", "sequence": flat}]
    entities = _sequences_to_af3_entities(raw_sequences)
    seed = payload.get("seed")
    seeds = payload.get("model_seeds")
    if not isinstance(seeds, list) or not seeds:
        seeds = [int(seed)] if seed is not None else [1]
    name = str(payload.get("name") or "af3_job").strip() or "af3_job"
    return {
        "name": name,
        "sequences": entities,
        "modelSeeds": [int(s) for s in seeds],
        "dialect": "alphafold3",
        "version": 3,
    }


def _sanitized_job_name(name: str) -> str:
    # AF3 sanitizes the job name for its output directory the same way; keep
    # this in sync so we know where to look for results afterward.
    return "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in name)


def _docker_gpu_flags() -> list[str]:
    device = os.getenv("AF3_CUDA_VISIBLE_DEVICES", "").strip()
    if device:
        return ["--gpus", f'"device={device}"']
    return ["--gpus", "all"]


def _run_af3(payload: dict[str, Any], *, job_id: str) -> dict[str, Any]:
    if not MODEL_DIR.exists() or not any(MODEL_DIR.iterdir()):
        raise RuntimeError(f"AF3 model parameters not found under {MODEL_DIR}")
    if not DB_DIR.exists() or not any(DB_DIR.iterdir()):
        raise RuntimeError(f"AF3 genetic databases not found under {DB_DIR}")

    af3_input = _build_af3_input(payload)
    job_name = str(af3_input.get("name") or "af3_job")
    sanitized = _sanitized_job_name(job_name)
    timeout_s = int(payload.get("timeout_s") or os.getenv("AF3_TIMEOUT_S", "21600"))

    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"af3-{file_stem(job_id, default='job')}-", dir=str(WORK_ROOT)) as tmp_raw:
        tmp = Path(tmp_raw)
        input_dir = tmp / "input"
        output_dir = tmp / "output"
        input_dir.mkdir()
        output_dir.mkdir()
        (input_dir / "fold_input.json").write_text(json.dumps(af3_input, indent=2), encoding="utf-8")

        cmd = [
            "docker",
            "run",
            "--rm",
            # Without this the container runs as root, so AF3's output files
            # land root-owned on the host - the pipeline user that launched
            # this worker can then read them but not delete them, and the
            # TemporaryDirectory cleanup on the way out fails with EPERM.
            "--user", f"{os.getuid()}:{os.getgid()}",
            *_docker_gpu_flags(),
            "-v",
            f"{input_dir}:/work/af_input",
            "-v",
            f"{output_dir}:/work/af_output",
            "-v",
            f"{MODEL_DIR}:/work/models",
            "-v",
            f"{DB_DIR}:/work/public_databases",
            # --user above has no matching /etc/passwd entry in the image, so
            # $HOME would otherwise be unset/unwritable and JAX's compilation
            # cache and similar tools that need a writable home dir would fail.
            "-e", "HOME=/tmp",
        ]
        if UNIFIED_MEMORY:
            cmd += [
                "-e", "XLA_PYTHON_CLIENT_PREALLOCATE=false",
                "-e", "TF_FORCE_UNIFIED_MEMORY=true",
                "-e", "XLA_CLIENT_MEM_FRACTION=3.2",
            ]
        cmd += [
            DOCKER_IMAGE,
            "python",
            "run_alphafold.py",
            "--json_path=/work/af_input/fold_input.json",
            "--model_dir=/work/models",
            "--db_dir=/work/public_databases",
            "--output_dir=/work/af_output",
            f"--max_template_date={MAX_TEMPLATE_DATE}",
        ]
        if payload.get("num_recycles") is not None:
            cmd.append(f"--num_recycles={int(payload['num_recycles'])}")
        if payload.get("num_diffusion_samples") is not None:
            cmd.append(f"--num_diffusion_samples={int(payload['num_diffusion_samples'])}")

        proc = JOBS.run_command(job_id, cmd, timeout_s=timeout_s)
        if proc.returncode != 0:
            raise RuntimeError(
                f"AF3 failed exit={proc.returncode}: {' '.join(cmd)}\n"
                f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
            )

        job_dir = output_dir / sanitized
        if not job_dir.exists():
            candidates = [p for p in output_dir.iterdir() if p.is_dir()]
            job_dir = candidates[0] if len(candidates) == 1 else output_dir

        model_cif = _pick(job_dir, f"{sanitized}_model.cif", "*_model.cif")
        confidences = _pick(job_dir, f"{sanitized}_confidences.json", "*_confidences.json")
        summary = _pick(job_dir, f"{sanitized}_summary_confidences.json", "*_summary_confidences.json")

        confidences_data = _read_json(confidences)
        summary_data = _read_json(summary)

        pae_scores: dict[str, Any] = {}
        if isinstance(confidences_data, dict):
            pae_scores["pae"] = confidences_data.get("pae")
            pae_scores["atom_plddts"] = confidences_data.get("atom_plddts")
            pae_scores["token_chain_ids"] = confidences_data.get("token_chain_ids")
        if isinstance(summary_data, dict):
            pae_scores["ptm"] = summary_data.get("ptm")
            pae_scores["iptm"] = summary_data.get("iptm")
            pae_scores["chain_pair_iptm"] = summary_data.get("chain_pair_iptm")
            pae_scores["chain_pair_pae_min"] = summary_data.get("chain_pair_pae_min")
            pae_scores["chain_ptm"] = summary_data.get("chain_ptm")
            pae_scores["chain_iptm"] = summary_data.get("chain_iptm")
            pae_scores["chain_ids"] = summary_data.get("chain_ids")
            pae_scores["ranking_score"] = summary_data.get("ranking_score")
            pae_scores["has_clash"] = summary_data.get("has_clash")

        atom_plddts = pae_scores.get("atom_plddts")
        best_plddt = (
            sum(atom_plddts) / len(atom_plddts)
            if isinstance(atom_plddts, list) and atom_plddts
            else None
        )

        model_cif_text = model_cif.read_text(encoding="utf-8") if model_cif else None
        archive = _archive_base64(job_dir)
        return {
            "ranked_0_cif": model_cif_text,
            "pae_scores": pae_scores,
            "best_plddt": best_plddt,
            "best_model": job_name,
            "ranking_debug": {"order": [job_name], "plddts": {job_name: best_plddt}},
            "archive_base64": archive,
            "archives": [{"name": "af3_results.tar.gz", "base64": archive}],
            "files": [
                str(p.relative_to(job_dir)) for p in sorted(job_dir.rglob("*")) if p.is_file()
            ] if job_dir.exists() else [],
            "stdout_tail": proc.stdout[-4000:],
            "stderr_tail": proc.stderr[-4000:],
        }


def _pick(root: Path, exact: str, pattern: str) -> Path | None:
    if not root.exists():
        return None
    direct = root / exact
    if direct.exists():
        return direct
    matches = sorted(root.glob(pattern))
    return matches[0] if matches else None


def _read_json(path: Path | None) -> Any:
    if path is None or not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _archive_base64(job_dir: Path) -> str:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if job_dir.exists():
            for path in sorted(job_dir.rglob("*")):
                if path.is_file():
                    tar.add(path, arcname=path.relative_to(job_dir).as_posix())
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _docker_image_ready() -> bool:
    import subprocess

    try:
        out = subprocess.run(
            ["docker", "images", "-q", DOCKER_IMAGE],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return bool(out.stdout.strip())
    except Exception:
        return False


def _health_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "model": "alphafold3",
        "docker_image": DOCKER_IMAGE,
        "docker_image_ready": _docker_image_ready(),
        "model_dir": str(MODEL_DIR),
        "model_dir_ready": MODEL_DIR.exists() and any(MODEL_DIR.iterdir()) if MODEL_DIR.exists() else False,
        "db_dir": str(DB_DIR),
        "db_dir_ready": DB_DIR.exists() and any(DB_DIR.iterdir()) if DB_DIR.exists() else False,
        "unified_memory": UNIFIED_MEMORY,
        "ready": (
            _docker_image_ready()
            and MODEL_DIR.exists()
            and DB_DIR.exists()
        ),
    }


class AF3HTTPWorkerHandler(BaseHTTPRequestHandler):
    server_version = "AF3HTTPWorker/1.0"

    def do_GET(self) -> None:
        route = self.path.split("?", 1)[0].rstrip("/")
        if route == "/healthz":
            _json_response(self, HTTPStatus.OK, _health_payload())
            return
        if route == "/status":
            job_id = job_id_from_query(self.path)
            if not job_id:
                _json_response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing id"})
                return
            _json_response(self, HTTPStatus.OK, JOBS.status_response(job_id))
            return
        _json_response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        route = self.path.rstrip("/")
        if route not in {"/run", "/cancel"}:
            _json_response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(request, dict):
                raise ValueError("request JSON must be an object")
            job_id = job_id_from_request(request)
            if route == "/cancel":
                _json_response(self, HTTPStatus.OK, JOBS.cancel(job_id))
                return
            payload = request.get("input", request)
            if not isinstance(payload, dict):
                raise ValueError("input must be an object")
            # Submitted in the background: the actual AF3 run (genetic-database
            # search + diffusion) routinely takes tens of minutes, long enough
            # for network intermediaries to silently drop an idle HTTP
            # connection before a synchronous response could ever be sent
            # (observed: worker finished, but the client's connection was
            # already gone -- BrokenPipeError/Connection timed out). The
            # client now polls GET /status instead of holding one connection
            # open for the whole run.
            JOBS.submit(job_id, lambda: _run_af3(payload, job_id=job_id))
            _json_response(self, HTTPStatus.OK, {"id": job_id, "status": "PENDING"})
        except ValueError as exc:
            _json_response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except Exception as exc:
            print(f"[ERROR] /run failed: {exc}\n{traceback.format_exc()}", flush=True)
            _json_response(
                self,
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "status": "FAILED", "error": str(exc), "traceback": traceback.format_exc(limit=8)},
            )

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="AlphaFold 3 worker")
    parser.add_argument("--host", default=os.getenv("AF3_WORKER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("AF3_WORKER_PORT", "18110")))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), AF3HTTPWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
