"""Basic eval for the IncidentPilot agent.

For each case in eval_cases.yaml:
  1. reset the simulation and wait until metrics are quiet (previous incident aged out)
  2. start the scenario and wait for symptoms to appear
  3. run the agent with a vague prompt (no hints)
  4. grade the answer:
       - keyword check (must_mention groups)
       - LLM judge vs the scenario's answer key from sim-admin
  5. reset

Usage:
  ./venv/bin/python agent/eval.py                          # all cases
  ./venv/bin/python agent/eval.py --cases bad-deploy-payment,healthy-baseline
  ./venv/bin/python agent/eval.py --no-judge
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent  # noqa: E402  (also loads .env)
from openai import OpenAI  # noqa: E402

HERE = Path(__file__).resolve().parent
SIM_ADMIN = os.getenv("SIM_ADMIN_URL", "http://localhost:8100")
OPS_URL = agent.OPS_URL
OP_HEADERS = {"x-operator-key": os.getenv("OPERATOR_KEY", "operator-dev-key")}
JUDGE_MODEL = os.getenv("OPENAI_JUDGE_MODEL", agent.MODEL)

http = httpx.Client(timeout=20.0)

JUDGE_PROMPT = """You are grading an incident-investigation agent.

Ground truth for this incident:
{truth}

The agent's final answer:
<answer>
{answer}
</answer>

Grade the answer:
- root_cause_correct: true only if the agent identifies the same root cause as the ground truth (right component and right failure mode). Mentioning it as one possibility among several, without committing, is false.
- remediation_ok: true if the recommended action matches the correct remediation (or, for a healthy system, recommends no disruptive action). False if it recommends a listed wrong remediation as the main fix.
- score: 0 to 1 overall quality, considering evidence cited.
- reason: one or two sentences.

Respond with JSON only: {{"root_cause_correct": bool, "remediation_ok": bool, "score": number, "reason": string}}"""


# ---------- simulation control (operator plane, never given to the agent) ----------

def reset_sim():
    http.post(f"{SIM_ADMIN}/reset", headers=OP_HEADERS).raise_for_status()
    http.post(f"{OPS_URL}/operator/reset", headers=OP_HEADERS).raise_for_status()


def start_scenario(name: str):
    http.post(f"{SIM_ADMIN}/scenarios/{name}/start", headers=OP_HEADERS).raise_for_status()


def answer_key(name: str) -> dict:
    r = http.get(f"{SIM_ADMIN}/scenarios/{name}/answer-key", headers=OP_HEADERS)
    r.raise_for_status()
    return r.json()


QUIET_CHECKS = [
    # (PromQL, max value) -- normal background noise is ~0.04 5xx/s and ~0 lag
    ('sum(rate(http_requests_total{status=~"5.."}[5m]))', 0.15),
    ("sum(kafka_consumergroup_lag) or vector(0)", 50),
]


def prom_value(query: str) -> float:
    r = http.get(f"{agent.PROM_URL}/api/v1/query", params={"query": query}).json()
    result = r["data"]["result"]
    return float(result[0]["value"][1]) if result else 0.0


def wait_until_quiet(min_seconds: int, max_seconds: int):
    """After a reset, wait until the previous incident has aged out of the metric
    windows, so it can't leak into the next case."""
    wait(min_seconds, "settling after reset")
    deadline = time.time() + max_seconds
    while True:
        values = [(q, prom_value(q), limit) for q, limit in QUIET_CHECKS]
        noisy = [(q, v) for q, v, limit in values if v > limit]
        if not noisy:
            print("  ✓ system quiet")
            return
        if time.time() > deadline:
            print(f"  ⚠️  still not quiet after {max_seconds}s, running anyway: {noisy}")
            return
        print(f"\r  ⏳ waiting for quiet: " + ", ".join(f"{v:.2f}" for _, v in noisy) + "   ",
              end="", flush=True)
        time.sleep(10)


def wait(seconds: int, label: str):
    for remaining in range(seconds, 0, -1):
        print(f"\r  ⏳ {label}: {remaining:3d}s ", end="", flush=True)
        time.sleep(1)
    print(f"\r  ⏳ {label}: done      ")


# ---------- grading ----------

def keyword_check(answer: str, groups: list[list[str]]) -> tuple[bool, list]:
    text = answer.lower()
    missing = [g for g in groups if not any(k.lower() in text for k in g)]
    return not missing, missing


def judge(client: OpenAI, answer: str, truth: str) -> dict:
    resp = client.chat.completions.create(
        model=JUDGE_MODEL,
        messages=[{"role": "user", "content": JUDGE_PROMPT.format(truth=truth, answer=answer)}],
        response_format={"type": "json_object"},
    )
    try:
        return json.loads(resp.choices[0].message.content)
    except (json.JSONDecodeError, TypeError) as e:
        return {"root_cause_correct": False, "remediation_ok": False, "score": 0,
                "reason": f"judge returned invalid JSON: {e}"}


# ---------- runner ----------

def run_case(client: OpenAI, case: dict, prompt: str, settle: int, quiet_timeout: int,
             use_judge: bool) -> dict:
    name, scenario = case["name"], case.get("scenario")
    print(f"\n▶ {name}")

    reset_sim()
    wait_until_quiet(settle, quiet_timeout)
    if scenario:
        start_scenario(scenario)
        wait(case.get("warmup", 90), f"warming up {scenario}")

    t0 = time.time()
    result = agent.ask(client, [], prompt, verbose=False)
    elapsed = time.time() - t0
    answer = result["answer"]
    print(f"  🤖 agent finished: {result['steps']} steps, {len(result['tool_calls'])} tool calls, {elapsed:.0f}s")

    kw_ok, missing = keyword_check(answer, case.get("must_mention", []))
    if scenario:
        key = answer_key(scenario)
        truth = yaml.safe_dump(key, sort_keys=False)
    else:
        key, truth = None, case["expectation"]

    verdict = judge(client, answer, truth) if use_judge else None
    passed = kw_ok and result["stopped"] is None and (
        verdict is None or (verdict.get("root_cause_correct") and verdict.get("remediation_ok")))

    print(f"  keywords: {'✅' if kw_ok else '❌ missing ' + str(missing)}")
    if verdict:
        print(f"  judge: root_cause={verdict.get('root_cause_correct')} "
              f"remediation={verdict.get('remediation_ok')} score={verdict.get('score')} "
              f"— {verdict.get('reason')}")
    print(f"  {'PASS ✅' if passed else 'FAIL ❌'}")

    return {
        "case": name, "scenario": scenario, "passed": bool(passed),
        "keywords_ok": kw_ok, "keywords_missing": missing, "judge": verdict,
        "steps": result["steps"], "tool_calls": result["tool_calls"],
        "stopped": result["stopped"], "seconds": round(elapsed, 1),
        "answer": answer, "answer_key": key,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cases", help="comma-separated case names (default: all)")
    ap.add_argument("--settle", type=int, default=30,
                    help="minimum seconds to wait after reset (default 30)")
    ap.add_argument("--quiet-timeout", type=int, default=480,
                    help="max extra seconds to wait for the previous incident to age out of "
                         "metrics before running anyway (default 480)")
    ap.add_argument("--no-judge", action="store_true", help="keyword check only, no LLM judge")
    args = ap.parse_args()

    spec = yaml.safe_load((HERE / "eval_cases.yaml").read_text())
    cases = spec["cases"]
    if args.cases:
        wanted = set(args.cases.split(","))
        unknown = wanted - {c["name"] for c in cases}
        if unknown:
            sys.exit(f"unknown case(s): {', '.join(sorted(unknown))}")
        cases = [c for c in cases if c["name"] in wanted]

    client = OpenAI()
    print(f"agent model: {agent.MODEL}   judge: {'off' if args.no_judge else JUDGE_MODEL}   cases: {len(cases)}")

    results = []
    try:
        for case in cases:
            prompt = case.get("prompt", spec["default_prompt"])
            try:
                results.append(run_case(client, case, prompt, args.settle, args.quiet_timeout, not args.no_judge))
            except Exception as e:  # keep going; record the failure
                print(f"  💥 error: {type(e).__name__}: {e}")
                results.append({"case": case["name"], "passed": False, "error": f"{type(e).__name__}: {e}"})
    finally:
        reset_sim()

    passed = sum(r["passed"] for r in results)
    print("\n" + "=" * 60)
    for r in results:
        extra = r.get("error") or f"{r['steps']} steps, {r['seconds']}s"
        print(f"  {'✅' if r['passed'] else '❌'} {r['case']:<28} {extra}")
    print(f"\n  {passed}/{len(results)} passed")

    out_dir = HERE / "eval_results"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    out.write_text(json.dumps({"model": agent.MODEL, "judge_model": JUDGE_MODEL,
                               "passed": passed, "total": len(results), "results": results}, indent=2))
    print(f"  results: {out}")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
