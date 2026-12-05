"""OTel setup. Providers are never global: AgentTelemetry traces the agents; ServiceTelemetry is one
synthetic service (its own Tracer/Logger/Meter providers, because the Resource is per provider)."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from opentelemetry import trace
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import AggregationTemporality, InMemoryMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.trace import Context, Span

from ..db import Database, dumps
from .store import AGENT_SERVICE, SQLiteSpanExporter, StoreLogExporter, TelemetryStore, clean_attrs

LATENCY_BUCKETS = [0.005, 0.01, 0.025, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 7.5, 10.0, 15.0, 30.0]


def _clean(attrs: dict[str, Any] | None) -> dict[str, Any]:
    return {k: v if isinstance(v, (str, int, float, bool)) else str(v) for k, v in (attrs or {}).items()}


class AgentTelemetry:
    """Tracing for the agents: one trace per incident, each agent hop / tool / LLM call a child span."""

    def __init__(self, db: Database, otlp_endpoint: str = "") -> None:
        resource = Resource.create({"service.name": AGENT_SERVICE, "service.version": "0.1.0",
                                    "deployment.environment": "demo"})
        self.provider = TracerProvider(resource=resource)
        self.provider.add_span_processor(SimpleSpanProcessor(SQLiteSpanExporter(db)))
        if otlp_endpoint:  # optional mirror to a real collector
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            self.provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint.rstrip("/") + "/v1/traces")))
        self.tracer = self.provider.get_tracer("aiops.agents")
        self._roots: dict[str, Span] = {}

    def _incident_context(self, incident_id: str) -> Context:
        root = self._roots.get(incident_id)
        if root is None:
            root = self.tracer.start_span("incident", attributes={"incident.id": incident_id})
            self._roots[incident_id] = root
        return trace.set_span_in_context(root)

    @contextmanager
    def agent_span(self, name: str, incident_id: str, attrs: dict[str, Any] | None = None) -> Iterator[Span]:
        """Span for an agent hop, parented to the incident's root span (so one trace per incident)."""
        with self.tracer.start_as_current_span(name, context=self._incident_context(incident_id),
                                               attributes=_clean(attrs)) as span:
            yield span

    @contextmanager
    def child_span(self, name: str, attrs: dict[str, Any] | None = None) -> Iterator[Span]:
        """Span nested under the current span (tool calls, LLM calls)."""
        with self.tracer.start_as_current_span(name, attributes=_clean(attrs)) as span:
            yield span

    def trace_id_for(self, incident_id: str) -> str | None:
        root = self._roots.get(incident_id)
        return format(root.get_span_context().trace_id, "032x") if root else None

    def end_incident(self, incident_id: str) -> None:
        root = self._roots.pop(incident_id, None)
        if root:
            root.end()

    def shutdown(self) -> None:
        for incident_id in list(self._roots):
            self.end_incident(incident_id)
        self.provider.shutdown()


def histogram_quantile(q: float, bounds: tuple | list, counts: tuple | list, vmin: float | None, vmax: float | None) -> float | None:
    """Estimate a quantile from OTel explicit-bucket histogram data (linear interpolation inside the bucket)."""
    total = sum(counts)
    if not total:
        return None
    rank, cum = q * total, 0
    for i, c in enumerate(counts):
        if c and cum + c >= rank:
            lo = bounds[i - 1] if i > 0 else (vmin if vmin is not None else 0.0)
            hi = bounds[i] if i < len(bounds) else (vmax if vmax is not None else lo)
            if vmin is not None:
                lo = max(lo, vmin)
            if vmax is not None:
                hi = min(hi, vmax)
            hi = max(hi, lo)
            return lo + (hi - lo) * ((rank - cum) / c)
        cum += c
    return vmax


class ServiceTelemetry:
    """OTel providers for one synthetic service. Traces/logs flow through SDK exporters into the TelemetryStore;
    metrics are pulled per tick from a delta-temporality reader and converted to OTel-named rows."""

    def __init__(self, store: TelemetryStore, service: str, version: str, otlp_endpoint: str = "") -> None:
        self.service, self.version = service, version
        self.resource_attrs = {
            "service.name": service, "service.version": version, "deployment.environment": "production",
            "host.name": f"{service}-host-1", "k8s.pod.name": f"{service}-7d9f6c-x2k4p", "cloud.region": "eu-west-1"}
        resource = Resource.create(self.resource_attrs)
        self.tracer_provider = TracerProvider(resource=resource)
        self.tracer_provider.add_span_processor(SimpleSpanProcessor(SQLiteSpanExporter(store.db, store)))
        if otlp_endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            self.tracer_provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint.rstrip("/") + "/v1/traces")))
        self.tracer = self.tracer_provider.get_tracer("synthetic")
        self.logger_provider = LoggerProvider(resource=resource)
        self.logger_provider.add_log_record_processor(SimpleLogRecordProcessor(StoreLogExporter(store)))
        self.logger = self.logger_provider.get_logger("synthetic")
        self._reader = InMemoryMetricReader(preferred_temporality={
            Counter: AggregationTemporality.DELTA, Histogram: AggregationTemporality.DELTA})
        self.meter_provider = MeterProvider(resource=resource, metric_readers=[self._reader])
        meter = self.meter_provider.get_meter("synthetic")
        self.latency = meter.create_histogram("http.server.request.duration", unit="s",
                                              explicit_bucket_boundaries_advisory=LATENCY_BUCKETS)
        self.requests = meter.create_counter("http.server.request.count", unit="{request}")
        self._meter = meter
        self._gauges: dict[str, Any] = {}

    def gauge(self, name: str, value: float, attrs: dict[str, Any] | None = None) -> None:
        g = self._gauges.get(name)
        if g is None:
            g = self._gauges[name] = self._meter.create_gauge(name)
        g.set(value, attrs or {})

    def collect_metrics(self, ts_ns: int) -> list[tuple]:
        """Drain the delta reader into store rows. Histograms become stat rows (p50/p95/p99/count)."""
        res = dumps(clean_attrs(self.resource_attrs))
        rows: list[tuple] = []
        data = self._reader.get_metrics_data()
        for rm in (data.resource_metrics if data else []):
            for sm in rm.scope_metrics:
                for m in sm.metrics:
                    for dp in m.data.data_points:
                        attrs = clean_attrs(dp.attributes)
                        if hasattr(dp, "bucket_counts"):
                            for stat, q in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99)):
                                v = histogram_quantile(q, dp.explicit_bounds, dp.bucket_counts, dp.min, dp.max)
                                if v is not None:
                                    rows.append((ts_ns, self.service, m.name, v, dumps({**attrs, "stat": stat}), res))
                            rows.append((ts_ns, self.service, m.name, float(dp.count), dumps({**attrs, "stat": "count"}), res))
                        else:
                            rows.append((ts_ns, self.service, m.name, float(dp.value), dumps(attrs), res))
        return rows

    def shutdown(self) -> None:
        self.tracer_provider.shutdown()
        self.logger_provider.shutdown()
        self.meter_provider.shutdown()
