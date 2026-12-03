"""For each fault: inject, wait, assert the PromQL signal moved and the expected log line is in Loki, clear, assert recovery.

Run: ./venv/bin/python scripts/test_faults.py [fault_name ...]
"""
import sys
import time

import httpx

ADMIN = "http://localhost:8100"
PROM = "http://localhost:9090"
LOKI = "http://localhost:3100"
OP = {"x-operator-key": "operator-dev-key"}
c = httpx.Client(timeout=15)

ERR5 = lambda svc: f'sum(rate(http_requests_total{{service="{svc}",status=~"5.."}}[30s]))/sum(rate(http_requests_total{{service="{svc}"}}[30s]))'

# name -> (inject body, signal query, predicate on value, loki selector+filter, optional extra setup)
CASES = {
    "gateway_errors": ({"kind": "gateway_errors", "params": {"error_rate": 0.6}},
                       ERR5("payment-service"), lambda v: v > 0.1,
                       '{service="payment-gateway"} |= "provider returned internal error"'),
    "gateway_outage": ({"kind": "gateway_outage"}, ERR5("order-service"), lambda v: v > 0.3,
                       '{service="payment-gateway"} |= "provider unavailable"'),
    "http_5xx": ({"kind": "http_5xx", "target": "order-service", "params": {"error_rate": 0.4}},
                 ERR5("order-service"), lambda v: v > 0.15,
                 '{service="order-service"} |= "unexpected error while creating order"'),
    "db_slow_queries": ({"kind": "db_slow_queries", "params": {"added_latency_ms": 700}},
                        'histogram_quantile(0.95, sum by (le) (rate(db_query_duration_seconds_bucket[30s])))',
                        lambda v: v > 0.4, '{service="db-simulator"} |= "slow query"'),
    "db_pool_exhaustion": ({"kind": "db_pool_exhaustion", "params": {"pool_size": 6, "leak_connections": 6}, "ramp_seconds": 20},
                           'max(db_pool_in_use) / max(db_pool_size)', lambda v: v > 0.9,
                           '{service="db-simulator"} |= "connection pool timeout"'),
    "instance_failure": ({"kind": "instance_failure", "target": "payment-service/1", "params": {"error_rate": 0.8}},
                         'max(sum by (instance) (rate(http_requests_total{service="payment-service",status=~"5.."}[30s])))',
                         lambda v: v > 0.5, '{service="payment-service"} |= "unexpected error while processing payment"'),
    "bad_deploy": ({"kind": "bad_deploy", "params": {"failing_method": "upi", "error_rate": 0.95, "bad_version": "2.14.0"}},
                   'sum(rate(payments_total{status="failed",method="upi"}[30s]))', lambda v: v > 0.3,
                   '{service="payment-service"} |= "vpa_handle"'),
}


def q(expr: str) -> float:
    r = c.get(f"{PROM}/api/v1/query", params={"query": expr}).json()["data"]["result"]
    return float(r[0]["value"][1]) if r and r[0]["value"][1] not in ("NaN",) else 0.0


def loki_hits(selector: str) -> int:
    now = time.time_ns()
    r = c.get(f"{LOKI}/loki/api/v1/query_range", params={"query": selector, "limit": 5,
              "start": now - 120 * 10**9, "end": now}).json()
    return sum(len(s["values"]) for s in r["data"]["result"])


def run(name: str) -> bool:
    body, expr, pred, logsel = CASES[name]
    baseline = q(expr)
    deployed = None
    if name == "bad_deploy":
        deployed = c.post(f"{ADMIN}/deployments", headers=OP, json={
            "service": "payment-service", "version": "2.14.0", "author": "dev.x",
            "changelog": "Refactor payment instrument construction"}).json()
    fid = c.post(f"{ADMIN}/faults", headers=OP, json=body).json()["id"]
    time.sleep(60 if name == "db_pool_exhaustion" else 45)
    during = q(expr)
    hits = loki_hits(logsel)
    c.delete(f"{ADMIN}/faults/{fid}", headers=OP)
    if deployed:
        c.post(f"{ADMIN}/reset", headers=OP)
    time.sleep(50)
    after = q(expr)
    ok_signal, ok_logs = pred(during), hits > 0
    ok_recover = after < during * 0.6 or not pred(after)
    ok = ok_signal and ok_logs and ok_recover
    print(f"{'PASS' if ok else 'FAIL'} {name}: baseline={baseline:.3f} during={during:.3f} after={after:.3f} "
          f"signal={ok_signal} loki_hits={hits} recovered={ok_recover}")
    return ok


if __name__ == "__main__":
    names = sys.argv[1:] or list(CASES)
    results = [run(n) for n in names]
    sys.exit(0 if all(results) else 1)
