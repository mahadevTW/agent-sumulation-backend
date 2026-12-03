import os
import time

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from common.logging import get_logger
from service import scenarios, store
from service.catalog import BASELINE_VERSIONS, FAULT_CATALOG

log = get_logger("sim-admin")
OPERATOR_KEY = os.getenv("OPERATOR_KEY", "operator-dev-key")
INTERNAL_KEY = os.getenv("INTERNAL_KEY", "internal-dev-key")

store.init()
app = FastAPI(title="IncidentPilot sim-admin (operator plane)",
              description="Fault injection, deployments and scenarios. NOT for the investigating agent.")

# (service -> ordered list of instance ids by first poll) so "payment-service/1" resolves to a stable replica
_instances: dict[str, list[str]] = {}


def operator(x_operator_key: str | None = Header(None)):
    if x_operator_key != OPERATOR_KEY:
        raise HTTPException(401, "invalid operator key")


def internal(x_internal_key: str | None = Header(None)):
    if x_internal_key != INTERNAL_KEY:
        raise HTTPException(401, "invalid internal key")


class FaultIn(BaseModel):
    kind: str
    target: str | None = None
    params: dict = {}
    ramp_seconds: float = 0


class DeployIn(BaseModel):
    service: str
    version: str
    author: str = "ci-bot"
    changelog: str = ""


def create_fault(kind: str, target: str | None, params: dict, ramp_seconds: float, scenario: str | None = None) -> dict:
    spec = FAULT_CATALOG.get(kind)
    if not spec:
        raise HTTPException(422, f"unknown fault kind {kind}; see GET /faults/catalog")
    return store.add_fault(kind, target or spec["default_target"], {**spec["params"], **params},
                           ramp_seconds, scenario)


def _matches(fault: dict, service: str, instance: str) -> bool:
    target = fault["target"]
    if "/" in target:
        svc, ordinal = target.split("/", 1)
        if svc != service:
            return False
        ids = _instances.get(service, [])
        return instance in ids and ids.index(instance) == int(ordinal) - 1
    return target == service


@app.get("/internal/state", dependencies=[Depends(internal)], include_in_schema=False)
def internal_state(service: str, instance: str):
    ids = _instances.setdefault(service, [])
    if instance not in ids:
        ids.append(instance)
    version = store.current_version(service)
    out = []
    for f in store.list_faults():
        if not _matches(f, service, instance):
            continue
        # a regression only manifests while the release that introduced it is the running version
        bad_version = f["params"].get("bad_version")
        if f["kind"] == "bad_deploy" and bad_version and bad_version != version:
            continue
        out.append(f)
    return {"faults": out, "version": version}


class RemediateIn(BaseModel):
    action: str
    service: str


@app.post("/internal/remediate", dependencies=[Depends(internal)], include_in_schema=False)
def remediate(body: RemediateIn):
    """Called by ops-api after it performed a real action. Clears faults that action genuinely fixes."""
    cleared = []
    for f in store.list_faults():
        spec = FAULT_CATALOG.get(f["kind"], {})
        base_target = f["target"].split("/")[0]
        if body.action in spec.get("cleared_by", []) and base_target == body.service:
            store.delete_faults("id=?", (f["id"],))
            cleared.append(f["kind"])
    if cleared:
        log.info(f"remediation {body.action} on {body.service} cleared {len(cleared)} fault(s)",
                 extra={"cleared": cleared})
    return {"cleared": cleared}


@app.post("/internal/rollback", dependencies=[Depends(internal)], include_in_schema=False)
def internal_rollback(service: str):
    dep = store.rollback(service)
    if not dep:
        raise HTTPException(409, "no previous version to roll back to")
    return dep


@app.get("/internal/deployments", dependencies=[Depends(internal)], include_in_schema=False)
def internal_deployments(service: str | None = None, since: float | None = None, limit: int = 50):
    return store.list_deployments(service, since, limit)


@app.get("/internal/deployments/{dep_id}", dependencies=[Depends(internal)], include_in_schema=False)
def internal_deployment(dep_id: str):
    d = store.get_deployment(dep_id)
    if not d:
        raise HTTPException(404, "deployment not found")
    return d


@app.get("/faults/catalog", dependencies=[Depends(operator)])
def catalog():
    return FAULT_CATALOG


@app.post("/faults", status_code=201, dependencies=[Depends(operator)])
def post_fault(body: FaultIn):
    f = create_fault(body.kind, body.target, body.params, body.ramp_seconds)
    log.info(f"fault {f['kind']} enabled on {f['target']}", extra={"fault_id": f["id"]})
    return f


@app.get("/faults", dependencies=[Depends(operator)])
def get_faults():
    return store.list_faults()


@app.delete("/faults/{fault_id}", dependencies=[Depends(operator)])
def delete_fault(fault_id: str):
    if not store.delete_faults("id=?", (fault_id,)):
        raise HTTPException(404, "fault not found")
    return {"deleted": fault_id}


@app.delete("/faults", dependencies=[Depends(operator)])
def clear_faults():
    return {"deleted": store.delete_faults()}


@app.post("/deployments", status_code=201, dependencies=[Depends(operator)])
def post_deployment(body: DeployIn):
    if body.service not in BASELINE_VERSIONS:
        raise HTTPException(422, f"unknown service {body.service}")
    return store.add_deployment(body.service, body.version, body.author, body.changelog)


@app.get("/deployments", dependencies=[Depends(operator)])
def get_deployments(service: str | None = None):
    return store.list_deployments(service)


@app.get("/scenarios", dependencies=[Depends(operator)])
def get_scenarios(include_answer_key: bool = False):
    return [scenarios.public_view(s, include_answer_key) for s in scenarios.load_all().values()]


@app.get("/scenarios/status", dependencies=[Depends(operator)])
def scenario_status():
    return scenarios.status()


@app.post("/scenarios/{name}/start", dependencies=[Depends(operator)])
async def start_scenario(name: str):
    try:
        out = scenarios.start(name, create_fault)
    except KeyError:
        raise HTTPException(404, f"unknown scenario {name}")
    log.info(f"scenario {name} started")
    return out


@app.post("/scenarios/stop", dependencies=[Depends(operator)])
def stop_scenario():
    return scenarios.stop()


@app.get("/scenarios/{name}/answer-key", dependencies=[Depends(operator)])
def answer_key(name: str):
    s = scenarios.load_all().get(name)
    if not s:
        raise HTTPException(404, f"unknown scenario {name}")
    return s["answer_key"]


@app.post("/reset", dependencies=[Depends(operator)])
def reset():
    scenarios.stop()
    store.reset_all()
    _instances.clear()
    return {"status": "reset", "at": time.time()}


@app.get("/health/live", include_in_schema=False)
def live():
    return {"status": "ok"}
