import json

import pytest

from app.otel.instrument import histogram_quantile
from app.otel.query import CPU, ERROR_RATIO, LATENCY
from app.otel.store import AGENT_SERVICE, RETENTION_NS
from tests.conftest import STEP, T0, World

EXPECTED = {  # scenario -> (rule_id, service) that must breach
    "db_pool_exhaustion": ("db_pool_pending_high", "inventory-svc"),
    "memory_leak": ("memory_high", "payment-svc"),
    "bad_deploy": ("error_ratio_high", "checkout-api"),
    "cache_stampede": ("cache_hit_low", "redis"),
    "disk_full": ("disk_high", "postgres"),
}


def test_histogram_quantile_interpolates_within_bucket():
    bounds, counts = [0.1, 0.2, 0.5, 1.0], [0, 10, 0, 0, 0]
    assert 0.1 <= histogram_quantile(0.5, bounds, counts, 0.11, 0.19) <= 0.2
    assert histogram_quantile(0.5, bounds, [0] * 5, None, None) is None


def test_baseline_is_healthy_and_has_all_signals(world):
    assert world.breaches() == []
    names = {r["name"] for r in world.db.query("SELECT DISTINCT name FROM otel_metrics")}
    assert {"http.server.request.duration", "http.server.request.count", "process.cpu.utilization",
            "system.memory.utilization", "system.disk.utilization", "db.client.connection.count",
            "db.client.connection.pending_requests", "messaging.queue.depth", "cache.hit_ratio"} <= names
    p95 = world.q.query_metrics("checkout-api", LATENCY, 20, now_ns=world.now)
    assert 0.1 < p95["latest"] < 0.35 and p95["unit"] == "s"  # target 0.18
    assert world.q.query_metrics("checkout-api", ERROR_RATIO, 20, now_ns=world.now)["latest"] < 0.03
    assert 0.2 < world.q.query_metrics("checkout-api", CPU, 20, now_ns=world.now)["latest"] < 0.5


def test_logs_correlate_to_stored_spans_and_use_semconv_resources(world):
    world.sim.inject("db_pool_exhaustion", world.now)
    world.tick(8)
    logs = [lg for lg in world.q.fetch_logs(None, 30, min_severity="ERROR", now_ns=world.now) if lg["trace_id"]]
    assert logs
    for lg in logs[:10]:
        spans = world.q.get_trace(lg["trace_id"])
        assert any(s["span_id"] == lg["span_id"] for s in spans)  # log -> span resolves
    res = world.q.get_resource_attrs("inventory-svc")
    assert {"service.name", "service.version", "deployment.environment", "host.name", "k8s.pod.name",
            "cloud.region"} <= set(res) and res["service.name"] == "inventory-svc"


def test_traces_expose_dependency_graph_and_origin_errors(world):
    world.sim.inject("db_pool_exhaustion", world.now)
    world.tick(8)
    edges = {(e["from"], e["to"]) for e in world.q.dependency_map(120, world.now)}
    assert {("checkout-api", "payment-svc"), ("checkout-api", "inventory-svc"),
            ("inventory-svc", "postgres"), ("payment-svc", "payment-gateway")} <= edges
    errs = world.q.fetch_traces(None, 30, "error", 5, world.now)
    assert errs
    origin = [e for t in errs for e in t["errors"] if e["origin"]]
    assert origin and origin[0]["service"] == "inventory-svc" and origin[0]["exception_type"] == "PoolTimeoutError"
    assert errs[0]["slowest_span"]["name"] == "pool.acquire"  # by self time, not the root


@pytest.mark.parametrize("sid", list(EXPECTED))
def test_each_scenario_breaches_its_intended_metric(world, sid):
    world.sim.inject(sid, world.now)
    rule, svc = EXPECTED[sid]
    for _ in range(35):
        world.tick()
        if any(b.rule_id == rule and b.service == svc for b in world.breaches()):
            return
    pytest.fail(f"{sid}: expected {rule} on {svc}, got {[b.text for b in world.breaches()]}")


def test_upstream_timeout_breaches_latency_or_errors(world):
    world.sim.inject("upstream_timeout", world.now)
    for _ in range(15):
        world.tick()
    assert {b.service for b in world.breaches()} & {"payment-svc", "checkout-api"}


@pytest.mark.parametrize("sid", [s for s in EXPECTED] + ["upstream_timeout"])
def test_correct_fix_recovers_and_wrong_fix_does_not(db, settings, sid):
    w = World(db, settings)
    w.tick(20)
    sc = w.sim.scenarios[sid]
    w.sim.inject(sid, w.now)
    w.tick(32)
    assert w.breaches()
    bad = w.sim.apply_fix("definitely_wrong", now_ns=w.now)
    assert bad["applied"] and not bad["effective"]
    w.tick(6)
    assert w.breaches(), "wrong fix must not recover the system"
    good = w.sim.apply_fix(sc.correct_fix, now_ns=w.now)
    assert good["effective"]
    w.tick(8)
    assert w.sim.active is None and w.breaches() == []
    assert ("scenario.cleared", {"scenario_id": sid, "self_healed": False}) in w.events
    rem = w.q.remediation_events(300, w.now)
    assert [r["attributes"]["remediation.effective"] for r in rem] == [False, True]
    w.sim.shutdown()


def test_bad_deploy_changes_service_version_and_rollback_restores_it(world):
    world.sim.inject("bad_deploy", world.now)
    world.tick(6)
    assert world.q.get_resource_attrs("checkout-api")["service.version"] == "3.9.0"
    dep = world.q.deploy_events(300, world.now)
    assert dep and dep[0]["attributes"]["deployment.id"] == "dep-4821"
    change = world.q.version_changes(300, world.now)
    assert [(c["service"], c["from"], c["to"]) for c in change] == [("checkout-api", "3.8.0", "3.9.0")]
    world.sim.apply_fix("rollback_deploy", now_ns=world.now)
    assert world.sim.versions["checkout-api"] == "3.8.0"


def test_false_alarm_self_heals_without_any_fix(world):
    world.sim.inject("false_alarm_spike", world.now)
    seen = False
    for _ in range(12):
        world.tick()
        seen = seen or bool(world.breaches())
    assert seen, "spike should be long enough to trip the 3-sample rule"
    assert world.sim.active is None and world.breaches() == []
    assert any(t == "scenario.cleared" and d["self_healed"] for t, d in world.events)


def test_inject_guards(world):
    world.sim.inject("disk_full", world.now)
    with pytest.raises(RuntimeError):
        world.sim.inject("memory_leak", world.now)
    with pytest.raises(KeyError):
        world.sim.clear() or world.sim.inject("nope", world.now)


def test_same_seed_gives_identical_metrics(db, settings):
    from app.db import Database
    rows = []
    for _ in range(2):
        d = Database(":memory:")
        w = World(d, settings, seed=42)
        w.tick(10)
        rows.append(d.query("SELECT ts_ns, service, name, value, attributes FROM otel_metrics ORDER BY ts_ns, service, name, attributes"))
        w.sim.shutdown()
    assert rows[0] == rows[1] and len(rows[0]) > 100


def test_prune_drops_old_synthetic_rows_but_keeps_agent_spans(world):
    world.db.execute("INSERT INTO otel_spans (span_id, trace_id, service, name, kind, start_ns, end_ns, status, attributes, events, resource)"
                     " VALUES ('a1','t1','aiops-agents','old','INTERNAL',1,2,'OK','{}','[]','{}')")
    far_future = T0 + RETENTION_NS + 100 * STEP
    world.store.prune(far_future)
    assert world.db.query("SELECT COUNT(*) AS n FROM otel_metrics")[0]["n"] == 0
    assert world.db.query("SELECT COUNT(*) AS n FROM otel_logs")[0]["n"] == 0
    assert [r["span_id"] for r in world.db.query("SELECT span_id FROM otel_spans")] == ["a1"]
