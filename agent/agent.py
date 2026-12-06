"""IncidentPilot debugging agent: a plain Python tool-use loop, no framework.

Three read-only tools to start with:
  - query_prometheus : PromQL instant query
  - query_loki       : LogQL query over the last N minutes
  - ops_api_get      : GET any ops-api /v1/* endpoint

LLM: OpenAI Chat Completions with function calling. OPENAI_API_KEY is read from .env.

Run:  ./venv/bin/python agent/agent.py
      ./venv/bin/python agent/agent.py "why are payments failing?"
"""

import json
import os
import sys
import time

from pathlib import Path

import httpx
from dotenv import load_dotenv
from openai import OpenAI

# Read OPENAI_API_KEY (and the optional settings below) from the repo-root .env.
# Values already exported in the shell take precedence.
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

MODEL = os.getenv("OPENAI_MODEL", "gpt-5.5")
REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT")  # optional: low | medium | high
MAX_STEPS = 30            # hard cap on model calls per question
MAX_TOOL_OUTPUT = 12_000  # chars; longer results are cut and marked as cut

PROM_URL = os.getenv("PROM_URL", "http://localhost:9090")
LOKI_URL = os.getenv("LOKI_URL", "http://localhost:3100")
OPS_URL = os.getenv("OPS_URL", "http://localhost:8000")
OPS_KEY = os.getenv("OPS_API_KEY", "agent-dev-key")

http = httpx.Client(timeout=20.0)

SYSTEM = """You are an on-call SRE agent investigating incidents in a small payments system.

Services: order-service (public entry, POST /orders) -> payment-service (2 replicas) -> payment-gateway (external provider "acmepay") and db-simulator; order-service also publishes to kafka-simulator (consumer group settlement-worker). traffic-generator sends steady load.

Tools:
- query_prometheus: PromQL instant queries. Useful metrics: http_requests_total, http_request_duration_seconds_bucket, payments_total, dependency_requests_total, dependency_request_duration_seconds_bucket, circuit_breaker_state, db_pool_in_use, db_pool_size, db_pool_timeouts_total, db_query_duration_seconds_bucket, kafka_consumergroup_lag, build_info, ALERTS. Labels include service, instance, status, route.
- query_loki: LogQL. Stream labels: service, container, level. Logs are JSON (instance, version, request_id, route, status, duration_ms, msg); use `| json`.
- ops_api_get: read-only ops API. Paths: /v1/services, /v1/services/{name}, /v1/services/{name}/health, /v1/services/{name}/dependencies, /v1/dependencies/graph, /v1/deployments?service=&since=&limit=, /v1/database/metrics, /v1/database/connections, /v1/database/slow-queries, /v1/kafka/consumer-groups, /v1/incidents?q=&service=, /v1/tickets, /v1/actions/catalog.

How to work:
- Start broad (error rates and latency per service, firing alerts), then narrow to the service, instance and dependency that explain the symptom.
- Correlate timing: compare when errors began with recent deployments.
- Separate what is happening NOW from what already ended. Check current state with short windows (rate over [1m]-[2m], logs from the last 2-5 minutes) before concluding. Logs and longer windows can still show an earlier incident that is already over: report it as resolved, and don't recommend remediation for a problem that is no longer occurring (e.g. rolling back a version that is no longer running).
- The system has normal background noise: about 2% client 4xx errors and occasional gateway declines/502s. That alone is not an incident. If nothing is wrong right now, say so plainly.
- Back every claim with evidence from a tool result. Don't guess; if the evidence is inconclusive, say so.
- You cannot take actions yet. Recommend remediation instead.

Final answer format: Summary (1-2 lines), Root cause, Evidence (bullets with the queries/numbers), Recommended action."""

_TOOL_SPECS = [
    {
        "name": "query_prometheus",
        "description": "Run a PromQL instant query against Prometheus and return the result vector. Use rate()/increase() over a window like [5m] for counters.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "PromQL expression"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "query_loki",
        "description": "Run a LogQL query against Loki over the last `minutes` minutes. Returns matching log lines (newest first) or metric results.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": 'LogQL, e.g. {service="payment-service", level="ERROR"} | json'},
                "minutes": {"type": "integer", "description": "Look-back window in minutes (default 15)"},
                "limit": {"type": "integer", "description": "Max lines (default 50)"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ops_api_get",
        "description": "HTTP GET against the ops API. Path must start with /v1/ and may include a query string.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "e.g. /v1/deployments?limit=10"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
]

TOOLS = [{"type": "function", "function": spec} for spec in _TOOL_SPECS]


# ---------- tool implementations ----------

def query_prometheus(query: str) -> dict:
    r = http.get(f"{PROM_URL}/api/v1/query", params={"query": query})
    body = r.json()
    if body.get("status") != "success":
        raise RuntimeError(body.get("error", r.text))
    return [
        {"metric": s.get("metric", {}), "value": s.get("value", [None, None])[1]}
        for s in body["data"]["result"]
    ] if body["data"]["resultType"] == "vector" else body["data"]


def query_loki(query: str, minutes: int = 15, limit: int = 50) -> list:
    now = time.time_ns()
    r = http.get(
        f"{LOKI_URL}/loki/api/v1/query_range",
        params={"query": query, "start": now - minutes * 60 * 10**9, "end": now,
                "limit": limit, "direction": "backward"},
    )
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if body.get("status") != "success":
        raise RuntimeError(r.text.strip())
    data = body["data"]
    if data["resultType"] == "streams":
        lines = [(ts, line) for s in data["result"] for ts, line in s["values"]]
        lines.sort(reverse=True)
        return [line for _, line in lines[:limit]]
    # metric query (count_over_time etc.): keep the last point per series
    return [{"metric": s["metric"], "last": s["values"][-1][1] if s.get("values") else None}
            for s in data["result"]]


def ops_api_get(path: str):
    if not path.startswith("/v1/"):
        raise ValueError("path must start with /v1/")
    r = http.get(f"{OPS_URL}{path}", headers={"x-api-key": OPS_KEY})
    try:
        body = r.json()
    except ValueError:
        body = r.text
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {body}")
    return body


TOOL_FUNCS = {"query_prometheus": query_prometheus, "query_loki": query_loki, "ops_api_get": ops_api_get}


def run_tool(name: str, args: dict) -> tuple[str, bool]:
    """Returns (result_text, is_error)."""
    try:
        out = json.dumps(TOOL_FUNCS[name](**args), default=str)
        if len(out) > MAX_TOOL_OUTPUT:
            out = out[:MAX_TOOL_OUTPUT] + f"\n...[cut: {len(out)} chars total; narrow the query]"
        return out, False
    except Exception as e:  # report the failure to the model so it can adjust
        return f"Error: {type(e).__name__}: {e}", True


# ---------- the agent loop ----------

def ask(client: OpenAI, messages: list, question: str, verbose: bool = True) -> dict:
    """Run the tool loop for one question. `messages` is extended in place.

    Returns {"answer", "steps", "tool_calls": [(name, args), ...], "stopped"}.
    """
    log = print if verbose else (lambda *a, **k: None)
    if not messages:
        messages.append({"role": "system", "content": SYSTEM})
    messages.append({"role": "user", "content": question})
    calls: list = []

    for step in range(1, MAX_STEPS + 1):
        extra = {"reasoning_effort": REASONING_EFFORT} if REASONING_EFFORT else {}
        response = client.chat.completions.create(
            model=MODEL, messages=messages, tools=TOOLS, **extra
        )
        choice = response.choices[0]
        msg = choice.message
        messages.append(msg.model_dump(exclude_none=True))

        if not msg.tool_calls:
            stopped = None if choice.finish_reason == "stop" else choice.finish_reason
            return {"answer": msg.content or "", "steps": step, "tool_calls": calls, "stopped": stopped}

        if msg.content and msg.content.strip():
            log(f"\n  💭 {msg.content.strip()}")

        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError as e:
                args, text, is_error = {}, f"Error: invalid JSON arguments: {e}", True
            else:
                text, is_error = run_tool(tc.function.name, args) if tc.function.name in TOOL_FUNCS \
                    else (f"Error: unknown tool {tc.function.name}", True)
            calls.append((tc.function.name, args))
            log(f"  🔧 {tc.function.name}({json.dumps(args)})")
            if is_error:
                log(f"     ⚠️  {text[:200]}")
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": text})

    return {"answer": f"[stopped after {MAX_STEPS} steps without a final answer]",
            "steps": MAX_STEPS, "tool_calls": calls, "stopped": "max_steps"}


def main():
    client = OpenAI()
    messages: list = []  # kept across questions so follow-ups have context
    print(f"model: {MODEL}")

    if len(sys.argv) > 1:
        print(ask(client, messages, " ".join(sys.argv[1:]))["answer"])
        return

    print("IncidentPilot agent. Describe the issue (Ctrl-D to quit).")
    while True:
        try:
            q = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if q:
            print("\n" + ask(client, messages, q)["answer"])


if __name__ == "__main__":
    main()
