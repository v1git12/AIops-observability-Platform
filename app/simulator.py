"""Synthetic production system: six services emitting OTel metrics, traces and logs, with injectable scenarios.

Ticks are driven by `tick(now_ns)` (tests pass a fake clock) or by `run()` on wall-clock time. All randomness
comes from a seeded RNG, so a given seed produces identical telemetry.
"""
from __future__ import annotations

import asyncio
import math
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from opentelemetry import trace
from opentelemetry.logs import SeverityNumber
from opentelemetry.trace import SpanKind, Status, StatusCode

from .config import Settings
from .otel.instrument import ServiceTelemetry
from .otel.store import TelemetryStore
from .scenarios import Scenario, load_scenarios

_S = 1_000_000_000

# Healthy baselines per service. metric keys: see app.scenarios.MetricKey
BASELINES: dict[str, dict[str, Any]] = {
    "checkout-api": {"version": "3.8.0", "latency": 0.18, "error_rate": 0.004, "cpu": 0.35, "memory": 0.55, "rate": 55},
    "payment-svc": {"version": "2.3.1", "latency": 0.25, "error_rate": 0.004, "cpu": 0.30, "memory": 0.50, "queue": 20, "rate": 40},
    "inventory-svc": {"version": "1.12.4", "latency": 0.12, "error_rate": 0.003, "cpu": 0.28, "memory": 0.48,
                      "pool_used": 8, "pool_max": 20, "pool_pending": 0, "rate": 45},
    "auth-svc": {"version": "5.0.2", "latency": 0.05, "error_rate": 0.001, "cpu": 0.20, "memory": 0.40, "rate": 70},
    "postgres": {"version": "15.4", "cpu": 0.30, "memory": 0.60, "disk": 0.50},
    "redis": {"version": "7.2.4", "cpu": 0.15, "memory": 0.45, "cache_hit": 0.93},
}
SEV = {"INFO": SeverityNumber.INFO, "WARN": SeverityNumber.WARN, "ERROR": SeverityNumber.ERROR}


@dataclass
class Node:
    """One span in a synthetic trace; durations are computed bottom-up, times assigned top-down."""
    service: str
    name: str
    kind: SpanKind
    own_ms: float
    attrs: dict[str, Any] = field(default_factory=dict)
    children: list["Node"] = field(default_factory=list)
    error: tuple[str, str, int] | None = None  # (type, message, http code)
    propagated: bool = False
    http: bool = False
    dur_ms: float = 0.0
    start_ns: int = 0


@dataclass
class ActiveScenario:
    scenario: Scenario
    started_tick: int
    started_ns: int
    fix_tick: int | None = None
    fix_level: float = 1.0
    old_version: str | None = None
    attempts: list[str] = field(default_factory=list)


class Simulator:
    RECOVERY_TICKS = 3

    def __init__(self, store: TelemetryStore, settings: Settings, scenarios: dict[str, Scenario] | None = None,
                 seed: int = 7, on_event: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.store, self.settings = store, settings
        self.scenarios = scenarios if scenarios is not None else load_scenarios(settings.data_dir / "scenarios.json")
        self.rng = random.Random(seed)
        self.on_event = on_event
        self.tick_no = 0
        self.active: ActiveScenario | None = None
        self.cur: dict[str, dict[str, float]] = {s: {} for s in BASELINES}
        self.versions = {s: b["version"] for s, b in BASELINES.items()}
        self.tel = {s: ServiceTelemetry(store, s, self.versions[s], settings.otlp_endpoint) for s in BASELINES}
        self._emitted: dict[tuple[str, str], Any] = {}

    # ---- public control -----------------------------------------------------------------------
    def inject(self, scenario_id: str, now_ns: int | None = None) -> ActiveScenario:
        if scenario_id not in self.scenarios:
            raise KeyError(f"unknown scenario '{scenario_id}'")
        if self.active:
            raise RuntimeError(f"scenario '{self.active.scenario.id}' is already active")
        sc = self.scenarios[scenario_id]
        now_ns = now_ns or time.time_ns()
        self.active = ActiveScenario(sc, self.tick_no, now_ns)
        if sc.deploy:
            self.active.old_version = self.versions[sc.deploy.service]
            self._set_version(sc.deploy.service, sc.deploy.to_version)
            flag = f" ({sc.deploy.feature_flag}=on)" if sc.deploy.feature_flag else ""
            self._log(sc.deploy.service, "INFO",
                      f"Deployment {sc.deploy.deployment_id} rolled out: {sc.deploy.service} "
                      f"{self.active.old_version} -> {sc.deploy.to_version}{flag}", now_ns,
                      {"deployment.id": sc.deploy.deployment_id, "deployment.from_version": self.active.old_version,
                       "deployment.to_version": sc.deploy.to_version,
                       **({f"feature_flag.{sc.deploy.feature_flag}": True} if sc.deploy.feature_flag else {})})
        self._emit("scenario.injected", {"scenario_id": sc.id, "title": sc.title, "service": sc.service})
        return self.active

    def clear(self) -> None:
        a, self.active = self.active, None
        if a and a.scenario.deploy and a.old_version:
            self._set_version(a.scenario.deploy.service, a.old_version)

    def apply_fix(self, action: str, service: str | None = None, now_ns: int | None = None) -> dict[str, Any]:
        """Simulated remediation. Only the scenario's correct fix starts recovery; anything else is a no-op."""
        now_ns = now_ns or time.time_ns()
        a = self.active
        if a is None:
            return {"action": action, "applied": False, "effective": False, "message": "no active incident to remediate"}
        if a.fix_tick is not None:
            return {"action": action, "applied": False, "effective": False, "message": "recovery already in progress"}
        a.attempts.append(action)
        target = service or a.scenario.service
        effective = a.scenario.correct_fix is not None and action == a.scenario.correct_fix
        self._log(target, "INFO",
                  f"Remediation '{action}' applied" + ("" if effective else "; no improvement observed"), now_ns,
                  {"remediation.action": action, "remediation.effective": effective})
        if effective:
            a.fix_tick, a.fix_level = self.tick_no, self._level(a)
            if a.scenario.deploy and a.old_version:  # rollback restores the previous version immediately
                self._set_version(a.scenario.deploy.service, a.old_version)
            self._emit("scenario.recovering", {"scenario_id": a.scenario.id, "action": action})
        return {"action": action, "applied": True, "effective": effective,
                "message": "fix applied, metrics recovering" if effective else "no improvement observed"}

    def status(self) -> dict[str, Any]:
        a = self.active
        return {"tick": self.tick_no, "active": None if a is None else {
            "scenario_id": a.scenario.id, "elapsed_ticks": self.tick_no - a.started_tick,
            "level": round(self._level(a), 3), "recovering": a.fix_tick is not None, "attempts": list(a.attempts)}}

    def shutdown(self) -> None:
        for t in self.tel.values():
            t.shutdown()

    async def run(self) -> None:
        while True:
            self.tick()
            await asyncio.sleep(self.settings.sim_tick_seconds)

    def warmup(self, ticks: int = 20, end_ns: int | None = None) -> None:
        end_ns = end_ns or time.time_ns()
        step = int(self.settings.sim_tick_seconds * _S)
        for i in range(ticks, 0, -1):
            self.tick(end_ns - i * step)

    # ---- scenario level -----------------------------------------------------------------------
    def _level(self, a: ActiveScenario) -> float:
        sc, t = a.scenario, self.tick_no - a.started_tick
        if sc.shape == "spike":
            base = 1.0 if 1 <= t <= sc.duration_ticks else (0.5 if t == 0 else 0.0)
        else:
            base = min(1.0, t / max(1, sc.ramp_ticks))
        if a.fix_tick is not None:
            progress = (self.tick_no - a.fix_tick) / self.RECOVERY_TICKS
            return max(0.0, a.fix_level * (1 - progress))
        return base

    # ---- tick ---------------------------------------------------------------------------------
    def tick(self, now_ns: int | None = None) -> None:
        now_ns = now_ns or time.time_ns()
        self.tick_no += 1
        a = self.active
        level = self._level(a) if a else 0.0
        self._emitted = {}
        for svc in BASELINES:
            self.cur[svc] = self._values(svc, level)
        for _ in range(3 if (a and level > 0.1) else 2):
            self._trace(now_ns, level)
        self._scenario_logs(now_ns, level)
        for svc in BASELINES:
            self._record_metrics(svc, now_ns)
        self.store.flush()
        if self.tick_no % 120 == 0:
            self.store.prune(now_ns)
        if a:
            done_recovering = a.fix_tick is not None and level <= 0.0
            done_spike = a.scenario.shape == "spike" and self.tick_no - a.started_tick > a.scenario.duration_ticks + 1
            if done_recovering or done_spike:
                self._emit("scenario.cleared", {"scenario_id": a.scenario.id, "self_healed": done_spike})
                self.active = None

    def _values(self, svc: str, level: float) -> dict[str, float]:
        base, rng = BASELINES[svc], self.rng
        vals = {k: float(v) for k, v in base.items() if k != "version"}
        if self.active:
            for e in self.active.scenario.effects:
                if e.service == svc and e.metric in vals:
                    vals[e.metric] = vals[e.metric] + (e.to - vals[e.metric]) * level
        for k in ("latency", "cpu", "memory", "disk", "cache_hit", "queue", "rate"):
            if k in vals:
                vals[k] *= 1 + rng.gauss(0, 0.03)
        for k in ("cpu", "memory", "disk", "cache_hit", "error_rate"):
            if k in vals:
                vals[k] = min(max(vals[k], 0.0), 1.0)
        if "pool_used" in vals:
            vals["pool_used"] = min(round(vals["pool_used"]), vals["pool_max"])
            vals["pool_pending"] = max(0, round(vals["pool_pending"]))
        return vals

    # ---- metrics ------------------------------------------------------------------------------
    def _record_metrics(self, svc: str, now_ns: int) -> None:
        v, t, rng = self.cur[svc], self.tel[svc], self.rng
        if "latency" in v:
            p95 = max(v["latency"], 0.001)
            sigma = 0.35
            median = p95 / math.exp(1.645 * sigma)
            total = max(1, int(v["rate"] * (1 + rng.gauss(0, 0.05))))
            for _ in range(total):
                t.latency.record(rng.lognormvariate(math.log(median), sigma))
            errors = min(total, int(total * v["error_rate"] + rng.random()))
            code = self._error_code(svc)
            if total - errors:
                t.requests.add(total - errors, {"http.response.status_code": 200})
            if errors:
                t.requests.add(errors, {"http.response.status_code": code})
        for key, name, attrs in (("cpu", "process.cpu.utilization", None), ("memory", "system.memory.utilization", None),
                                 ("disk", "system.disk.utilization", None), ("queue", "messaging.queue.depth", None),
                                 ("cache_hit", "cache.hit_ratio", None), ("pool_max", "db.client.connection.max", None),
                                 ("pool_pending", "db.client.connection.pending_requests", None),
                                 ("pool_used", "db.client.connection.count", {"db.client.connection.state": "used"})):
            if key in v:
                t.gauge(name, v[key], attrs)
        self.store.add_metrics(t.collect_metrics(now_ns))

    def _error_code(self, svc: str) -> int:
        if self.active:
            for f in self.active.scenario.faults:
                if f.service == svc and f.error:
                    return f.error.code
        return 500

    # ---- traces -------------------------------------------------------------------------------
    def _factor(self, svc: str) -> float:
        base = BASELINES[svc].get("latency")
        return min(max(self.cur[svc].get("latency", base) / base, 0.8), 30.0) if base else 1.0

    def _node(self, svc: str, name: str, kind: SpanKind, own_ms: float, attrs: dict[str, Any] | None = None,
              http: bool = False, level: float = 0.0) -> Node:
        n = Node(svc, name, kind, own_ms * self._factor(svc) * (1 + self.rng.gauss(0, 0.08)), dict(attrs or {}), http=http)
        if self.active:
            for f in self.active.scenario.faults:
                if f.service == svc and f.span == name and self.rng.random() < f.prob * level:
                    n.own_ms += f.extra_ms
                    if f.error:
                        n.error = (f.error.type, f.error.message, f.error.code)
        return n

    def _flow(self, level: float) -> Node:
        def call(caller: str, callee: str, method: str, route: str, server: Node) -> Node:
            client = self._node(caller, f"{method} {callee} {route}", SpanKind.CLIENT, 1.0, {
                "http.request.method": method, "url.full": f"http://{callee}{route}", "peer.service": callee},
                http=True, level=level)
            client.children.append(server)
            return client

        def server(svc: str, method: str, route: str, own: float, children: list[Node] | None = None) -> Node:
            n = self._node(svc, f"{method} {route}", SpanKind.SERVER, own, {
                "http.request.method": method, "http.route": route}, http=True, level=level)
            n.children = children or []
            return n

        pg = self._node("postgres", "postgres: SELECT inventory", SpanKind.SERVER, 14,
                        {"db.system": "postgresql", "db.operation.name": "SELECT"}, level=level)
        db = self._node("inventory-svc", "SELECT inventory", SpanKind.CLIENT, 3, {
            "db.system": "postgresql", "db.operation.name": "SELECT", "peer.service": "postgres",
            "db.statement": "SELECT qty FROM inventory WHERE sku = ?"}, level=level)
        db.children.append(pg)
        pool = self._node("inventory-svc", "pool.acquire", SpanKind.INTERNAL, 1.5,
                          {"db.client.connection.pool.name": "inventory-pool"}, level=level)
        inv = server("inventory-svc", "POST", "/reserve", 18, [pool, db])
        redis = self._node("redis", "redis: GET session", SpanKind.SERVER, 1.2, {"db.system": "redis"}, level=level)
        rc = self._node("payment-svc", "GET session", SpanKind.CLIENT, 0.5,
                        {"db.system": "redis", "peer.service": "redis"}, level=level)
        rc.children.append(redis)
        gw = self._node("payment-svc", "POST payment-gateway /v1/charge", SpanKind.CLIENT, 110,
                        {"http.request.method": "POST", "url.full": "https://api.payment-gateway.example/v1/charge",
                         "peer.service": "payment-gateway"}, http=True, level=level)
        pay = server("payment-svc", "POST", "/charge", 45, [rc, gw])
        auth = server("auth-svc", "GET", "/validate", 8)
        root = server("checkout-api", "POST", "/checkout", 14, [
            call("checkout-api", "auth-svc", "GET", "/validate", auth),
            call("checkout-api", "inventory-svc", "POST", "/reserve", inv),
            call("checkout-api", "payment-svc", "POST", "/charge", pay)])
        root.attrs["url.path"] = "/checkout"
        return root

    def _compute(self, n: Node) -> None:
        for c in n.children:
            self._compute(c)
        n.dur_ms = n.own_ms + sum(c.dur_ms for c in n.children)
        failed = next((c for c in n.children if c.error), None)
        if n.error is None and failed and (n.http or n.kind == SpanKind.INTERNAL or n.attrs.get("db.system")):
            n.error, n.propagated = (failed.error[0], failed.error[1], failed.error[2]), True

    def _assign(self, n: Node, start_ns: int) -> None:
        n.start_ns = start_ns
        cursor = start_ns + int(n.own_ms * 1e6 / 2)
        for c in n.children:
            self._assign(c, cursor)
            cursor += int(c.dur_ms * 1e6)

    def _emit_span(self, n: Node, parent_ctx: Any, level: float) -> None:
        tel = self.tel[n.service]
        attrs = dict(n.attrs)
        if n.http:
            attrs["http.response.status_code"] = n.error[2] if n.error else 200
        if n.error:
            attrs["error.type"] = n.error[0]
        span = tel.tracer.start_span(n.name, context=parent_ctx, kind=n.kind, start_time=n.start_ns, attributes=attrs)
        ctx = trace.set_span_in_context(span)
        self._emitted[(n.service, n.name)] = ctx
        for c in n.children:
            self._emit_span(c, ctx, level)
        end_ns = n.start_ns + int(n.dur_ms * 1e6)
        if n.error:
            if not n.propagated:
                span.add_event("exception", {"exception.type": n.error[0], "exception.message": n.error[1],
                                             "exception.stacktrace": f"{n.error[0]}: {n.error[1]}\n    at {n.service}.{n.name.replace(' ', '_')}"},
                               timestamp=end_ns - 1000)
            span.set_status(Status(StatusCode.ERROR, n.error[1][:120]))
            if not n.propagated:
                self._log_span_error(n, ctx, end_ns)
        elif n.kind == SpanKind.SERVER and n.http and self.rng.random() < 0.3:
            self._log(n.service, "INFO", f"handled {n.name} status=200 in {n.dur_ms:.0f}ms", end_ns, None, ctx)
        span.end(end_time=end_ns)

    def _log_span_error(self, n: Node, ctx: Any, end_ns: int) -> None:
        self._log(n.service, "ERROR", f"{n.name} failed: {n.error[0]}: {n.error[1]}", end_ns - 500,
                  {"exception.type": n.error[0]}, ctx)

    def _trace(self, now_ns: int, level: float) -> None:
        root = self._flow(level)
        self._compute(root)
        self._assign(root, now_ns - int(root.dur_ms * 1e6))
        self._emit_span(root, None, level)

    # ---- logs ---------------------------------------------------------------------------------
    def _log(self, svc: str, severity: str, body: str, ts_ns: int, attrs: dict[str, Any] | None = None,
             ctx: Any = None) -> None:
        self.tel[svc].logger.emit(timestamp=ts_ns, observed_timestamp=ts_ns, context=ctx,
                                  severity_number=SEV[severity], severity_text=severity, body=body,
                                  attributes=attrs or {})

    def _scenario_logs(self, now_ns: int, level: float) -> None:
        a = self.active
        if not a:
            return
        for lg in a.scenario.logs:
            if level < lg.min_level:
                continue
            for i in range(lg.per_tick):
                ctx = self._emitted.get((lg.service, lg.span)) if lg.span else None
                attrs = {"exception.type": lg.exception} if lg.exception else {}
                self._log(lg.service, lg.severity, lg.body, now_ns - (i + 1) * 1_000_000, attrs, ctx)

    # ---- helpers ------------------------------------------------------------------------------
    def _set_version(self, svc: str, version: str) -> None:
        old = self.tel[svc]
        self.store.add_metrics(old.collect_metrics(time.time_ns()))
        old.shutdown()
        self.versions[svc] = version
        self.tel[svc] = ServiceTelemetry(self.store, svc, version, self.settings.otlp_endpoint)

    def _emit(self, type_: str, data: dict[str, Any]) -> None:
        if self.on_event:
            self.on_event(type_, data)
