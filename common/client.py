import time

import httpx
from prometheus_client import Counter, Histogram

from common.app import request_id_var
from common.logging import SERVICE

DEP_REQUESTS = Counter("dependency_requests_total", "Outbound dependency calls", ["service", "dependency", "outcome"])
DEP_LATENCY = Histogram(
    "dependency_request_duration_seconds",
    "Outbound dependency latency",
    ["service", "dependency"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)


class DependencyError(Exception):
    def __init__(self, dependency: str, kind: str, detail: str, status: int | None = None):
        super().__init__(f"{dependency}: {kind}: {detail}")
        self.dependency, self.kind, self.detail, self.status = dependency, kind, detail, status


async def call(
    client: httpx.AsyncClient,
    dependency: str,
    method: str,
    url: str,
    timeout: float,
    **kwargs,
) -> httpx.Response:
    """Outbound call with request-id propagation. Raises DependencyError on timeout/connect/5xx."""
    headers = {**kwargs.pop("headers", {}), "x-request-id": request_id_var.get()}
    start = time.perf_counter()
    outcome = "ok"
    try:
        resp = await client.request(method, url, timeout=timeout, headers=headers, **kwargs)
        if resp.status_code >= 500:
            outcome = f"http_{resp.status_code}"
            raise DependencyError(dependency, "http_error", f"status {resp.status_code}", resp.status_code)
        return resp
    except httpx.TimeoutException:
        outcome = "timeout"
        raise DependencyError(dependency, "timeout", f"timeout after {int(timeout * 1000)}ms")
    except httpx.TransportError as e:
        outcome = "connect_error"
        raise DependencyError(dependency, "connect_error", type(e).__name__)
    finally:
        DEP_REQUESTS.labels(SERVICE, dependency, outcome).inc()
        DEP_LATENCY.labels(SERVICE, dependency).observe(time.perf_counter() - start)
