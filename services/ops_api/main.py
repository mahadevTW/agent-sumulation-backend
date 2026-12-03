import asyncio
import socket
import time

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from common.logging import get_logger
from service import actions, config, state

log = get_logger("ops-api")
state.init()
http = httpx.AsyncClient(timeout=5)
ADMIN_HDR = {"x-internal-key": config.INTERNAL_KEY}

app = FastAPI(
    title="IncidentPilot Ops API",
    description=(
        "Agent-facing operational API: service catalog, health, dependencies, deployments, database and Kafka "
        "inspection, incident history, tickets and controlled actions. Metrics and logs are queried directly from "
        "Prometheus (:9090) and Loki (:3100). Authenticate with header `x-api-key`."
    ),
    version="1.0.0",
)


def agent_auth(x_api_key: str | None = Header(None)):
    if x_api_key != config.API_KEY:
        raise HTTPException(401, "invalid or missing x-api-key")


def operator_auth(x_operator_key: str | None = Header(None)):
    if x_operator_key != config.OPERATOR_KEY:
        raise HTTPException(401, "invalid or missing x-operator-key")


def _service(name: str) -> dict:
    if name not in config.SERVICES:
        raise HTTPException(404, f"unknown service {name}")
    return config.SERVICES[name]


async def _prom(query: str) -> list[dict]:
    r = await http.get(f"{config.PROM_URL}/api/v1/query", params={"query": query})
    return r.json()["data"]["result"]


async def _replica_ips(name: str) -> list[str]:
    try:
        return sorted({i[4][0] for i in socket.getaddrinfo(name, 8080, type=socket.SOCK_STREAM)})
    except socket.gaierror:
        return []


async def _probe(ip: str) -> dict:
    t = time.perf_counter()
    try:
        r = await http.get(f"http://{ip}:8080/health/ready", timeout=2)
        body = r.json()
        return {"address": ip, "http_status": r.status_code, "status": body.get("status"),
                "version": body.get("version"), "checks": body.get("checks", {}),
                "latency_ms": round((time.perf_counter() - t) * 1000, 1)}
    except Exception as e:
        return {"address": ip, "http_status": None, "status": "unreachable", "error": type(e).__name__}


# ---------------------------------------------------------------- services

@app.get("/v1/services", dependencies=[Depends(agent_auth)], tags=["services"])
async def list_services():
    """All services with owner, tier and the currently deployed version."""
    out = []
    for name, meta in config.SERVICES.items():
        dep = (await http.get(f"{config.ADMIN_URL}/internal/deployments", headers=ADMIN_HDR,
                              params={"service": name, "limit": 1})).json()
        out.append({"name": name, **{k: meta[k] for k in ("owner", "tier", "replicas", "runbook")},
                    "version": dep[0]["version"] if dep else None})
    return out


@app.get("/v1/services/{name}", dependencies=[Depends(agent_auth)], tags=["services"])
async def get_service(name: str):
    meta = _service(name)
    dep = (await http.get(f"{config.ADMIN_URL}/internal/deployments", headers=ADMIN_HDR,
                          params={"service": name, "limit": 1})).json()
    return {"name": name, **meta, "version": dep[0]["version"] if dep else None,
            "last_deployed_at": dep[0]["deployed_at"] if dep else None}


@app.get("/v1/services/{name}/health", dependencies=[Depends(agent_auth)], tags=["services"])
async def service_health(name: str):
    """Deep health: per-replica readiness probe plus Prometheus scrape status."""
    _service(name)
    ips = await _replica_ips(name)
    replicas = await asyncio.gather(*[_probe(ip) for ip in ips])
    up = await _prom(f'up{{job="{name}"}}')
    healthy = bool(replicas) and all(r["http_status"] == 200 for r in replicas)
    return {"service": name, "healthy": healthy,
            "replicas": replicas, "scrape_up": [{"instance": u["metric"]["instance"], "up": u["value"][1] == "1"} for u in up]}


@app.get("/v1/services/{name}/dependencies", dependencies=[Depends(agent_auth)], tags=["services"])
async def service_dependencies(name: str):
    meta = _service(name)
    observed = await _prom(f'sum by (dependency) (rate(dependency_requests_total{{service="{name}"}}[5m])) > 0')
    callers = [s for s, m in config.SERVICES.items() if name in m["dependencies"]]
    return {"service": name, "declared_dependencies": meta["dependencies"],
            "observed_dependencies": sorted(o["metric"]["dependency"] for o in observed),
            "depended_on_by": callers}


@app.get("/v1/dependencies/graph", dependencies=[Depends(agent_auth)], tags=["services"])
async def dependency_graph():
    obs = await _prom("sum by (service, dependency) (rate(dependency_requests_total[5m])) > 0")
    edges = {(o["metric"]["service"], o["metric"]["dependency"]): float(o["value"][1]) for o in obs}
    declared = {(s, d) for s, m in config.SERVICES.items() for d in m["dependencies"]}
    return {"nodes": list(config.SERVICES),
            "edges": [{"from": a, "to": b, "declared": (a, b) in declared, "observed_rps": round(edges.get((a, b), 0), 2)}
                      for a, b in sorted(declared | set(edges))]}


# ---------------------------------------------------------------- deployments

@app.get("/v1/deployments", dependencies=[Depends(agent_auth)], tags=["deployments"])
async def deployments(service: str | None = None, since: float | None = None, limit: int = 50):
    """Deployment history, newest first. `since` is a unix timestamp."""
    r = await http.get(f"{config.ADMIN_URL}/internal/deployments", headers=ADMIN_HDR,
                       params={k: v for k, v in {"service": service, "since": since, "limit": limit}.items() if v is not None})
    return r.json()


@app.get("/v1/deployments/{dep_id}", dependencies=[Depends(agent_auth)], tags=["deployments"])
async def deployment(dep_id: str):
    r = await http.get(f"{config.ADMIN_URL}/internal/deployments/{dep_id}", headers=ADMIN_HDR)
    if r.status_code == 404:
        raise HTTPException(404, "deployment not found")
    return r.json()


# ---------------------------------------------------------------- database & kafka

@app.get("/v1/database/metrics", dependencies=[Depends(agent_auth)], tags=["database"])
async def database_metrics():
    s = (await http.get(f"{config.DB_URL}/internal/stats")).json()
    p95 = await _prom('histogram_quantile(0.95, sum by (class, le) (rate(db_query_duration_seconds_bucket[1m])))')
    qps = await _prom("sum(rate(db_queries_total[1m]))")
    timeouts = await _prom("sum(rate(db_pool_timeouts_total[1m]))")
    return {"pool": {k: s["pool"][k] for k in ("size", "in_use", "waiting")},
            "utilisation": round(s["pool"]["in_use"] / max(1, s["pool"]["size"]), 3),
            "queries_per_sec": round(float(qps[0]["value"][1]), 2) if qps else 0,
            "pool_timeouts_per_sec": round(float(timeouts[0]["value"][1]), 3) if timeouts else 0,
            "query_p95_seconds": {x["metric"]["class"]: round(float(x["value"][1]), 4)
                                  for x in p95 if x["value"][1] != "NaN"}}


@app.get("/v1/database/connections", dependencies=[Depends(agent_auth)], tags=["database"])
async def database_connections():
    s = (await http.get(f"{config.DB_URL}/internal/stats")).json()
    now = time.time()
    return {"pool_size": s["pool"]["size"], "in_use": s["pool"]["in_use"], "waiting": s["pool"]["waiting"],
            "connections": [{"id": c["id"], "caller": c["caller"], "query_class": c["query_class"],
                             "held_seconds": round(now - c["since"], 2)} for c in s["connections"]]}


@app.get("/v1/database/slow-queries", dependencies=[Depends(agent_auth)], tags=["database"])
async def database_slow_queries(limit: int = 20):
    s = (await http.get(f"{config.DB_URL}/internal/stats")).json()
    return s["slow_queries"][:limit]


@app.get("/v1/kafka/consumer-groups", dependencies=[Depends(agent_auth)], tags=["kafka"])
async def kafka_groups():
    return (await http.get(f"{config.KAFKA_URL}/internal/consumer-groups")).json()


@app.get("/v1/kafka/consumer-groups/{group}/lag", dependencies=[Depends(agent_auth)], tags=["kafka"])
async def kafka_group_lag(group: str):
    for g in (await http.get(f"{config.KAFKA_URL}/internal/consumer-groups")).json():
        if g["group"] == group:
            return g
    raise HTTPException(404, "consumer group not found")


# ---------------------------------------------------------------- incidents & tickets

@app.get("/v1/incidents", dependencies=[Depends(agent_auth)], tags=["incidents"])
async def incidents(service: str | None = None, q: str | None = None, limit: int = 50):
    """Past incidents with root cause and resolution. `q` does a text search."""
    return state.list_incidents(service, q, limit)


@app.get("/v1/incidents/{incident_id}", dependencies=[Depends(agent_auth)], tags=["incidents"])
async def incident(incident_id: str):
    i = state.get_incident(incident_id)
    if not i:
        raise HTTPException(404, "incident not found")
    return i


class TicketIn(BaseModel):
    title: str
    description: str
    severity: str = Field("sev3", pattern="^sev[1-4]$")
    service: str | None = None
    evidence: list[str] = []


class TicketPatch(BaseModel):
    status: str | None = Field(None, pattern="^(open|investigating|mitigated|resolved)$")
    description: str | None = None
    severity: str | None = Field(None, pattern="^sev[1-4]$")
    evidence: list[str] | None = None


@app.post("/v1/tickets", status_code=201, dependencies=[Depends(agent_auth)], tags=["tickets"])
async def create_ticket(t: TicketIn):
    return state.create_ticket(t.title, t.description, t.severity, t.service, t.evidence)


@app.get("/v1/tickets", dependencies=[Depends(agent_auth)], tags=["tickets"])
async def tickets(status: str | None = None):
    return state.list_tickets(status)


@app.patch("/v1/tickets/{ticket_id}", dependencies=[Depends(agent_auth)], tags=["tickets"])
async def patch_ticket(ticket_id: str, p: TicketPatch):
    t = state.update_ticket(ticket_id, p.model_dump())
    if not t:
        raise HTTPException(404, "ticket not found")
    return t


# ---------------------------------------------------------------- actions

class ActionIn(BaseModel):
    action: str
    params: dict = {}
    justification: str = Field(..., min_length=10, description="Why this action; shown to the approver")


async def _execute(act: dict) -> dict:
    try:
        result = await actions.HANDLERS[act["action"]](**act["params"])
        log.info(f"action {act['action']} executed", extra={"action_id": act["id"], "params": act["params"]})
        return state.set_action(act["id"], status="succeeded", result=result, executed_at=time.time())
    except Exception as e:
        log.error(f"action {act['action']} failed: {e}", extra={"action_id": act["id"]})
        return state.set_action(act["id"], status="failed", result={"error": str(e)}, executed_at=time.time())


@app.get("/v1/actions/catalog", dependencies=[Depends(agent_auth)], tags=["actions"])
async def action_catalog():
    return actions.describe_catalog()


@app.post("/v1/actions", status_code=202, dependencies=[Depends(agent_auth)], tags=["actions"])
async def request_action(a: ActionIn):
    """Low-risk actions run immediately. Higher-risk actions return status `pending_approval`
    and run only after a human approves via the operator plane."""
    spec = actions.CATALOG.get(a.action)
    if not spec:
        raise HTTPException(422, f"unknown action {a.action}; see GET /v1/actions/catalog")
    missing = [p for p in spec[1] if p not in a.params]
    if missing:
        raise HTTPException(422, f"missing params: {missing}")
    if "service" in a.params and a.params["service"] not in config.SERVICES:
        raise HTTPException(422, f"unknown service {a.params['service']}")
    risk = spec[0]
    needs_approval = risk not in actions.AUTO_APPROVED
    act = state.create_action(a.action, a.params, a.justification, risk,
                              "pending_approval" if needs_approval else "approved")
    log.warning(f"action requested: {a.action}", extra={"action_id": act["id"], "risk": risk, "params": a.params})
    return act if needs_approval else await _execute(act)


@app.get("/v1/actions", dependencies=[Depends(agent_auth)], tags=["actions"])
async def list_actions(status: str | None = None):
    return state.list_actions(status)


@app.get("/v1/actions/{action_id}", dependencies=[Depends(agent_auth)], tags=["actions"])
async def get_action(action_id: str):
    a = state.get_action(action_id)
    if not a:
        raise HTTPException(404, "action not found")
    return a


# ---------------------------------------------------------------- operator plane: approvals (separate key)

@app.get("/operator/approvals", dependencies=[Depends(operator_auth)], tags=["operator"])
async def pending_approvals():
    return state.list_actions("pending_approval")


@app.post("/operator/approvals/{action_id}/approve", dependencies=[Depends(operator_auth)], tags=["operator"])
async def approve(action_id: str):
    a = state.get_action(action_id)
    if not a:
        raise HTTPException(404, "action not found")
    if a["status"] != "pending_approval":
        raise HTTPException(409, f"action is {a['status']}")
    a = state.set_action(action_id, status="approved", decided_at=time.time())
    return await _execute(a)


@app.post("/operator/approvals/{action_id}/reject", dependencies=[Depends(operator_auth)], tags=["operator"])
async def reject(action_id: str):
    a = state.get_action(action_id)
    if not a:
        raise HTTPException(404, "action not found")
    if a["status"] != "pending_approval":
        raise HTTPException(409, f"action is {a['status']}")
    return state.set_action(action_id, status="rejected", decided_at=time.time())


@app.post("/operator/reset", dependencies=[Depends(operator_auth)], tags=["operator"])
async def reset():
    state.reset()
    return {"status": "reset"}


@app.get("/health/live", include_in_schema=False)
async def live():
    return {"status": "ok"}
