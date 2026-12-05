"""SQLite persistence. One connection guarded by a lock; fine for a single-process demo app."""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
  incident_id TEXT PRIMARY KEY, state TEXT NOT NULL, severity TEXT, service TEXT, title TEXT,
  scenario_id TEXT, opened_at TEXT NOT NULL, resolved_at TEXT, resolved_by TEXT, data TEXT
);
CREATE TABLE IF NOT EXISTS handoffs (
  handoff_id TEXT PRIMARY KEY, incident_id TEXT NOT NULL, from_agent TEXT, to_agent TEXT,
  created_at TEXT NOT NULL, valid INTEGER NOT NULL DEFAULT 1, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, type TEXT NOT NULL,
  agent TEXT, incident_id TEXT, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, incident_id TEXT, agent TEXT, model TEXT,
  mock INTEGER, latency_ms REAL, input_tokens INTEGER, output_tokens INTEGER,
  retries INTEGER DEFAULT 0, validation_failed INTEGER DEFAULT 0, error TEXT
);
CREATE TABLE IF NOT EXISTS otel_spans (
  span_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL, parent_span_id TEXT, service TEXT, name TEXT,
  kind TEXT, start_ns INTEGER, end_ns INTEGER, status TEXT, attributes TEXT, events TEXT, resource TEXT
);
CREATE TABLE IF NOT EXISTS otel_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ns INTEGER, service TEXT, severity TEXT, body TEXT,
  trace_id TEXT, span_id TEXT, attributes TEXT, resource TEXT
);
CREATE TABLE IF NOT EXISTS otel_metrics (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ns INTEGER, service TEXT, name TEXT, value REAL,
  attributes TEXT, resource TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_incident ON events(incident_id);
CREATE INDEX IF NOT EXISTS ix_handoffs_incident ON handoffs(incident_id);
CREATE INDEX IF NOT EXISTS ix_spans_trace ON otel_spans(trace_id);
CREATE INDEX IF NOT EXISTS ix_logs_trace ON otel_logs(trace_id);
CREATE INDEX IF NOT EXISTS ix_metrics_lookup ON otel_metrics(service, name, ts_ns);
"""


class Database:
    def __init__(self, path: str = ":memory:") -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run a write; returns lastrowid."""
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur.lastrowid or 0

    def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        with self._lock:
            self._conn.executemany(sql, [tuple(r) for r in rows])
            self._conn.commit()

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, separators=(",", ":"))


def loads(text: str | None) -> Any:
    return json.loads(text) if text else None
