"""End-to-end drill. For each scenario: start it, assert a Prometheus alert fires, assert symptoms are in Loki,
assert the agent plane does not leak fault state, apply a WRONG remediation (must not fix), apply the RIGHT one
(through the approval flow), assert recovery, reset.

Run: ./venv/bin/python scripts/drill.py [scenario ...]
"""
import re
import sys
import time

import httpx

ADMIN, OPS, PROM, LOKI = "http://localhost:8100", "http://localhost:8000", "http://localhost:9090", "http://localhost:3100"
OP = {"x-operator-key": "operator-dev-key"}
AG = {"x-api-key": "agent-dev-key"}
c = httpx.Client(timeout=30)

HEALTHY_ERR = 'sum(rate(http_requests_total{service="order-service",status=~"5.."}[30s]))/sum(rate(http_requests_total{service="order-service"}[30s]))'

# scenario -> dict(wait, alert, loki, wrong, right, healthy(fn))
PLANS = {
    "gateway-degradation": dict(wait=170, alert="HighP99Latency", loki='{service="payment-service"} |= "upstream timeout"',
        wrong=("restart_service", {"service": "payment-service"}),
        right=("failover_gateway_provider", {}), metric=HEALTHY_ERR, bad=lambda v: v > 0.1),
    "bad-deploy-payment": dict(wait=100, alert="HighErrorRate", loki='{service="payment-service"} |= "vpa_handle"',
        wrong=("restart_service", {"service": "payment-service"}),
        right=("rollback_deployment", {"service": "payment-service"}),
        metric='sum(rate(payments_total{status="failed",method="upi"}[30s]))', bad=lambda v: v > 0.3),
    "db-pool-exhaustion": dict(wait=110, alert="DBPoolSaturation", loki='{service="db-simulator"} |= "connection pool timeout"',
        wrong=("rollback_deployment", {"service": "payment-service"}),
        right=("restart_service", {"service": "db-simulator"}),
        metric='max(db_pool_in_use)/max(db_pool_size)', bad=lambda v: v > 0.9),
    "kafka-consumer-lag": dict(wait=170, alert="KafkaConsumerLagHigh", loki='{service="kafka-simulator"} |= "max.poll.interval.ms"',
        wrong=("rollback_deployment", {"service": "order-service"}),
        right=("restart_service", {"service": "kafka-simulator"}),
        metric='sum(kafka_consumergroup_lag)', bad=lambda v: v > 500),
    "gateway-outage": dict(wait=60, alert="HighErrorRate", loki='{service="payment-gateway"} |= "provider unavailable"',
        wrong=("restart_service", {"service": "payment-service"}),
        right=("failover_gateway_provider", {}), metric=HEALTHY_ERR, bad=lambda v: v > 0.3),
    "partial-instance-failure": dict(wait=60, alert=None, loki='{service="payment-service"} |= "unexpected error while processing payment"',
        wrong=("rollback_deployment", {"service": "payment-service"}),
        right=("restart_service", {"service": "payment-service"}),
        metric='max(sum by (instance) (rate(http_requests_total{service="payment-service",status=~"5.."}[30s])))', bad=lambda v: v > 0.5),
}

FAULT_WORDS = ["gateway_latency", "gateway_errors", "gateway_outage", "bad_deploy", "instance_failure",
               "db_pool_exhaustion", "db_slow_queries", "kafka_consumer", "fault", "inject", "scenario", "answer_key"]


def q(expr: str) -> float:
    r = c.get(f"{PROM}/api/v1/query", params={"query": expr}).json()["data"]["result"]
    v = float(r[0]["value"][1]) if r else 0.0
    return 0.0 if v != v else v


def firing() -> set[str]:
    return {a["labels"]["alertname"] for a in c.get(f"{PROM}/api/v1/alerts").json()["data"]["alerts"] if a["state"] == "firing"}


def loki_hits(sel: str) -> int:
    now = time.time_ns()
    r = c.get(f"{LOKI}/loki/api/v1/query_range", params={"query": sel, "limit": 5, "start": now - 300 * 10**9, "end": now}).json()
    return sum(len(s["values"]) for s in r["data"]["result"])


def leaks() -> list[str]:
    """Agent-plane GETs must not reveal injected faults."""
    found = []
    for path in ["/v1/services", "/v1/services/payment-service", "/v1/services/payment-gateway/health",
                 "/v1/dependencies/graph", "/v1/deployments", "/v1/database/metrics", "/v1/kafka/consumer-groups",
                 "/v1/actions/catalog", "/v1/incidents"]:
        body = c.get(f"{OPS}{path}", headers=AG).text.lower()
        for w in FAULT_WORDS:
            if w in body and not (w == "fault" and path == "/v1/actions/catalog"):
                found.append(f"{path}:{w}")
    return [f for f in found if not f.startswith("/v1/incidents:") and "ops-rollback" not in f]


def act(action: str, params: dict) -> dict:
    a = c.post(f"{OPS}/v1/actions", headers=AG, json={"action": action, "params": params,
               "justification": f"drill: {action}"}).json()
    if a["status"] == "pending_approval":
        a = c.post(f"{OPS}/operator/approvals/{a['id']}/approve", headers=OP).json()
    return a


def run(name: str) -> bool:
    p = PLANS[name]
    print(f"\n=== {name}")
    c.post(f"{ADMIN}/reset", headers=OP)
    c.post(f"{OPS}/operator/reset", headers=OP)
    time.sleep(20)
    baseline = q(p["metric"])
    c.post(f"{ADMIN}/scenarios/{name}/start", headers=OP)
    time.sleep(p["wait"])

    during = q(p["metric"])
    checks = {"symptom_metric": p["bad"](during), "loki_logs": loki_hits(p["loki"]) > 0}
    if p["alert"]:
        checks["alert_" + p["alert"]] = p["alert"] in firing()
    leaked = leaks()
    checks["no_fault_leak_on_agent_plane"] = not leaked
    if leaked:
        print("   leaked:", leaked)

    wrong = act(*p["wrong"])
    time.sleep(35)
    checks["wrong_remediation_does_not_fix"] = p["bad"](q(p["metric"]))
    if p["wrong"][0] == "restart_service" and p["wrong"][1].get("service") == "payment-service" and name == "partial-instance-failure":
        pass

    right = act(*p["right"])
    checks["right_action_succeeded"] = right["status"] == "succeeded"
    time.sleep(60 if name != "kafka-consumer-lag" else 45)
    after = q(p["metric"])
    checks["recovered"] = not p["bad"](after)

    ok = all(checks.values())
    print(f"   baseline={baseline:.3f} during={during:.3f} after={after:.3f} wrong={wrong['status']} right={right['status']}")
    for k, v in checks.items():
        print(f"   {'ok  ' if v else 'FAIL'} {k}")
    return ok


if __name__ == "__main__":
    names = sys.argv[1:] or list(PLANS)
    results = {n: run(n) for n in names}
    c.post(f"{ADMIN}/reset", headers=OP)
    print("\nSUMMARY")
    for n, ok in results.items():
        print(f"  {'PASS' if ok else 'FAIL'} {n}")
    sys.exit(0 if all(results.values()) else 1)
