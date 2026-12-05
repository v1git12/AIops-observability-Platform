"""Agent-facing telemetry tools. Agents read telemetry ONLY through TelemetryQuery (never the DB directly).

All windows are relative to `now_ns` (defaults to wall clock) so tests and the simulator can use a fake clock.
"""
from __future__ import annotations

import re
import time
from typing import Any

from ..db import Database, loads
from .store import AGENT_SERVICE

LATENCY = "http.server.request.duration"
REQ_COUNT = "http.server.request.count"
ERROR_RATIO = "http.server.error_ratio"  # derived from REQ_COUNT by status code
CPU = "process.cpu.utilization"
MEMORY = "system.memory.utilization"
DISK = "system.disk.utilization"
POOL_USED = "db.client.connection.count"
POOL_MAX = "db.client.connection.max"
POOL_PENDING = "db.client.connection.pending_requests"
QUEUE = "messaging.queue.depth"
CACHE_HIT = "cache.hit_ratio"

UNITS = {LATENCY: "s", ERROR_RATIO: "ratio", CPU: "ratio", MEMORY: "ratio", DISK: "ratio", POOL_USED: "connections",
         POOL_MAX: "connections", POOL_PENDING: "requests", QUEUE: "messages", CACHE_HIT: "ratio", REQ_COUNT: "requests"}
SEVERITY_ORDER = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3, "FATAL": 4}
_S = 1_000_000_000


class TelemetryQuery:
    def __init__(self, db: Database, clock=time.time_ns) -> None:
        self.db, self._clock = db, clock

    def _now(self, now_ns: int | None) -> int:
        return now_ns if now_ns is not None else self._clock()

    # ---- metrics ------------------------------------------------------------------------------
    def series(self, service: str, metric: str, window_s: float = 60, stat: str | None = None,
               now_ns: int | None = None) -> list[tuple[int, float]]:
        now = self._now(now_ns)
        lo = now - int(window_s * _S)
        if metric == ERROR_RATIO:
            rows = self.db.query(
                "SELECT ts_ns, SUM(CASE WHEN json_extract(attributes,'$.\"http.response.status_code\"') >= 500"
                " THEN value ELSE 0 END) AS err, SUM(value) AS total FROM otel_metrics"
                " WHERE service=? AND name=? AND ts_ns>? AND ts_ns<=? GROUP BY ts_ns ORDER BY ts_ns",
                (service, REQ_COUNT, lo, now))
            return [(r["ts_ns"], (r["err"] / r["total"]) if r["total"] else 0.0) for r in rows]
        if metric == LATENCY and stat is None:
            stat = "p95"
        sql = "SELECT ts_ns, value FROM otel_metrics WHERE service=? AND name=? AND ts_ns>? AND ts_ns<=?"
        params: list[Any] = [service, metric, lo, now]
        if stat:
            sql += " AND json_extract(attributes,'$.stat') = ?"
            params.append(stat)
        rows = self.db.query(sql + " ORDER BY ts_ns", params)
        return [(r["ts_ns"], r["value"]) for r in rows]

    def tail(self, service: str, metric: str, n: int, stat: str | None = None, now_ns: int | None = None) -> list[tuple[int, float]]:
        """Last n points (any age within 5 min), oldest first."""
        return self.series(service, metric, 300, stat, now_ns)[-n:]

    def query_metrics(self, service: str, metric: str, window_s: float = 60, stat: str | None = None,
                      now_ns: int | None = None) -> dict[str, Any]:
        pts = self.series(service, metric, window_s, stat, now_ns)
        vals = [v for _, v in pts]
        slope = 0.0
        if len(pts) >= 2 and pts[-1][0] > pts[0][0]:
            slope = (vals[-1] - vals[0]) / ((pts[-1][0] - pts[0][0]) / _S) * 60  # change per minute
        step = max(1, len(pts) // 30)
        return {"service": service, "metric": metric, "stat": stat or ("p95" if metric == LATENCY else None),
                "unit": UNITS.get(metric, ""), "window_s": window_s, "n": len(pts),
                "latest": vals[-1] if vals else None, "avg": sum(vals) / len(vals) if vals else None,
                "min": min(vals) if vals else None, "max": max(vals) if vals else None,
                "slope_per_min": round(slope, 4), "points": [[t, round(v, 4)] for t, v in pts[::step]]}

    def services_with_metric(self, metric: str, now_ns: int | None = None, window_s: float = 120) -> list[str]:
        now = self._now(now_ns)
        name = REQ_COUNT if metric == ERROR_RATIO else metric
        rows = self.db.query("SELECT DISTINCT service FROM otel_metrics WHERE name=? AND ts_ns>?",
                             (name, now - int(window_s * _S)))
        return sorted(r["service"] for r in rows)

    def red_metrics(self, service: str, window_s: float = 60, now_ns: int | None = None) -> dict[str, Any]:
        now = self._now(now_ns)
        lo = now - int(window_s * _S)
        row = self.db.query("SELECT SUM(value) AS total FROM otel_metrics WHERE service=? AND name=? AND ts_ns>? AND ts_ns<=?",
                            (service, REQ_COUNT, lo, now))[0]
        err = self.series(service, ERROR_RATIO, window_s, None, now)
        lat = self.series(service, LATENCY, window_s, "p95", now)
        return {"service": service, "window_s": window_s, "rate_per_s": round((row["total"] or 0) / window_s, 2),
                "error_ratio": round(sum(v for _, v in err) / len(err), 4) if err else None,
                "p95_s": round(sum(v for _, v in lat) / len(lat), 4) if lat else None}

    # ---- traces -------------------------------------------------------------------------------
    @staticmethod
    def _span(r: dict[str, Any]) -> dict[str, Any]:
        return {"span_id": r["span_id"], "trace_id": r["trace_id"], "parent_span_id": r["parent_span_id"],
                "service": r["service"], "name": r["name"], "kind": r["kind"], "start_ns": r["start_ns"],
                "duration_ms": round((r["end_ns"] - r["start_ns"]) / 1e6, 1), "status": r["status"],
                "attributes": loads(r["attributes"]) or {}, "events": loads(r["events"]) or []}

    def get_trace(self, trace_id: str) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM otel_spans WHERE trace_id=? ORDER BY start_ns", (trace_id,))
        return [self._span(r) for r in rows]

    def fetch_traces(self, service: str | None = None, window_s: float = 120, status: str | None = None,
                     limit: int = 10, now_ns: int | None = None) -> list[dict[str, Any]]:
        """Trace summaries (newest first). status: 'error' keeps traces containing an ERROR span."""
        now = self._now(now_ns)
        sql = ("SELECT trace_id, MAX(end_ns) AS last_end FROM otel_spans WHERE service != ? AND end_ns>? AND end_ns<=?")
        params: list[Any] = [AGENT_SERVICE, now - int(window_s * _S), now]
        if service:
            sql += " AND service=?"
            params.append(service)
        if status == "error":
            sql += " AND status='ERROR'"
        rows = self.db.query(sql + " GROUP BY trace_id ORDER BY last_end DESC LIMIT ?", [*params, limit])
        return [self.summarize_trace(r["trace_id"]) for r in rows]

    def summarize_trace(self, trace_id: str) -> dict[str, Any]:
        spans = self.get_trace(trace_id)
        root = next((s for s in spans if s["parent_span_id"] is None), spans[0])
        errors = []
        for s in spans:
            if s["status"] == "ERROR":
                exc = next((e["attributes"] for e in s["events"] if e["name"] == "exception"), {})
                errors.append({"service": s["service"], "span": s["name"], "span_id": s["span_id"],
                               "exception_type": exc.get("exception.type") or s["attributes"].get("error.type"),
                               "message": exc.get("exception.message"), "origin": bool(exc)})
        child_ms: dict[str, float] = {}
        for s in spans:
            if s["parent_span_id"]:
                child_ms[s["parent_span_id"]] = child_ms.get(s["parent_span_id"], 0.0) + s["duration_ms"]
        slowest = max(spans, key=lambda s: s["duration_ms"] - child_ms.get(s["span_id"], 0.0))  # by self time
        return {"trace_id": trace_id, "start_ns": root["start_ns"], "root": root["name"], "root_service": root["service"],
                "duration_ms": root["duration_ms"],
                "status": "ERROR" if errors else "OK", "services": sorted({s["service"] for s in spans}),
                "span_count": len(spans), "errors": errors,
                "slowest_span": {"service": slowest["service"], "name": slowest["name"],
                                 "self_ms": round(slowest["duration_ms"] - child_ms.get(slowest["span_id"], 0.0), 1)}}

    def dependency_map(self, window_s: float = 300, now_ns: int | None = None) -> list[dict[str, Any]]:
        now = self._now(now_ns)
        rows = self.db.query(
            "SELECT service, json_extract(attributes,'$.\"peer.service\"') AS peer, COUNT(*) AS calls,"
            " SUM(status='ERROR') AS errors, AVG(end_ns-start_ns)/1e6 AS avg_ms FROM otel_spans"
            " WHERE kind='CLIENT' AND service != ? AND end_ns>? AND end_ns<=? AND peer IS NOT NULL"
            " GROUP BY service, peer ORDER BY calls DESC", (AGENT_SERVICE, now - int(window_s * _S), now))
        return [{"from": r["service"], "to": r["peer"], "calls": r["calls"], "errors": r["errors"] or 0,
                 "avg_ms": round(r["avg_ms"], 1)} for r in rows]

    # ---- logs ---------------------------------------------------------------------------------
    def fetch_logs(self, service: str | None = None, window_s: float = 120, trace_id: str | None = None,
                   min_severity: str = "INFO", limit: int = 50, contains: str | None = None,
                   now_ns: int | None = None) -> list[dict[str, Any]]:
        now = self._now(now_ns)
        sql = "SELECT * FROM otel_logs WHERE ts_ns>? AND ts_ns<=?"
        params: list[Any] = [now - int(window_s * _S), now]
        if service:
            sql += " AND service=?"
            params.append(service)
        if trace_id:
            sql += " AND trace_id=?"
            params.append(trace_id)
        if contains:
            sql += " AND body LIKE ?"
            params.append(f"%{contains}%")
        floor = SEVERITY_ORDER.get(min_severity.upper(), 1)
        sql += " AND severity IN (%s)" % ",".join(f"'{k}'" for k, v in SEVERITY_ORDER.items() if v >= floor)
        rows = self.db.query(sql + " ORDER BY id DESC LIMIT ?", [*params, limit])
        return [{"id": r["id"], "ts_ns": r["ts_ns"], "service": r["service"], "severity": r["severity"], "body": r["body"],
                 "trace_id": r["trace_id"], "span_id": r["span_id"], "attributes": loads(r["attributes"]) or {}}
                for r in reversed(rows)]

    def log_clusters(self, service: str | None = None, window_s: float = 120, min_severity: str = "WARN",
                     now_ns: int | None = None) -> list[dict[str, Any]]:
        """Group similar log bodies (digits normalised) to spot dominant error patterns."""
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for lg in self.fetch_logs(service, window_s, None, min_severity, 500, None, now_ns):
            key = (lg["service"], re.sub(r"\d+", "N", lg["body"]))
            g = groups.setdefault(key, {"service": lg["service"], "pattern": key[1], "severity": lg["severity"],
                                        "count": 0, "example_id": lg["id"], "first_ts_ns": lg["ts_ns"]})
            g["count"] += 1
        return sorted(groups.values(), key=lambda g: -g["count"])

    def deploy_events(self, window_s: float = 900, now_ns: int | None = None,
                      active_only: bool = True) -> list[dict[str, Any]]:
        """Deployment markers (logs carrying deployment.id). active_only drops deployments that were rolled back."""
        now = self._now(now_ns)
        rows = self.db.query(
            "SELECT * FROM otel_logs WHERE ts_ns>? AND ts_ns<=? AND json_extract(attributes,'$.\"deployment.id\"') IS NOT NULL"
            " ORDER BY ts_ns", (now - int(window_s * _S), now))
        out = [{"id": r["id"], "ts_ns": r["ts_ns"], "service": r["service"], "body": r["body"],
                "attributes": loads(r["attributes"])} for r in rows]
        if active_only:
            out = [d for d in out if self.get_resource_attrs(d["service"]).get("service.version")
                   == d["attributes"].get("deployment.to_version")]
        return out

    def remediation_events(self, window_s: float = 900, now_ns: int | None = None) -> list[dict[str, Any]]:
        now = self._now(now_ns)
        rows = self.db.query(
            "SELECT * FROM otel_logs WHERE ts_ns>? AND ts_ns<=? AND json_extract(attributes,'$.\"remediation.action\"') IS NOT NULL"
            " ORDER BY ts_ns", (now - int(window_s * _S), now))
        return [{"id": r["id"], "ts_ns": r["ts_ns"], "service": r["service"], "body": r["body"],
                 "attributes": loads(r["attributes"])} for r in rows]

    # ---- resource -----------------------------------------------------------------------------
    def get_resource_attrs(self, service: str) -> dict[str, Any]:
        for table, order in (("otel_spans", "end_ns"), ("otel_logs", "ts_ns"), ("otel_metrics", "ts_ns")):
            rows = self.db.query(f"SELECT resource FROM {table} WHERE service=? ORDER BY {order} DESC LIMIT 1", (service,))
            if rows:
                return loads(rows[0]["resource"]) or {}
        return {}

    def version_changes(self, window_s: float = 900, now_ns: int | None = None) -> list[dict[str, Any]]:
        """Services running a different service.version now than at the start of the window (bad-deploy signal)."""
        now = self._now(now_ns)
        rows = self.db.query(
            "SELECT service, json_extract(resource,'$.\"service.version\"') AS version, MIN(ts_ns) AS first_ns,"
            " MAX(ts_ns) AS last_ns FROM otel_metrics WHERE ts_ns>? AND ts_ns<=? GROUP BY service, version",
            (now - int(window_s * _S), now))
        by_service: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_service.setdefault(r["service"], []).append(r)
        out = []
        for svc, vs in by_service.items():
            earliest = min(vs, key=lambda r: r["first_ns"])
            current = max(vs, key=lambda r: r["last_ns"])
            if current["version"] != earliest["version"]:
                out.append({"service": svc, "from": earliest["version"], "to": current["version"], "at_ns": current["first_ns"]})
        return out

    # ---- live overview for the UI -------------------------------------------------------------
    _OVERVIEW_METRICS = (LATENCY, ERROR_RATIO, CPU, MEMORY, DISK, POOL_PENDING, QUEUE, CACHE_HIT)

    def live_overview(self, rules: list[dict[str, Any]] | None = None, window_s: float = 90, now_ns: int | None = None,
                      feed: bool = True) -> dict[str, Any]:
        """One snapshot of every service's golden signals + recent traces and logs, for the live telemetry tab."""
        now = self._now(now_ns)
        limits = {r["metric"]: {"op": r["op"], "value": r["value"], "rule": r["id"]} for r in rules or []}
        services = sorted({s for m in (REQ_COUNT, CPU) for s in self.services_with_metric(m, now, window_s)})
        out = []
        for svc in services:
            metrics = {}
            for m in self._OVERVIEW_METRICS:
                pts = self.series(svc, m, window_s, "p95" if m == LATENCY else None, now)
                if not pts:
                    continue
                vals = [round(v, 4) for _, v in pts][-60:]
                lim = limits.get(m)
                breached = bool(lim) and len(vals) >= 3 and all(
                    (v > lim["value"]) if lim["op"] == ">" else (v < lim["value"]) for v in vals[-3:])
                metrics[m] = {"unit": UNITS.get(m, ""), "latest": vals[-1], "points": vals, "threshold": lim, "breached": breached}
            res = self.get_resource_attrs(svc)
            out.append({"service": svc, "version": res.get("service.version"), "environment": res.get("deployment.environment"),
                        "red": self.red_metrics(svc, 15, now), "metrics": metrics,
                        "breached": any(x["breached"] for x in metrics.values())})
        if not feed:
            return {"now_ns": now, "window_s": window_s, "services": out}
        traces = {t["trace_id"]: t for t in self.fetch_traces(None, window_s, None, 8, now)}
        traces.update({t["trace_id"]: t for t in self.fetch_traces(None, window_s, "error", 4, now)})
        return {"now_ns": now, "window_s": window_s, "services": out, "dependencies": self.dependency_map(window_s, now),
                "traces": sorted(traces.values(), key=lambda t: -t["start_ns"])[:10],
                "logs": self.fetch_logs(None, window_s, None, "INFO", 40, None, now)}  # oldest first
