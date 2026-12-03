import asyncio
import random
import time

from fastapi import HTTPException
from prometheus_client import Counter, Gauge
from pydantic import BaseModel

from common import faults
from common.app import create_app
from common.logging import get_logger

log = get_logger("kafka")

TOPIC = "order.events"
GROUP = "settlement-worker"
PARTITIONS = 3
BASE_CONSUME_PER_SEC = 40.0  # per whole group; comfortably above baseline produce rate

LAG = Gauge("kafka_consumergroup_lag", "Messages behind log end offset", ["group", "topic", "partition"])
PRODUCED = Counter("kafka_messages_produced_total", "Messages produced", ["topic"])
CONSUMED = Counter("kafka_messages_consumed_total", "Messages consumed", ["group", "topic"])
LOG_END = Gauge("kafka_topic_partition_log_end_offset", "Log end offset", ["topic", "partition"])
COMMITTED = Gauge("kafka_consumergroup_committed_offset", "Committed offset", ["group", "topic", "partition"])

log_end = [0] * PARTITIONS
committed = [0] * PARTITIONS
state = {"last_poll": time.time(), "stall_logged": False, "slow_logged": False}


def publish_gauges() -> None:
    for p in range(PARTITIONS):
        LAG.labels(GROUP, TOPIC, str(p)).set(log_end[p] - committed[p])
        LOG_END.labels(TOPIC, str(p)).set(log_end[p])
        COMMITTED.labels(GROUP, TOPIC, str(p)).set(committed[p])


async def consumer_loop() -> None:
    carry = 0.0
    tick = 0.25
    while True:
        await asyncio.sleep(tick)
        if faults.active("kafka_consumer_stalled"):
            if not state["stall_logged"]:
                log.error("consumer poll loop blocked: max.poll.interval.ms exceeded, member removed from group",
                          extra={"group": GROUP, "topic": TOPIC})
                state["stall_logged"] = True
            publish_gauges()
            continue
        state["stall_logged"] = False
        rate = BASE_CONSUME_PER_SEC
        slow = faults.active("kafka_consumer_slow")
        if slow:
            rate *= 1 - (1 - slow.get("rate_factor", 0.2)) * slow["intensity"]
            if not state["slow_logged"]:
                log.warning("settlement handler latency elevated, batch processing slower than poll interval",
                            extra={"group": GROUP, "topic": TOPIC})
                state["slow_logged"] = True
        else:
            state["slow_logged"] = False
        carry += rate * tick
        budget = int(carry)
        carry -= budget
        state["last_poll"] = time.time()
        while budget > 0 and any(log_end[p] > committed[p] for p in range(PARTITIONS)):
            for p in range(PARTITIONS):
                if budget > 0 and committed[p] < log_end[p]:
                    committed[p] += 1
                    budget -= 1
                    CONSUMED.labels(GROUP, TOPIC).inc()
        publish_gauges()


async def start() -> None:
    publish_gauges()
    asyncio.create_task(consumer_loop())


async def ready_check() -> dict:
    total_lag = sum(log_end[p] - committed[p] for p in range(PARTITIONS))
    return {"consumer": {"ok": total_lag < 5000, "lag": total_lag}}


app = create_app("kafka-simulator", ready_check=ready_check, on_startup=start)


class Message(BaseModel):
    key: str
    value: dict = {}


@app.post("/topics/{topic}/messages", status_code=202)
async def produce(topic: str, m: Message):
    if topic != TOPIC:
        raise HTTPException(404, "unknown topic")
    p = hash(m.key) % PARTITIONS
    log_end[p] += 1
    PRODUCED.labels(topic).inc()
    return {"topic": topic, "partition": p, "offset": log_end[p] - 1}


@app.get("/internal/consumer-groups")
async def groups():
    parts = [{"partition": p, "log_end_offset": log_end[p], "committed_offset": committed[p],
              "lag": log_end[p] - committed[p]} for p in range(PARTITIONS)]
    return [{"group": GROUP, "topic": TOPIC, "state": "Stable", "total_lag": sum(x["lag"] for x in parts),
             "seconds_since_last_poll": round(time.time() - state["last_poll"], 1), "partitions": parts}]


@app.post("/internal/skip-to-end")
async def skip_to_end(group: str = GROUP):
    """Operational control used by the clear_consumer_lag action: commit offsets to log end."""
    if group != GROUP:
        raise HTTPException(404, "unknown group")
    skipped = sum(log_end[p] - committed[p] for p in range(PARTITIONS))
    for p in range(PARTITIONS):
        committed[p] = log_end[p]
    publish_gauges()
    log.warning(f"offsets reset to log end for group {group}, {skipped} messages skipped",
                extra={"group": group, "skipped": skipped})
    return {"skipped": skipped}
