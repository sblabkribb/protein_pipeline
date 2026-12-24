#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import gzip
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from typing import Any, Iterator
import uuid

try:
    from http_worker_jobs import JobManager, job_id_from_request
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_jobs import JobManager, job_id_from_request


JOBS = JobManager()
_LIMITER: "_ConcurrencyLimiter | None" = None

_DATABASE_ALIASES = {
    "uniref100": "UniRef100",
    "uniref90": "UniRef90",
    "uniref50": "UniRef50",
    "uniprotkb": "UniProtKB",
    "uniprotkb/trembl": "UniProtKB/TrEMBL",
    "trembl": "UniProtKB/TrEMBL",
    "swiss-prot": "UniProtKB/Swiss-Prot",
    "swissprot": "UniProtKB/Swiss-Prot",
    "nr": "NR",
    "clusterednr": "ClusteredNR",
    "pdb": "PDB",
    "pdb70": "PDB70",
}


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _mmseqs_bin() -> str | None:
    explicit = os.getenv("MMSEQS_BIN", "").strip()
    return explicit or shutil.which("mmseqs")


def _db_root() -> Path:
    return Path(os.getenv("MMSEQS_DB_ROOT", "/home/pipeline/models/mmseqsdb")).expanduser()


def _tmp_root() -> Path:
    return Path(os.getenv("MMSEQS_TMP_ROOT", "/home/pipeline/models/mmseqs-tmp")).expanduser()


def _int_env(name: str, default: int | None = None, *, minimum: int | None = None) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if minimum is not None:
        value = max(minimum, value)
    return value


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _gpuserver_running() -> bool:
    """Is an `mmseqs gpuserver` process actually up on this machine?

    --gpu-server-wait-timeout does not cover the case that matters. A gpuserver
    killed without a chance to clean up leaves its /dev/shm segment behind, and
    a search that finds that segment waits on a server nobody is running: it
    never times out, so one stale file hangs every MSA on the host until
    somebody notices. Asking the process table first is what keeps that from
    happening; the timeout only handles a server that is still starting up.
    """
    try:
        done = subprocess.run(
            ["pgrep", "-f", "bin/mmseqs gpuserver"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except Exception:
        # pgrep missing or wedged: let the search try, the timeout and the
        # fallback below still apply.
        return True
    return done.returncode == 0 and done.stdout.strip() != b""


def _is_missing_gpuserver(exc: BaseException) -> bool:
    """Did this search fail only because no gpuserver answered?

    MMseqs prints `Waiting for \x60gpuserver\x60` and gives up at
    --gpu-server-wait-timeout, so the word appears in what it wrote. Any other
    failure is a real one and must not be retried a different way: it would
    hide the cause behind a second, slower run.
    """
    return "gpuserver" in str(exc).lower()


def _reset_dir(path: Path) -> None:
    """Empty a directory so a second mmseqs run does not read the first's work."""
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)


def _cpu_count() -> int:
    return max(1, int(os.cpu_count() or 1))


def _server_default_threads() -> int:
    return max(1, _cpu_count() // 2)


def _server_default_max_threads() -> int:
    return max(1, min(_cpu_count(), _server_default_threads() + 8))


def _resolve_threads(payload: dict[str, Any]) -> int:
    force = _int_env("MMSEQS_FORCE_THREADS", None, minimum=1)
    if force is not None:
        threads = force
    else:
        default_threads = _int_env("MMSEQS_DEFAULT_THREADS", _server_default_threads(), minimum=1)
        min_threads = _int_env("MMSEQS_MIN_THREADS", default_threads, minimum=1)
        raw = payload.get("threads")
        try:
            threads = int(raw) if raw is not None else int(default_threads or 1)
        except (TypeError, ValueError):
            threads = int(default_threads or 1)
        threads = max(threads, int(min_threads or 1))
    max_threads = _int_env("MMSEQS_MAX_THREADS", _server_default_max_threads(), minimum=1)
    return max(1, min(int(threads), int(max_threads or threads)))


def _resolve_use_gpu(_payload: dict[str, Any]) -> bool:
    # Keep CPU services stable even when callers send a legacy use_gpu=true field.
    return _bool_env("MMSEQS_USE_GPU", False)


class _ConcurrencyLimiter:
    def __init__(self, *, max_active: int, queue_timeout_s: float) -> None:
        self.max_active = max(1, int(max_active))
        self.queue_timeout_s = max(0.001, float(queue_timeout_s))
        self._active = 0
        self._pending = 0
        self._condition = threading.Condition()

    @contextmanager
    def slot(self) -> Iterator[None]:
        deadline = time.monotonic() + self.queue_timeout_s
        pending = False
        with self._condition:
            while self._active >= self.max_active:
                if not pending:
                    self._pending += 1
                    pending = True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if pending:
                        self._pending -= 1
                    raise TimeoutError(
                        f"MMseqs queue timed out after {self.queue_timeout_s:.1f}s "
                        f"(active={self._active}, max_active={self.max_active})"
                    )
                self._condition.wait(remaining)
            if pending:
                self._pending -= 1
            self._active += 1
        try:
            yield
        finally:
            with self._condition:
                self._active = max(0, self._active - 1)
                self._condition.notify_all()

    def snapshot(self) -> dict[str, int | float]:
        with self._condition:
            return {
                "max_active": self.max_active,
                "active": self._active,
                "pending": self._pending,
                "queue_timeout_s": self.queue_timeout_s,
            }


def _limiter() -> _ConcurrencyLimiter:
    global _LIMITER
    if _LIMITER is None:
        _LIMITER = _ConcurrencyLimiter(
            max_active=int(_int_env("MMSEQS_MAX_CONCURRENT", 1, minimum=1) or 1),
            queue_timeout_s=float(_int_env("MMSEQS_QUEUE_TIMEOUT_S", 21600, minimum=1) or 21600),
        )
    return _LIMITER


def _database_name(target_db: str) -> str:
    raw = str(target_db or "").strip()
    key = raw.lower()
    return _DATABASE_ALIASES.get(key, raw)


def _target_db_name(payload: dict[str, Any], *, use_gpu: bool) -> str:
    target_db = str(payload.get("target_db") or "uniref90")
    if use_gpu:
        override = os.getenv("MMSEQS_GPU_TARGET_DB", "").strip()
        if override:
            return override
    return target_db


def _decode_a3m_gz_b64(value: str) -> str:
    return gzip.decompress(base64.b64decode(value)).decode("utf-8", errors="replace")


def _gzip_b64(text: str) -> str:
    return base64.b64encode(gzip.compress(text.encode("utf-8"))).decode("ascii")


def _first_fasta_record(fasta_text: str) -> tuple[str, str]:
    header: str | None = None
    parts: list[str] = []
    for raw in str(fasta_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header is not None:
                break
            header = line[1:].strip().split()[0]
            continue
        if header is not None:
            parts.append(line)
    if not header:
        raise ValueError("FASTA text is missing a header")
    seq = "".join(parts).strip()
    if not seq:
        raise ValueError("FASTA text is missing a sequence")
    return header, seq


def _aligned_target_to_query_length(query_seq: str, qstart: int, qaln: str, taln: str) -> str:
    aligned = ["-"] * len(query_seq)
    qpos = max(1, int(qstart))
    for qc, tc in zip(qaln, taln, strict=False):
        if qc in {"-", "."}:
            continue
        if qpos > len(query_seq):
            break
        aligned[qpos - 1] = "-" if tc in {"-", "."} else str(tc).upper()
        qpos += 1
    return "".join(aligned)


def _a3m_gz_b64_from_tsv(tsv: str, *, query_id: str, query_seq: str, max_hits: int | None) -> str:
    lines = [f">{query_id}", query_seq]
    seen: set[str] = set()
    kept = 0
    for raw in str(tsv or "").splitlines():
        if not raw.strip():
            continue
        parts = raw.rstrip("\n").split("\t")
        if len(parts) < 6:
            continue
        qid, tid, qstart_raw, _qend, qaln, taln = parts[:6]
        if qid != query_id or tid in seen:
            continue
        try:
            qstart = int(qstart_raw)
        except Exception:
            continue
        seen.add(tid)
        kept += 1
        lines.extend([f">{tid}", _aligned_target_to_query_length(query_seq, qstart, qaln, taln)])
        if max_hits is not None and kept >= max_hits:
            break
    return _gzip_b64("\n".join(lines) + "\n")


def _run(cmd: list[str], *, cwd: Path | None = None, timeout_s: int | None = None, job_id: str | None = None) -> str:
    if job_id:
        proc = JOBS.run_command(job_id, cmd, cwd=cwd, timeout_s=timeout_s)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Command failed exit={proc.returncode}: {' '.join(cmd)}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        return proc.stdout
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = proc.communicate()
        raise TimeoutError(
            f"Command timed out after {timeout_s}s: {' '.join(cmd)}\n"
            f"stdout:\n{stdout}\nstderr:\n{stderr}"
        )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed exit={proc.returncode}: {' '.join(cmd)}\n"
            f"stdout:\n{stdout}\nstderr:\n{stderr}"
        )
    return stdout


def _db_prefix(target_db: str) -> Path:
    safe = "".join(ch for ch in str(target_db or "").lower() if ch.isalnum() or ch in {"_", "-", "."})
    if not safe:
        raise ValueError("target_db is required")
    return _db_root() / safe


def _db_ready(prefix: Path) -> bool:
    return Path(f"{prefix}.dbtype").exists() or Path(f"{prefix}.ready").exists()


def _ensure_db(target_db: str, threads: int, *, download: bool) -> Path:
    prefix = _db_prefix(target_db)
    if _db_ready(prefix):
        return prefix
    if not download:
        raise FileNotFoundError(
            f"MMseqs DB not found: {prefix}. Set MMSEQS_DB_ROOT, provide target_fasta, "
            "or enable payload.download_db/MMSEQS_AUTO_DOWNLOAD_DB."
        )
    bin_path = _mmseqs_bin()
    if not bin_path:
        raise RuntimeError("mmseqs binary not found")
    prefix.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_root() / f"download_{prefix.name}"
    tmp.mkdir(parents=True, exist_ok=True)
    _run([bin_path, "databases", _database_name(target_db), str(prefix), str(tmp), "--threads", str(int(threads))])
    Path(f"{prefix}.ready").write_text("ok\n", encoding="utf-8")
    return prefix


def _handle_search(payload: dict[str, Any], job_id: str) -> dict[str, Any]:
    bin_path = _mmseqs_bin()
    if not bin_path:
        raise RuntimeError("mmseqs binary not found. Install MMseqs2 and set MMSEQS_BIN.")
    query_fasta = str(payload.get("query_fasta") or "")
    query_id, query_seq = _first_fasta_record(query_fasta)
    threads = _resolve_threads(payload)
    use_gpu = _resolve_use_gpu(payload)
    max_seqs = payload.get("max_seqs")
    max_hits = int(max_seqs) if max_seqs is not None else None
    timeout_s = int(payload.get("timeout_s") or os.getenv("MMSEQS_TIMEOUT_S", "21600"))

    with tempfile.TemporaryDirectory(prefix=f"mmseqs-{job_id}-", dir=str(_tmp_root())) as tmp_raw:
        tmp = Path(tmp_raw)
        query_path = tmp / "query.fasta"
        result_path = tmp / "result.tsv"
        query_path.write_text(query_fasta, encoding="utf-8")

        target_fasta = str(payload.get("target_fasta") or "")
        if target_fasta.strip():
            target = tmp / "target.fasta"
            target.write_text(target_fasta, encoding="utf-8")
            target_arg = str(target)
        else:
            download = bool(payload.get("download_db")) or os.getenv("MMSEQS_AUTO_DOWNLOAD_DB", "").lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
            target_arg = str(_ensure_db(_target_db_name(payload, use_gpu=use_gpu), threads, download=download))

        mm_tmp = tmp / "mmseqs-tmp"
        cmd = [
            bin_path,
            "easy-search",
            str(query_path),
            target_arg,
            str(result_path),
            str(mm_tmp),
            "--threads",
            str(threads),
            "--format-output",
            "query,target,qstart,qend,qaln,taln,evalue,bits,pident,alnlen",
        ]
        if max_hits is not None:
            cmd.extend(["--max-seqs", str(max_hits)])
        if use_gpu:
            cmd.extend(["--gpu", "1"])
        if use_gpu and _bool_env("MMSEQS_USE_GPU_SERVER", False) and _gpuserver_running():
            # Without a gpuserver every search batches the whole target DB onto
            # the card itself, which is both slow and where the GPU prefilter
            # intermittently died (libmarv dbbatching). A running
            # `mmseqs gpuserver` on the same CUDA_VISIBLE_DEVICES holds the DB
            # instead, so a search only sends its query.
            server_cmd = cmd + [
                "--gpu-server",
                "1",
                "--gpu-server-wait-timeout",
                str(_int_env("MMSEQS_GPU_SERVER_WAIT_S", 60, minimum=1) or 60),
            ]
            try:
                _run(server_cmd, timeout_s=timeout_s, job_id=job_id)
            except Exception as exc:
                if not _is_missing_gpuserver(exc):
                    raise
                # The gpuserver holds the DB on a card other people also use, so
                # it is meant to be taken down when they need the room, and it
                # does not survive a reboot. Falling back keeps every search
                # working while it is gone: slower, and back to the flaky
                # batching, but not a lost alignment.
                _reset_dir(mm_tmp)
                _run(cmd, timeout_s=timeout_s, job_id=job_id)
        else:
            _run(cmd, timeout_s=timeout_s, job_id=job_id)
        tsv = result_path.read_text(encoding="utf-8", errors="replace") if result_path.exists() else ""
        return {
            "task": "search",
            "tsv": tsv,
            "a3m_gz_b64": _a3m_gz_b64_from_tsv(tsv, query_id=query_id, query_seq=query_seq, max_hits=max_hits),
            "hit_count": sum(1 for line in tsv.splitlines() if line.strip()),
            "query_id": query_id,
            "query_length": len(query_seq),
        }


def _cluster_output(prefix: Path, *, return_representatives: bool) -> dict[str, Any]:
    cluster_tsv_path = Path(f"{prefix}_cluster.tsv")
    reps_path = Path(f"{prefix}_rep_seq.fasta")
    out: dict[str, Any] = {
        "task": "cluster",
        "cluster_tsv": cluster_tsv_path.read_text(encoding="utf-8", errors="replace")
        if cluster_tsv_path.exists()
        else "",
    }
    if return_representatives:
        out["representatives_fasta"] = reps_path.read_text(encoding="utf-8", errors="replace") if reps_path.exists() else ""
    return out


def _handle_cluster(payload: dict[str, Any], job_id: str) -> dict[str, Any]:
    bin_path = _mmseqs_bin()
    if not bin_path:
        raise RuntimeError("mmseqs binary not found. Install MMseqs2 and set MMSEQS_BIN.")
    sequences_fasta = str(payload.get("sequences_fasta") or "")
    if not sequences_fasta.strip():
        raise ValueError("'sequences_fasta' is required")
    threads = _resolve_threads(payload)
    timeout_s = int(payload.get("timeout_s") or os.getenv("MMSEQS_TIMEOUT_S", "21600"))
    method = str(payload.get("cluster_method") or "linclust").strip().lower()
    if method not in {"linclust", "cluster"}:
        raise ValueError("cluster_method must be linclust or cluster")

    with tempfile.TemporaryDirectory(prefix=f"mmseqs-cluster-{job_id}-", dir=str(_tmp_root())) as tmp_raw:
        tmp = Path(tmp_raw)
        seq_path = tmp / "sequences.fasta"
        seq_path.write_text(sequences_fasta, encoding="utf-8")
        prefix = tmp / "clusters"
        cmd = [bin_path, f"easy-{method}", str(seq_path), str(prefix), str(tmp / "tmp"), "--threads", str(threads)]
        if payload.get("min_seq_id") is not None:
            cmd.extend(["--min-seq-id", str(float(payload["min_seq_id"]))])
        if payload.get("coverage") is not None:
            cmd.extend(["-c", str(float(payload["coverage"]))])
        if payload.get("cov_mode") is not None:
            cmd.extend(["--cov-mode", str(int(payload["cov_mode"]))])
        if payload.get("kmer_per_seq") is not None:
            cmd.extend(["--kmer-per-seq", str(int(payload["kmer_per_seq"]))])
        _run(cmd, timeout_s=timeout_s, job_id=job_id)
        return _cluster_output(prefix, return_representatives=bool(payload.get("return_representatives")))


def _health_payload() -> dict[str, Any]:
    bin_path = _mmseqs_bin()
    db_root = _db_root()
    tmp_root = _tmp_root()
    gpu_enabled = _bool_env("MMSEQS_USE_GPU", False)
    gpu_target_db = os.getenv("MMSEQS_GPU_TARGET_DB", "").strip()
    gpu_target_prefix = _db_prefix(gpu_target_db) if gpu_target_db else None
    return {
        "ok": True,
        "ready": bool(bin_path),
        "model": "mmseqs2",
        "binary": bin_path,
        "binary_exists": bool(bin_path),
        "db_root": str(db_root),
        "db_root_exists": db_root.exists(),
        "tmp_root": str(tmp_root),
        "tmp_root_exists": tmp_root.exists(),
        "queue": _limiter().snapshot(),
        "gpu": {
            "enabled": gpu_enabled,
            "cuda_visible_devices": os.getenv("CUDA_VISIBLE_DEVICES", ""),
            "gpu_target_db": gpu_target_db,
            "gpu_target_ready": _db_ready(gpu_target_prefix) if gpu_target_prefix else None,
            "gpu_target_prefix": str(gpu_target_prefix) if gpu_target_prefix else "",
        },
        "thread_policy": {
            "server_default_threads": _server_default_threads(),
            "default_threads": _int_env("MMSEQS_DEFAULT_THREADS", _server_default_threads(), minimum=1),
            "min_threads": _int_env(
                "MMSEQS_MIN_THREADS",
                _int_env("MMSEQS_DEFAULT_THREADS", _server_default_threads(), minimum=1),
                minimum=1,
            ),
            "max_threads": _int_env("MMSEQS_MAX_THREADS", _server_default_max_threads(), minimum=1),
            "force_threads": _int_env("MMSEQS_FORCE_THREADS", None, minimum=1),
        },
    }


class MMseqsHTTPWorkerHandler(BaseHTTPRequestHandler):
    server_version = "MMseqsHTTPWorker/1.0"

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
            task = str(payload.get("task") or "search").strip().lower()
            job_id = job_id_from_request(request)
            _tmp_root().mkdir(parents=True, exist_ok=True)
            with _limiter().slot():
                if task == "search":
                    output = _handle_search(payload, job_id)
                elif task == "cluster":
                    output = _handle_cluster(payload, job_id)
                else:
                    raise ValueError("Unknown task. Supported tasks: search, cluster")
            _json_response(self, HTTPStatus.OK, {"id": job_id, "status": "COMPLETED", "output": output})
        except TimeoutError as exc:
            _json_response(
                self,
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "status": "FAILED", "error": str(exc), "traceback": traceback.format_exc(limit=8)},
            )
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
    parser.add_argument("--host", default=os.getenv("MMSEQS_WORKER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("MMSEQS_WORKER_PORT", "18106")))
    args = parser.parse_args()
    _tmp_root().mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), MMseqsHTTPWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
