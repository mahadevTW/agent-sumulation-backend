import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

from common import faults
from common.logging import SERVICE, get_logger

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
log = get_logger("http")

HTTP_REQUESTS = Counter("http_requests_total", "HTTP requests handled", ["service", "route", "method", "status"])
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["service", "route", "method"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
BUILD_INFO = Gauge("build_info", "Running build", ["service", "version"])
SILENT_ROUTES = {"/metrics", "/health/live", "/health/ready"}


def create_app(
    title: str,
    ready_check: Callable[[], Awaitable[dict]] | None = None,
    on_startup: Callable[[], Awaitable[None]] | None = None,
) -> FastAPI:
    def on_version_change(old: str, new: str) -> None:
        BUILD_INFO.remove(SERVICE, old)
        BUILD_INFO.labels(SERVICE, new).set(1)
        log.info(f"deployed version {new} (previous {old})", extra={"event": "version_change"})

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        BUILD_INFO.labels(SERVICE, os.getenv("SERVICE_VERSION", "0.0.0")).set(1)
        faults.version_listeners.append(on_version_change)
        tasks = [asyncio.create_task(faults.poll_forever())]
        if on_startup:
            await on_startup()
        log.info("service started", extra={"event": "startup"})
        yield
        for t in tasks:
            t.cancel()

    app = FastAPI(title=title, lifespan=lifespan)

    @app.middleware("http")
    async def observe(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        request_id_var.set(rid)
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["x-request-id"] = rid
            return response
        except Exception:
            log.exception("unhandled exception", extra={"request_id": rid, "path": request.url.path})
            return Response("internal error", status_code=500)
        finally:
            dur = time.perf_counter() - start
            route = getattr(request.scope.get("route"), "path", request.url.path)
            if route not in SILENT_ROUTES:
                HTTP_REQUESTS.labels(SERVICE, route, request.method, str(status)).inc()
                HTTP_LATENCY.labels(SERVICE, route, request.method).observe(dur)
                level = logging.ERROR if status >= 500 else logging.WARNING if status >= 400 else logging.INFO
                log.log(
                    level,
                    f"{request.method} {route} -> {status}",
                    extra={"request_id": rid, "route": route, "method": request.method,
                           "status": status, "duration_ms": round(dur * 1000, 1)},
                )

    @app.get("/metrics", include_in_schema=False)
    async def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/health/live")
    async def live():
        return {"status": "ok", "service": SERVICE}

    @app.get("/health/ready")
    async def ready(response: Response):
        checks = await ready_check() if ready_check else {}
        ok = all(v.get("ok", True) for v in checks.values())
        response.status_code = 200 if ok else 503
        return {"status": "ready" if ok else "degraded", "service": SERVICE,
                "version": os.getenv("SERVICE_VERSION", "0.0.0"), "checks": checks}

    return app
