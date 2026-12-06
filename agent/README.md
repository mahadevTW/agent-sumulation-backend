# IncidentPilot debugging agent

A minimal incident-investigation agent: a plain Python loop over the OpenAI Chat Completions API with function calling. No LangChain or other framework. The agent investigates the simulated production system in this repo using three read-only tools.

| Tool | What it does |
|---|---|
| `query_prometheus(query)` | PromQL instant query against Prometheus (`:9090`) |
| `query_loki(query, minutes, limit)` | LogQL query over the last N minutes against Loki (`:3100`) |
| `ops_api_get(path)` | GET any `/v1/*` endpoint of ops-api (`:8000`). Operator endpoints are refused |

It can't take actions yet (restart, rollback…). It reports a root cause and recommends a fix.

## How it works

```
question ─► LLM ─► tool calls? ──yes──► run tools ─► append results ─┐
             ▲                                                       │
             └───────────────────────────────────────────────────────┘
                          no ──► final answer
```

All of it is in `ask()` in [agent.py](agent.py). The loop stops on a final answer or after `MAX_STEPS` (30) model calls. Tool results longer than 12k characters are cut, and the model is told so.

## Setup

```bash
# 1. Start the simulation (from the repo root)
docker compose up -d

# 2. Python env (Python 3.12+)
python3 -m venv venv
./venv/bin/pip install -r agent/requirements.txt

# 3. API key
cp .env.example .env      # then put your OPENAI_API_KEY in .env
```

The agent reads `.env` from the repo root. Variables already exported in your shell take precedence.

| Variable | Default | |
|---|---|---|
| `OPENAI_API_KEY` | (required) | |
| `OPENAI_MODEL` | `gpt-5.5` | Model the agent uses |
| `OPENAI_REASONING_EFFORT` | unset | `low` / `medium` / `high`, for reasoning models |
| `OPENAI_JUDGE_MODEL` | same as `OPENAI_MODEL` | Model the eval's judge uses |
| `PROM_URL`, `LOKI_URL`, `OPS_URL` | `localhost` ports | Override if the stack runs elsewhere |

## Run the agent manually

Interactive. Follow-up questions keep the conversation context:

```bash
./venv/bin/python agent/agent.py
> Customers say some payments are failing. What's going on?
```

One-shot:

```bash
./venv/bin/python agent/agent.py "Why is checkout slow?"
```

The agent prints each tool call as it goes (`🔧 query_prometheus(...)`), then a final answer with Summary, Root cause, Evidence and Recommended action.

### Give it an incident to find

With the system healthy there's nothing to debug, so start a scenario first, wait a minute or two for symptoms to show, then ask:

```bash
make scenarios                            # list scenarios
make incident NAME=bad-deploy-payment     # start one
# ...wait ~2 minutes...
./venv/bin/python agent/agent.py "Something seems off in production. Investigate."
make clear                                # stop the incident and reset
```

Scenarios: `bad-deploy-payment`, `partial-instance-failure`, `db-pool-exhaustion`, `gateway-outage`, `gateway-degradation`, `kafka-consumer-lag`. To check the agent's answer yourself, the expected root cause is under `answer_key` in `scenarios/<name>.yaml`.

## Run the eval

[eval.py](eval.py) automates the steps above for every case in [eval_cases.yaml](eval_cases.yaml):

1. Reset the simulation, then wait until the previous incident has aged out of the metrics (5xx rate and Kafka lag back to normal, up to `--quiet-timeout`). Without this, one case's errors leak into the next and the agent reports the wrong incident.
2. Start the scenario and wait `warmup` seconds for symptoms.
3. Run the agent with the same vague prompt for every case (no hints).
4. Grade the answer:
   - **Keyword check:** every `must_mention` group must appear in the answer (e.g. `2.14.0`, `upi`, `rollback`).
   - **LLM judge:** compares the answer with the scenario's answer key from sim-admin and grades the root cause and the remediation.
5. Reset.

A case passes when the keywords match, the agent finished on its own, and the judge marks both the root cause and the remediation correct. The `healthy-baseline` case starts no fault and runs first; it checks that the agent doesn't invent an incident.

```bash
./venv/bin/python agent/eval.py                                       # all 7 cases, about 60 min
./venv/bin/python agent/eval.py --cases bad-deploy-payment            # one case, about 5 min
./venv/bin/python agent/eval.py --cases gateway-outage,healthy-baseline
./venv/bin/python agent/eval.py --no-judge                            # keyword check only
```

Output is a per-case PASS/FAIL line plus a summary. Full results (answer, tool calls, judge reasoning, timings) go to `agent/eval_results/<timestamp>.json`, which is gitignored. The exit code is 0 only if every case passed.

Notes:
- The eval drives sim-admin with the operator key. It resets the simulation before and after each case, so don't run it while you're using the system for something else.
- Each case can wait up to 8 minutes for the system to go quiet after the previous one, so a full run is slow.
- LLM answers vary from run to run. Run a case a few times before drawing conclusions.
- To add a case, add an entry to `eval_cases.yaml`. To add a tool, add a spec to `_TOOL_SPECS` and a function to `TOOL_FUNCS` in `agent.py`.
