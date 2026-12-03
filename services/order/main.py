import asyncio
import os
import uuid
from collections import OrderedDict

import httpx
from fastapi import HTTPException
from prometheus_client import Counter
from pydantic import BaseModel

from common import faults
from common.app import create_app, request_id_var
from common.client import DependencyError, call
from common.logging import get_logger

log = get_logger("order")
DB_URL = os.getenv("DB_URL", "http://db-simulator:8080")
PAYMENT_URL = os.getenv("PAYMENT_URL", "http://payment-service:8080")
KAFKA_URL = os.getenv("KAFKA_URL", "http://kafka-simulator:8080")
PAYMENT_TIMEOUT = 4.0

ORDERS = Counter("orders_total", "Orders by outcome", ["status"])

# no keep-alive: each request re-resolves DNS so calls spread across payment replicas
http = httpx.AsyncClient(limits=httpx.Limits(max_keepalive_connections=0))
orders: OrderedDict[str, dict] = OrderedDict()

app = create_app("order-service")


async def publish_event(order_id: str, rec: dict) -> None:
    """Best-effort publish; a Kafka problem must never fail the order."""
    try:
        await call(http, "kafka-simulator", "POST", f"{KAFKA_URL}/topics/order.events/messages", 2.0,
                   json={"key": order_id, "value": {"order_id": order_id, "total": rec["total"]}})
    except DependencyError as e:
        log.warning(f"failed to publish order event: {e.kind} {e.detail}", extra={"order_id": order_id})


class OrderItem(BaseModel):
    sku: str
    qty: int = 1
    price: float


class OrderRequest(BaseModel):
    customer_id: str
    items: list[OrderItem]
    payment_method: str = "card"


@app.post("/orders", status_code=201)
async def create_order(o: OrderRequest):
    rid = request_id_var.get()
    if not o.items or any(i.qty < 1 or i.price <= 0 for i in o.items):
        ORDERS.labels("rejected").inc()
        raise HTTPException(422, "invalid order")

    f = faults.active("http_5xx")
    if f and faults.roll(f.get("error_rate", 0.3), f["intensity"]):
        log.error("unexpected error while creating order: internal server error",
                  extra={"request_id": rid, "customer_id": o.customer_id})
        ORDERS.labels("failed").inc()
        raise HTTPException(500, "internal server error")

    order_id = "ord_" + uuid.uuid4().hex[:12]
    total = round(sum(i.qty * i.price for i in o.items), 2)

    try:
        await call(http, "db-simulator", "POST", f"{DB_URL}/query", 3.0,
                   json={"query_class": "insert_order", "caller": "order-service"})
    except DependencyError as e:
        log.error(f"failed to persist order: {e.kind} {e.detail}",
                  extra={"request_id": rid, "order_id": order_id, "dependency": "db-simulator"})
        ORDERS.labels("failed").inc()
        raise HTTPException(503, "order could not be saved")

    try:
        r = await call(http, "payment-service", "POST", f"{PAYMENT_URL}/payments", PAYMENT_TIMEOUT,
                       json={"order_id": order_id, "amount": total, "method": o.payment_method})
        payment = r.json()
    except DependencyError as e:
        log.error(f"payment failed for order {order_id}: {e.kind} {e.detail}",
                  extra={"request_id": rid, "order_id": order_id, "dependency": "payment-service",
                         "upstream_status": e.status})
        ORDERS.labels("payment_failed").inc()
        rec = {"order_id": order_id, "customer_id": o.customer_id, "total": total, "status": "payment_failed"}
        orders[order_id] = rec
        raise HTTPException(502, "payment could not be processed")

    if r.status_code >= 400:
        ORDERS.labels("rejected").inc()
        raise HTTPException(r.status_code, "payment rejected")

    status = "confirmed" if payment["status"] == "captured" else "payment_declined"
    ORDERS.labels(status).inc()
    rec = {"order_id": order_id, "customer_id": o.customer_id, "total": total, "status": status,
           "payment_id": payment["payment_id"]}
    orders[order_id] = rec
    if status == "confirmed":
        asyncio.create_task(publish_event(order_id, rec))
    if len(orders) > 5000:
        orders.popitem(last=False)
    return rec


@app.get("/orders/{order_id}")
async def get_order(order_id: str):
    rec = orders.get(order_id)
    if not rec:
        raise HTTPException(404, "order not found")
    return rec
