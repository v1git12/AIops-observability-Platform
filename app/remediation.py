"""Shared remediation helpers: the action catalog and recovery verification (used by SRE and the human step)."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from .otel.query import TelemetryQuery
from .thresholds import evaluate

ACTION_CATALOG: dict[str, str] = {
    "increase_db_pool": "Raise the database connection pool max size and roll the config",
    "restart_service": "Rolling-restart the affected service pods",
    "rollback_deploy": "Roll back the most recent deployment of the affected service",
    "cleanup_disk": "Purge archived WAL / old logs and rotate to free disk space",
    "enable_circuit_breaker": "Enable a circuit breaker / fail fast on the failing upstream dependency",
    "warm_cache": "Pre-warm hot cache keys and add TTL jitter to avoid synchronized expiry",
}


async def verify_recovery(q: TelemetryQuery, rules: list[dict[str, Any]], services: list[str],
                          tick_seconds: float, max_ticks: int) -> dict[str, Any]:
    """Poll until no threshold breach (2 consecutive healthy samples) remains on `services`, or time out."""
    t0 = time.monotonic()
    remaining: list[str] = []
    for _ in range(max_ticks):
        await asyncio.sleep(tick_seconds)
        breaches = evaluate(q, rules, services=services or None, min_consecutive=2)
        # healthy = none of the originally affected services still breaching
        remaining = [b.text for b in breaches]
        if not remaining:
            return {"recovered": True, "waited_s": round(time.monotonic() - t0, 2), "remaining": []}
    return {"recovered": False, "waited_s": round(time.monotonic() - t0, 2), "remaining": remaining[:5]}
