import os

API_KEY = os.getenv("AGENT_API_KEY", "agent-dev-key")
ADMIN_URL = os.getenv("SIM_ADMIN_URL", "http://sim-admin:8080")
INTERNAL_KEY = os.getenv("INTERNAL_KEY", "internal-dev-key")
OPERATOR_KEY = os.getenv("OPERATOR_KEY", "operator-dev-key")
PROM_URL = os.getenv("PROM_URL", "http://prometheus:9090")
DB_URL = os.getenv("DB_URL", "http://db-simulator:8080")
KAFKA_URL = os.getenv("KAFKA_URL", "http://kafka-simulator:8080")
PAYMENT_URL = os.getenv("PAYMENT_URL", "http://payment-service:8080")
COMPOSE_PROJECT = os.getenv("COMPOSE_PROJECT", "incidentpilot")

# Service catalog: static metadata an on-call engineer would find in a service registry.
# Dependencies here are the *declared* ones; observed edges come from Prometheus.
SERVICES = {
    "order-service": {"owner": "team-checkout", "tier": "tier-1", "port": 8080, "replicas": 1,
                      "runbook": "https://wiki.internal/runbooks/order-service",
                      "dependencies": ["payment-service", "db-simulator", "kafka-simulator"]},
    "payment-service": {"owner": "team-payments", "tier": "tier-0", "port": 8080, "replicas": 2,
                        "runbook": "https://wiki.internal/runbooks/payment-service",
                        "dependencies": ["payment-gateway", "db-simulator"]},
    "payment-gateway": {"owner": "team-payments (vendor: acmepay)", "tier": "tier-0", "port": 8080, "replicas": 1,
                        "runbook": "https://wiki.internal/runbooks/payment-gateway", "dependencies": []},
    "db-simulator": {"owner": "team-data-platform", "tier": "tier-0", "port": 8080, "replicas": 1,
                     "runbook": "https://wiki.internal/runbooks/database", "dependencies": []},
    "kafka-simulator": {"owner": "team-data-platform", "tier": "tier-1", "port": 8080, "replicas": 1,
                        "runbook": "https://wiki.internal/runbooks/kafka", "dependencies": []},
}
