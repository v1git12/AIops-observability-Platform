import pytest
from fastapi.testclient import TestClient

from app import kpi
from app.config import ROOT, Settings
from app.db import Database, dumps
from app.demo import DemoSeeder
from app.main import create_app
from app.scenarios import load_scenarios
from tests.test_pipeline import Rig

SCEN = load_scenarios(ROOT / "data" / "scenarios.json")


def by_key(res, agent, cat):
    return {m["key"]: m for m in res["agents"][agent][cat]}


def iso(t):  # seconds since epoch -> ISO UTC
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def add_incident(db, iid, scenario, state, opened, resolved=None, by=None, data=None):
    db.execute("INSERT INTO incidents (incident_id,state,severity,service,title,scenario_id,opened_at,resolved_at,resolved_by,data)"
               " VALUES (?,?,?,?,?,?,?,?,?,?)", (iid, state, "high", "svc", "t", scenario, iso(opened),
                                                 iso(resolved) if resolved else None, by, dumps(data or {})))


def add_event(db, t, type_, agent=None, iid=None, data=None):
    db.execute("INSERT INTO events (ts,type,agent,incident_id,data) VALUES (?,?,?,?,?)", (iso(t), type_, agent, iid, dumps(data or {})))


def add_handoff(db, iid, frm, to, t, **kw):
    h = {"handoff_id": f"h{db.execute('SELECT 1')}{frm}{iid}", "incident_id": iid, "from_agent": frm, "to_agent": to,
         "created_at": iso(t), "summary": kw.get("summary", "s"), "evidence": kw.get("evidence", [{"kind": "metric", "ref": "a/b"}]),
         "actions_taken": ["x"], "confidence": 0.8, "reason_for_escalation": None, "payload": kw.get("payload", {})}
    db.execute("INSERT INTO handoffs VALUES (?,?,?,?,?,1,?)", (f"{h['handoff_id']}", iid, frm, to, iso(t), dumps(h)))


def add_call(db, agent, iid, latency, tin=100, tout=50, **kw):
    db.execute("INSERT INTO llm_calls (ts,incident_id,agent,model,mock,latency_ms,input_tokens,output_tokens,retries,validation_failed,error)"
               " VALUES (?,?,?,?,?,?,?,?,?,?,?)", (iso(1000), iid, agent, "m", 0, latency, tin, tout, kw.get("retries", 0),
                                                   kw.get("vf", 0), kw.get("error")))


@pytest.fixture
def fixture_db():
    db = Database(":memory:")
    T = 1_000_000.0
    # incident A: db_pool, resolved by SRE. injected T, opened T+10, SRE started T+14, resolved T+40
    add_event(db, T, "sim.scenario.injected", data={"scenario_id": "db_pool_exhaustion"})
    add_incident(db, "A", "db_pool_exhaustion", "RESOLVED", T + 10, T + 40, "sre", {"rounds": 1})
    add_event(db, T + 10, "incident.opened", iid="A")
    for ag, s, e in (("observability", 10, 13), ("sre", 14, 40)):
        add_event(db, T + s, "step.started", ag, "A"); add_event(db, T + e, "step.finished", ag, "A")
    add_handoff(db, "A", "observability", "sre", T + 13, payload={"suspected_service": "inventory-svc"})
    add_handoff(db, "A", "sre", "human", T + 40, payload={"resolved": True, "fix": {"action": "increase_db_pool"}})
    # incident B: bad_deploy, escalated to RCA, human closed. injected T+100, opened T+105
    add_event(db, T + 100, "sim.scenario.injected", data={"scenario_id": "bad_deploy"})
    add_incident(db, "B", "bad_deploy", "CLOSED", T + 105, T + 205, "human",
                 {"rounds": 1, "decisions": [{"decision": "approve", "hypothesis_rank": 1, "fix_action": None}]})
    for ag, s, e in (("observability", 105, 108), ("sre", 109, 111), ("rca", 112, 120)):
        add_event(db, T + s, "step.started", ag, "B"); add_event(db, T + e, "step.finished", ag, "B")
    add_handoff(db, "B", "observability", "sre", T + 108, payload={"suspected_service": "payment-svc"})  # wrong service
    add_handoff(db, "B", "sre", "rca", T + 111, payload={"resolved": False, "fix": None})
    add_handoff(db, "B", "rca", "human", T + 120, payload={"hypotheses": [
        {"rank": 1, "root_cause": "Bad deployment regression", "confidence": 0.9, "fix_action": "rollback_deploy"}],
        "dropped_evidence": 1}, evidence=[{"kind": "trace", "ref": "t"}] * 3)
    # incident C: false alarm, dismissed. injected T+300, opened T+305
    add_event(db, T + 300, "sim.scenario.injected", data={"scenario_id": "false_alarm_spike"})
    add_incident(db, "C", "false_alarm_spike", "DISMISSED", T + 305, T + 309, None, {"rounds": 1})
    add_handoff(db, "C", "observability", "human", T + 308, payload={"dismissed": True, "suspected_service": "checkout-api"})
    # one injected real fault that never produced an incident (missed detection)
    add_event(db, T + 400, "sim.scenario.injected", data={"scenario_id": "memory_leak"})
    add_event(db, T + 120, "runbook.updated", "human", "B", {"key": "learned_bad_deploy"})
    add_event(db, T + 1, "tool.called", "sre", "A"); add_event(db, T + 2, "tool.called", "sre", "A")
    add_event(db, T + 3, "tool.error", "sre", "A")
    for lat in (100, 200, 300, 400): add_call(db, "sre", "A", lat)
    add_call(db, "sre", "B", 500, retries=1, vf=1)
    add_call(db, "rca", "B", 900, tin=2000, tout=800, error="boom")
    yield db
    db.close()


def test_kpi_math_on_handbuilt_fixture(fixture_db):
    res = kpi.compute(fixture_db, SCEN)
    s = res["summary"]
    assert (s["incidents"], s["resolved_by_sre"], s["closed_by_human"], s["dismissed"]) == (3, 1, 1, 1)
    assert s["auto_resolution_rate"] == 0.5 and s["mttr_s"] == 65.0  # (30 + 100) / 2

    obs_p, obs_q = by_key(res, "observability", "process"), by_key(res, "observability", "quality")
    assert obs_p["mttd"]["value"] == pytest.approx(20 / 3, abs=1e-3)  # (10 + 5 + 5) / 3
    assert obs_p["dismissal_rate"]["value"] == pytest.approx(1 / 3, abs=1e-3)
    assert obs_p["escalation_rate"]["value"] == pytest.approx(2 / 3, abs=1e-3)
    assert obs_q["detection_recall"]["value"] == pytest.approx(2 / 3, abs=1e-3)  # db_pool, bad_deploy found; memory_leak missed
    assert obs_q["detection_precision"]["value"] == pytest.approx(2 / 3, abs=1e-3)  # 2 real of 3 incidents
    assert obs_q["false_alarm_dismissal"]["value"] == 1.0
    assert obs_q["localization_accuracy"]["value"] == 0.5  # A right, B wrong

    sre_p, sre_q, sre_s = by_key(res, "sre", "process"), by_key(res, "sre", "quality"), by_key(res, "sre", "system")
    assert sre_p["mtta"]["value"] == 4.0  # A: 4, B: 4
    assert sre_p["mttr_sre"]["value"] == 30.0
    assert sre_p["runbook_hit_rate"]["value"] == 0.5 and sre_p["auto_resolution_rate"]["value"] == 0.5
    assert sre_q["fix_success_rate"]["value"] == 1.0 and sre_q["fix_correctness"]["value"] == 1.0
    assert sre_s["llm_latency_p50"]["value"] == 300.0 and sre_s["llm_latency_p50"]["unit"] == "ms"
    assert sre_s["retry_rate"]["value"] == 0.2 and sre_s["schema_failure_rate"]["value"] == 0.2
    assert sre_s["tool_error_rate"]["value"] == pytest.approx(1 / 2)
    assert sre_s["cost_per_incident"]["value"] == pytest.approx((5 * 100 * 3 + 5 * 50 * 15) / 1e6 / 2, abs=1e-4)

    rca_p, rca_q, rca_s = by_key(res, "rca", "process"), by_key(res, "rca", "quality"), by_key(res, "rca", "system")
    assert rca_p["time_to_hypothesis"]["value"] == 8.0 and rca_p["mttr_human"]["value"] == 100.0
    assert rca_p["human_intervention_rate"]["value"] == 0.5  # 1 of 2 non-dismissed
    assert rca_p["approval_rate"]["value"] == 1.0 and rca_p["runbook_entries_learned"]["value"] == 1.0
    assert rca_q["top1_accuracy"]["value"] == 1.0 and rca_q["top3_accuracy"]["value"] == 1.0
    assert rca_q["fix_in_top1"]["value"] == 1.0
    assert rca_q["evidence_resolvability"]["value"] == 0.75  # 3 kept, 1 dropped
    assert rca_q["calibration_gap"]["value"] == pytest.approx(0.1)  # |0.9 - 1.0|
    assert rca_q["human_agreement"]["value"] == 1.0
    assert rca_s["llm_error_rate"]["value"] == 1.0 and rca_s["llm_error_rate"]["status"] == "bad"


def test_status_thresholds_and_empty_db():
    assert kpi.metric("a", "A", "system", 0.9, "ratio", 0.8, "higher")["status"] == "good"
    assert kpi.metric("a", "A", "system", 0.7, "ratio", 0.8, "higher")["status"] == "warn"
    assert kpi.metric("a", "A", "system", 0.2, "ratio", 0.8, "higher")["status"] == "bad"
    assert kpi.metric("a", "A", "system", 5, "s", 4, "lower")["status"] == "warn"
    assert kpi.metric("a", "A", "system", None, "s", 4, "lower")["status"] == "na"
    db = Database(":memory:")
    res = kpi.compute(db, SCEN)
    assert res["summary"]["incidents"] == 0
    for agent in kpi.AGENTS:
        assert set(res["agents"][agent]) == {"system", "process", "quality"}
        assert all(m["value"] in (None, 0.0) for cat in res["agents"][agent].values() for m in cat)
    db.close()


@pytest.mark.anyio
async def test_demo_seed_populates_all_categories_for_all_agents(tmp_path):
    seq = [("db_pool_exhaustion", False), ("false_alarm_spike", False), ("bad_deploy", True), ("bad_deploy", False)]
    async with Rig(tmp_path, tick=0.04) as rig:
        seeder = DemoSeeder(rig.orch, rig.sim, seq)
        seeder.start()
        await rig.wait(lambda: not seeder.progress["running"], timeout=90, what="demo finished")
        assert seeder.progress["error"] is None
        incs = sorted(rig.orch.list_incidents(), key=lambda i: i["opened_at"])
        assert [i["state"] for i in incs] == ["RESOLVED", "DISMISSED", "CLOSED", "RESOLVED"]
        assert incs[3]["resolved_by"] == "sre"  # the learned fix handled the repeat
        res = kpi.compute(rig.db, rig.sim.scenarios)
        for agent in kpi.AGENTS:
            for cat in ("system", "process", "quality"):
                vals = [m for m in res["agents"][agent][cat] if m["value"] is not None]
                assert len(vals) >= 3, (agent, cat, [m["key"] for m in vals])
        assert by_key(res, "rca", "quality")["top1_accuracy"]["value"] == 1.0
        assert by_key(res, "observability", "quality")["detection_recall"]["value"] == 1.0
        assert res["summary"]["resolved_by_sre"] == 2 and res["summary"]["dismissed"] == 1
        assert kpi.compact_summary(rig.db, rig.sim.scenarios)["summary"]["incidents"] == 4


def test_kpi_and_demo_endpoints(tmp_path):
    s = Settings(openrouter_api_key="", db_path=":memory:", sim_autostart=False, mock_delay_seconds=0,
                 runbook_path=str(tmp_path / "rb.json"))
    with TestClient(create_app(s)) as c:
        r = c.get("/api/kpis")
        assert r.status_code == 200 and set(r.json()["agents"]) == {"observability", "sre", "rca"}
        assert list(c.get("/api/kpis?agent=sre").json()["agents"]) == ["sre"]
        assert c.get("/api/kpis?agent=nope").status_code == 404
        assert c.get("/api/demo/status").json()["running"] is False
    live = Settings(openrouter_api_key="sk-x", db_path=":memory:", sim_autostart=False, runbook_path=str(tmp_path / "rb2.json"))
    with TestClient(create_app(live)) as c:
        assert c.post("/api/demo/seed").status_code == 409  # live mode requires force=true
