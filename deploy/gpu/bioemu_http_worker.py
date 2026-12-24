#!/usr/bin/env python3
from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import traceback
from typing import Any

try:
    from http_worker_inputs import allowed_env, bioemu_config_text
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_inputs import allowed_env, bioemu_config_text
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request


JOBS = JobManager()


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _python() -> str:
    return os.getenv("BIOEMU_PYTHON", "/home/pipeline/models/venvs/bioemu/bin/python")


def _cache_root() -> Path:
    return Path(os.getenv("BIOEMU_CACHE_ROOT", "/home/pipeline/models/cache/bioemu")).expanduser()


def _sequence_from_payload(payload: dict[str, Any]) -> str:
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
    return "".join(ch for ch in raw if ch.isalpha()).upper()


def _write_config_text(tmp: Path, text: str | None, name: str) -> Path | None:
    if not text or not text.strip():
        return None
    path = tmp / name
    path.write_text(text, encoding="utf-8")
    return path


def _looks_like_denoiser_config(text: str | None) -> bool:
    raw = str(text or "").strip().lower()
    if not raw:
        return False
    return "_target_:" in raw or "fk_potentials:" in raw or "steering_config:" in raw


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return default


def _rewrite_pdb_chain_ids(pdb_text: str, chain_id: str | None) -> str:
    requested = str(chain_id or "").strip()
    if not requested:
        return pdb_text
    chain = requested[0]
    lines: list[str] = []
    for line in pdb_text.splitlines(keepends=True):
        if line.startswith(("ATOM  ", "HETATM", "TER")):
            newline = ""
            body = line
            if body.endswith("\r\n"):
                body, newline = body[:-2], "\r\n"
            elif body.endswith("\n"):
                body, newline = body[:-1], "\n"
            if len(body) < 22:
                body = body.ljust(22)
            body = f"{body[:21]}{chain}{body[22:]}"
            line = f"{body}{newline}"
        lines.append(line)
    return "".join(lines)


def _single_chain_from_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        parts = [
            item.strip()
            for item in value.replace(";", ",").split(",")
            if item.strip()
        ]
    elif isinstance(value, (list, tuple, set)):
        parts = [str(item).strip() for item in value if str(item).strip()]
    else:
        return None
    if len(parts) != 1:
        return None
    return parts[0][0]


def _requested_output_chain_id(payload: dict[str, Any]) -> str | None:
    for key in ("output_chain_id", "chain_id"):
        chain_id = _single_chain_from_value(payload.get(key))
        if chain_id:
            return chain_id
    for key in ("design_chains", "target_chains", "chains"):
        chain_id = _single_chain_from_value(payload.get(key))
        if chain_id:
            return chain_id
    return None


def _convert_xtc_to_pdbs(output_dir: Path, max_return: int) -> None:
    xtc = output_dir / "samples.xtc"
    top = output_dir / "topology.pdb"
    if not xtc.exists() or not top.exists():
        return
    import mdtraj as md

    traj = md.load(str(xtc), top=str(top))
    for idx in range(min(int(max_return), traj.n_frames)):
        out = output_dir / f"sample_{idx:03d}.pdb"
        if not out.exists():
            traj[idx].save_pdb(str(out))


def _collect_sample_pdbs(
    output_dir: Path,
    *,
    max_return: int,
    output_chain_id: str | None = None,
    allow_topology_fallback: bool = False,
) -> dict[str, Any]:
    topology_path = output_dir / "topology.pdb"
    sample_paths = sorted(output_dir.glob("sample_*.pdb"))[: int(max_return)]
    samples = [
        {
            "id": f"bioemu_{idx:03d}",
            "frame_index": idx,
            "pdb": _rewrite_pdb_chain_ids(
                path.read_text(encoding="utf-8", errors="replace"),
                output_chain_id,
            ),
        }
        for idx, path in enumerate(sample_paths)
    ]
    topology_pdb = _rewrite_pdb_chain_ids(
        topology_path.read_text(encoding="utf-8", errors="replace")
        if topology_path.exists()
        else "",
        output_chain_id,
    )
    unphysical_paths = sorted(output_dir.glob("*_unphysical.xtc"))
    if not samples and unphysical_paths:
        unphysical_names = ", ".join(path.name for path in unphysical_paths)
        raise RuntimeError(
            "BioEmu filtered all generated samples; no physical sample PDBs were returned. "
            f"Unphysical trajectory file(s): {unphysical_names}. "
            "Increase bioemu_num_samples, use physical steering, or set bioemu_filter_samples=false for debugging."
        )
    if not samples and allow_topology_fallback and topology_pdb:
        samples.append({"id": "bioemu_topology", "frame_index": None, "pdb": topology_pdb})
    if not samples:
        raise RuntimeError(f"BioEmu output missing sample PDBs in {output_dir}")
    return {"sample_pdbs": samples, "topology_pdb": topology_pdb}


def _health_payload() -> dict[str, Any]:
    python = Path(_python())
    cache = _cache_root()
    return {
        "ok": True,
        "ready": python.exists(),
        "model": "bioemu",
        "python": str(python),
        "python_exists": python.exists(),
        "cache_root": str(cache),
        "cache_root_exists": cache.exists(),
    }


def _run_sample(payload: dict[str, Any], *, job_id: str = "manual") -> dict[str, Any]:
    health = _health_payload()
    if not health["ready"]:
        raise RuntimeError(f"BioEmu is not ready: {health}")
    sequence = _sequence_from_payload(payload)
    num_samples = max(1, int(payload.get("num_samples") or 1))
    max_return = max(
        1,
        int(
            payload.get("max_return_sample_pdbs")
            or payload.get("max_return_structures")
            or num_samples
        ),
    )
    min_return = max(0, int(payload.get("min_return_sample_pdbs") or 0))
    batch_size_100 = payload.get("batch_size_100")
    # BioEmu computes effective batch_size = int(batch_size_100 * (100/L)**2).
    # That goes to 0 for sequences longer than ~316 aa with the default 10,
    # raising "range() arg 3 must not be zero" in bioemu.sample. Clamp here so
    # the effective batch_size is always >= 1.
    import math
    seq_len = len(sequence)
    min_bs100 = max(1, math.ceil((seq_len / 100.0) ** 2))
    if batch_size_100 is None or int(batch_size_100) < min_bs100:
        batch_size_100 = min_bs100
    model_name = str(payload.get("model_name") or "bioemu-v1.1")
    filter_samples = _as_bool(payload.get("filter_samples"), True)
    allow_topology_fallback = _as_bool(payload.get("allow_topology_fallback"), False)
    output_chain_id = _requested_output_chain_id(payload)
    base_seed = payload.get("base_seed")
    timeout_s = int(payload.get("timeout_s") or os.getenv("BIOEMU_TIMEOUT_S", "21600"))

    cache = _cache_root()
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "embeds").mkdir(parents=True, exist_ok=True)
    (cache / "so3").mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.setdefault("HF_HOME", str(cache / "huggingface"))
    env.setdefault("COLABFOLD_DIR", str(cache / "colabfold"))
    env.update(allowed_env(payload.get("env")))
    for key in ("steering_config_path", "denoiser_config_path"):
        if payload.get(key):
            raise ValueError(f"{key} is not accepted; send the config as text")
    steering_config_text = bioemu_config_text(
        payload.get("steering_config_text"), field="steering_config_text"
    )
    denoiser_config_text = bioemu_config_text(
        payload.get("denoiser_config_text"), field="denoiser_config_text"
    )

    with tempfile.TemporaryDirectory(prefix="bioemu-") as tmp_raw:
        tmp = Path(tmp_raw)
        output_dir = tmp / "out"
        steering_config = None
        denoiser_config = _write_config_text(tmp, denoiser_config_text, "denoiser.yaml")
        if (
            denoiser_config is None
            and _looks_like_denoiser_config(str(steering_config_text or ""))
        ):
            denoiser_config = _write_config_text(tmp, steering_config_text, "denoiser.yaml")
        else:
            steering_config = _write_config_text(tmp, steering_config_text, "steering.yaml")
        cmd = [_python(), "-m", "bioemu.sample", sequence, str(num_samples), str(output_dir)]
        if batch_size_100 is not None:
            cmd.extend(["--batch_size_100", str(int(batch_size_100))])
        cmd.extend(["--model_name", model_name])
        cmd.extend(["--filter_samples", "True" if filter_samples else "False"])
        cmd.extend(["--cache_embeds_dir", str(cache / "embeds")])
        cmd.extend(["--cache_so3_dir", str(cache / "so3")])
        if denoiser_config is not None:
            cmd.extend(["--denoiser_config", str(denoiser_config)])
        if base_seed is not None:
            cmd.extend(["--base_seed", str(int(base_seed))])
        if steering_config is not None:
            cmd.extend(["--steering_config", str(steering_config)])

        proc = JOBS.run_command(job_id, cmd, timeout_s=timeout_s, env=env)
        if proc.returncode != 0:
            raise RuntimeError(
                f"BioEmu failed exit={proc.returncode}: {' '.join(cmd)}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        _convert_xtc_to_pdbs(output_dir, max_return=max_return)
        output = _collect_sample_pdbs(
            output_dir,
            max_return=max_return,
            output_chain_id=output_chain_id,
            allow_topology_fallback=allow_topology_fallback,
        )
        sample_count = len(output.get("sample_pdbs") or [])
        output.update(
            {
                "sequence": sequence,
                "num_samples": num_samples,
                "model_name": model_name,
                "summary": {
                    "requested_num_samples": num_samples,
                    "filter_samples": filter_samples,
                    "requested_sample_pdb_count": max_return,
                    "min_required_sample_pdb_count": min_return,
                    "returned_sample_pdb_count": sample_count,
                    "topology_pdb_returned": bool(output.get("topology_pdb")),
                    "output_chain_id": output_chain_id,
                },
                "stdout_tail": proc.stdout[-4000:],
                "stderr_tail": proc.stderr[-4000:],
            }
        )
        if min_return > 0 and sample_count < min_return:
            output.update(
                {
                    "status": "error",
                    "message": (
                        "BioEmu returned fewer sample_pdbs than required "
                        f"({sample_count} < {min_return}). Set filter_samples=false "
                        "if you need an exact returned backbone count."
                    ),
                }
            )
        return output


class BioEmuHTTPWorkerHandler(BaseHTTPRequestHandler):
    server_version = "BioEmuHTTPWorker/1.0"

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
        try:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(request, dict):
                raise ValueError("request JSON must be an object")
            if self.path.rstrip("/") == "/cancel":
                job_id = job_id_from_request(request)
                _json_response(self, HTTPStatus.OK, JOBS.cancel(job_id))
                return
            payload = request.get("input", request)
            if not isinstance(payload, dict):
                raise ValueError("input must be an object")
            job_id = job_id_from_request(request)
            JOBS.submit(job_id, lambda: _run_sample(payload, job_id=job_id))
            _json_response(self, HTTPStatus.OK, {"id": job_id, "status": "PENDING"})
        except Exception as exc:
            _json_response(
                self,
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "status": "FAILED", "error": str(exc), "traceback": traceback.format_exc(limit=8)},
            )

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("BIOEMU_WORKER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("BIOEMU_WORKER_PORT", "18103")))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), BioEmuHTTPWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
