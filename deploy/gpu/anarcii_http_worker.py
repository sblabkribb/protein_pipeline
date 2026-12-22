#!/usr/bin/env python3
"""HTTP worker exposing ANARCII IMGT antibody numbering.

Same RunPod-compatible protocol as the other workers in this directory:
``GET /healthz``, ``POST /run``, ``POST /cancel``.

Why this exists: ANARCII is a torch model, and models belong on the GPU host with
ProteinMPNN, RFD3, BioEmu and the rest. Installing it into the pipeline MCP
service would drag torch (and, from PyPI, the whole CUDA wheel set) onto an
orchestration host that has no GPU. The pipeline calls this worker instead.

The model is small and runs fine on CPU; it uses CUDA when torch reports a device,
because on this host one is available.

Reachability note: bop's ACG is a per-port allowlist, so the chosen port has to be
opened explicitly before the pipeline host can reach it. 18101-18108 are taken by
the existing fleet, hence 18109 as the default here.

Run:
    python anarcii_http_worker.py --host 0.0.0.0 --port 18109
"""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import traceback
from typing import Any

try:
    from http_worker_jobs import JobManager, job_id_from_request
except ModuleNotFoundError:  # pragma: no cover - depends on deployment layout
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_jobs import JobManager, job_id_from_request


JOBS = JobManager()

# Numbering is short and the model is not thread-safe, so serialise by default.
_MAX_CONCURRENCY = max(1, int(os.getenv("ANARCII_MAX_CONCURRENCY", "1") or "1"))
_LIMITER = threading.BoundedSemaphore(_MAX_CONCURRENCY)
_MODEL_LOCK = threading.Lock()
_MODEL: Any = None
_MODEL_ERROR: str | None = None

MAX_SEQUENCES = max(1, int(os.getenv("ANARCII_MAX_SEQUENCES", "16") or "16"))
MAX_SEQUENCE_LENGTH = max(
    32, int(os.getenv("ANARCII_MAX_SEQUENCE_LENGTH", "4000") or "4000")
)


def _use_cpu() -> bool:
    """CPU unless torch reports a usable CUDA device."""
    forced = os.getenv("ANARCII_FORCE_CPU", "").strip().lower()
    if forced in {"1", "true", "yes"}:
        return True
    try:
        import torch

        return not bool(torch.cuda.is_available())
    except Exception:
        return True


def _load_model() -> Any:
    """Load ANARCII once. Weights ship with the package: no network required."""
    global _MODEL, _MODEL_ERROR
    with _MODEL_LOCK:
        if _MODEL is not None:
            return _MODEL
        try:
            from anarcii import Anarcii

            _MODEL = Anarcii(
                seq_type="antibody",
                mode="accuracy",
                batch_size=8,
                cpu=_use_cpu(),
                ncpu=int(os.getenv("ANARCII_NCPU", "2") or "2"),
                verbose=False,
            )
            _MODEL_ERROR = None
        except Exception as exc:
            _MODEL_ERROR = f"{type(exc).__name__}: {exc}"
            raise
        return _MODEL


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _jsonable(value: Any) -> Any:
    """ANARCII keys numbering by (position, insertion) tuples; JSON needs lists."""
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def normalize_sequences(payload: dict[str, Any]) -> dict[str, str]:
    """Accept {"sequences": {...}} or {"sequences": [{"id", "sequence"}, ...]}."""
    raw = payload.get("sequences")
    if raw is None and payload.get("sequence") is not None:
        raw = {"query": payload.get("sequence")}
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list):
        items = []
        for index, entry in enumerate(raw, start=1):
            if not isinstance(entry, dict):
                raise ValueError("each sequence entry must be an object")
            items.append(
                (str(entry.get("id") or f"seq_{index}"), entry.get("sequence"))
            )
    else:
        raise ValueError("sequences must be an object or a list of objects")

    for key, value in items:
        text = "".join(str(value or "").split()).upper()
        if not text:
            raise ValueError(f"sequence {key!r} is empty")
        if len(text) > MAX_SEQUENCE_LENGTH:
            raise ValueError(
                f"sequence {key!r} is longer than {MAX_SEQUENCE_LENGTH} residues"
            )
        out[str(key)] = text
    if not out:
        raise ValueError("at least one sequence is required")
    if len(out) > MAX_SEQUENCES:
        raise ValueError(f"at most {MAX_SEQUENCES} sequences per request")
    return out


def handle_number(payload: dict[str, Any], *, numberer: Any | None = None) -> dict[str, Any]:
    """Number one or more sequences, returning ANARCII's own output shape."""
    sequences = normalize_sequences(payload)
    scfv = bool(payload.get("scfv", False))
    model = numberer if numberer is not None else _load_model()
    result = model.number(sequences, scfv=scfv)
    if not isinstance(result, dict) or not result:
        raise RuntimeError("ANARCII returned no numbering")
    return {"ok": True, "output": _jsonable(result), "scfv": scfv}


def _health_payload() -> dict[str, Any]:
    try:
        import anarcii  # noqa: F401

        installed = True
        detail = None
    except Exception as exc:
        installed = False
        detail = f"{type(exc).__name__}: {exc}"
    return {
        "ok": True,
        "ready": installed,
        "model": "anarcii",
        "scheme": "imgt",
        "gpu_required": False,
        "cpu_mode": _use_cpu(),
        "loaded": _MODEL is not None,
        "max_concurrency": _MAX_CONCURRENCY,
        "max_sequences": MAX_SEQUENCES,
        "detail": detail or _MODEL_ERROR,
    }


class AnarciiHTTPWorkerHandler(BaseHTTPRequestHandler):
    server_version = "AnarciiHTTPWorker/1.0"

    def do_GET(self) -> None:
        if self.path.rstrip("/") != "/healthz":
            _json_response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        _json_response(self, HTTPStatus.OK, _health_payload())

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
            task = str(payload.get("task") or "number").strip().lower()
            if task != "number":
                raise ValueError("unknown task. Supported tasks: number")

            with _LIMITER:
                output = handle_number(payload)
            _json_response(self, HTTPStatus.OK, output)
        except ValueError as exc:
            _json_response(
                self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
            )
        except Exception as exc:
            _json_response(
                self,
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc(limit=8),
                },
            )

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main() -> None:
    parser = argparse.ArgumentParser(description="ANARCII IMGT numbering worker")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=18109)
    parser.add_argument(
        "--preload",
        action="store_true",
        help="load the model at startup so the first request is not slow",
    )
    args = parser.parse_args()

    if args.preload:
        try:
            _load_model()
        except Exception as exc:  # a preload failure must still leave /healthz up
            sys.stderr.write(f"anarcii preload failed: {exc}\n")

    server = ThreadingHTTPServer((args.host, args.port), AnarciiHTTPWorkerHandler)
    sys.stderr.write(f"anarcii worker listening on {args.host}:{args.port}\n")
    server.serve_forever()


if __name__ == "__main__":
    main()
