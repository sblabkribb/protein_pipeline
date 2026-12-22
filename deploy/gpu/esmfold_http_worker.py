#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import gc
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import tarfile
import threading
import time
import traceback
from typing import Any

try:
    from http_worker_jobs import JobManager, job_id_from_request, terminate_current_process_later
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_jobs import JobManager, job_id_from_request, terminate_current_process_later


JOBS = JobManager()


_MODEL: Any | None = None
_TOKENIZER: Any | None = None
_DEVICE: str | None = None

# Idle eviction: free GPU weights when no request for ESMFOLD_IDLE_TIMEOUT seconds.
# 0 (or negative) disables eviction and keeps the legacy always-resident behavior.
_MODEL_LOCK = threading.RLock()
_INFLIGHT = 0
_LAST_USED = 0.0


def _idle_timeout() -> float:
    try:
        return float(os.getenv("ESMFOLD_IDLE_TIMEOUT", "600"))
    except ValueError:
        return 600.0


def _free_model() -> None:
    """Drop the cached model and release its GPU memory. Caller must hold _MODEL_LOCK."""
    global _MODEL, _TOKENIZER
    if _MODEL is None:
        return
    _MODEL = None
    _TOKENIZER = None
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
    print("[esmfold] model evicted after idle timeout, GPU memory released", flush=True)


def _idle_reaper() -> None:
    timeout = _idle_timeout()
    if timeout <= 0:
        return
    interval = min(60.0, max(5.0, timeout / 4.0))
    while True:
        time.sleep(interval)
        with _MODEL_LOCK:
            if (
                _MODEL is not None
                and _INFLIGHT == 0
                and (time.monotonic() - _LAST_USED) >= timeout
            ):
                _free_model()


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _cache_root() -> Path:
    return Path(os.getenv("ESMFOLD_CACHE_ROOT", "/home/pipeline/models/cache/esmfold")).expanduser()


def _model_name() -> str:
    return os.getenv("ESMFOLD_MODEL_NAME", "facebook/esmfold_v1").strip() or "facebook/esmfold_v1"


def _sequence_records(payload: dict[str, Any]) -> list[tuple[str, str]]:
    raw_records = payload.get("sequences")
    if isinstance(raw_records, list) and raw_records:
        out: list[tuple[str, str]] = []
        for idx, item in enumerate(raw_records):
            if not isinstance(item, dict):
                continue
            seq_id = _safe_name(str(item.get("id") or f"seq_{idx+1}"))
            seq = _clean_sequence(str(item.get("sequence") or ""))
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
                header = _safe_name(stripped[1:].split()[0] or "query")
                continue
            parts.append(stripped)
        seq = _clean_sequence("".join(parts))
        if seq:
            return [(header, seq)]

    seq = _clean_sequence(sequence)
    if not seq:
        raise ValueError("'sequence' or 'sequences' is required")
    return [("query", seq)]


def _clean_sequence(value: str) -> str:
    return "".join(ch for ch in str(value or "") if ch.isalpha() or ch == ":").upper()


def _safe_name(value: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in {"_", "-", "."} else "_" for ch in str(value or "").strip())
    return safe or "query"


def _settings_from_payload(payload: dict[str, Any]) -> dict[str, int | None]:
    num_recycles = payload.get("num_recycles", payload.get("num_recycle"))
    chunk_size = payload.get("chunk_size")
    raw_flags = str(payload.get("extra_flags") or payload.get("alphafold_extra_flags") or "").strip()
    if raw_flags:
        tokens = shlex.split(raw_flags)
        idx = 0
        while idx < len(tokens):
            token = tokens[idx]
            value: str | None = None
            if "=" in token:
                token, value = token.split("=", 1)
            elif idx + 1 < len(tokens):
                value = tokens[idx + 1]
            if token in {"--num-recycles", "--num-recycle"} and value is not None:
                num_recycles = value
                if "=" not in tokens[idx]:
                    idx += 1
            elif token == "--chunk-size" and value is not None:
                chunk_size = value
                if "=" not in tokens[idx]:
                    idx += 1
            idx += 1
    return {
        "num_recycles": int(num_recycles) if num_recycles is not None else None,
        "chunk_size": int(chunk_size) if chunk_size is not None else None,
    }


def _mean_plddt_from_pdb(pdb_text: str) -> float:
    ca_values: list[float] = []
    atom_values: list[float] = []
    for line in str(pdb_text or "").splitlines():
        if not line.startswith("ATOM"):
            continue
        try:
            value = float(line[60:66])
        except Exception:
            continue
        atom_values.append(value)
        if line[12:16].strip() == "CA":
            ca_values.append(value)
    values = ca_values or atom_values
    if not values:
        return 0.0
    mean = sum(values) / len(values)
    if max(values) <= 1.0:
        mean *= 100.0
    return mean


def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes) -> None:
    info = tarfile.TarInfo(arcname)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def _archive_base64(seq_id: str, pdb_text: str) -> str:
    safe_id = _safe_name(seq_id)
    ranking = {
        "order": ["model_1"],
        "plddts": {"model_1": _mean_plddt_from_pdb(pdb_text)},
    }
    ranking_bytes = json.dumps(ranking, separators=(",", ":")).encode("utf-8")
    pdb_bytes = pdb_text.encode("utf-8", errors="replace")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        _add_bytes(tar, f"{safe_id}.pdb", pdb_bytes)
        _add_bytes(tar, "ranked_0.pdb", pdb_bytes)
        _add_bytes(tar, "ranking_debug.json", ranking_bytes)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _health_payload() -> dict[str, Any]:
    cache = _cache_root()
    torch_exists = importlib.util.find_spec("torch") is not None
    transformers_exists = importlib.util.find_spec("transformers") is not None
    ready = bool(torch_exists and transformers_exists)
    cuda = _DEVICE == "cuda" if _MODEL is not None else None
    return {
        "ok": True,
        "ready": ready,
        "model": "esmfold",
        "model_name": _model_name(),
        "cache_root": str(cache),
        "cache_root_exists": cache.exists(),
        "cuda_available": cuda,
        "torch_exists": torch_exists,
        "transformers_exists": transformers_exists,
        "error": None if ready else "torch or transformers is missing",
        "loaded": _MODEL is not None,
        "device": _DEVICE,
    }


def _load_model(chunk_size: int | None = None):
    global _MODEL, _TOKENIZER, _DEVICE
    with _MODEL_LOCK:
        if _MODEL is not None and _TOKENIZER is not None:
            if chunk_size:
                _set_chunk_size(_MODEL, chunk_size)
            return _MODEL, _TOKENIZER, _DEVICE

        return _load_model_locked(chunk_size=chunk_size)


def _load_model_locked(chunk_size: int | None = None):
    global _MODEL, _TOKENIZER, _DEVICE
    cache = _cache_root()
    cache.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(cache / "hf"))
    os.environ.setdefault("TRANSFORMERS_CACHE", str(cache / "hf"))
    os.environ.setdefault("TORCH_HOME", str(cache / "torch"))

    import torch
    from transformers import AutoTokenizer
    from transformers import EsmForProteinFolding

    model_name = _model_name()
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    model = EsmForProteinFolding.from_pretrained(model_name, low_cpu_mem_usage=True)
    device = "cuda" if torch.cuda.is_available() and not _env_true("ESMFOLD_CPU_ONLY") else "cpu"
    model = model.eval().to(device)
    if chunk_size:
        _set_chunk_size(model, chunk_size)
    _MODEL = model
    _TOKENIZER = tokenizer
    _DEVICE = device
    return model, tokenizer, device


def _env_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "y", "on"}


def _set_chunk_size(model: Any, chunk_size: int) -> None:
    if hasattr(model, "trunk") and hasattr(model.trunk, "set_chunk_size"):
        model.trunk.set_chunk_size(int(chunk_size))


def _infer_pdb(sequence: str, *, num_recycles: int | None, chunk_size: int | None) -> str:
    global _INFLIGHT, _LAST_USED
    with _MODEL_LOCK:
        _INFLIGHT += 1
        _LAST_USED = time.monotonic()
    try:
        return _infer_pdb_inner(sequence, num_recycles=num_recycles, chunk_size=chunk_size)
    finally:
        with _MODEL_LOCK:
            _INFLIGHT -= 1
            _LAST_USED = time.monotonic()


def _infer_pdb_inner(sequence: str, *, num_recycles: int | None, chunk_size: int | None) -> str:
    import torch

    model, tokenizer, device = _load_model(chunk_size=chunk_size)
    inputs = tokenizer([sequence], return_tensors="pt", add_special_tokens=False)
    inputs = {key: value.to(device) for key, value in inputs.items()}
    kwargs: dict[str, Any] = dict(inputs)
    if num_recycles is not None:
        kwargs["num_recycles"] = int(num_recycles)
    with torch.no_grad():
        output = model(**kwargs)
    if hasattr(model, "output_to_pdb"):
        pdbs = model.output_to_pdb(output)
        if pdbs:
            return str(pdbs[0])
    raise RuntimeError("ESMFold model did not expose output_to_pdb output")


def _run_predict(payload: dict[str, Any]) -> dict[str, Any]:
    health = _health_payload()
    if not health["ready"]:
        raise RuntimeError(f"ESMFold is not ready: {health}")

    records = _sequence_records(payload)
    settings = _settings_from_payload(payload)
    num_recycles_int = settings["num_recycles"]
    chunk_size_int = settings["chunk_size"]
    if chunk_size_int is None:
        chunk_size_int = int(os.getenv("ESMFOLD_CHUNK_SIZE", "128"))
    max_return = int(payload.get("max_return_records") or len(records))
    outputs: dict[str, Any] = {}
    archives: list[dict[str, str]] = []
    files: list[str] = []

    for seq_id, seq in records[: max(1, max_return)]:
        pdb = _infer_pdb(seq, num_recycles=num_recycles_int, chunk_size=chunk_size_int)
        archive = _archive_base64(seq_id, pdb)
        outputs[seq_id] = {
            "archive_base64": archive,
            "archives": [{"name": f"{seq_id}_esmfold_results.tar.gz", "base64": archive}],
            "files": [f"{seq_id}.pdb", "ranked_0.pdb", "ranking_debug.json"],
            "pdb": pdb,
            "ranked_0_pdb": pdb,
            "best_plddt": _mean_plddt_from_pdb(pdb),
        }
        archives.append({"name": f"{seq_id}_esmfold_results.tar.gz", "base64": archive})
        files.extend([f"{seq_id}.pdb", "ranked_0.pdb", "ranking_debug.json"])

    if len(records) == 1:
        seq_id = records[0][0]
        out = dict(outputs[seq_id])
        out["records"] = outputs
        return out
    return {"records": outputs, "archives": archives, "files": files}


class ESMFoldHTTPWorkerHandler(BaseHTTPRequestHandler):
    server_version = "ESMFoldHTTPWorker/1.0"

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
            JOBS.register_callback(job_id, terminate_current_process_later)
            try:
                output = _run_predict(payload)
            finally:
                JOBS.finish(job_id)
            _json_response(self, HTTPStatus.OK, {"id": job_id, "status": "COMPLETED", "output": output})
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
    parser.add_argument("--host", default=os.getenv("ESMFOLD_WORKER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("ESMFOLD_WORKER_PORT", "18162")))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), ESMFoldHTTPWorkerHandler)
    timeout = _idle_timeout()
    if timeout > 0:
        threading.Thread(target=_idle_reaper, name="esmfold-idle-reaper", daemon=True).start()
        print(f"idle eviction enabled: free GPU after {timeout:.0f}s idle", flush=True)
    else:
        print("idle eviction disabled (ESMFOLD_IDLE_TIMEOUT<=0)", flush=True)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
