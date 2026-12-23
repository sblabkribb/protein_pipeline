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
import subprocess
import tarfile
import tempfile
import traceback
from typing import Any

try:
    from http_worker_inputs import tool_args
    from http_worker_jobs import JobManager, job_id_from_request
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_inputs import tool_args
    from http_worker_jobs import JobManager, job_id_from_request


JOBS = JobManager()


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _completed_response(job_id: str, output: dict[str, Any]) -> dict[str, Any]:
    response: dict[str, Any] = {"id": job_id, "status": "COMPLETED", "output": output}
    for key in ("best_plddt", "best_model", "ranked_0_pdb", "ranking_debug"):
        if key in output:
            response[key] = output[key]
    return response


def _colabfold_batch() -> str:
    return os.getenv(
        "COLABFOLD_BATCH",
        "/home/pipeline/models/src/localcolabfold/.pixi/envs/default/bin/colabfold_batch",
    )


def _cache_root() -> Path:
    return Path(os.getenv("COLABFOLD_CACHE_ROOT", "/home/pipeline/models/cache/colabfold")).expanduser()


def _sequence_records(payload: dict[str, Any]) -> list[tuple[str, str]]:
    raw_records = payload.get("sequences")
    if isinstance(raw_records, list) and raw_records:
        out: list[tuple[str, str]] = []
        for idx, item in enumerate(raw_records):
            if not isinstance(item, dict):
                continue
            seq_id = str(item.get("id") or f"seq_{idx+1}")
            seq = "".join(ch for ch in str(item.get("sequence") or "") if ch.isalpha() or ch == ":").upper()
            if seq:
                out.append((seq_id, seq))
        if out:
            return out
    sequence = str(payload.get("sequence") or "").strip()
    if sequence.startswith(">"):
        header = "query"
        parts: list[str] = []
        for line in sequence.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(">"):
                header = stripped[1:].split()[0] or "query"
                continue
            parts.append(stripped)
        sequence = "".join(parts)
        return [(header, sequence)]
    sequence = "".join(ch for ch in sequence if ch.isalpha() or ch == ":").upper()
    if not sequence:
        raise ValueError("'sequence' or 'sequences' is required")
    return [("query", sequence)]


def _write_fasta(path: Path, records: list[tuple[str, str]]) -> None:
    path.write_text("".join(f">{seq_id}\n{seq}\n" for seq_id, seq in records), encoding="utf-8")


def _pick_first(root: Path, patterns: list[str]) -> Path | None:
    for pattern in patterns:
        matches = sorted(root.glob(pattern))
        if matches:
            return matches[0]
    return None


def _mean_numeric(values: Any) -> float | None:
    if not isinstance(values, list):
        return None
    nums = [float(v) for v in values if isinstance(v, (int, float))]
    if not nums:
        return None
    return sum(nums) / len(nums)


def _ranking_debug_from_scores(score_path: Path) -> bytes | None:
    try:
        data = json.loads(score_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    mean_plddt = _mean_numeric(data.get("plddt") or data.get("plddts"))
    if mean_plddt is None:
        return None
    ranking = {"order": ["model_1"], "plddts": {"model_1": mean_plddt}}
    return json.dumps(ranking, separators=(",", ":")).encode("utf-8")


def _ranking_debug_dict_from_scores(score_path: Path) -> dict[str, Any] | None:
    raw = _ranking_debug_from_scores(score_path)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes) -> None:
    info = tarfile.TarInfo(arcname)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def _model_type_from_payload(payload: dict[str, Any]) -> str | None:
    raw = payload.get("model_type") or payload.get("model_preset")
    if raw is None:
        return None
    value = str(raw).strip()
    if not value:
        return None
    aliases = {
        "monomer": "alphafold2_ptm",
        "monomer_ptm": "alphafold2_ptm",
        "ptm": "alphafold2_ptm",
        "multimer": "alphafold2_multimer_v3",
        "multimer_v3": "alphafold2_multimer_v3",
    }
    return aliases.get(value.lower(), value)


def _extra_flags_from_payload(payload: dict[str, Any]) -> list[str]:
    raw = payload.get("extra_flags") or payload.get("alphafold_extra_flags") or ""
    return tool_args(raw, field="extra_flags")


def _archive_base64(results: Path) -> str:
    ranking = _pick_first(results, ["*ranking_debug.json", "ranking_debug.json"])
    score = _pick_first(results, ["*scores_rank_001*.json", "*scores_rank*.json"])
    pdb = _pick_first(results, ["*rank_001*.pdb", "*ranked_0*.pdb", "*.pdb"])
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path in sorted(results.rglob("*")):
            if path.is_file():
                tar.add(path, arcname=path.relative_to(results).as_posix())
        if ranking is not None:
            tar.add(ranking, arcname="ranking_debug.json")
        elif score is not None:
            ranking_bytes = _ranking_debug_from_scores(score)
            if ranking_bytes is not None:
                _add_bytes(tar, "ranking_debug.json", ranking_bytes)
        if pdb is not None:
            tar.add(pdb, arcname="ranked_0.pdb")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _best_plddt_from_ranking_debug(ranking: dict[str, Any]) -> tuple[str | None, float | None]:
    plddts = ranking.get("plddts")
    if isinstance(plddts, dict) and plddts:
        order = ranking.get("order")
        if isinstance(order, list) and order:
            first = order[0]
            if isinstance(first, str) and isinstance(plddts.get(first), (int, float)):
                return first, float(plddts[first])
        best_model = None
        best_score = float("-inf")
        for key, value in plddts.items():
            if not isinstance(key, str) or not isinstance(value, (int, float)):
                continue
            score = float(value)
            if score > best_score:
                best_model = key
                best_score = score
        if best_model is not None:
            return best_model, best_score
    for key in ("mean_plddt", "plddt", "avg_plddt"):
        value = ranking.get(key)
        if isinstance(value, (int, float)):
            return None, float(value)
    return None, None


def _direct_metrics(results: Path) -> dict[str, Any]:
    ranking_path = _pick_first(results, ["*ranking_debug.json", "ranking_debug.json"])
    score_path = _pick_first(results, ["*scores_rank_001*.json", "*scores_rank*.json"])
    pdb_path = _pick_first(results, ["*rank_001*.pdb", "*ranked_0*.pdb", "*.pdb"])

    ranking: dict[str, Any] | None = None
    if ranking_path is not None:
        try:
            loaded = json.loads(ranking_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                ranking = loaded
        except Exception:
            ranking = None
    if ranking is None and score_path is not None:
        ranking = _ranking_debug_dict_from_scores(score_path)

    best_model = None
    best_plddt = None
    if ranking is not None:
        best_model, best_plddt = _best_plddt_from_ranking_debug(ranking)

    ranked_0_pdb = None
    if pdb_path is not None:
        ranked_0_pdb = pdb_path.read_text(encoding="utf-8", errors="replace")

    return {
        "best_model": best_model,
        "best_plddt": best_plddt,
        "ranking_debug": ranking or {},
        "ranked_0_pdb": ranked_0_pdb,
    }


def _archive_names(archive_base64: str) -> list[str]:
    raw = base64.b64decode(archive_base64)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        return tar.getnames()


def _health_payload() -> dict[str, Any]:
    binary = Path(_colabfold_batch())
    cache = _cache_root()
    return {
        "ok": True,
        "ready": binary.exists(),
        "model": "colabfold",
        "colabfold_batch": str(binary),
        "colabfold_batch_exists": binary.exists(),
        "cache_root": str(cache),
        "cache_root_exists": cache.exists(),
    }


def _run_predict(payload: dict[str, Any], *, job_id: str = "manual") -> dict[str, Any]:
    health = _health_payload()
    if not health["ready"]:
        raise RuntimeError(f"ColabFold is not ready: {health}")
    records = _sequence_records(payload)
    timeout_s = int(payload.get("timeout_s") or os.getenv("COLABFOLD_TIMEOUT_S", "21600"))
    cache = _cache_root()
    cache.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.setdefault("XDG_CACHE_HOME", str(cache / "xdg"))
    env.setdefault("COLABFOLD_DIR", str(cache))

    with tempfile.TemporaryDirectory(prefix="colabfold-") as tmp_raw:
        tmp = Path(tmp_raw)
        fasta = tmp / "input.fasta"
        results = tmp / "results"
        _write_fasta(fasta, records)
        cmd = [_colabfold_batch(), str(fasta), str(results), "--overwrite-existing-results"]
        if payload.get("msa_mode"):
            cmd.extend(["--msa-mode", str(payload["msa_mode"])])
        model_type = _model_type_from_payload(payload)
        if model_type:
            cmd.extend(["--model-type", model_type])
        if payload.get("num_recycle") is not None:
            cmd.extend(["--num-recycle", str(int(payload["num_recycle"]))])
        if payload.get("num_models") is not None:
            cmd.extend(["--num-models", str(int(payload["num_models"]))])
        if payload.get("random_seed") is not None:
            cmd.extend(["--random-seed", str(int(payload["random_seed"]))])
        cmd.extend(_extra_flags_from_payload(payload))
        proc = JOBS.run_command(job_id, cmd, timeout_s=timeout_s, env=env)
        if proc.returncode != 0:
            raise RuntimeError(
                f"ColabFold failed exit={proc.returncode}: {' '.join(cmd)}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        archive = _archive_base64(results)
        direct_metrics = _direct_metrics(results)
        return {
            "archive_base64": archive,
            "archives": [{"name": "colabfold_results.tar.gz", "base64": archive}],
            **direct_metrics,
            "files": [str(path.relative_to(results)) for path in sorted(results.rglob("*")) if path.is_file()],
            "stdout_tail": proc.stdout[-4000:],
            "stderr_tail": proc.stderr[-4000:],
        }


class ColabFoldHTTPWorkerHandler(BaseHTTPRequestHandler):
    server_version = "ColabFoldHTTPWorker/1.0"

    def do_GET(self) -> None:
        if self.path.rstrip("/") != "/healthz":
            _json_response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        _json_response(self, HTTPStatus.OK, _health_payload())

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
            _json_response(self, HTTPStatus.OK, _completed_response(job_id, _run_predict(payload, job_id=job_id)))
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("COLABFOLD_WORKER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("COLABFOLD_WORKER_PORT", "18161")))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), ColabFoldHTTPWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
