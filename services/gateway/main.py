import asyncio
import random
import uuid

from fastapi import HTTPException
from prometheus_client import Counter
from pydantic import BaseModel

from common import faults
from common.app import create_app, request_id_var
from common.latency import sleep_ms
from common.logging import get_logger

log = get_logger("gateway")
PROVIDER = "acmepay"
BASE_MEDIAN_MS = 120
BASE_DECLINE_RATE = 0.04
BASE_ERROR_RATE = 0.002

CHARGES = Counter("gateway_charges_total", "Charge attempts by outcome", ["provider", "outcome"])
DECLINE_REASONS = ["insufficient_funds", "card_declined", "upi_limit_exceeded", "do_not_honor"]

app = create_app("payment-gateway")


class Charge(BaseModel):
    amount: float
    currency: str = "INR"
    method: str
    reference: str


@app.post("/v1/charges")
async def create_charge(c: Charge):
    rid = request_id_var.get()

    outage = faults.active("gateway_outage")
    if outage:
        CHARGES.labels(PROVIDER, "unavailable").inc()
        log.error("provider unavailable: upstream connection refused",
                  extra={"request_id": rid, "provider": PROVIDER, "reference": c.reference})
        raise HTTPException(503, "service unavailable")

    median = BASE_MEDIAN_MS
    lat = faults.active("gateway_latency")
    if lat:
        median += lat.get("added_latency_ms", 3000) * lat["intensity"]
    await sleep_ms(median)

    err = faults.active("gateway_errors")
    error_rate = BASE_ERROR_RATE + (err.get("error_rate", 0.5) * err["intensity"] if err else 0)
    if random.random() < error_rate:
        CHARGES.labels(PROVIDER, "error").inc()
        log.error("provider returned internal error",
                  extra={"request_id": rid, "provider": PROVIDER, "reference": c.reference})
        raise HTTPException(502, "bad gateway")

    if random.random() < BASE_DECLINE_RATE:
        reason = random.choice(DECLINE_REASONS)
        CHARGES.labels(PROVIDER, "declined").inc()
        return {"status": "declined", "reason": reason, "provider": PROVIDER}

    CHARGES.labels(PROVIDER, "approved").inc()
    return {"status": "approved", "charge_id": "ch_" + uuid.uuid4().hex[:14], "provider": PROVIDER}
