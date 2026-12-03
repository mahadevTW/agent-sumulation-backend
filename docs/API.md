# API reference

Interactive OpenAPI: http://localhost:8000/docs (ops-api), http://localhost:8100/docs (sim-admin), http://localhost:8001/docs (order-service). Static copies: `docs/openapi/*.json` (`make openapi`).

All ops-api `/v1/*` calls need `x-api-key: agent-dev-key`. Missing or wrong key returns `401`.

## Prometheus (`:9090`)

```bash
curl -G localhost:9090/api/v1/query --data-urlencode 'query=sum by (service) (rate(http_requests_total{status=~"5.."}[1m]))'
curl -G localhost:9090/api/v1/query_range --data-urlencode 'query=up' -d start=2026-12-03T10:00:00Z -d end=2026-12-03T10:15:00Z -d step=15
curl localhost:9090/api/v1/alerts
```

Alerts defined: `HighErrorRate`, `HighP99Latency`, `ServiceDown`, `DBPoolSaturation`, `KafkaConsumerLagHigh`.

## Loki (`:3100`)

```bash
curl -G localhost:3100/loki/api/v1/query_range \
  --data-urlencode 'query={service="payment-service", level="ERROR"} | json' \
  --data-urlencode 'limit=20' --data-urlencode 'start=1796293000000000000'
curl localhost:3100/loki/api/v1/labels
curl localhost:3100/loki/api/v1/label/service/values
```

## ops-api (`:8000`)

### Services

| Method | Path | Returns |
|---|---|---|
| GET | `/v1/services` | All services: owner, tier, replicas, runbook, deployed version |
| GET | `/v1/services/{name}` | One service plus `last_deployed_at` |
| GET | `/v1/services/{name}/health` | Per-replica readiness probe plus Prometheus scrape status |
| GET | `/v1/services/{name}/dependencies` | Declared and observed dependencies, and callers |
| GET | `/v1/dependencies/graph` | All edges with observed request rate |

```bash
curl -H 'x-api-key: agent-dev-key' localhost:8000/v1/services/payment-service/health
```
```json
{
  "service": "payment-service",
  "healthy": true,
  "replicas": [
    {"address": "172.18.0.5", "http_status": 200, "status": "ready", "version": "2.13.4",
     "checks": {"gateway_breaker": {"ok": true, "state": "closed"}}, "latency_ms": 2.9}
  ],
  "scrape_up": [{"instance": "172.18.0.5:8080", "up": true}]
}
```

```bash
curl -H 'x-api-key: agent-dev-key' localhost:8000/v1/dependencies/graph
```
```json
{"nodes": ["order-service", "payment-service", "payment-gateway", "db-simulator", "kafka-simulator"],
 "edges": [{"from": "payment-service", "to": "payment-gateway", "declared": true, "observed_rps": 5.94}]}
```

### Deployments

| Method | Path | Query |
|---|---|---|
| GET | `/v1/deployments` | `service`, `since` (unix ts), `limit` |
| GET | `/v1/deployments/{id}` | |

```json
[{"id": "dep_14b08991", "service": "order-service", "version": "5.7.2", "sha": "56afda2",
  "author": "rohan.d", "changelog": "Tune payment client timeout to 4s",
  "deployed_at": 1796121224.38, "status": "active"}]
```
`status` is `active` or `superseded`. About two weeks of history is seeded.

### Database and Kafka

| Method | Path | Returns |
|---|---|---|
| GET | `/v1/database/metrics` | Pool size, in use, waiting, utilisation, qps, timeouts/s, p95 by query class |
| GET | `/v1/database/connections` | Checked-out connections with caller and hold time |
| GET | `/v1/database/slow-queries?limit=` | Recent queries over 500 ms |
| GET | `/v1/kafka/consumer-groups` | Groups with per-partition offsets and lag |
| GET | `/v1/kafka/consumer-groups/{group}/lag` | One group |

```json
{"pool": {"size": 20, "in_use": 1, "waiting": 0}, "utilisation": 0.05, "queries_per_sec": 27.38,
 "pool_timeouts_per_sec": 0.0, "query_p95_seconds": {"insert_order": 0.0222}}
```

### Incident history and tickets

| Method | Path | Notes |
|---|---|---|
| GET | `/v1/incidents` | `service`, `q` (text search), `limit`. Past incidents with root cause and resolution |
| GET | `/v1/incidents/{id}` | |
| POST | `/v1/tickets` | Body below. Returns `201` |
| GET | `/v1/tickets` | `status` filter |
| PATCH | `/v1/tickets/{id}` | `status` (`open`, `investigating`, `mitigated`, `resolved`), `description`, `severity`, `evidence` (appended) |

```bash
curl -X POST -H 'x-api-key: agent-dev-key' -H 'content-type: application/json' localhost:8000/v1/tickets -d '{
  "title": "UPI payments failing after payment-service 2.14.0",
  "description": "UPI 5xx began at the 2.14.0 deploy; card and wallet unaffected.",
  "severity": "sev1", "service": "payment-service",
  "evidence": ["promql: sum by (method) (rate(payments_total{status=\"failed\"}[1m]))"]}'
```

### Actions

| Method | Path | Notes |
|---|---|---|
| GET | `/v1/actions/catalog` | Available actions, risk, required params, whether approval is needed |
| POST | `/v1/actions` | Request an action. `202` always |
| GET | `/v1/actions` / `/v1/actions/{id}` | Status and result |

| Action | Risk | Params |
|---|---|---|
| `restart_service` | high | `service` |
| `rollback_deployment` | high | `service` |
| `failover_gateway_provider` | medium | none |
| `clear_consumer_lag` | medium | none |
| `scale_db_pool` | low | `size` (1 to 100) |
| `toggle_circuit_breaker` | low | `state`: `open`, `closed`, `auto` |

```bash
curl -X POST -H 'x-api-key: agent-dev-key' -H 'content-type: application/json' localhost:8000/v1/actions -d '{
  "action": "rollback_deployment", "params": {"service": "payment-service"},
  "justification": "Errors began at 2.14.0 deploy; KeyError vpa_handle in logs"}'
```
```json
{"id": "act_1a2b3c4d", "action": "rollback_deployment", "risk": "high", "status": "pending_approval",
 "params": {"service": "payment-service"}, "result": null}
```

Status flow: `pending_approval` then `approved`, `succeeded` or `failed`, or `rejected`. Low-risk actions skip straight to `succeeded` or `failed`. `justification` is required (min 10 chars) and is shown to the approver.

### Operator approvals (`x-operator-key: operator-dev-key`, not for the agent)

| Method | Path |
|---|---|
| GET | `/operator/approvals` |
| POST | `/operator/approvals/{id}/approve` |
| POST | `/operator/approvals/{id}/reject` |
| POST | `/operator/reset` |

The agent key gets `401` here.

## sim-admin (`:8100`, `x-operator-key`)

| Method | Path | Notes |
|---|---|---|
| GET | `/faults/catalog` | Kinds, default params, which actions clear each |
| POST | `/faults` | `{kind, target?, params?, ramp_seconds?}` |
| GET / DELETE | `/faults`, `/faults/{id}` | |
| GET | `/scenarios` | `?include_answer_key=true` to include grading data |
| POST | `/scenarios/{name}/start`, `/scenarios/stop` | |
| GET | `/scenarios/{name}/answer-key` | |
| POST / GET | `/deployments` | Record a deployment (`service`, `version`, `author`, `changelog`) |
| POST | `/reset` | Remove faults, stop scenario, restore deployment history |

A `bad_deploy` fault with `params.bad_version` only manifests while that version is the active deployment, so a real rollback fixes it.

## Error shape

```json
{"detail": "unknown service foo"}
```
`401` auth, `404` not found, `409` wrong state (for example approving an action that is not pending), `422` validation.
