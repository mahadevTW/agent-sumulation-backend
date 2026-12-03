"""Scenario loader and timeline runner."""
import asyncio
import os
import time
from pathlib import Path

import yaml

from common.logging import get_logger
from service import store

log = get_logger("scenarios")
DIR = Path(os.getenv("SCENARIO_DIR", "/scenarios"))

run: dict = {"name": None, "started_at": None, "tasks": [], "fired": []}


def load_all() -> dict[str, dict]:
    return {p.stem: yaml.safe_load(p.read_text()) for p in sorted(DIR.glob("*.yaml"))}


def public_view(s: dict, include_key: bool) -> dict:
    out = {"name": s["name"], "title": s["title"], "description": s["description"], "steps": s["steps"]}
    if include_key:
        out["answer_key"] = s["answer_key"]
    return out


async def _fire(scenario: dict, step: dict, create_fault) -> None:
    await asyncio.sleep(step["at"])
    if "deploy" in step:
        d = step["deploy"]
        store.add_deployment(d["service"], d["version"], d.get("author", "ci-bot"), d.get("changelog", ""))
    if "fault" in step:
        f = step["fault"]
        create_fault(f["kind"], f.get("target"), f.get("params", {}), f.get("ramp_seconds", 0), scenario["name"])
    run["fired"].append({"at": step["at"], "ts": time.time()})


def start(name: str, create_fault) -> dict:
    scenarios = load_all()
    if name not in scenarios:
        raise KeyError(name)
    stop()
    s = scenarios[name]
    run.update(name=name, started_at=time.time(), fired=[],
               tasks=[asyncio.create_task(_fire(s, st, create_fault)) for st in s["steps"]])
    return status()


def stop() -> dict:
    for t in run["tasks"]:
        t.cancel()
    cleared = store.delete_faults("scenario IS NOT NULL")
    run.update(name=None, started_at=None, tasks=[], fired=[])
    return {"stopped": True, "faults_removed": cleared}


def status() -> dict:
    return {"running": run["name"], "started_at": run["started_at"], "steps_fired": len(run["fired"]),
            "steps_total": len(load_all().get(run["name"], {}).get("steps", [])) if run["name"] else 0}
