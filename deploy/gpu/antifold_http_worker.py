#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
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
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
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
    return os.getenv("ANTIFOLD_PYTHON", "/home/pipeline/models/venvs/antifold/bin/python")


def _model_path() -> Path:
    return Path(os.getenv("ANTIFOLD_MODEL_PATH", "/home/pipeline/models/antifold/model.pt")).expanduser()


def _internal_model_path() -> Path:
    """Where antifold.antiscripts.load_model() ACTUALLY looks for weights.

    Its --model_path CLI flag is a no-op for the non-ESM-IF1 path: load_model()
    always recomputes the checkpoint location as
    f"{package_root}/models/model.pt" (package_root being one level above the
    installed `antifold` package) and passes THAT to load_IF1_checkpoint,
    ignoring whatever path the caller asked for. If that file is missing it
    silently kicks off its own single-threaded urlretrieve download with no
    progress output, which looks exactly like a hang. Deployment keeps the
    real weights at _model_path() and symlinks them into this internal
    location instead of fighting the CLI flag.
    """
    # Deliberately not .resolve()d: bin/python is typically a symlink to the
    # system interpreter (venv --without-pip layout), which would resolve
    # straight past the venv into /usr and miss its site-packages entirely.
    antifold_pkg = Path(_python()).parent.parent / "lib"
    matches = sorted(antifold_pkg.glob("python3.*/site-packages/antifold/__init__.py"))
    if not matches:
        raise RuntimeError("could not locate the installed antifold package")
    package_root = matches[0].parent.parent
    return package_root / "models" / "model.pt"


def _required_token() -> str | None:
    return os.getenv("ANTIFOLD_WORKER_TOKEN", "").strip() or None


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "input")).strip("._")
    return cleaned or "input"


def _decode_pdb(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("pdb_base64"), str) and payload["pdb_base64"].strip():
        return base64.b64decode(payload["pdb_base64"]).decode("utf-8", errors="replace")
    text = payload.get("pdb_text") or payload.get("pdb_content")
    if isinstance(text, str) and text.strip():
        return text
    raise ValueError("'pdb_base64' or 'pdb_text' is required")


def _health_payload() -> dict[str, Any]:
    python = Path(_python())
    model = _model_path()
    try:
        internal_model = _internal_model_path()
        internal_ok = internal_model.exists() and internal_model.stat().st_size == model.stat().st_size
        internal_error = None
    except Exception as exc:  # noqa: BLE001
        internal_model = None
        internal_ok = False
        internal_error = str(exc)
    return {
        "ok": True,
        "ready": bool(python.exists() and model.exists() and internal_ok),
        "model": "antifold",
        "python": str(python),
        "python_exists": python.exists(),
        "model_path": str(model),
        "model_path_exists": model.exists(),
        "internal_model_path": str(internal_model) if internal_model else None,
        "internal_model_path_matches": internal_ok,
        "internal_model_path_error": internal_error,
    }


def _iter_fasta_records(text: str):
    header: str | None = None
    parts: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header is not None:
                yield header, "".join(parts)
            header = line[1:].strip()
            parts = []
            continue
        parts.append(line)
    if header is not None:
        yield header, "".join(parts)


def _parse_output_fasta(text: str) -> dict[str, Any]:
    records = list(_iter_fasta_records(text))
    if not records:
        raise RuntimeError("AntiFold output FASTA is empty")
    native_header, native_seq = records[0]
    samples: list[dict[str, Any]] = []
    for idx, (header, seq) in enumerate(records[1:], start=1):
        samples.append(
            {
                "name": f"sample_{idx}",
                "sample": idx,
                "header": header,
                # AntiFold joins heavy/light with "/"; use ":" to match this
                # codebase's multimer convention.
                "sequence": seq.replace("/", ":"),
            }
        )
    return {
        "native": {
            "name": "native",
            "header": native_header,
            "sequence": native_seq.replace("/", ":"),
        },
        "samples": samples,
        "raw_fasta": text,
    }


def _run_design(payload: dict[str, Any], *, job_id: str = "manual") -> dict[str, Any]:
    health = _health_payload()
    if not health["ready"]:
        raise RuntimeError(f"AntiFold is not ready: {health}")
    python = _python()
    pdb_name = _safe_name(str(payload.get("pdb_name") or "input"))
    pdb_text = _decode_pdb(payload)
    heavy_chain = str(payload.get("heavy_chain") or "H").strip() or "H"
    light_chain = str(payload.get("light_chain") or "L").strip() or None
    nanobody_chain = str(payload.get("nanobody_chain") or "").strip() or None
    antigen_chain = str(payload.get("antigen_chain") or "").strip() or None
    regions = str(payload.get("regions") or "CDR1 CDR2 CDR3H").strip()
    num_seq = int(payload.get("num_seq_per_target") or 8)
    sampling_temp = str(payload.get("sampling_temp") or "0.20")
    seed = int(payload.get("seed") or 42)
    esm_if1_mode = bool(payload.get("esm_if1_mode", False))
    custom_chain_mode = bool(payload.get("custom_chain_mode", False)) or bool(antigen_chain)
    timeout_s = float(payload.get("timeout_s") or os.getenv("ANTIFOLD_TIMEOUT_S", "1800"))

    with tempfile.TemporaryDirectory(prefix="antifold-") as tmp_raw:
        tmp = Path(tmp_raw)
        raw_path = tmp / f"{pdb_name}_raw.pdb"
        raw_path.write_text(pdb_text, encoding="utf-8")

        # The caller (gateway prep / MCP client) is responsible for IMGT
        # renumbering via ANARCII before this payload is built -- this worker
        # assumes pdb_text is already numbered, matching AntiFold's own
        # documented requirement.
        imgt_path = raw_path
        out_dir = tmp / "out"
        cmd = [
            python,
            "-m",
            "antifold.main",
            "--pdb_file",
            str(imgt_path),
            "--out_dir",
            str(out_dir),
            "--regions",
            regions,
            "--num_seq_per_target",
            str(num_seq),
            "--sampling_temp",
            sampling_temp,
            "--seed",
            str(seed),
        ]
        if heavy_chain and not nanobody_chain:
            cmd.extend(["--heavy_chain", heavy_chain])
        if light_chain and not nanobody_chain:
            cmd.extend(["--light_chain", light_chain])
        if nanobody_chain:
            cmd.extend(["--nanobody_chain", nanobody_chain])
        if antigen_chain:
            cmd.extend(["--antigen_chain", antigen_chain])
        if custom_chain_mode:
            cmd.append("--custom_chain_mode")
        if esm_if1_mode:
            cmd.append("--esm_if1_mode")

        env = os.environ.copy()
        env.setdefault("CUDA_VISIBLE_DEVICES", os.getenv("ANTIFOLD_CUDA_VISIBLE_DEVICES", "1"))

        proc = JOBS.run_command(job_id, cmd, timeout_s=timeout_s, env=env)
        if proc.returncode != 0:
            raise RuntimeError(
                f"AntiFold failed exit={proc.returncode}: {' '.join(cmd)}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        fasta_candidates = sorted(out_dir.glob(f"**/{Path(imgt_path).stem}*.fasta"))
        if not fasta_candidates:
            fasta_candidates = sorted(out_dir.glob("**/*.fasta"))
        if not fasta_candidates:
            raise RuntimeError(f"AntiFold did not produce a FASTA file. stdout:\n{proc.stdout}")
        output = _parse_output_fasta(fasta_candidates[0].read_text(encoding="utf-8", errors="replace"))
        csv_candidates = sorted(out_dir.glob(f"**/{Path(imgt_path).stem}*.csv")) or sorted(out_dir.glob("**/*.csv"))
        if csv_candidates:
            output["logits_csv"] = csv_candidates[0].read_text(encoding="utf-8", errors="replace")
        output["regions"] = regions
        output["imgt_numbered_pdb"] = imgt_path.read_text(encoding="utf-8", errors="replace")
        output["stdout_tail"] = proc.stdout[-4000:]
        output["stderr_tail"] = proc.stderr[-4000:]
        output["command"] = cmd
        return output


class AntiFoldWorkerHandler(BaseHTTPRequestHandler):
    server_version = "AntiFoldHTTPWorker/1.0"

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
                job_id = job_id_from_request(request)
                _json_response(self, HTTPStatus.OK, JOBS.cancel(job_id))
                return
            payload = request.get("input", request)
            if not isinstance(payload, dict):
                raise ValueError("input must be an object")
            job_id = job_id_from_request(request)
            JOBS.submit(job_id, lambda: _run_design(payload, job_id=job_id))
            _json_response(self, HTTPStatus.OK, {"id": job_id, "status": "PENDING"})
        except Exception as exc:
            _json_response(
                self,
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "status": "FAILED", "error": str(exc), "traceback": traceback.format_exc(limit=8)},
            )

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def _ensure_internal_model_symlink() -> None:
    """See _internal_model_path()'s docstring: without this, a fresh install
    silently kicks off antifold's own single-threaded urlretrieve download on
    the first real request (looks exactly like a hung job)."""
    try:
        internal = _internal_model_path()
        real = _model_path()
        if not real.exists() or internal.exists():
            return
        internal.parent.mkdir(parents=True, exist_ok=True)
        internal.symlink_to(real)
        print(f"linked {internal} -> {real}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"warning: could not set up internal model symlink: {exc}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("ANTIFOLD_WORKER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("ANTIFOLD_WORKER_PORT", "18111")))
    args = parser.parse_args()
    _ensure_internal_model_symlink()
    server = ThreadingHTTPServer((args.host, args.port), AntiFoldWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
