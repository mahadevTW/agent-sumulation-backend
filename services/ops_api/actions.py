"""Operational actions. Each performs a real change on the running environment."""
import socket

import httpx

from service import config
from common.logging import get_logger

log = get_logger("actions")

ADMIN_HDR = {"x-internal-key": config.INTERNAL_KEY}
DOCKER = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds="/var/run/docker.sock"),
                           base_url="http://docker", timeout=60)
http = httpx.AsyncClient(timeout=10)

# action -> (risk, required params, description)
CATALOG = {
    "restart_service": ("high", ["service"], "Restart all containers of a service (brief unavailability)"),
    "rollback_deployment": ("high", ["service"], "Redeploy the previous version of a service"),
    "scale_db_pool": ("low", ["size"], "Set the database connection pool size (1-100)"),
    "failover_gateway_provider": ("medium", [], "Route payment traffic to the secondary payment provider"),
    "toggle_circuit_breaker": ("low", ["state"], "Force the payment-service gateway breaker 'open', 'closed', or 'auto'"),
    "clear_consumer_lag": ("medium", [], "Skip the settlement consumer group to the log end (drops unprocessed messages)"),
}
AUTO_APPROVED = {"low"}


def describe_catalog() -> list[dict]:
    return [{"action": a, "risk": r, "required_params": p, "description": d,
             "requires_approval": r not in AUTO_APPROVED} for a, (r, p, d) in CATALOG.items()]


async def _remediated(action: str, service: str) -> list[str]:
    r = await http.post(f"{config.ADMIN_URL}/internal/remediate", headers=ADMIN_HDR,
                        json={"action": action, "service": service})
    return r.json().get("cleared", [])


async def _containers(service: str) -> list[dict]:
    flt = '{"label":["com.docker.compose.project=%s","com.docker.compose.service=%s"]}' % (config.COMPOSE_PROJECT, service)
    r = await DOCKER.get("/containers/json", params={"filters": flt})
    return r.json()


async def restart_service(service: str, **_) -> dict:
    if service not in config.SERVICES:
        raise ValueError(f"unknown service {service}")
    ids = [c["Id"] for c in await _containers(service)]
    if not ids:
        raise RuntimeError(f"no running containers for {service}")
    for cid in ids:
        r = await DOCKER.post(f"/containers/{cid}/restart", params={"t": 5})
        if r.status_code >= 300:
            raise RuntimeError(f"docker restart failed: {r.status_code}")
    cleared = await _remediated("restart_service", service)
    return {"restarted_containers": len(ids), "service": service, "faults_cleared_hint": bool(cleared)}


async def rollback_deployment(service: str, **_) -> dict:
    r = await http.post(f"{config.ADMIN_URL}/internal/rollback", headers=ADMIN_HDR, params={"service": service})
    if r.status_code != 200:
        raise RuntimeError(r.json().get("detail", "rollback failed"))
    dep = r.json()
    await _remediated("rollback_deployment", service)
    return {"service": service, "now_running": dep["version"], "deployment_id": dep["id"]}


async def scale_db_pool(size: int, **_) -> dict:
    size = int(size)
    if not 1 <= size <= 100:
        raise ValueError("size must be between 1 and 100")
    r = await http.post(f"{config.DB_URL}/internal/pool", params={"size": size})
    return r.json()


async def failover_gateway_provider(**_) -> dict:
    await _remediated("failover_gateway_provider", "payment-gateway")
    return {"provider": "secondary", "status": "traffic routed to secondary provider"}


async def toggle_circuit_breaker(state: str, **_) -> dict:
    if state not in ("open", "closed", "auto"):
        raise ValueError("state must be open, closed or auto")
    ips = {i[4][0] for i in socket.getaddrinfo("payment-service", 8080, type=socket.SOCK_STREAM)}
    for ip in ips:
        await http.post(f"http://{ip}:8080/internal/breaker", params={} if state == "auto" else {"state": state})
    return {"replicas_updated": len(ips), "state": state}


async def clear_consumer_lag(**_) -> dict:
    r = await http.post(f"{config.KAFKA_URL}/internal/skip-to-end")
    return r.json()


HANDLERS = {
    "restart_service": restart_service, "rollback_deployment": rollback_deployment,
    "scale_db_pool": scale_db_pool, "failover_gateway_provider": failover_gateway_provider,
    "toggle_circuit_breaker": toggle_circuit_breaker, "clear_consumer_lag": clear_consumer_lag,
}
