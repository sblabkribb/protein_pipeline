#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import select
import socket
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request


def split_upstreams(raw: str | None) -> list[str]:
    text = str(raw or "").replace("\n", ",").replace(";", ",")
    upstreams = [part.strip().rstrip("/") for part in text.split(",") if part.strip()]
    if not upstreams:
        raise ValueError("at least one upstream URL is required")
    return upstreams


class QueueTimeout(TimeoutError):
    pass


class QueueCancelled(RuntimeError):
    pass


class PendingRequest:
    def __init__(self, job_id: str | None) -> None:
        self.job_id = job_id
        self.cancelled = False


class RoundRobinState:
    def __init__(self, upstreams: list[str], *, max_active: int | None = None) -> None:
        if not upstreams:
            raise ValueError("upstreams must not be empty")
        self.upstreams = tuple(upstream.rstrip("/") for upstream in upstreams)
        active_limit = int(max_active or len(self.upstreams))
        self.max_active = max(1, min(active_limit, len(self.upstreams)))
        self._condition = threading.Condition(threading.Lock())
        self._next = 0
        self._job_upstreams: dict[str, str] = {}
        self._active_upstreams: set[str] = set()
        self._pending: deque[PendingRequest] = deque()
        self._pending_by_job: dict[str, PendingRequest] = {}

    def next_upstream(self) -> str:
        with self._condition:
            upstream = self.upstreams[self._next % len(self.upstreams)]
            self._next += 1
            return upstream

    def _remove_pending_locked(self, request: PendingRequest) -> None:
        try:
            self._pending.remove(request)
        except ValueError:
            pass
        if request.job_id and self._pending_by_job.get(request.job_id) is request:
            self._pending_by_job.pop(request.job_id, None)

    def _available_upstream_locked(self, exclude: set[str] | None = None) -> str | None:
        excluded = exclude or set()
        if len(self._active_upstreams) >= self.max_active:
            return None
        for _ in range(len(self.upstreams)):
            upstream = self.upstreams[self._next % len(self.upstreams)]
            self._next += 1
            if upstream in excluded:
                continue
            if upstream in self._active_upstreams:
                continue
            return upstream
        return None

    def acquire_upstream(
        self,
        job_id: str | None = None,
        *,
        queue_timeout_s: float | None = None,
        exclude: set[str] | None = None,
    ) -> str:
        key = str(job_id or "").strip() or None
        request = PendingRequest(job_id=key)
        deadline = None if queue_timeout_s is None else time.monotonic() + max(0.0, float(queue_timeout_s))
        with self._condition:
            self._pending.append(request)
            if key:
                self._pending_by_job[key] = request
            while True:
                if request.cancelled:
                    self._remove_pending_locked(request)
                    self._condition.notify_all()
                    raise QueueCancelled(f"queued job {key or '<anonymous>'} was cancelled")
                is_head = bool(self._pending) and self._pending[0] is request
                if is_head:
                    upstream = self._available_upstream_locked(exclude)
                    if upstream is not None:
                        self._pending.popleft()
                        if key:
                            self._pending_by_job.pop(key, None)
                        self._active_upstreams.add(upstream)
                        self._condition.notify_all()
                        return upstream
                if deadline is None:
                    self._condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._remove_pending_locked(request)
                    self._condition.notify_all()
                    raise QueueTimeout(f"timed out waiting for an available upstream for {key or '<anonymous>'}")
                self._condition.wait(remaining)

    def release_upstream(self, upstream: str) -> None:
        key = upstream.rstrip("/")
        with self._condition:
            self._active_upstreams.discard(key)
            self._condition.notify_all()

    def cancel_pending(self, job_id: str) -> bool:
        key = str(job_id or "").strip()
        if not key:
            return False
        with self._condition:
            request = self._pending_by_job.get(key)
            if request is None:
                return False
            request.cancelled = True
            self._remove_pending_locked(request)
            self._condition.notify_all()
            return True

    def queue_metrics(self) -> dict[str, Any]:
        with self._condition:
            return {
                "policy": "fifo",
                "upstream_concurrency": 1,
                "upstream_count": len(self.upstreams),
                "max_active": self.max_active,
                "active": len(self._active_upstreams),
                "pending": len(self._pending),
                "active_upstreams": sorted(self._active_upstreams),
                "known_jobs": len(self._job_upstreams),
            }

    def record_job(self, job_id: str, upstream: str) -> None:
        key = str(job_id or "").strip()
        if not key:
            return
        with self._condition:
            self._job_upstreams[key] = upstream.rstrip("/")

    def forget_job(self, job_id: str) -> None:
        key = str(job_id or "").strip()
        if not key:
            return
        with self._condition:
            self._job_upstreams.pop(key, None)

    def job_upstream(self, job_id: str) -> str | None:
        key = str(job_id or "").strip()
        if not key:
            return None
        with self._condition:
            return self._job_upstreams.get(key)


def _json_body(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _read_json_bytes(body: bytes) -> dict[str, Any] | None:
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _job_id_from_body(body: bytes) -> str | None:
    data = _read_json_bytes(body)
    if not isinstance(data, dict):
        return None
    raw = data.get("id")
    return str(raw).strip() if raw is not None and str(raw).strip() else None


def _job_id_from_response(body: bytes) -> str | None:
    data = _read_json_bytes(body)
    if not isinstance(data, dict):
        return None
    raw = data.get("id")
    return str(raw).strip() if raw is not None and str(raw).strip() else None


def _headers_for_upstream(inbound_headers: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    inbound = inbound_headers or {}
    auth = inbound.get("Authorization") or inbound.get("authorization")
    if auth:
        headers["Authorization"] = auth
    return headers


def _proxy_http(
    url: str,
    method: str,
    body: bytes | None,
    *,
    timeout_s: float,
    inbound_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers=_headers_for_upstream(inbound_headers),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as response:
            return int(response.status), dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), dict(exc.headers.items()), exc.read()


class _RequestContext:
    """Shared, mutable per-request state observed by the disconnect watcher."""

    def __init__(self, job_id: str | None = None, body: bytes = b"") -> None:
        self.job_id = job_id
        self.body = body
        self.upstream: str | None = None
        self.done = threading.Event()


def _socket_is_alive(conn: Any, *, poll_s: float) -> bool:
    """Return False once the inbound peer has closed (FIN/EOF) or the socket is dead."""
    try:
        ready, _, _ = select.select([conn], [], [], poll_s)
    except (OSError, ValueError):
        return False
    if not ready:
        return True
    try:
        peek = conn.recv(1, socket.MSG_PEEK)
    except (BlockingIOError, InterruptedError):
        return True
    except OSError:
        return False
    return peek != b""


def _cancel_inflight(state: RoundRobinState, ctx: "_RequestContext", *, timeout_s: float) -> None:
    """Release the work tied to a request whose client has disconnected."""
    job_id = ctx.job_id
    upstream = ctx.upstream
    if upstream is None:
        # Still queued (or not yet dispatched): drop it from the FIFO by job id.
        if job_id and state.cancel_pending(job_id):
            return
        upstream = state.job_upstream(job_id) if job_id else None
    if upstream is None:
        return
    # Already dispatched: cancel the worker job so it stops burning the GPU. The
    # worker's /run then returns, which lets forward_run's finally release the slot.
    try:
        _proxy_http(f"{upstream}/cancel", "POST", ctx.body, timeout_s=timeout_s)
    except urllib.error.URLError:
        pass
    finally:
        if job_id:
            state.forget_job(job_id)


def _disconnect_watcher(
    is_alive: "Callable[[], bool]",
    ctx: "_RequestContext",
    state: RoundRobinState,
    *,
    timeout_s: float,
    poll_s: float = 1.0,
) -> None:
    """Watch the inbound connection; cancel the in-flight request if the client vanishes."""
    while not ctx.done.wait(poll_s):
        if not is_alive():
            _cancel_inflight(state, ctx, timeout_s=timeout_s)
            return


def forward_run(
    state: RoundRobinState,
    body: bytes,
    *,
    timeout_s: float,
    queue_timeout_s: float | None = None,
    inbound_headers: dict[str, str] | None = None,
    ctx: "_RequestContext | None" = None,
) -> tuple[int, dict[str, str], bytes]:
    request_job_id = _job_id_from_body(body)
    if ctx is not None:
        ctx.job_id = request_job_id or ctx.job_id
        if not ctx.body:
            ctx.body = body
    errors: list[str] = []
    attempted: set[str] = set()
    while len(attempted) < len(state.upstreams):
        upstream: str | None = None
        try:
            upstream = state.acquire_upstream(
                request_job_id,
                queue_timeout_s=queue_timeout_s,
                exclude=attempted,
            )
            if ctx is not None:
                ctx.upstream = upstream
            if request_job_id:
                state.record_job(request_job_id, upstream)
            status, headers, data = _proxy_http(
                f"{upstream}/run",
                "POST",
                body,
                timeout_s=timeout_s,
                inbound_headers=inbound_headers,
            )
        except urllib.error.URLError as exc:
            if upstream:
                attempted.add(upstream)
                errors.append(f"{upstream}: {exc}")
            if request_job_id:
                state.forget_job(request_job_id)
            continue
        except QueueCancelled as exc:
            return (
                HTTPStatus.OK,
                {"Content-Type": "application/json"},
                _json_body({"id": request_job_id, "cancelled": True, "status": "CANCELLED", "error": str(exc)}),
            )
        except QueueTimeout as exc:
            return (
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"Content-Type": "application/json"},
                _json_body({"id": request_job_id, "ok": False, "status": "FAILED", "error": str(exc), "queue": state.queue_metrics()}),
            )
        finally:
            if upstream:
                state.release_upstream(upstream)
        response_job_id = _job_id_from_response(data)
        if response_job_id:
            state.record_job(response_job_id, upstream)
        return status, headers, data
    return (
        HTTPStatus.BAD_GATEWAY,
        {"Content-Type": "application/json"},
        _json_body({"ok": False, "status": "FAILED", "error": "all upstreams unavailable", "upstream_errors": errors}),
    )


def forward_cancel(
    state: RoundRobinState,
    body: bytes,
    *,
    timeout_s: float,
    inbound_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    job_id = _job_id_from_body(body)
    if job_id and state.cancel_pending(job_id):
        return (
            HTTPStatus.OK,
            {"Content-Type": "application/json"},
            _json_body({"id": job_id, "cancelled": True, "status": "cancelled_pending"}),
        )
    upstream = state.job_upstream(job_id or "") if job_id else None
    upstreams = [upstream] if upstream else list(state.upstreams)
    responses: list[dict[str, Any]] = []
    errors: list[str] = []
    for target in upstreams:
        if target is None:
            continue
        try:
            status, headers, data = _proxy_http(
                f"{target}/cancel",
                "POST",
                body,
                timeout_s=timeout_s,
                inbound_headers=inbound_headers,
            )
        except urllib.error.URLError as exc:
            errors.append(f"{target}: {exc}")
            continue
        parsed = _read_json_bytes(data) or {}
        responses.append({"upstream": target, "status_code": status, "response": parsed})
        if isinstance(parsed, dict) and parsed.get("cancelled") is True:
            return status, headers, data
        if upstream:
            return status, headers, data
    return (
        HTTPStatus.OK,
        {"Content-Type": "application/json"},
        _json_body({"id": job_id, "cancelled": False, "status": "not_found", "responses": responses, "errors": errors}),
    )


def _get_json(url: str, *, timeout_s: float) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=timeout_s) as response:
        data = json.loads(response.read().decode("utf-8") or "{}")
    return data if isinstance(data, dict) else {}


def health_payload(state: RoundRobinState, *, timeout_s: float) -> dict[str, Any]:
    statuses: list[dict[str, Any]] = []
    ready = False
    for upstream in state.upstreams:
        try:
            payload = _get_json(f"{upstream.rstrip('/')}/healthz", timeout_s=timeout_s)
            upstream_ready = bool(payload.get("ready"))
            ready = ready or upstream_ready
            statuses.append({"upstream": upstream, "ok": bool(payload.get("ok", True)), "ready": upstream_ready})
        except Exception as exc:
            statuses.append({"upstream": upstream, "ok": False, "ready": False, "error": str(exc)})
    return {
        "ok": True,
        "ready": ready,
        "model": "colabfold_lb",
        "upstreams": statuses,
        "queue": state.queue_metrics(),
    }


def _write_response(
    handler: BaseHTTPRequestHandler,
    status: int,
    headers: dict[str, str],
    body: bytes,
) -> None:
    handler.send_response(int(status))
    content_type = headers.get("Content-Type") or headers.get("content-type") or "application/json"
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class RoundRobinProxyHandler(BaseHTTPRequestHandler):
    server_version = "RoundRobinHTTPProxy/1.0"
    state: RoundRobinState
    timeout_s: float
    queue_timeout_s: float
    health_timeout_s: float

    def setup(self) -> None:
        super().setup()
        # Enable TCP keepalive so a hard-dropped client (no FIN) is still detected
        # within a couple of minutes, which wakes the disconnect watcher.
        try:
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
            if hasattr(socket, "TCP_KEEPINTVL"):
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 15)
            if hasattr(socket, "TCP_KEEPCNT"):
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 4)
        except OSError:
            pass

    def do_GET(self) -> None:
        if self.path.rstrip("/") not in {"/healthz", "/status"}:
            _write_response(self, HTTPStatus.NOT_FOUND, {"Content-Type": "application/json"}, _json_body({"ok": False, "error": "not found"}))
            return
        body = _json_body(health_payload(self.state, timeout_s=self.health_timeout_s))
        _write_response(self, HTTPStatus.OK, {"Content-Type": "application/json"}, body)

    def do_POST(self) -> None:
        path = self.path.rstrip("/")
        if path not in {"/run", "/cancel"}:
            _write_response(self, HTTPStatus.NOT_FOUND, {"Content-Type": "application/json"}, _json_body({"ok": False, "error": "not found"}))
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        inbound_headers = {str(k): str(v) for k, v in self.headers.items()}
        if path == "/run":
            ctx = _RequestContext(job_id=_job_id_from_body(body), body=body)
            watcher = threading.Thread(
                target=_disconnect_watcher,
                args=(lambda: _socket_is_alive(self.connection, poll_s=0.0), ctx, self.state),
                kwargs={"timeout_s": self.timeout_s},
                daemon=True,
            )
            watcher.start()
            try:
                status, headers, data = forward_run(
                    self.state,
                    body,
                    timeout_s=self.timeout_s,
                    queue_timeout_s=self.queue_timeout_s,
                    inbound_headers=inbound_headers,
                    ctx=ctx,
                )
            finally:
                ctx.done.set()
        else:
            status, headers, data = forward_cancel(
                self.state,
                body,
                timeout_s=self.timeout_s,
                inbound_headers=inbound_headers,
            )
        try:
            _write_response(self, status, headers, data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            # Client already gone; the watcher has handled cancellation.
            pass

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("COLABFOLD_LB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("COLABFOLD_LB_PORT", "18160")))
    parser.add_argument(
        "--upstreams",
        default=os.getenv("COLABFOLD_LB_UPSTREAMS", "http://127.0.0.1:18161,http://127.0.0.1:18163"),
    )
    parser.add_argument("--timeout-s", type=float, default=float(os.getenv("COLABFOLD_LB_TIMEOUT_S", "5400")))
    parser.add_argument("--queue-timeout-s", type=float, default=float(os.getenv("COLABFOLD_LB_QUEUE_TIMEOUT_S", "21600")))
    parser.add_argument("--health-timeout-s", type=float, default=float(os.getenv("COLABFOLD_LB_HEALTH_TIMEOUT_S", "5")))
    parser.add_argument("--max-active", type=int, default=int(os.getenv("COLABFOLD_LB_MAX_ACTIVE", "0") or "0"))
    args = parser.parse_args()

    upstreams = split_upstreams(args.upstreams)
    max_active = int(args.max_active) if int(args.max_active) > 0 else len(upstreams)
    RoundRobinProxyHandler.state = RoundRobinState(upstreams, max_active=max_active)
    RoundRobinProxyHandler.timeout_s = float(args.timeout_s)
    RoundRobinProxyHandler.queue_timeout_s = float(args.queue_timeout_s)
    RoundRobinProxyHandler.health_timeout_s = float(args.health_timeout_s)
    server = ThreadingHTTPServer((args.host, int(args.port)), RoundRobinProxyHandler)
    print(
        f"listening: http://{args.host}:{args.port} -> {','.join(upstreams)} "
        f"(queue=fifo max_active={RoundRobinProxyHandler.state.max_active})",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
