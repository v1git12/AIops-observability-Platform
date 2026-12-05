"""In-process event bus: publish -> persist to SQLite -> fan out to live SSE subscribers."""
from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, AsyncIterator

from .db import Database, dumps, loads
from .schemas import AgentEvent, now_iso

REPLAY_SIZE = 200


class EventBus:
    def __init__(self, db: Database) -> None:
        self._db = db
        self._recent: deque[AgentEvent] = deque(maxlen=REPLAY_SIZE)
        self._subscribers: set[asyncio.Queue[AgentEvent]] = set()

    def publish(self, type: str, *, agent: str | None = None, incident_id: str | None = None,
                data: dict[str, Any] | None = None) -> AgentEvent:
        ev = AgentEvent(type=type, agent=agent, incident_id=incident_id, data=data or {}, ts=now_iso())
        ev.id = self._db.execute(
            "INSERT INTO events (ts, type, agent, incident_id, data) VALUES (?,?,?,?,?)",
            (ev.ts, ev.type, ev.agent, ev.incident_id, dumps(ev.data)),
        )
        self._recent.append(ev)
        for q in list(self._subscribers):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:  # slow consumer: drop rather than block the pipeline
                pass
        return ev

    def history(self, incident_id: str | None = None, limit: int = 500) -> list[AgentEvent]:
        sql, params = "SELECT * FROM events", []
        if incident_id:
            sql += " WHERE incident_id = ?"
            params.append(incident_id)
        rows = self._db.query(sql + " ORDER BY id DESC LIMIT ?", [*params, limit])
        return [AgentEvent(id=r["id"], ts=r["ts"], type=r["type"], agent=r["agent"],
                           incident_id=r["incident_id"], data=loads(r["data"]) or {}) for r in reversed(rows)]

    async def subscribe(self, last_event_id: int = 0) -> AsyncIterator[AgentEvent]:
        """Yield recent events newer than last_event_id, then live events. Cleans up on close."""
        queue: asyncio.Queue[AgentEvent] = asyncio.Queue(maxsize=1000)
        replay = [e for e in self._recent if (e.id or 0) > last_event_id]
        self._subscribers.add(queue)
        try:
            for ev in replay:
                yield ev
            while True:
                yield await queue.get()
        finally:
            self._subscribers.discard(queue)


def format_sse(ev: AgentEvent) -> str:
    # No `event:` line: browsers deliver unnamed events to onmessage, and the type travels inside the JSON payload.
    return f"id: {ev.id}\ndata: {ev.model_dump_json()}\n\n"
