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
import shutil
import subprocess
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


def _root() -> Path:
    return Path(os.getenv("PROTEINMPNN_ROOT", "/home/pipeline/models/src/ProteinMPNN")).expanduser()


def _python() -> str:
    explicit = os.getenv("PROTEINMPNN_PYTHON", "").strip()
    return explicit or sys_executable_fallback()


def sys_executable_fallback() -> str:
    return shutil.which("python3") or "python3"


def _required_token() -> str | None:
    return os.getenv("PROTEINMPNN_WORKER_TOKEN", "").strip() or None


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


def _chains_arg(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return " ".join(part for part in re.split(r"[\s,]+", value.strip()) if part)
    if isinstance(value, list):
        return " ".join(str(item).strip() for item in value if str(item).strip())
    return str(value).strip()


def _fixed_positions_payload(pdb_name: str, fixed_positions: dict[str, list[int]] | None) -> dict[str, Any]:
    if not fixed_positions:
        return {}
    normalized: dict[str, list[int]] = {}
    for chain, positions in fixed_positions.items():
        normalized[str(chain)] = sorted({int(pos) for pos in positions})
    return {pdb_name: normalized}


def _write_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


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
        raise RuntimeError("ProteinMPNN output FASTA is empty")
    native_header, native_seq = records[0]
    samples: list[dict[str, Any]] = []
    for idx, (header, seq) in enumerate(records[1:], start=1):
        samples.append(
            {
                "name": f"sample_{idx}",
                "sample": idx,
                "header": header,
                "sequence": seq.replace("/", ""),
            }
        )
    return {
        "native": {
            "name": "native",
            "header": native_header,
            "sequence": native_seq.replace("/", ""),
        },
        "samples": samples,
        "raw_fasta": text,
    }


def _health_payload() -> dict[str, Any]:
    root = _root()
    python = _python()
    script = root / "protein_mpnn_run.py"
    vanilla = root / "vanilla_model_weights"
    soluble = root / "soluble_model_weights"
    return {
        "ok": True,
        "ready": bool(Path(python).exists() and script.exists() and vanilla.exists() and soluble.exists()),
        "model": "proteinmpnn",
        "python": python,
        "python_exists": Path(python).exists(),
        "root": str(root),
        "script_exists": script.exists(),
        "vanilla_weights_exists": vanilla.exists(),
        "soluble_weights_exists": soluble.exists(),
    }


def _run_design(payload: dict[str, Any], *, job_id: str = "manual") -> dict[str, Any]:
    health = _health_payload()
    if not health["ready"]:
        raise RuntimeError(f"ProteinMPNN is not ready: {health}")
    root = _root()
    python = _python()
    pdb_name = _safe_name(str(payload.get("pdb_name") or "input"))
    pdb_text = _decode_pdb(payload)
    num_seq = int(payload.get("num_seq_per_target") or 1)
    batch_size = int(payload.get("batch_size") or 1)
    sampling_temp = str(payload.get("sampling_temp") or "0.1")
    model_name = str(payload.get("model_name") or "v_48_020")
    if not re.fullmatch(r"[A-Za-z0-9_]+", model_name):
        raise ValueError("model_name must be the name of a bundled model")
    seed = int(payload.get("seed") or 0)
    backbone_noise = float(payload.get("backbone_noise") or 0.0)
    timeout_s = int(payload.get("timeout_s") or os.getenv("PROTEINMPNN_TIMEOUT_S", "21600"))

    with tempfile.TemporaryDirectory(prefix="proteinmpnn-") as tmp_raw:
        tmp = Path(tmp_raw)
        pdb_path = tmp / f"{pdb_name}.pdb"
        out_dir = tmp / "out"
        pdb_path.write_text(pdb_text, encoding="utf-8")

        cmd = [
            python,
            str(root / "protein_mpnn_run.py"),
            "--pdb_path",
            str(pdb_path),
            "--out_folder",
            str(out_dir),
            "--model_name",
            model_name,
            "--num_seq_per_target",
            str(num_seq),
            "--batch_size",
            str(batch_size),
            "--sampling_temp",
            sampling_temp,
            "--seed",
            str(seed),
            "--backbone_noise",
            str(backbone_noise),
            "--suppress_print",
            "1",
        ]
        if bool(payload.get("use_soluble_model", True)):
            cmd.append("--use_soluble_model")
        chains = _chains_arg(payload.get("pdb_path_chains"))
        if chains:
            cmd.extend(["--pdb_path_chains", chains])
        fixed_payload = _fixed_positions_payload(
            pdb_name,
            payload.get("fixed_positions") if isinstance(payload.get("fixed_positions"), dict) else None,
        )
        if fixed_payload:
            fixed_path = tmp / "fixed_positions.jsonl"
            _write_jsonl(fixed_path, fixed_payload)
            cmd.extend(["--fixed_positions_jsonl", str(fixed_path)])

        proc = JOBS.run_command(
            job_id,
            cmd,
            cwd=root,
            timeout_s=timeout_s,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"ProteinMPNN failed exit={proc.returncode}: {' '.join(cmd)}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        fasta_path = out_dir / "seqs" / f"{pdb_name}.fa"
        if not fasta_path.exists():
            candidates = sorted((out_dir / "seqs").glob("*.fa")) if (out_dir / "seqs").exists() else []
            if not candidates:
                raise RuntimeError(f"ProteinMPNN did not produce a FASTA file. stdout:\n{proc.stdout}")
            fasta_path = candidates[0]
        output = _parse_output_fasta(fasta_path.read_text(encoding="utf-8", errors="replace"))
        output["stdout_tail"] = proc.stdout[-4000:]
        output["stderr_tail"] = proc.stderr[-4000:]
        output["command"] = cmd
        return output


class ProteinMPNNWorkerHandler(BaseHTTPRequestHandler):
    server_version = "ProteinMPNNHTTPWorker/2.0"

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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("PROTEINMPNN_WORKER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PROTEINMPNN_WORKER_PORT", "18101")))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), ProteinMPNNWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
