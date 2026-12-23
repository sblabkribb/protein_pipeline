#!/usr/bin/env python3
"""PLACER as an HTTP worker.

PLACER places a small molecule -- a ligand, a substrate, a reaction
intermediate -- in a protein and scores how well the site holds it. The number
to read is `prmsd`, the predicted RMS deviation of the ligand's atoms in
angstrom; the model's own documentation calls below 2.0 trustworthy.

    in : pdb_base64 | pdb_text, pdb_name, ligand, n_samples, rerank
    out: {"scores": [ ... one row per model, best first ... ],
          "scores_csv": ..., "models_pdb": ..., "best": { ... }}

The molecule must sit in a CHAIN OF ITS OWN. PLACER's PDB reader parses the
ligands into chains of their own and then refuses the file if one of those
names is already a protein chain ("One or more of ligand chains already exist
in parsed protein chains"), so a HETATM written in the protein's own chain
cannot be used. That is a property of the input, not of this worker, so the
error is passed through as the model words it.

The model itself is never downloaded here: --placer-dir and the Python of its
virtual environment are the installation that is already on this host.
"""
from __future__ import annotations

import argparse
import base64
import csv
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import tempfile
import traceback
from typing import Any

try:
    from http_worker_jobs import (
        worker_gpu_pool,
        ConcurrencyLimiter,
        JobManager,
        job_id_from_query,
        job_id_from_request,
    )
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_jobs import (
        worker_gpu_pool,
        ConcurrencyLimiter,
        JobManager,
        job_id_from_query,
        job_id_from_request,
    )


JOBS = JobManager()

#: Concurrent PLACER jobs. Measured at ~6GB each on this host's cards, so two
#: at a time stay well inside one slot budget. Tune with PLACER_MAX_CONCURRENCY.
_LIMITER = ConcurrencyLimiter(
    "PLACER",
    2,
    gpu_pool=worker_gpu_pool("PLACER"),
    gpu_cost=2,
)

NAME = "input"  # the structure is copied under this name, so the output names are known
RERANK = ("prmsd", "plddt", "plddt_pde")


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _python() -> str:
    return os.getenv("PLACER_PYTHON", "/data/pipeline/envs/placer/bin/python")


def _placer_dir() -> Path:
    return Path(os.getenv("PLACER_DIR", "/data/pipeline/software/PLACER")).expanduser()


def _required_token() -> str | None:
    return os.getenv("PLACER_WORKER_TOKEN", "").strip() or None


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "input")).strip("._")
    return cleaned or "input"


def _decode_pdb(payload: dict[str, Any]) -> str:
    raw = payload.get("pdb_base64")
    if isinstance(raw, str) and raw.strip():
        return base64.b64decode(raw).decode("utf-8", errors="replace")
    text = payload.get("pdb_text") or payload.get("pdb_content")
    if isinstance(text, str) and text.strip():
        return text
    raise ValueError("'pdb_base64' or 'pdb_text' is required")


def _parse_scores(csv_text: str) -> list[dict[str, Any]]:
    """The model's CSV -> one row per model, numbers as numbers.

    The rows come back in the order the model ranked them, best first by
    whatever `rerank` asked for, and that order is kept.
    """
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    parsed: list[dict[str, Any]] = []
    for row in rows:
        record: dict[str, Any] = {}
        for key, value in row.items():
            if key is None:
                continue
            text = (value or "").strip()
            try:
                record[key] = float(text) if text else None
            except ValueError:
                record[key] = text
        parsed.append(record)
    return parsed


def _health_payload() -> dict[str, Any]:
    python = Path(_python())
    placer_dir = _placer_dir()
    script = placer_dir / "run_PLACER.py"
    weights = placer_dir / "weights"
    return {
        "ok": True,
        "ready": bool(python.exists() and script.is_file() and weights.is_dir()),
        "model": "placer",
        "concurrency": _LIMITER.snapshot(),
        "python": str(python),
        "python_exists": python.exists(),
        "placer_dir": str(placer_dir),
        "run_placer_exists": script.is_file(),
        "weights_exists": weights.is_dir(),
        "cuda_visible_devices": os.getenv("CUDA_VISIBLE_DEVICES", ""),
    }


@_LIMITER.guard
def _run_placer(payload: dict[str, Any], *, job_id: str = "manual") -> dict[str, Any]:
    health = _health_payload()
    if not health["ready"]:
        raise RuntimeError(f"PLACER is not ready: {health}")

    placer_dir = _placer_dir()
    pdb_name = _safe_name(str(payload.get("pdb_name") or "input"))
    pdb_text = _decode_pdb(payload)

    n_samples = int(payload.get("n_samples") or 50)
    if n_samples < 1:
        raise ValueError("n_samples must be at least 1")
    rerank = str(payload.get("rerank") or "prmsd").strip()
    if rerank not in RERANK:
        raise ValueError("rerank must be one of " + ", ".join(RERANK))
    ligand = str(payload.get("ligand") or "").strip()
    if ligand and not re.fullmatch(r"[A-Za-z0-9]{1,3}(-[0-9A-Za-z]+)*", ligand):
        raise ValueError(
            "ligand must be a residue name such as LDP, or one with an index such as D-LDP-501"
        )
    include_models = bool(payload.get("include_models", True))
    timeout_s = float(payload.get("timeout_s") or os.getenv("PLACER_TIMEOUT_S", "7200"))

    with tempfile.TemporaryDirectory(prefix="placer-") as tmp_raw:
        tmp = Path(tmp_raw)
        out_dir = tmp / "out"
        out_dir.mkdir()
        # The model runs with its own folder as the working directory, so every
        # path it is handed has to be absolute.
        structure = tmp / f"{NAME}.pdb"
        structure.write_text(pdb_text, encoding="utf-8")

        cmd = [
            _python(),
            str(placer_dir / "run_PLACER.py"),
            "--ifile", str(structure),
            "--odir", str(out_dir),
            "--suffix", NAME,
            "-n", str(n_samples),
            "--rerank", rerank,
        ]
        if ligand:
            cmd.extend(["--predict_ligand", ligand])

        env = os.environ.copy()
        # Only card 0: the others belong to other people on this host.
        env.setdefault("CUDA_VISIBLE_DEVICES", os.getenv("PLACER_CUDA_VISIBLE_DEVICES", "0"))

        proc = JOBS.run_command(job_id, cmd, timeout_s=timeout_s, env=env, cwd=str(placer_dir))
        if proc.returncode != 0:
            raise RuntimeError(
                f"PLACER failed exit={proc.returncode}: {' '.join(cmd)}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )

        found = sorted(p.name for p in out_dir.iterdir())
        models = [n for n in found if n.endswith("_model.pdb")]
        scores = [n for n in found if n.endswith(".csv")]
        if len(models) != 1 or len(scores) != 1:
            raise RuntimeError(
                "PLACER did not write exactly one model file and one score file: "
                + ", ".join(found)
                + f"\nstdout:\n{proc.stdout}"
            )
        csv_text = (out_dir / scores[0]).read_text(encoding="utf-8", errors="replace")
        models_pdb = (out_dir / models[0]).read_text(encoding="utf-8", errors="replace")

    rows = _parse_scores(csv_text)
    if not rows:
        raise RuntimeError("PLACER's score file has no rows")

    output: dict[str, Any] = {
        "model": "placer",
        "pdb_name": pdb_name,
        "ligand": ligand,
        "n_samples": n_samples,
        "rerank": rerank,
        "scores": rows,
        "scores_csv": csv_text,
        # The rows come back ranked, so the first one is the model the chosen
        # `rerank` liked best.
        "best": rows[0],
        "model_count": len(rows),
        "stdout_tail": proc.stdout[-4000:],
        "stderr_tail": proc.stderr[-4000:],
        "command": cmd,
    }
    if include_models:
        output["models_pdb"] = models_pdb
    return output


class PlacerWorkerHandler(BaseHTTPRequestHandler):
    server_version = "PlacerHTTPWorker/1.0"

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
        if self.path.rstrip("/") not in {"/run", "/cancel"}:
            _json_response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        token = _required_token()
        if token and self.headers.get("Authorization") != f"Bearer {token}":
            _json_response(self, HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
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
            JOBS.submit(job_id, lambda: _run_placer(payload, job_id=job_id))
            _json_response(self, HTTPStatus.OK, {"id": job_id, "status": "PENDING"})
        except Exception as exc:
            _json_response(
                self,
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {
                    "ok": False,
                    "status": "FAILED",
                    "error": str(exc),
                    "traceback": traceback.format_exc(limit=8),
                },
            )

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("PLACER_WORKER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PLACER_WORKER_PORT", "18116")))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), PlacerWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
