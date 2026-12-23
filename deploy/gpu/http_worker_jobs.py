from __future__ import annotations

import contextlib
from dataclasses import dataclass
import fcntl
import functools
import itertools
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
import traceback
from typing import Any, Callable



class JobCancelled(RuntimeError):
    """Raised when a job is cancelled while it was still queued."""


#: JobManagers register here so ConcurrencyLimiter can check cancellation
#: without being handed a manager. A worker has exactly one.
_JOB_MANAGERS: list[Any] = []


def job_is_cancelled(job_id: str) -> bool:
    key = str(job_id or "")
    if not key:
        return False
    return any(m.is_cancelled(key) for m in _JOB_MANAGERS)


class ConcurrencyLimiter:
    """Bounded concurrency gate with an observable queue.

    Every worker here serves requests from a ThreadingHTTPServer, so without a
    gate each arriving job starts immediately and they all contend for the same
    GPUs. A bare threading.BoundedSemaphore blocks correctly but is opaque: a
    worker with forty threads parked on it looks exactly like an idle one. This
    tracks running/waiting so /healthz can show the queue, caps how many callers
    may park at once (a runaway submitter gets a clear error instead of
    thousands of stuck threads), and accepts a timeout so nobody waits forever.

    Settings come from the environment as <PREFIX>_MAX_CONCURRENCY,
    <PREFIX>_MAX_WAITING and <PREFIX>_QUEUE_TIMEOUT_S, so limits are tunable
    per worker via systemd without touching code.

    The queue default is deliberately deep (256). It bounds parked threads, not
    throughput, and a shallow bound turns a large batch into a partial refusal:
    at 64 a 100-job submission was accepted 72 and refused 28. Concurrency is
    what protects the hardware; this only protects the process.
    """

    def __init__(
        self,
        env_prefix: str,
        default_max_concurrency: int,
        *,
        default_max_waiting: int = 256,
        default_queue_timeout_s: float = 21600.0,
        gpu_pool: "GpuSlotPool | None" = None,
        gpu_cost: int = 1,
    ) -> None:
        self.name = env_prefix

        def _env_int(suffix: str, fallback: int) -> int:
            raw = os.getenv(f"{env_prefix}_{suffix}", "").strip()
            try:
                return max(1, int(raw)) if raw else max(1, int(fallback))
            except ValueError:
                return max(1, int(fallback))

        self._max = _env_int("MAX_CONCURRENCY", default_max_concurrency)
        self._max_waiting = _env_int("MAX_WAITING", default_max_waiting)
        raw_timeout = os.getenv(f"{env_prefix}_QUEUE_TIMEOUT_S", "").strip()
        try:
            self._timeout_s = float(raw_timeout) if raw_timeout else float(default_queue_timeout_s)
        except ValueError:
            self._timeout_s = float(default_queue_timeout_s)
        #: Optional second gate: the card-wide slot pool shared with every
        #: other worker on this GPU. The per-worker cap alone cannot stop two
        #: different models from filling the same card.
        self._gpu_pool = gpu_pool
        self._gpu_cost = max(1, int(gpu_cost))
        self._cv = threading.Condition()
        self._running = 0
        #: Arrival-ordered tickets of everyone waiting; only the head may take
        #: a slot, so admission is first-come-first-served rather than whoever
        #: the OS happens to wake first.
        self._queue: list[int] = []
        self._seq = itertools.count()
        self._admitted = 0
        self._queued = 0

    def acquire(self, timeout_s: float | None = None) -> float:
        """Take a slot, blocking until one frees. Returns seconds waited."""
        budget = self._timeout_s if timeout_s is None else float(timeout_s)
        started = time.monotonic()
        deadline = started + max(0.0, budget)
        with self._cv:
            if len(self._queue) >= self._max_waiting:
                raise RuntimeError(
                    f"{self.name} queue full: {len(self._queue)} waiting, "
                    f"{self._running} running, limit {self._max_waiting}. Submit the "
                    f"rest once some finish, or raise {self.name}_MAX_WAITING. Live "
                    f"counts: GET /healthz -> concurrency."
                )
            seq = next(self._seq)
            self._queue.append(seq)
            blocked = False
            try:
                while not (self._queue[0] == seq and self._running < self._max):
                    blocked = True
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"{self.name}: waited {int(time.monotonic() - started)}s for a free "
                            f"slot ({self._max} concurrent)"
                        )
                    self._cv.wait(timeout=min(remaining, 30.0))
                self._running += 1
                self._admitted += 1
                if blocked:
                    self._queued += 1
                self._queue.pop(0)
                self._cv.notify_all()
                return time.monotonic() - started
            finally:
                # Departing for any reason must clear this ticket and wake the
                # new head, or the queue wedges behind someone who already left.
                if seq in self._queue:
                    self._queue.remove(seq)
                self._cv.notify_all()

    def release(self) -> None:
        with self._cv:
            self._running = max(0, self._running - 1)
            # notify_all, not notify: only the queue head may proceed, and a
            # single wake could land on someone who must keep waiting.
            self._cv.notify_all()

    @contextlib.contextmanager
    def slot(self, timeout_s: float | None = None):
        waited = self.acquire(timeout_s)
        try:
            yield waited
        finally:
            self.release()

    def __enter__(self) -> "ConcurrencyLimiter":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.release()
        return False

    def guard(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        """Decorator form: hold a slot for the whole call."""

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            waited = self.acquire()
            if waited > 0.5:
                print(
                    f"[queue] {self.name}: waited {waited:.1f}s "
                    f"({self._running}/{self._max} running, {len(self._queue)} waiting)",
                    flush=True,
                )
            try:
                # Cancelling a queued job used to do nothing: JobManager.cancel
                # only knows jobs whose subprocess already started, so a job
                # waiting here was reported not_found and then ran anyway once
                # its turn came. Check on the way out of the queue.
                job_id = kwargs.get("job_id")
                if job_id and job_is_cancelled(job_id):
                    raise JobCancelled(f"job {job_id} was cancelled while queued")
                if self._gpu_pool is None:
                    return fn(*args, **kwargs)
                # Card-wide gate, taken after the per-worker one so a worker
                # cannot hold GPU slots while queued behind its own limit.
                with self._gpu_pool.slots(self._gpu_cost, self._timeout_s) as gpu_waited:
                    if gpu_waited > 0.5:
                        print(
                            f"[gpu] {self.name}: waited {gpu_waited:.1f}s for "
                            f"{self._gpu_cost} slot(s) on gpu{self._gpu_pool.device}",
                            flush=True,
                        )
                    return fn(*args, **kwargs)
            finally:
                self.release()

        return wrapper

    def snapshot(self) -> dict[str, Any]:
        with self._cv:
            return {
                "max_concurrency": self._max,
                "running": self._running,
                "waiting": len(self._queue),
                "max_waiting": self._max_waiting,
                "policy": "fifo",
                "queue_timeout_s": self._timeout_s,
                "admitted_total": self._admitted,
                "queued_total": self._queued,
                "gpu": self._gpu_pool.snapshot() if self._gpu_pool else None,
                "gpu_cost": self._gpu_cost if self._gpu_pool else None,
            }



class GpuSlotPool:
    """Cross-process GPU admission, shared by every worker on one card.

    ConcurrencyLimiter bounds one worker. It cannot see the others: each model
    runs in its own process, so eight AF3 containers and four ESMFold requests
    each stay inside their own cap and still land on the same card together.
    Measured 2026-08-27: that pair took GPU1 from 6.9GB to 23.5GB with nothing
    in the system aware of the total.

    Slots are files under a shared directory, claimed with flock. The kernel
    drops a process's locks when it exits, so a crashed or killed worker cannot
    leak a slot the way a shared counter file would. Claiming several slots at
    once is serialised behind a short-lived gate lock, which keeps two workers
    from each grabbing half of what they need and deadlocking.

    Cost is in slots, so a slot is a unit of GPU memory: size the pool as
    (usable VRAM / slot size) and charge each job the number of slots its peak
    footprint needs.
    """

    def __init__(self, device: str, total_slots: int, root: str | None = None) -> None:
        self.device = str(device)
        self.total = max(1, int(total_slots))
        base = root or os.getenv("BOP_GPU_SLOT_ROOT", "/dev/shm/bop_gpu_slots")
        self.dir = Path(base) / f"gpu{self.device}"
        self.dir.mkdir(parents=True, exist_ok=True)
        for i in range(self.total):
            (self.dir / f"slot{i:02d}").touch(exist_ok=True)
        self._gate = self.dir / ".gate"
        self._gate.touch(exist_ok=True)

    def _try_claim(self, cost: int) -> list[int] | None:
        """One serialised attempt. Returns held fds, or None if short."""
        gate_fd = os.open(self._gate, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(gate_fd, fcntl.LOCK_EX)
            held: list[int] = []
            for i in range(self.total):
                if len(held) >= cost:
                    break
                fd = os.open(self.dir / f"slot{i:02d}", os.O_RDWR | os.O_CREAT)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    os.close(fd)
                    continue
                held.append(fd)
            if len(held) < cost:
                for fd in held:
                    os.close(fd)
                return None
            return held
        finally:
            os.close(gate_fd)

    def acquire(self, cost: int = 1, timeout_s: float = 21600.0,
                poll_s: float = 0.5) -> tuple[list[int], float]:
        """Claim `cost` slots on this card. Returns (held fds, seconds waited)."""
        cost = max(1, min(int(cost), self.total))
        started = time.monotonic()
        deadline = started + max(0.0, float(timeout_s))
        while True:
            held = self._try_claim(cost)
            if held is not None:
                return held, time.monotonic() - started
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"gpu{self.device}: waited {int(time.monotonic() - started)}s for "
                    f"{cost} of {self.total} slots"
                )
            time.sleep(poll_s)

    def release(self, held: list[int]) -> None:
        for fd in held:
            try:
                os.close(fd)          # closing drops the flock
            except OSError:
                pass

    @contextlib.contextmanager
    def slots(self, cost: int = 1, timeout_s: float = 21600.0):
        held, waited = self.acquire(cost, timeout_s)
        try:
            yield waited
        finally:
            self.release(held)

    def snapshot(self) -> dict[str, Any]:
        """Free/used counts, probed without holding anything."""
        free = 0
        for i in range(self.total):
            fd = os.open(self.dir / f"slot{i:02d}", os.O_RDWR | os.O_CREAT)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                free += 1
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                os.close(fd)
        return {"device": self.device, "total_slots": self.total,
                "free_slots": free, "used_slots": self.total - free}


#: Slots per physical card. Sized from measured footprints (2026-08-27):
#: gpu1 permanently carries ~15.8GB of resident models (ESMFold worker 14.3GB
#: + the ESM embedding service 1.5GB), so it has less room to hand out than
#: gpu0, which idles at ~1.6GB. One slot is budgeted at roughly 4GB.
_DEFAULT_GPU_SLOTS = {"0": 9, "1": 6}


def default_gpu_slots(device: str) -> int:
    """Slot count for a card. Single source of truth: every worker sizing the
    same card must agree, or one of them would hand out slots the others do
    not know exist and the cap would silently leak."""
    return _DEFAULT_GPU_SLOTS.get(str(device), 6)


def docker_gpu_flags() -> list[str]:
    """`--gpus` for a container, honouring this worker's CUDA_VISIBLE_DEVICES.

    A container does NOT inherit CUDA_VISIBLE_DEVICES the way a subprocess
    does. With a bare `--gpus all` every container sees both cards and the
    framework picks the first, so pinning the worker in systemd silently has
    no effect on the work it actually launches. Reading the variable here is
    what makes the pin real.
    """
    raw = os.getenv("CUDA_VISIBLE_DEVICES", "").strip()
    device = raw.split(",")[0].strip() if raw else ""
    if device and device.isdigit():
        return ["--gpus", f"device={device}"]
    return ["--gpus", "all"]


def worker_gpu_pool(env_prefix: str) -> "GpuSlotPool | None":
    """Slot pool for the physical card this worker is pinned to.

    Reads CUDA_VISIBLE_DEVICES, which names the *physical* device even though
    the process itself will see it as cuda:0 - the pool is shared with other
    workers, so it has to be keyed by the real card. Returns None when the
    worker is not pinned: an unpinned worker cannot know which card it will
    land on, so it must not claim slots on a card it may not use. Pin the
    worker in systemd to bring it under the card-wide cap.
    """
    raw = os.getenv("CUDA_VISIBLE_DEVICES", "").strip()
    device = raw.split(",")[0].strip() if raw else ""
    if not device or not device.isdigit():
        return None
    return gpu_slot_pool(device, env_prefix, default_gpu_slots(device))


def gpu_slot_pool(device: str, env_prefix: str, default_slots: int) -> "GpuSlotPool":
    """Pool for one card, sized by <PREFIX>_GPU<N>_SLOTS or a code default."""
    raw = os.getenv(f"{env_prefix}_GPU{device}_SLOTS", "").strip() or os.getenv(
        f"BOP_GPU{device}_SLOTS", "").strip()
    try:
        slots = int(raw) if raw else int(default_slots)
    except ValueError:
        slots = int(default_slots)
    return GpuSlotPool(device, slots)


@dataclass
class _ManagedJob:
    id: str
    proc: subprocess.Popen[str] | None = None
    cancel_callback: Callable[[], None] | None = None


@dataclass
class _JobResult:
    # RUNNING -> COMPLETED | FAILED. Kept separate from _ManagedJob (which
    # tracks the live, cancellable process/callback) so a completed job's
    # result survives being polled well after the process itself is gone.
    status: str = "RUNNING"
    output: Any = None
    error: str | None = None


class JobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, _ManagedJob] = {}
        self._results: dict[str, _JobResult] = {}
        #: Cancelled ids, kept whether or not a process exists yet, so a job
        #: still sitting in the concurrency queue can be dropped on admission.
        self._cancelled: set[str] = set()
        _JOB_MANAGERS.append(self)

    def is_cancelled(self, job_id: str) -> bool:
        with self._lock:
            return str(job_id) in self._cancelled

    def submit(self, job_id: str, fn: Callable[[], Any]) -> None:
        """Run fn() in a background thread; poll its outcome via get_status().

        fn is responsible for calling start_process/run_command internally if
        it wants the job to be cancellable mid-flight -- submit() itself only
        tracks the RUNNING/COMPLETED/FAILED result, not the process.
        """
        key = str(job_id)
        with self._lock:
            self._results[key] = _JobResult(status="RUNNING")

        def _runner() -> None:
            try:
                output = fn()
                with self._lock:
                    self._results[key] = _JobResult(status="COMPLETED", output=output)
            except Exception as exc:  # noqa: BLE001 - surface any failure to the poller
                detail = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=8)}"
                with self._lock:
                    self._results[key] = _JobResult(status="FAILED", error=detail)

        threading.Thread(target=_runner, daemon=True, name=f"job-{key}").start()

    def get_status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            result = self._results.get(str(job_id))
        if result is None:
            return {"id": job_id, "status": "NOT_FOUND"}
        return {"id": job_id, "status": result.status, "output": result.output, "error": result.error}

    def clear(self, job_id: str) -> None:
        """Drop a job's stored result once the caller has retrieved it."""
        with self._lock:
            self._results.pop(str(job_id), None)

    def status_response(self, job_id: str) -> dict[str, Any]:
        """The standard GET /status body every async worker returns.

        COMPLETED spreads the output dict's keys at the top level too, matching
        the shape the old synchronous /run response used to return directly --
        callers parse this exactly the same way regardless of which path
        produced it.
        """
        result = self.get_status(job_id)
        status = result["status"]
        if status == "COMPLETED":
            output = result.get("output") or {}
            return {"id": job_id, "status": "COMPLETED", "output": output, **output}
        if status == "FAILED":
            return {"id": job_id, "status": "FAILED", "error": result.get("error")}
        return {"id": job_id, "status": status}

    def start_process(self, job_id: str, cmd: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        kwargs.setdefault("start_new_session", True)
        proc = subprocess.Popen(cmd, **kwargs)
        with self._lock:
            self._jobs[str(job_id)] = _ManagedJob(id=str(job_id), proc=proc)
        return proc

    def register_callback(self, job_id: str, callback: Callable[[], None]) -> None:
        with self._lock:
            self._jobs[str(job_id)] = _ManagedJob(id=str(job_id), cancel_callback=callback)

    def finish(self, job_id: str) -> None:
        with self._lock:
            self._jobs.pop(str(job_id), None)

    def run_command(
        self,
        job_id: str,
        cmd: list[str],
        *,
        timeout_s: int | float | None = None,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        proc = self.start_process(
            job_id,
            cmd,
            stdout=kwargs.pop("stdout", subprocess.PIPE),
            stderr=kwargs.pop("stderr", subprocess.PIPE),
            text=kwargs.pop("text", True),
            **kwargs,
        )
        try:
            try:
                stdout, stderr = proc.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                self.cancel(job_id)
                stdout, stderr = proc.communicate()
                raise TimeoutError(
                    f"Command timed out after {timeout_s}s: {' '.join(cmd)}\n"
                    f"stdout:\n{stdout}\nstderr:\n{stderr}"
                )
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
        finally:
            self.finish(job_id)

    def cancel(self, job_id: str) -> dict[str, Any]:
        key = str(job_id)
        with self._lock:
            self._cancelled.add(key)
            job = self._jobs.get(key)
            queued = key in self._results and self._results[key].status == "RUNNING"
        if job is None:
            if queued:
                # Submitted but no subprocess yet: it is waiting in the
                # concurrency queue and will be dropped when admitted.
                return {"id": key, "cancelled": True, "status": "cancel_requested_queued"}
            return {"id": key, "cancelled": False, "status": "not_found"}

        if job.cancel_callback is not None:
            job.cancel_callback()
            self.finish(key)
            return {"id": key, "cancelled": True, "status": "cancel_requested"}

        proc = job.proc
        if proc is None:
            self.finish(key)
            return {"id": key, "cancelled": False, "status": "not_cancellable"}
        if proc.poll() is not None:
            self.finish(key)
            return {"id": key, "cancelled": False, "status": "already_finished", "returncode": proc.returncode}

        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            self.finish(key)
            return {"id": key, "cancelled": False, "status": "not_found"}
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()
        self.finish(key)
        return {"id": key, "cancelled": True, "status": "cancelled", "returncode": proc.returncode}


def terminate_current_process_later(delay_s: float = 0.2) -> None:
    def _terminate() -> None:
        os.kill(os.getpid(), signal.SIGTERM)

    timer = threading.Timer(delay_s, _terminate)
    timer.daemon = True
    timer.start()


def job_id_from_request(request: dict[str, Any]) -> str:
    raw = str(request.get("id") or "").strip()
    if raw:
        return raw
    import uuid

    return uuid.uuid4().hex


def job_id_from_query(path: str) -> str:
    """Extract ?id=<job_id> from a GET /status request path."""
    from urllib.parse import parse_qs, urlsplit

    query = parse_qs(urlsplit(path).query)
    return str((query.get("id") or [""])[0]).strip()
