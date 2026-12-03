import asyncio
import time
from collections import deque

from fastapi import HTTPException
from prometheus_client import Counter, Gauge, Histogram
from pydantic import BaseModel

from common import faults
from common.app import create_app, request_id_var
from common.latency import sleep_ms
from common.logging import get_logger

log = get_logger("db")

BASE_POOL_SIZE = 20
POOL_WAIT_TIMEOUT = 2.0
SLOW_QUERY_MS = 500
# median latency in ms per query class
QUERY_CLASSES = {"select_order": 4, "insert_order": 8, "select_payment": 5, "insert_payment": 10, "update_payment": 9}

POOL_SIZE = Gauge("db_pool_size", "Configured connection pool size")
POOL_IN_USE = Gauge("db_pool_in_use", "Connections currently checked out")
POOL_WAITING = Gauge("db_pool_waiting", "Requests waiting for a connection")
POOL_WAIT = Histogram("db_pool_wait_seconds", "Time waiting for a pooled connection",
                      buckets=(0.001, 0.005, 0.025, 0.1, 0.5, 1, 2, 5))
POOL_TIMEOUTS = Counter("db_pool_timeouts_total", "Pool acquisition timeouts")
QUERY_LATENCY = Histogram("db_query_duration_seconds", "Query latency", ["class"],
                          buckets=(0.002, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5))
QUERIES = Counter("db_queries_total", "Queries executed", ["class", "outcome"])

# runtime state: effective pool capacity is tracked manually so it can shrink/leak at runtime
state = {"capacity": BASE_POOL_SIZE, "in_use": 0, "waiting": 0, "leaked": 0}
cond = asyncio.Condition()
slow_queries: deque = deque(maxlen=200)
active_conns: dict[int, dict] = {}
_next_id = 0


async def ready_check() -> dict:
    used = state["in_use"] + state["leaked"]
    return {"pool": {"ok": used < state["capacity"], "in_use": used, "size": state["capacity"]}}


async def sync_capacity() -> None:
    """Apply db_pool_exhaustion fault: shrink capacity and/or leak connections."""
    f = faults.active("db_pool_exhaustion")
    base = BASE_POOL_SIZE
    if f:
        base = max(1, int(f.get("pool_size", 6)))
        # leaked connections are never returned; they count as checked out and can consume the whole pool
        state["leaked"] = int(f.get("leak_connections", 0) * f["intensity"])
    else:
        state["leaked"] = 0
    state["capacity"] = int(state.get("override_capacity") or base)
    state["leaked"] = min(state["leaked"], state["capacity"])
    POOL_SIZE.set(state["capacity"])
    POOL_IN_USE.set(state["in_use"] + state["leaked"])


app = create_app("db-simulator", ready_check=ready_check)


class Query(BaseModel):
    query_class: str
    caller: str = "unknown"


@app.post("/query")
async def run_query(q: Query):
    global _next_id
    if q.query_class not in QUERY_CLASSES:
        raise HTTPException(400, f"unknown query class {q.query_class}")
    await sync_capacity()

    wait_start = time.perf_counter()
    async with cond:
        state["waiting"] += 1
        POOL_WAITING.set(state["waiting"])
        try:
            await asyncio.wait_for(
                cond.wait_for(lambda: state["in_use"] + state["leaked"] < state["capacity"]),
                timeout=POOL_WAIT_TIMEOUT,
            )
        except asyncio.TimeoutError:
            POOL_TIMEOUTS.inc()
            QUERIES.labels(q.query_class, "pool_timeout").inc()
            log.error(f"connection pool timeout after {int(POOL_WAIT_TIMEOUT * 1000)}ms",
                      extra={"request_id": request_id_var.get(), "caller": q.caller,
                             "pool_in_use": state["in_use"], "pool_size": state["capacity"]})
            raise HTTPException(503, "connection pool exhausted")
        finally:
            state["waiting"] -= 1
            POOL_WAITING.set(state["waiting"])
        state["in_use"] += 1
        _next_id += 1
        conn_id = _next_id
        active_conns[conn_id] = {"id": conn_id, "caller": q.caller, "query_class": q.query_class, "since": time.time()}
        POOL_IN_USE.set(state["in_use"] + state["leaked"])
    POOL_WAIT.observe(time.perf_counter() - wait_start)

    try:
        median = QUERY_CLASSES[q.query_class]
        slow = faults.active("db_slow_queries")
        if slow and (not slow.get("query_class") or slow["query_class"] == q.query_class):
            median = median + slow.get("added_latency_ms", 800) * slow["intensity"]
        dur = await sleep_ms(median)
        QUERY_LATENCY.labels(q.query_class).observe(dur)
        QUERIES.labels(q.query_class, "ok").inc()
        if dur * 1000 >= SLOW_QUERY_MS:
            slow_queries.appendleft({"ts": time.time(), "query_class": q.query_class,
                                     "duration_ms": round(dur * 1000, 1), "caller": q.caller})
            log.warning(f"slow query {q.query_class} took {round(dur * 1000)}ms",
                        extra={"request_id": request_id_var.get(), "caller": q.caller,
                               "query_class": q.query_class, "duration_ms": round(dur * 1000, 1)})
        return {"ok": True, "duration_ms": round(dur * 1000, 2)}
    finally:
        async with cond:
            state["in_use"] -= 1
            active_conns.pop(conn_id, None)
            POOL_IN_USE.set(state["in_use"] + state["leaked"])
            cond.notify_all()


@app.get("/internal/stats")
async def stats():
    await sync_capacity()
    return {
        "pool": {"size": state["capacity"], "in_use": state["in_use"] + state["leaked"],
                 "waiting": state["waiting"]},
        "slow_queries": list(slow_queries)[:50],
        "connections": list(active_conns.values())[:100],
    }


@app.post("/internal/pool")
async def set_pool(size: int | None = None):
    """Operational control used by scale_db_pool action. size=None clears the override."""
    state["override_capacity"] = size
    await sync_capacity()
    async with cond:
        cond.notify_all()
    log.info(f"pool size set to {state['capacity']}", extra={"event": "pool_resize"})
    return {"size": state["capacity"]}
