import asyncio
import math
import os
import random
import time

import httpx
from fastapi import HTTPException
from prometheus_client import Counter, Gauge

from common.app import create_app
from common.logging import get_logger

log = get_logger("traffic")
TARGET = os.getenv("ORDER_URL", "http://order-service:8080")
BASE_RPS = float(os.getenv("BASE_RPS", "8"))
MAX_INFLIGHT = 200

SENT = Counter("traffic_requests_total", "Client requests sent", ["outcome"])
RATE = Gauge("traffic_target_rps", "Current target request rate")

SKUS = [("SKU-1001", 249.0), ("SKU-1002", 599.0), ("SKU-2040", 89.5), ("SKU-3310", 1299.0), ("SKU-4120", 45.0)]
METHODS = ["card"] * 5 + ["upi"] * 4 + ["wallet"]

state = {"multiplier": 1.0, "paused": False}
inflight = 0


def current_rps() -> float:
    # gentle day/night style swing (~10 min period) plus jitter
    swing = 1 + 0.35 * math.sin(time.time() / 95)
    return max(0.2, BASE_RPS * state["multiplier"] * swing * random.uniform(0.9, 1.1))


def build_order() -> dict:
    n = random.choice([1, 1, 1, 2, 3])
    items = [{"sku": s, "qty": random.randint(1, 3), "price": p} for s, p in random.sample(SKUS, n)]
    order = {"customer_id": f"cust_{random.randint(1, 5000)}", "items": items,
             "payment_method": random.choice(METHODS)}
    if random.random() < 0.02:  # ~2% client mistakes -> legitimate 4xx baseline
        order["items"] = [] if random.random() < 0.5 else [{"sku": "SKU-X", "qty": 0, "price": 10}]
    return order


async def one_request(client: httpx.AsyncClient) -> None:
    global inflight
    inflight += 1
    try:
        for attempt in range(2):
            try:
                r = await client.post(f"{TARGET}/orders", json=build_order(), timeout=8.0)
                SENT.labels(f"http_{r.status_code // 100}xx").inc()
                # clients retry once on 5xx, like a real mobile app
                if r.status_code >= 500 and attempt == 0:
                    await asyncio.sleep(random.uniform(0.2, 0.8))
                    continue
                return
            except httpx.TimeoutException:
                SENT.labels("timeout").inc()
                return
            except httpx.TransportError:
                SENT.labels("connect_error").inc()
                return
    finally:
        inflight -= 1


async def run_forever() -> None:
    limits = httpx.Limits(max_connections=MAX_INFLIGHT, max_keepalive_connections=0)
    async with httpx.AsyncClient(limits=limits) as client:
        while True:
            if state["paused"]:
                RATE.set(0)
                await asyncio.sleep(1)
                continue
            rps = current_rps()
            RATE.set(rps)
            if inflight < MAX_INFLIGHT:
                asyncio.create_task(one_request(client))
            await asyncio.sleep(random.expovariate(rps))


async def start() -> None:
    asyncio.create_task(run_forever())


app = create_app("traffic-generator", on_startup=start)


@app.get("/control")
async def get_control():
    return {"base_rps": BASE_RPS, "multiplier": state["multiplier"], "paused": state["paused"],
            "current_rps": round(current_rps(), 2), "inflight": inflight}


@app.post("/control")
async def set_control(multiplier: float | None = None, paused: bool | None = None):
    if multiplier is not None:
        if not 0 < multiplier <= 10:
            raise HTTPException(422, "multiplier must be in (0, 10]")
        state["multiplier"] = multiplier
    if paused is not None:
        state["paused"] = paused
    return await get_control()
