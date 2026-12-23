#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import traceback
from typing import Any

try:
    from http_worker_inputs import is_inside, simple_dir_name, tool_args
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_inputs import is_inside, simple_dir_name, tool_args
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request


JOBS = JobManager()
import zipfile

#: Options the worker sets itself.
_WORKER_OPTIONS = ("--config", "--out_dir", "--protein_ligand_csv")


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _image() -> str:
    return os.getenv("DIFFDOCK_IMAGE", "rbgcsail/diffdock:latest")


def _write_encoded_file(root: Path, item: dict[str, Any]) -> Path:
    name = Path(str(item.get("filename") or "input.dat")).name
    data_b64 = str(item.get("data_b64") or item.get("base64") or "")
    data = base64.b64decode(data_b64) if data_b64 else str(item.get("text") or "").encode("utf-8")
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _decode_encoded_text(item: dict[str, Any]) -> str:
    data_b64 = str(item.get("data_b64") or item.get("base64") or "")
    if data_b64:
        return base64.b64decode(data_b64).decode("utf-8", errors="replace")
    return str(item.get("text") or "")


def _rewrite_csv_paths(csv_text: str) -> str:
    return csv_text.replace("inputs/", "/work/inputs/").replace("data/", "/work/data/")


def _zip_dir_b64(root: Path) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            if path.is_file() and not path.is_symlink() and is_inside(path, root):
                zf.write(path, path.relative_to(root).as_posix())
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _health_payload() -> dict[str, Any]:
    docker = shutil.which(os.getenv("DOCKER_BIN", "docker"))
    return {
        "ok": True,
        "ready": bool(docker),
        "model": "diffdock",
        "docker": docker,
        "docker_exists": bool(docker),
        "image": _image(),
    }


def _prepare_inputs(work: Path, payload: dict[str, Any]) -> None:
    data_dir = work / "data"
    inputs_dir = work / "inputs"
    data_dir.mkdir(parents=True, exist_ok=True)
    inputs_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(work, 0o777)
    os.chmod(data_dir, 0o777)
    os.chmod(inputs_dir, 0o777)
    csv_item = payload.get("protein_ligand_csv")
    if isinstance(csv_item, dict):
        csv_text = _rewrite_csv_paths(_decode_encoded_text(csv_item))
        (data_dir / Path(str(csv_item.get("filename") or "input.csv")).name).write_text(csv_text, encoding="utf-8")
    for key in ("pdb_files", "sdf_files"):
        items = payload.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    _write_encoded_file(inputs_dir, item)


def _run_dock(payload: dict[str, Any], *, job_id: str = "manual") -> dict[str, Any]:
    health = _health_payload()
    if not health["ready"]:
        raise RuntimeError(f"DiffDock is not ready: {health}")
    timeout_s = int(payload.get("timeout_s") or os.getenv("DIFFDOCK_TIMEOUT_S", "21600"))
    out_dir_name = simple_dir_name(payload.get("out_dir"), field="out_dir", default="results")
    extra_args = tool_args(payload.get("extra_args"), field="extra_args", reserved=_WORKER_OPTIONS)
    with tempfile.TemporaryDirectory(prefix="diffdock-", ignore_cleanup_errors=True) as tmp_raw:
        work = Path(tmp_raw)
        _prepare_inputs(work, payload)
        data_csv = sorted((work / "data").glob("*.csv"))
        if not data_csv:
            raise ValueError("protein_ligand_csv is required")
        command = [
            "docker",
            "run",
            "--rm",
            "--gpus",
            "all",
            "-v",
            f"{work}:/work",
            "-w",
            "/home/appuser/DiffDock",
            _image(),
            "micromamba",
            "run",
            "-n",
            "diffdock",
            "python",
            "-m",
            "inference",
            "--config",
            "default_inference_args.yaml",
            "--protein_ligand_csv",
            f"/work/data/{data_csv[0].name}",
            "--out_dir",
            f"/work/{out_dir_name}",
        ]
        command.extend(extra_args)
        proc = JOBS.run_command(job_id, command, timeout_s=timeout_s)
        out_dir = work / out_dir_name
        returncode = int(proc.returncode)
        output: dict[str, Any] = {
            "returncode": returncode,
            "stdout": proc.stdout[-12000:],
            "stderr": proc.stderr[-12000:],
        }
        if out_dir.is_dir() and not out_dir.is_symlink() and is_inside(out_dir, work):
            output["out_dir_zip_b64"] = _zip_dir_b64(out_dir)
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{work}:/work",
                "--entrypoint",
                "bash",
                _image(),
                "-lc",
                "chmod -R a+rwX /work || true",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if returncode != 0:
            output.setdefault("error", f"DiffDock failed exit={returncode}")
        return output


class DiffDockHTTPWorkerHandler(BaseHTTPRequestHandler):
    server_version = "DiffDockHTTPWorker/1.0"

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
            JOBS.submit(job_id, lambda: _run_dock(payload, job_id=job_id))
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
    parser.add_argument("--host", default=os.getenv("DIFFDOCK_WORKER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("DIFFDOCK_WORKER_PORT", "18105")))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), DiffDockHTTPWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
