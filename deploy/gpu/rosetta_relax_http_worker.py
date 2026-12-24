#!/usr/bin/env python3
from __future__ import annotations

import argparse
import gzip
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
    from http_worker_inputs import file_stem, tool_args
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_inputs import file_stem, tool_args
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request


JOBS = JobManager()


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _relax_binary() -> Path | None:
    raw = os.getenv("ROSETTA_RELAX_BIN", "").strip()
    return Path(raw) if raw else None


def _database_path() -> Path | None:
    raw = os.getenv("ROSETTA_DATABASE", "").strip()
    return Path(raw) if raw else None


def _path_ok(path: Path | None, *, executable: bool = False) -> bool:
    if path is None or not path.exists():
        return False
    return os.access(path, os.X_OK) if executable else True


def _is_number_token(value: object) -> bool:
    try:
        float(value)
        return True
    except Exception:
        return False


def _parse_scorefile(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise RuntimeError(f"Rosetta scorefile missing: {path}")
    text = path.read_text(encoding="utf-8", errors="replace")
    header: list[str] | None = None
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("SCORE:"):
            continue
        parts = stripped.split()
        if len(parts) < 3:
            continue
        values = parts[1:]
        if "description" in values and not _is_number_token(values[0]):
            header = values
            continue
        if header is None or len(values) < len(header):
            continue
        row: dict[str, Any] = {}
        for key, raw in zip(header, values):
            row[key] = float(raw) if _is_number_token(raw) else raw
        rows.append(row)
    if not rows:
        raise RuntimeError(f"No Rosetta score rows found in {path}")
    return rows


def _best_score_row(rows: list[dict[str, Any]]) -> dict[str, Any]:
    best_row: dict[str, Any] | None = None
    best_score: float | None = None
    for row in rows:
        raw = row.get("total_score", row.get("score"))
        if not isinstance(raw, (int, float)):
            continue
        value = float(raw)
        if best_score is None or value < best_score:
            best_score = value
            best_row = row
    if best_row is None:
        raise RuntimeError("Rosetta scorefile did not contain a numeric total_score")
    return best_row


def _read_pdb_text(path: Path) -> str:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return handle.read()
    return path.read_text(encoding="utf-8", errors="replace")


def _health_payload() -> dict[str, Any]:
    relax = _relax_binary()
    db = _database_path()
    relax_ok = _path_ok(relax, executable=True)
    db_ok = _path_ok(db)
    return {
        "ok": True,
        "ready": bool(relax_ok and db_ok),
        "model": "rosetta_relax",
        "relax_binary": str(relax) if relax else None,
        "relax_binary_exists": relax_ok,
        "database_path": str(db) if db else None,
        "database_exists": db_ok,
    }


def _run_relax(payload: dict[str, Any], *, job_id: str = "manual") -> dict[str, Any]:
    health = _health_payload()
    if not health["ready"]:
        raise RuntimeError(f"Rosetta Relax is not ready: {health}")
    pdb_content = str(payload.get("pdb_content") or payload.get("input_pdb_content") or "")
    if not pdb_content.strip():
        raise ValueError("'pdb_content' is required")
    target_id = file_stem(payload.get("target_id"), default="input")
    nstruct = int(payload.get("nstruct") or 1)
    extra_flags = tool_args(payload.get("extra_flags"), field="extra_flags")
    timeout_s = int(payload.get("timeout_s") or os.getenv("ROSETTA_TIMEOUT_S", "3600"))

    with tempfile.TemporaryDirectory(prefix="rosetta-relax-") as tmp:
        root = Path(tmp)
        input_pdb = root / f"{target_id}.pdb"
        output_dir = root / "out"
        score_path = output_dir / "score.sc"
        output_dir.mkdir(parents=True, exist_ok=True)
        input_pdb.write_text(pdb_content, encoding="utf-8")

        args = [
            str(_relax_binary()),
            "-database",
            str(_database_path()),
            "-s",
            str(input_pdb),
            "-ignore_unrecognized_res",
            "-nstruct",
            str(nstruct),
            "-out:file:scorefile",
            str(score_path),
            "-out:path:all",
            str(output_dir),
        ]
        args.extend(extra_flags)
        proc = JOBS.run_command(job_id, args, cwd=root, timeout_s=timeout_s)
        if proc.returncode != 0:
            raise RuntimeError(f"Rosetta relax failed exit={proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")

        rows = _parse_scorefile(score_path)
        best = _best_score_row(rows)
        desc = str(best.get("description") or f"{target_id}_relaxed")
        best_pdb = output_dir / f"{desc}.pdb"
        if not best_pdb.exists():
            candidates = sorted(output_dir.glob("*.pdb")) + sorted(output_dir.glob("*.pdb.gz"))
            if not candidates:
                raise RuntimeError("Rosetta relax did not produce a PDB file")
            best_pdb = candidates[0]
        pdb_text = _read_pdb_text(best_pdb)
        total_score = float(best.get("total_score", best.get("score", 0.0)))
        ca_count = sum(1 for line in pdb_text.splitlines() if line.startswith("ATOM") and line[12:16].strip() == "CA")
        return {
            "relaxed_pdb_content": pdb_text,
            "total_score": total_score,
            "score_per_res": total_score / max(ca_count, 1),
            "description": best_pdb.stem,
            "scorefile": score_path.read_text(encoding="utf-8", errors="replace"),
            "stdout_tail": proc.stdout[-4000:],
            "stderr_tail": proc.stderr[-4000:],
        }


class RosettaRelaxHTTPWorkerHandler(BaseHTTPRequestHandler):
    server_version = "RosettaRelaxHTTPWorker/1.0"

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
            JOBS.submit(job_id, lambda: _run_relax(payload, job_id=job_id))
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
    parser.add_argument("--host", default=os.getenv("ROSETTA_WORKER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("ROSETTA_WORKER_PORT", "18102")))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), RosettaRelaxHTTPWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
