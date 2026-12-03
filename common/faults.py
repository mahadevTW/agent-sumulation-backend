import asyncio
import os
import random
import time

import httpx

SERVICE = os.getenv("SERVICE_NAME", "unknown")
INSTANCE = os.getenv("HOSTNAME", "local")
ADMIN_URL = os.getenv("SIM_ADMIN_URL", "http://sim-admin:8080")
POLL_SECONDS = float(os.getenv("FAULT_POLL_SECONDS", "2"))
INTERNAL_KEY = os.getenv("INTERNAL_KEY", "internal-dev-key")

_faults: dict[str, dict] = {}
_updated_at = 0.0
version_listeners: list = []  # callables(old, new) invoked when the registry changes this service's version


def active(kind: str) -> dict | None:
    """Return params of an active fault of this kind targeting this service/instance, else None."""
    f = _faults.get(kind)  # sim-admin already filtered by service/instance
    if not f:
        return None
    ramp = f.get("ramp_seconds", 0) or 0
    started = f.get("started_at", 0)
    intensity = 1.0 if not ramp else min(1.0, max(0.0, (time.time() - started) / ramp))
    return {**f.get("params", {}), "intensity": intensity}


def roll(probability: float, intensity: float = 1.0) -> bool:
    return random.random() < probability * intensity


async def poll_forever() -> None:
    global _faults, _updated_at
    async with httpx.AsyncClient(timeout=1.5) as client:
        while True:
            try:
                r = await client.get(f"{ADMIN_URL}/internal/state", params={"service": SERVICE, "instance": INSTANCE},
                                     headers={"x-internal-key": INTERNAL_KEY})
                if r.status_code == 200:
                    body = r.json()
                    _faults = {f["kind"]: f for f in body["faults"]}
                    _updated_at = time.time()
                    new_version = body.get("version")
                    old_version = os.getenv("SERVICE_VERSION", "0.0.0")
                    if new_version and new_version != old_version:
                        os.environ["SERVICE_VERSION"] = new_version
                        for cb in version_listeners:
                            cb(old_version, new_version)
            except Exception:
                pass  # fail open: keep last known state
            await asyncio.sleep(POLL_SECONDS)
