import os
import time
import uuid
from collections import OrderedDict

import httpx
from fastapi import HTTPException
from prometheus_client import Counter, Gauge
from pydantic import BaseModel

from common import faults
from common.app import create_app, request_id_var
from common.client import DependencyError, call
from common.logging import INSTANCE, get_logger

log = get_logger("payment")
DB_URL = os.getenv("DB_URL", "http://db-simulator:8080")
GATEWAY_URL = os.getenv("GATEWAY_URL", "http://payment-gateway:8080")
GATEWAY_TIMEOUT = 2.5
GATEWAY_RETRIES = 1
BASELINE_ERROR_RATE = 0.003

PAYMENTS = Counter("payments_total", "Payments by outcome", ["status", "reason", "method", "provider"])
BREAKER_STATE = Gauge("circuit_breaker_state", "0=closed 1=half_open 2=open", ["dependency"])

http = httpx.AsyncClient()
store: OrderedDict[str, dict] = OrderedDict()


class Breaker:
    def __init__(self, threshold: int = 5, cooldown: float = 15.0):
        self.threshold, self.cooldown = threshold, cooldown
        self.failures, self.opened_at, self.state = 0, 0.0, "closed"
        self.forced: str | None = None  # operator override: "open" | "closed" | None

    def allow(self) -> bool:
        if self.forced == "closed":
            return True
        if self.forced == "open":
            return False
        if self.state == "open":
            if time.time() - self.opened_at >= self.cooldown:
                self.state = "half_open"
                BREAKER_STATE.labels("payment-gateway").set(1)
                return True
            return False
        return True

    def success(self) -> None:
        if self.state != "closed":
            log.info("circuit breaker closed for payment-gateway", extra={"event": "breaker_closed"})
        self.failures, self.state = 0, "closed"
        BREAKER_STATE.labels("payment-gateway").set(0)

    def failure(self) -> None:
        self.failures += 1
        if self.state == "half_open" or self.failures >= self.threshold:
            if self.state != "open":
                log.error(f"circuit breaker opened for payment-gateway after {self.failures} consecutive failures",
                          extra={"event": "breaker_open"})
            self.state, self.opened_at = "open", time.time()
            BREAKER_STATE.labels("payment-gateway").set(2)


breaker = Breaker()
BREAKER_STATE.labels("payment-gateway").set(0)


async def ready_check() -> dict:
    return {"gateway_breaker": {"ok": breaker.state != "open", "state": breaker.state}}


app = create_app("payment-service", ready_check=ready_check)


class PaymentRequest(BaseModel):
    order_id: str
    amount: float
    method: str = "card"  # card | upi | wallet
    currency: str = "INR"


def _fail(status: int, reason: str, method: str, detail: str):
    PAYMENTS.labels("failed", reason, method, "acmepay").inc()
    raise HTTPException(status, detail)


@app.post("/payments", status_code=201)
async def create_payment(p: PaymentRequest):
    rid = request_id_var.get()
    if p.amount <= 0 or p.method not in ("card", "upi", "wallet"):
        PAYMENTS.labels("rejected", "invalid_request", p.method, "none").inc()
        raise HTTPException(422, "invalid payment request")

    # baseline background noise: rare transient failures present in any real system
    if faults.roll(BASELINE_ERROR_RATE):
        log.error("transaction aborted: deadlock detected, retry exhausted",
                  extra={"request_id": rid, "order_id": p.order_id, "method": p.method})
        _fail(500, "internal_error", p.method, "internal server error")

    # fault: generic 5xx / single bad instance
    for kind in ("http_5xx", "instance_failure"):
        f = faults.active(kind)
        if f and faults.roll(f.get("error_rate", 0.3), f["intensity"]):
            log.error("unexpected error while processing payment: internal server error",
                      extra={"request_id": rid, "order_id": p.order_id, "method": p.method})
            _fail(500, "internal_error", p.method, "internal server error")

    # fault: regression introduced by a release, only on a specific payment method
    bd = faults.active("bad_deploy")
    if bd and p.method == bd.get("failing_method", "upi") and faults.roll(bd.get("error_rate", 0.9)):
        log.error("failed to build payment instrument: KeyError 'vpa_handle'",
                  extra={"request_id": rid, "order_id": p.order_id, "method": p.method,
                         "exc_type": "KeyError", "handler": "UpiInstrumentBuilder.build"})
        _fail(500, "internal_error", p.method, "internal server error")

    payment_id = "pay_" + uuid.uuid4().hex[:12]
    try:
        await call(http, "db-simulator", "POST", f"{DB_URL}/query", 3.0,
                   json={"query_class": "insert_payment", "caller": "payment-service"})
    except DependencyError as e:
        log.error(f"database write failed: {e.kind} {e.detail}",
                  extra={"request_id": rid, "order_id": p.order_id, "dependency": "db-simulator"})
        _fail(503, "db_unavailable", p.method, "database unavailable")

    if not breaker.allow():
        log.warning("gateway call short-circuited: circuit breaker open",
                    extra={"request_id": rid, "order_id": p.order_id, "dependency": "payment-gateway"})
        _fail(503, "gateway_circuit_open", p.method, "payment provider unavailable")

    result = None
    for attempt in range(GATEWAY_RETRIES + 1):
        try:
            r = await call(http, "payment-gateway", "POST", f"{GATEWAY_URL}/v1/charges", GATEWAY_TIMEOUT,
                           json={"amount": p.amount, "currency": p.currency, "method": p.method,
                                 "reference": payment_id})
            result = r.json()
            breaker.success()
            break
        except DependencyError as e:
            breaker.failure()
            lvl = log.warning if attempt < GATEWAY_RETRIES else log.error
            lvl(f"upstream {e.kind} calling payment-gateway: {e.detail} (attempt {attempt + 1}/{GATEWAY_RETRIES + 1})",
                extra={"request_id": rid, "order_id": p.order_id, "dependency": "payment-gateway",
                       "provider": "acmepay", "attempt": attempt + 1})
            if not breaker.allow():
                break

    if result is None:
        _fail(504, "gateway_timeout", p.method, "payment provider timeout")

    if result["status"] == "declined":
        PAYMENTS.labels("declined", result["reason"], p.method, result["provider"]).inc()
        status = "declined"
    else:
        PAYMENTS.labels("success", "none", p.method, result["provider"]).inc()
        status = "captured"

    try:
        await call(http, "db-simulator", "POST", f"{DB_URL}/query", 3.0,
                   json={"query_class": "update_payment", "caller": "payment-service"})
    except DependencyError as e:
        log.error(f"database update failed after charge: {e.detail}",
                  extra={"request_id": rid, "order_id": p.order_id, "payment_id": payment_id})

    rec = {"payment_id": payment_id, "order_id": p.order_id, "amount": p.amount, "method": p.method,
           "status": status, "decline_reason": result.get("reason"), "instance": INSTANCE}
    store[payment_id] = rec
    if len(store) > 5000:
        store.popitem(last=False)
    return rec


@app.get("/payments/{payment_id}")
async def get_payment(payment_id: str):
    rec = store.get(payment_id)
    if not rec:
        raise HTTPException(404, "payment not found")
    return rec


@app.post("/payments/{payment_id}/refund")
async def refund(payment_id: str):
    rec = store.get(payment_id)
    if not rec:
        raise HTTPException(404, "payment not found")
    if rec["status"] != "captured":
        raise HTTPException(409, "only captured payments can be refunded")
    rec["status"] = "refunded"
    return rec


@app.post("/internal/breaker")
async def set_breaker(state: str | None = None):
    """Operational control for toggle_circuit_breaker. state: open | closed | null to clear override."""
    breaker.forced = state if state in ("open", "closed") else None
    log.info(f"circuit breaker override set to {breaker.forced}", extra={"event": "breaker_override"})
    return {"forced": breaker.forced}
