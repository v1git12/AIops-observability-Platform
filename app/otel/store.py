"""OTel exporters and a buffered SQLite store for synthetic telemetry.

Synthetic services push spans/logs through the OTel SDK exporters below into `TelemetryStore`, which buffers
rows and writes them with one executemany per kind each simulator tick (`flush`). Agent spans (service
`aiops-agents`) are written directly and are never pruned.
"""
from __future__ import annotations

import threading
from typing import Any, Sequence

from opentelemetry.sdk.logs.export import LogRecordExporter, LogRecordExportResult
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from ..db import Database, dumps

AGENT_SERVICE = "aiops-agents"
RETENTION_NS = 60 * 60 * 1_000_000_000  # keep an hour of synthetic telemetry


def clean_attrs(a: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in (a or {}).items():
        out[k] = v if isinstance(v, (str, int, float, bool)) else list(v) if isinstance(v, (tuple, list)) else str(v)
    return out


def span_row(s: ReadableSpan) -> tuple:
    ctx = s.get_span_context()
    res = clean_attrs(s.resource.attributes)
    return (format(ctx.span_id, "016x"), format(ctx.trace_id, "032x"),
            format(s.parent.span_id, "016x") if s.parent else None,
            res.get("service.name"), s.name, s.kind.name, s.start_time, s.end_time, s.status.status_code.name,
            dumps(clean_attrs(s.attributes)),
            dumps([{"name": e.name, "ts_ns": e.timestamp, "attributes": clean_attrs(e.attributes)} for e in s.events]),
            dumps(res))


SPAN_SQL = ("INSERT OR REPLACE INTO otel_spans (span_id, trace_id, parent_span_id, service, name, kind, start_ns,"
            " end_ns, status, attributes, events, resource) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
LOG_SQL = ("INSERT INTO otel_logs (ts_ns, service, severity, body, trace_id, span_id, attributes, resource)"
           " VALUES (?,?,?,?,?,?,?,?)")
METRIC_SQL = "INSERT INTO otel_metrics (ts_ns, service, name, value, attributes, resource) VALUES (?,?,?,?,?,?)"


class TelemetryStore:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._lock = threading.Lock()
        self._spans: list[tuple] = []
        self._logs: list[tuple] = []
        self._metrics: list[tuple] = []

    def add_spans(self, rows: list[tuple]) -> None:
        with self._lock:
            self._spans += rows

    def add_logs(self, rows: list[tuple]) -> None:
        with self._lock:
            self._logs += rows

    def add_metrics(self, rows: list[tuple]) -> None:
        with self._lock:
            self._metrics += rows

    def flush(self) -> None:
        with self._lock:
            spans, logs, metrics = self._spans, self._logs, self._metrics
            self._spans, self._logs, self._metrics = [], [], []
        if spans:
            self.db.executemany(SPAN_SQL, spans)
        if logs:
            self.db.executemany(LOG_SQL, logs)
        if metrics:
            self.db.executemany(METRIC_SQL, metrics)

    def prune(self, now_ns: int) -> None:
        cutoff = now_ns - RETENTION_NS
        self.db.execute("DELETE FROM otel_metrics WHERE ts_ns < ?", (cutoff,))
        self.db.execute("DELETE FROM otel_logs WHERE ts_ns < ?", (cutoff,))
        self.db.execute("DELETE FROM otel_spans WHERE service != ? AND end_ns < ?", (AGENT_SERVICE, cutoff))


class SQLiteSpanExporter(SpanExporter):
    """Writes spans to SQLite directly (agents) or into a TelemetryStore buffer (synthetic services)."""

    def __init__(self, db: Database, store: TelemetryStore | None = None) -> None:
        self._db, self._store = db, store

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        rows = [span_row(s) for s in spans]
        if self._store:
            self._store.add_spans(rows)
        else:
            self._db.executemany(SPAN_SQL, rows)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass


class StoreLogExporter(LogRecordExporter):
    def __init__(self, store: TelemetryStore) -> None:
        self._store = store

    def export(self, batch: Sequence[Any]) -> LogRecordExportResult:
        rows = []
        for rec in batch:
            lr = rec.log_record
            res = clean_attrs(rec.resource.attributes)
            rows.append((lr.timestamp or lr.observed_timestamp, res.get("service.name"),
                         lr.severity_text or "INFO", str(lr.body),
                         format(lr.trace_id, "032x") if lr.trace_id else None,
                         format(lr.span_id, "016x") if lr.span_id else None,
                         dumps(clean_attrs(lr.attributes)), dumps(res)))
        self._store.add_logs(rows)
        return LogRecordExportResult.SUCCESS

    def shutdown(self, timeout_millis: float = 30000, **_: Any) -> None:
        pass

    def force_flush(self, timeout_millis: float = 10000) -> bool:
        return True
