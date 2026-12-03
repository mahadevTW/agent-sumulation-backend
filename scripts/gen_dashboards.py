"""Generate Grafana dashboard JSON into observability/grafana/dashboards/.

Run: ./venv/bin/python scripts/gen_dashboards.py
"""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "observability" / "grafana" / "dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}

_id = 0


def _next() -> int:
    global _id
    _id += 1
    return _id


def panel(title, exprs, x, y, w=8, h=7, unit="short", kind="timeseries", ds=PROM, legends=None, extra=None):
    targets = []
    for i, e in enumerate(exprs if isinstance(exprs, list) else [exprs]):
        t = {"refId": chr(65 + i), "expr": e, "datasource": ds}
        if legends:
            t["legendFormat"] = legends[i]
        elif ds is PROM:
            t["legendFormat"] = "{{service}}"
        targets.append(t)
    p = {"id": _next(), "title": title, "type": kind, "datasource": ds, "targets": targets,
         "gridPos": {"x": x, "y": y, "w": w, "h": h}, "fieldConfig": {"defaults": {"unit": unit}, "overrides": []}}
    if extra:
        p.update(extra)
    return p


def logs_panel(title, expr, x, y, w=24, h=9):
    return {"id": _next(), "title": title, "type": "logs", "datasource": LOKI,
            "targets": [{"refId": "A", "expr": expr, "datasource": LOKI}],
            "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "options": {"showTime": True, "wrapLogMessage": True, "enableLogDetails": True, "sortOrder": "Descending"}}


def row(title, y):
    return {"id": _next(), "type": "row", "title": title, "collapsed": False, "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}}


def dashboard(uid, title, panels, refresh="5s"):
    return {"uid": uid, "title": title, "tags": ["incidentpilot"], "timezone": "browser", "schemaVersion": 41,
            "version": 1, "refresh": refresh, "time": {"from": "now-15m", "to": "now"}, "panels": panels,
            "templating": {"list": []}, "annotations": {"list": []}}


APP = 'service=~"order-service|payment-service|payment-gateway|db-simulator"'
WIN = "[1m]"


def overview():
    p = [row("Golden signals", 0)]
    p.append(panel("Request throughput (req/s)", f'sum by (service) (rate(http_requests_total{{{APP}}}{WIN}))', 0, 1, unit="reqps"))
    p.append(panel("HTTP 5xx error rate", f'sum by (service) (rate(http_requests_total{{{APP},status=~"5.."}}{WIN})) / sum by (service) (rate(http_requests_total{{{APP}}}{WIN}))', 8, 1, unit="percentunit"))
    p.append(panel("Service availability (up)", 'min by (job) (up)', 16, 1, kind="stat", legends=["{{job}}"],
                   extra={"options": {"colorMode": "background", "textMode": "value_and_name"},
                          "fieldConfig": {"defaults": {"mappings": [{"type": "value", "options": {"0": {"text": "DOWN", "color": "red"}, "1": {"text": "UP", "color": "green"}}}], "unit": "short"}, "overrides": []}}))
    p.append(row("Latency", 8))
    for i, (q, name) in enumerate([(0.5, "P50"), (0.95, "P95"), (0.99, "P99")]):
        p.append(panel(f"{name} latency", f'histogram_quantile({q}, sum by (service, le) (rate(http_request_duration_seconds_bucket{{{APP}}}{WIN})))', i * 8, 9, unit="s"))
    p.append(row("Business", 16))
    p.append(panel("Payment outcomes (per sec)", 'sum by (status) (rate(payments_total[1m]))', 0, 17, w=12, legends=["{{status}}"], unit="ops"))
    p.append(panel("Payment success ratio (excl. customer declines)",
                   'sum(rate(payments_total{status="success"}[1m])) / sum(rate(payments_total{status=~"success|failed"}[1m]))', 12, 17, w=12, unit="percentunit", legends=["success ratio"]))
    p.append(row("Recent errors", 24))
    p.append(logs_panel("ERROR logs (all services)", '{level="ERROR", service=~"order-service|payment-service|payment-gateway|db-simulator"}', 0, 25))
    return dashboard("ip-overview", "IncidentPilot / Overview", p)


def services():
    p = [row("Dependency health", 0)]
    p.append(panel("Dependency call error ratio", 'sum by (service, dependency) (rate(dependency_requests_total{outcome!="ok"}[1m])) / sum by (service, dependency) (rate(dependency_requests_total[1m]))', 0, 1, w=12, unit="percentunit", legends=["{{service}} -> {{dependency}}"]))
    p.append(panel("Dependency p95 latency", 'histogram_quantile(0.95, sum by (service, dependency, le) (rate(dependency_request_duration_seconds_bucket[1m])))', 12, 1, w=12, unit="s", legends=["{{service}} -> {{dependency}}"]))
    p.append(panel("Dependency failures by outcome", 'sum by (dependency, outcome) (rate(dependency_requests_total{outcome!="ok"}[1m]))', 0, 8, w=12, legends=["{{dependency}}: {{outcome}}"], unit="ops"))
    p.append(panel("Circuit breaker state (0=closed 2=open)", 'max by (dependency, instance) (circuit_breaker_state)', 12, 8, w=12, legends=["{{dependency}} {{instance}}"]))
    p.append(row("Per-instance", 15))
    p.append(panel("payment-service req/s by instance", 'sum by (instance) (rate(http_requests_total{service="payment-service"}[1m]))', 0, 16, w=12, unit="reqps", legends=["{{instance}}"]))
    p.append(panel("payment-service 5xx by instance", 'sum by (instance) (rate(http_requests_total{service="payment-service",status=~"5.."}[1m]))', 12, 16, w=12, unit="reqps", legends=["{{instance}}"]))
    p.append(panel("Gateway charge outcomes", 'sum by (outcome) (rate(gateway_charges_total[1m]))', 0, 23, w=12, legends=["{{outcome}}"], unit="ops"))
    p.append(panel("Deployed versions", 'build_info', 12, 23, w=12, kind="table",
                   extra={"options": {"showHeader": True}, "transformations": [{"id": "labelsToFields"}]}))
    p.append(row("Logs", 30))
    p.append(logs_panel("Service logs (WARN+ERROR)", '{level=~"WARNING|ERROR"}', 0, 31))
    return dashboard("ip-services", "IncidentPilot / Services & Dependencies", p)


def database():
    p = [row("Connection pool", 0)]
    p.append(panel("Pool in use vs size", ['db_pool_in_use', 'db_pool_size', 'db_pool_waiting'], 0, 1, legends=["in use", "size", "waiting"]))
    p.append(panel("Pool utilisation", 'db_pool_in_use / db_pool_size', 8, 1, unit="percentunit", legends=["utilisation"]))
    p.append(panel("Pool wait p95", 'histogram_quantile(0.95, sum by (le) (rate(db_pool_wait_seconds_bucket[1m])))', 16, 1, unit="s", legends=["wait p95"]))
    p.append(row("Queries", 8))
    p.append(panel("Query latency p95 by class", 'histogram_quantile(0.95, sum by (class, le) (rate(db_query_duration_seconds_bucket[1m])))', 0, 9, unit="s", legends=["{{class}}"]))
    p.append(panel("Queries per second", 'sum by (class, outcome) (rate(db_queries_total[1m]))', 8, 9, unit="ops", legends=["{{class}} {{outcome}}"]))
    p.append(panel("Pool timeouts", 'rate(db_pool_timeouts_total[1m])', 16, 9, unit="ops", legends=["timeouts/s"]))
    p.append(row("Kafka", 16))
    p.append(panel("Consumer group lag", 'sum by (group, topic) (kafka_consumergroup_lag)', 0, 17, w=12, legends=["{{group}} / {{topic}}"]))
    p.append(panel("Messages produced vs consumed (per sec)", ['sum(rate(kafka_messages_produced_total[1m]))', 'sum(rate(kafka_messages_consumed_total[1m]))'], 12, 17, w=12, legends=["produced", "consumed"], unit="ops"))
    p.append(logs_panel("Database logs", '{service="db-simulator"} | json | level != "INFO"', 0, 24))
    return dashboard("ip-database", "IncidentPilot / Database & Kafka", p)


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for name, d in {"overview": overview(), "services": services(), "database": database()}.items():
        (OUT / f"{name}.json").write_text(json.dumps(d, indent=2))
        print(f"wrote {name}.json ({len(d['panels'])} panels)")
