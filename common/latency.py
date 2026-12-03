import asyncio
import math
import random


def lognormal(median_ms: float, sigma: float = 0.35) -> float:
    """Latency in seconds, log-normal around a median."""
    return random.lognormvariate(math.log(median_ms), sigma) / 1000.0


async def sleep_ms(median_ms: float, sigma: float = 0.35) -> float:
    d = lognormal(median_ms, sigma)
    await asyncio.sleep(d)
    return d
