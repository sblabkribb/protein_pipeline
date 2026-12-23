#!/usr/bin/env python3
"""CPU-only HTTP worker exposing the binder_score interface-confidence scorer.

Same RunPod-compatible protocol as the other workers in this directory:
``GET /healthz``, ``POST /run``, ``POST /cancel``. Deliberately no GPU and no
model weights; the scorer is numpy over artefacts a fold stage already produced,
so this can share a host with GPU workers without competing for VRAM.

The pipeline does not need this worker: it imports pipeline_mcp.binder_score
in-process. This exists so a portal can score an uploaded structure ad hoc.

Reachability note: bop's ACG is a per-port allowlist, so the chosen port has to
be opened explicitly before anything off-host can reach this.

Run:
    python binder_score_http_worker.py --host 0.0.0.0 --port 18108
"""

from __future__ import annotations

import argparse
import base64
import contextlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import traceback
from typing import Any

try:
    from http_worker_jobs import JobManager, job_id_from_request
except ModuleNotFoundError:  # pragma: no cover - depends on deployment layout
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_jobs import JobManager, job_id_from_request


def _bootstrap_pipeline_mcp() -> None:
    """Make pipeline_mcp importable without installing the package.

    The worker runs from the repo checkout, so the scorer lives at
    ../../pipeline-mcp/src relative to this file.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "pipeline-mcp" / "src"
        if (candidate / "pipeline_mcp" / "binder_score.py").exists():
            if str(candidate) not in sys.path:
                sys.path.insert(0, str(candidate))
            return
    extra = os.getenv("PIPELINE_MCP_SRC", "").strip()
    if extra and extra not in sys.path:
        sys.path.insert(0, extra)


_bootstrap_pipeline_mcp()

JOBS = JobManager()

_MAX_CONCURRENCY = max(1, int(os.getenv("BINDER_SCORE_MAX_CONCURRENCY", "8") or "8"))
_LIMITER = threading.BoundedSemaphore(_MAX_CONCURRENCY)


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _decode_text(payload: dict[str, Any], *names: str) -> str | None:
    """Read a text field, accepting a base64 sibling for transport safety."""
    for name in names:
        value = payload.get(name)
        if isinstance(value, str) and value.strip():
            return value
        for suffix in ("_base64", "_b64"):
            encoded = payload.get(f"{name}{suffix}")
            if isinstance(encoded, str) and encoded.strip():
                try:
                    return base64.b64decode(encoded).decode("utf-8", errors="replace")
                except Exception as exc:
                    raise ValueError(f"{name}{suffix} is not valid base64: {exc}") from exc
    return None


def _scores_text(payload: dict[str, Any]) -> str | None:
    """Accept the scores either as a JSON object or as raw JSON text."""
    scores = payload.get("scores")
    if isinstance(scores, dict) and scores:
        return json.dumps(scores)
    return _decode_text(payload, "scores_json", "scores_text")


def _score_one(
    payload: dict[str, Any],
    *,
    shared: dict[str, Any],
    workdir: Path,
    index: int,
) -> dict[str, Any]:
    from pipeline_mcp import binder_score

    structure = _decode_text(payload, "structure", "pdb", "cif", "structure_text")
    if not structure:
        raise ValueError("structure is required (pdb or mmCIF text)")

    item_dir = workdir / f"item{index}"
    item_dir.mkdir(parents=True, exist_ok=True)
    structure_path = item_dir / "structure.pdb"
    structure_path.write_text(structure, encoding="utf-8")

    scores_path = None
    scores_text = _scores_text(payload) or _scores_text(shared)
    if scores_text:
        scores_path = item_dir / "scores.json"
        scores_path.write_text(scores_text, encoding="utf-8")

    reference_path = None
    reference = _decode_text(payload, "reference_structure", "reference_pdb") or _decode_text(
        shared, "reference_structure", "reference_pdb"
    )
    if reference:
        reference_path = item_dir / "reference.pdb"
        reference_path.write_text(reference, encoding="utf-8")

    def _pick(name: str, default: Any) -> Any:
        value = payload.get(name)
        if value is None:
            value = shared.get(name)
        return default if value is None else value

    metric = str(_pick("primary_metric", binder_score.DEFAULT_PRIMARY_METRIC))
    outcome = binder_score.score_candidate(
        structure_path=structure_path,
        scores_path=scores_path,
        reference_structure_path=reference_path,
        epitope=_pick("epitope", None),
        pae_cutoff=float(_pick("pae_cutoff", binder_score.DEFAULT_PAE_CUTOFF)),
        dist_cutoff=float(_pick("dist_cutoff", binder_score.DEFAULT_DIST_CUTOFF)),
        primary_metric=metric,
    )

    candidate_id = payload.get("id")
    if candidate_id is not None:
        outcome["id"] = str(candidate_id)

    cutoff = _pick("cutoff", None)
    if cutoff is not None:
        outcome["cutoff"] = float(cutoff)
        outcome["passed"] = binder_score.passes_gate(
            outcome["metrics"], metric=metric, cutoff=float(cutoff)
        )
    return outcome


def _handle_sequences(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract per-chain sequences from a structure.

    PAE does not exist in a PDB file — it is a prediction confidence — so the
    only way to obtain it is to fold the sequence. This is the first step of
    that: pull the sequences out so a folding worker can be asked for them,
    which spares the user from carrying a scores file around.
    """
    from pipeline_mcp import binder_score as bs
    from pipeline_mcp.bio import pdb as pdb_utils

    structure = _decode_text(payload, "structure", "pdb", "cif", "structure_text")
    if not structure:
        raise ValueError("structure is required (pdb or mmCIF text)")

    text = bs.normalize_structure_text(structure)
    by_chain = pdb_utils.sequence_by_chain(text)
    order = [c for c in _chain_order(text) if c in by_chain]

    chains = [
        {"chain": c, "sequence": by_chain[c], "length": len(by_chain[c])} for c in order
    ]
    unknown = {c["chain"]: c["sequence"].count("X") for c in chains if "X" in c["sequence"]}
    return {
        "chains": chains,
        # ColabFold multimer takes chains joined by ':'
        "joined": ":".join(c["sequence"] for c in chains),
        "n_chains": len(chains),
        "unknown_residues": unknown,
        "warnings": (
            [
                f"{sum(unknown.values())} residue(s) could not be mapped to a "
                "one-letter code and became X"
            ]
            if unknown
            else []
        ),
    }


def _chain_order(text: str) -> list[str]:
    from pipeline_mcp.bio import pdb as pdb_utils

    seen: list[str] = []
    for atom in pdb_utils.iter_atoms(text):
        if atom.record == "ATOM" and atom.chain_id not in seen:
            seen.append(atom.chain_id)
    return seen


def _handle_annotate(payload: dict[str, Any]) -> dict[str, Any]:
    """Derive the positions worth masking from a complex, instead of having a
    human type six residue ranges."""
    from pipeline_mcp import paratope

    structure = _decode_text(payload, "structure", "pdb", "cif", "structure_text")
    if not structure:
        raise ValueError("structure is required (pdb or mmCIF text of the complex)")

    def _chains(key: str) -> list[str] | None:
        value = payload.get(key)
        if isinstance(value, str):
            parts = [p.strip() for p in value.replace(",", " ").split() if p.strip()]
            return parts or None
        if isinstance(value, list):
            parts = [str(p).strip() for p in value if str(p).strip()]
            return parts or None
        return None

    annotation = paratope.annotate_interface(
        structure,
        binder_chains=_chains("binder_chains"),
        target_chains=_chains("target_chains"),
        cutoff=float(payload.get("contact_cutoff") or paratope.DEFAULT_CONTACT_CUTOFF),
        max_segments=int(payload.get("max_segments") or paratope.DEFAULT_MAX_SEGMENTS),
        merge_gap=int(
            payload["merge_gap"] if payload.get("merge_gap") is not None
            else paratope.DEFAULT_MERGE_GAP
        ),
        min_contacts=int(payload.get("min_contacts") or 1),
        side_chain_only=bool(payload.get("side_chain_only")),
    )
    out = annotation.to_dict()
    out["chains"] = paratope.chains_in(structure)
    return out


def _handle_score(payload: dict[str, Any]) -> dict[str, Any]:
    candidates = payload.get("candidates")
    with tempfile.TemporaryDirectory(prefix="binder_score_") as tmp:
        workdir = Path(tmp)
        if isinstance(candidates, list) and candidates:
            results: list[dict[str, Any]] = []
            for index, item in enumerate(candidates):
                if not isinstance(item, dict):
                    raise ValueError("each entry of candidates must be an object")
                results.append(
                    _score_one(item, shared=payload, workdir=workdir, index=index)
                )
            passed_ids = [
                str(r.get("id") or i)
                for i, r in enumerate(results)
                if r.get("passed") is True
            ]
            unscored_ids = [
                str(r.get("id") or i)
                for i, r in enumerate(results)
                if r.get("passed") is None
            ]
            return {
                "results": results,
                "count": len(results),
                "passed_ids": passed_ids,
                "unscored_ids": unscored_ids,
            }
        return _score_one(payload, shared=payload, workdir=workdir, index=0)


def _health_payload() -> dict[str, Any]:
    ready = True
    detail: str | None = None
    version = None
    try:
        import numpy

        from pipeline_mcp import binder_score

        version = getattr(binder_score, "DEFAULT_PRIMARY_METRIC", None)
        numpy_version = numpy.__version__
    except Exception as exc:
        ready = False
        detail = str(exc)
        numpy_version = None
    return {
        "ok": True,
        "ready": ready,
        "model": "binder-score",
        "gpu_required": False,
        "numpy": numpy_version,
        "default_metric": version,
        "max_concurrency": _MAX_CONCURRENCY,
        "detail": detail,
    }


class BinderScoreHTTPWorkerHandler(BaseHTTPRequestHandler):
    server_version = "BinderScoreHTTPWorker/1.0"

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
            task = str(payload.get("task") or "score").strip().lower()
            if task not in {"score", "annotate", "sequences"}:
                raise ValueError(
                    "unknown task. Supported tasks: score, annotate, sequences"
                )

            cancelled = threading.Event()
            JOBS.register_callback(job_id, cancelled.set)
            try:
                with _LIMITER:
                    if task == "annotate":
                        output = _handle_annotate(payload)
                    elif task == "sequences":
                        output = _handle_sequences(payload)
                    else:
                        output = _handle_score(payload)
            finally:
                JOBS.finish(job_id)
            if cancelled.is_set():
                _json_response(
                    self,
                    HTTPStatus.OK,
                    {"id": job_id, "status": "CANCELLED", "output": None},
                )
                return
            _json_response(
                self,
                HTTPStatus.OK,
                {"id": job_id, "status": "COMPLETED", "output": output},
            )
        except ValueError as exc:
            _json_response(
                self,
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "status": "FAILED", "error": str(exc)},
            )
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
    parser.add_argument("--host", default=os.getenv("BINDER_SCORE_WORKER_HOST", "0.0.0.0"))
    parser.add_argument(
        "--port", type=int, default=int(os.getenv("BINDER_SCORE_WORKER_PORT", "18108"))
    )
    args = parser.parse_args()
    health = _health_payload()
    if not health.get("ready"):
        print(f"[binder-score] not ready: {health.get('detail')}", flush=True)
    server = ThreadingHTTPServer((args.host, args.port), BinderScoreHTTPWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()


if __name__ == "__main__":
    main()
