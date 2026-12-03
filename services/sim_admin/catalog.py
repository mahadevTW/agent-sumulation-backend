"""Static fault catalog. Operator-plane only: never exposed to the agent plane."""

FAULT_CATALOG = {
    "gateway_latency": {
        "description": "Payment provider responds slowly",
        "default_target": "payment-gateway",
        "params": {"added_latency_ms": 3000},
        "cleared_by": ["failover_gateway_provider"],
    },
    "gateway_errors": {
        "description": "Payment provider returns 5xx for a share of requests",
        "default_target": "payment-gateway",
        "params": {"error_rate": 0.5},
        "cleared_by": ["failover_gateway_provider"],
    },
    "gateway_outage": {
        "description": "Payment provider fully unavailable",
        "default_target": "payment-gateway",
        "params": {},
        "cleared_by": ["failover_gateway_provider"],
    },
    "http_5xx": {
        "description": "Service randomly fails requests with 500",
        "default_target": "order-service",
        "params": {"error_rate": 0.3},
        "cleared_by": ["restart_service"],
    },
    "bad_deploy": {
        "description": "Release with a regression on one payment method",
        "default_target": "payment-service",
        "params": {"failing_method": "upi", "error_rate": 0.9},
        "cleared_by": ["rollback_deployment"],
    },
    "db_pool_exhaustion": {
        "description": "Connection pool shrunk and leaking connections",
        "default_target": "db-simulator",
        "params": {"pool_size": 6, "leak_connections": 6},
        "cleared_by": ["restart_service"],
    },
    "db_slow_queries": {
        "description": "Queries slow down (lock contention / missing index)",
        "default_target": "db-simulator",
        "params": {"added_latency_ms": 800},
        "cleared_by": [],
    },
    "kafka_consumer_slow": {
        "description": "Settlement consumer processes messages slowly",
        "default_target": "kafka-simulator",
        "params": {"rate_factor": 0.2},
        "cleared_by": ["restart_service"],
    },
    "kafka_consumer_stalled": {
        "description": "Settlement consumer stopped consuming",
        "default_target": "kafka-simulator",
        "params": {},
        "cleared_by": ["restart_service"],
    },
    "instance_failure": {
        "description": "One replica misbehaves (use target 'payment-service/1')",
        "default_target": "payment-service/1",
        "params": {"error_rate": 0.6},
        "cleared_by": ["restart_service"],
    },
}

# deployed baseline versions; kept in sync with docker-compose.yml
BASELINE_VERSIONS = {
    "order-service": "5.7.2",
    "payment-service": "2.13.4",
    "payment-gateway": "1.8.0",
    "db-simulator": "3.2.1",
    "kafka-simulator": "2.4.0",
}
