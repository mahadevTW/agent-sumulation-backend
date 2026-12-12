# IncidentPilot: production incident simulation environment

A small, fully Dockerized production-like system for developing and testing an autonomous incident-investigation agent. It is a working miniature of production: real HTTP services, continuously generated traffic, real Prometheus metrics, centralized logs in Loki, deployment history, and operational actions. It is not a set of mock functions.

**Design rule: faults are causes, not labels.** An injected fault changes how a service actually behaves. Metrics, logs, health and deployment history change as a side effect of real requests. Nothing says "fault injected", and no agent-facing endpoint reveals active faults. The agent has to diagnose.

## Quick start

Requirements: Docker with the compose plugin (on macOS: `brew install colima && colima start --cpu 4 --memory 8`) or Podman (see below), Python 3.12+ on the host only for the helper scripts.

```bash
make up                       # or: docker compose up -d
```

### Podman

`make` uses Docker if its daemon answers and falls back to Podman otherwise (force it with `make up ENGINE=podman`). With Podman, `make` also finds the Podman API socket and mounts it into ops-api and alloy, so log shipping and `restart_service` keep working.

```bash
# macOS
brew install podman docker-compose    # podman compose runs docker-compose against Podman
podman machine init --cpus 4 --memory 8192 && podman machine start
make up

# Linux (rootless): the API socket must be on
systemctl --user enable --now podman.socket
make up
```

Without `make`, set the socket yourself: `CONTAINER_SOCK=$(podman info --format '{{.Host.RemoteSocket.Path}}' | sed 's|^unix://||') podman compose up -d`. Prefer docker-compose as the compose provider: `podman-compose` may not honor `deploy.replicas`, and payment-service needs two replicas.

| URL | What |
|---|---|
| http://localhost:3000 | Grafana (no login), dashboards in the IncidentPilot folder |
| http://localhost:9090 | Prometheus (PromQL, alerts) |
| http://localhost:3100 | Loki API only (no web UI, `/` returns 404; check `/ready`). Browse logs in Grafana: http://localhost:3000/explore |
| http://localhost:8000/docs | ops-api, the agent-facing API |
| http://localhost:8100/docs | sim-admin, operator plane (faults, scenarios) |
| http://localhost:8001/docs | order-service, the public entry point |

Traffic starts automatically (about 8 req/s with a gentle sine-wave swing).

## Debugging agent

A minimal OpenAI-based agent that investigates incidents with Prometheus, Loki and ops-api lives in [agent/](agent/README.md), with an eval that runs it against each scenario.

```bash
./venv/bin/pip install -r agent/requirements.txt && cp .env.example .env   # add OPENAI_API_KEY
./venv/bin/python agent/agent.py          # ask it about an issue
./venv/bin/python agent/eval.py           # score it against the scenarios
```

## Architecture

```mermaid
flowchart LR
  subgraph agentplane[Agent plane]
    OPS[ops-api :8000]
    PROM[Prometheus :9090]
    LOKI[Loki :3100]
  end
  subgraph operatorplane[Operator plane]
    ADMIN[sim-admin :8100]
  end
  subgraph app[Application services]
    TG[traffic-generator] --> ORD[order-service :8001]
    ORD --> PAY[payment-service x2]
    ORD --> KAFKA[kafka-simulator]
    PAY --> GW[payment-gateway]
    PAY --> DB[db-simulator]
    ORD --> DB
  end
  PROM -.scrapes.-> app
  ALLOY[Alloy] -->|container logs| LOKI
  GRAF[Grafana :3000] --> PROM
  GRAF --> LOKI
  OPS --> ADMIN
  ADMIN -.fault state polled every 2s.-> app
  OPS -->|docker restart| app
```

| Service | Role |
|---|---|
| order-service | `POST /orders`: writes to DB, calls payment-service, publishes an event to Kafka |
| payment-service (2 replicas) | `POST /payments`: DB write, gateway call with timeout, one retry and a circuit breaker |
| payment-gateway | Simulated external provider (`acmepay`) with realistic latency, declines and errors |
| db-simulator | Bounded connection pool, per-query-class latency, slow-query log |
| kafka-simulator | Topic with 3 partitions and a `settlement-worker` consumer group with real lag |
| traffic-generator | Continuous order traffic: UPI/card/wallet mix, about 2% client errors, client retries |
| ops-api | Agent API: catalog, health, dependencies, deployments, DB/Kafka, incidents, tickets, actions |
| sim-admin | Operator-only: fault injection, scenarios, deployments, reset. Never for the agent |

Networks: everything is on `incidentpilot-app`. Only order-service, ops-api, sim-admin and the observability UIs publish host ports. Volumes: `prometheus-data`, `loki-data`, `grafana-data`, `alloy-data`, `sim-state`, `ops-state`.

## Running an incident

```bash
make scenarios                       # list scenarios
make incident NAME=bad-deploy-payment
make clear                           # stop and restore everything
```

| Scenario | What happens |
|---|---|
| `gateway-degradation` | Provider latency ramps up, then charges start erroring |
| `bad-deploy-payment` | A decoy order-service deploy, then payment 2.14.0 breaks UPI payments |
| `db-pool-exhaustion` | Slow queries plus leaked connections saturate the DB pool |
| `kafka-consumer-lag` | Settlement consumer slows, then stalls |
| `gateway-outage` | Provider refuses all connections |
| `partial-instance-failure` | One payment replica returns 500s, the other is fine |

Each scenario's expected root cause is in `scenarios/*.yaml` under `answer_key`, served only by sim-admin (`GET /scenarios/{name}/answer-key`). It is for grading, not for the agent.

### Individual faults

```bash
curl -X POST localhost:8100/faults -H 'x-operator-key: operator-dev-key' -H 'content-type: application/json' \
  -d '{"kind":"gateway_latency","params":{"added_latency_ms":3000},"ramp_seconds":30}'
curl localhost:8100/faults -H 'x-operator-key: operator-dev-key'
curl -X DELETE localhost:8100/faults/flt_xxxx -H 'x-operator-key: operator-dev-key'
curl localhost:8100/faults/catalog -H 'x-operator-key: operator-dev-key'
```

Kinds: `gateway_latency`, `gateway_errors`, `gateway_outage`, `http_5xx`, `bad_deploy`, `db_pool_exhaustion`, `db_slow_queries`, `kafka_consumer_slow`, `kafka_consumer_stalled`, `instance_failure`. `target` selects a service, or `payment-service/1` for one replica. `ramp_seconds` ramps intensity from 0 to full.

## Agent API

The agent talks to three things over HTTP:

1. **Prometheus** `:9090`: `/api/v1/query`, `/api/v1/query_range`, `/api/v1/alerts`, `/api/v1/series`, `/api/v1/label/__name__/values`
2. **Loki** `:3100`: `/loki/api/v1/query_range`, `/loki/api/v1/labels`, `/loki/api/v1/label/{name}/values`
3. **ops-api** `:8000`: header `x-api-key: agent-dev-key`. OpenAPI at `/docs`, JSON at `/openapi.json`. Full reference in [docs/API.md](docs/API.md).

Metrics worth knowing: `http_requests_total`, `http_request_duration_seconds_bucket`, `payments_total`, `dependency_requests_total`, `dependency_request_duration_seconds_bucket`, `circuit_breaker_state`, `db_pool_in_use`, `db_pool_size`, `db_pool_timeouts_total`, `db_query_duration_seconds_bucket`, `kafka_consumergroup_lag`, `build_info`.

Logs are JSON with `service`, `instance`, `version`, `request_id`, `route`, `status`, `duration_ms`. Stream labels: `service`, `container`, `level`. Use `| json` for the rest. The same `request_id` appears across services for one request.

```logql
{service="payment-service", level="ERROR"} | json | line_format "{{.instance}} {{.msg}}"
```

### Approval flow

Risky actions (restart, rollback, failover, clear lag) return `202` with `status: pending_approval`. They run only after a human approves with the separate operator key:

```bash
make approvals
make approve ID=act_xxxx      # or: make reject ID=act_xxxx
```

Low-risk actions (`scale_db_pool`, `toggle_circuit_breaker`) run immediately. Actions change real state: a restart really restarts containers, a rollback really redeploys the previous version. A wrong action has no effect on the problem.

## Commands

| Command | Does |
|---|---|
| `make up` | Start everything (Docker or Podman) |
| `make down` | Stop, keep data |
| `make reset` | Stop, delete all volumes, start fresh |
| `make clear` | Remove all faults, reset deployments, tickets and actions |
| `make traffic M=3` | Triple the traffic |
| `make logs S=payment-service` | Tail one service |
| `make drill` | End-to-end check over every scenario (about 20 minutes) |
| `make test-faults` | Inject each fault, assert metrics, logs and recovery |
| `make check-dashboards` | Assert every Grafana panel returns data |
| `make openapi` | Export OpenAPI specs to `docs/openapi/` |

Helper scripts use a host venv: `make venv`.

## Credentials (local dev defaults)

| Header | Value | Grants |
|---|---|---|
| `x-api-key` | `agent-dev-key` | Agent plane, ops-api `/v1/*` |
| `x-operator-key` | `operator-dev-key` | sim-admin and `/operator/*` approvals |

## Notes

- Alloy and ops-api mount the Docker or Podman API socket (log discovery, and real container restarts). Fine on a laptop, not for shared hosts.
- Grafana runs with anonymous admin access for convenience.
- Prometheus keeps 3 days and Loki 72 hours.
