import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

DONE = {"RESOLVED", "CLOSED", "DISMISSED", "FAILED"}


@pytest.fixture
def client(tmp_path):
    s = Settings(openrouter_api_key="", db_path=":memory:", sim_tick_seconds=0.03, mock_delay_seconds=0,
                 runbook_path=str(tmp_path / "rb.json"), sim_autostart=True)
    with TestClient(create_app(s)) as c:
        yield c


def wait_for(client, pred, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.03)
    raise AssertionError("timed out; incidents=%s" % client.get("/api/incidents").json())


def first_incident(client, states):
    def pred():
        incs = client.get("/api/incidents").json()
        return incs[0] if incs and incs[0]["state"] in states else None
    return wait_for(client, pred)


def test_inject_errors_and_ground_truth_never_exposed(client):
    assert client.post("/api/scenarios/nope/inject").status_code == 404
    assert client.post("/api/scenarios/db_pool_exhaustion/inject").status_code == 200
    assert client.post("/api/scenarios/memory_leak/inject").status_code == 409
    assert client.get("/api/sim/status").json()["active"]["scenario_id"] == "db_pool_exhaustion"
    inc = first_incident(client, DONE)
    detail = client.get(f"/api/incidents/{inc['incident_id']}")
    blob = client.get("/api/incidents").text + detail.text + client.get("/api/scenarios").text
    for secret in ("scenario_id\":\"db_pool", "ground_truth", "correct_fix", "root_cause_keywords", "ground_truth_root_cause_id"):
        assert secret not in blob
    body = detail.json()
    assert body["state"] == "RESOLVED" and [h["to_agent"] for h in body["handoffs"]] == ["sre", "human"]
    assert any(e["type"] == "tool.result" for e in body["events"])


def test_human_in_the_loop_over_http_and_runbook_crud(client):
    assert client.post("/api/incidents/inc_nope/decision", json={"decision": "reject"}).status_code == 404
    client.post("/api/scenarios/bad_deploy/inject")
    inc = first_incident(client, {"AWAITING_HUMAN"} | DONE)
    assert inc["state"] == "AWAITING_HUMAN"
    iid = inc["incident_id"]
    detail = client.get(f"/api/incidents/{iid}").json()
    top = detail["handoffs"][-1]["payload"]["hypotheses"][0]
    trace_id = detail["handoffs"][-1]["evidence"][0]["ref"] if detail["handoffs"][-1]["evidence"][0]["kind"] == "trace" else None
    if trace_id:
        assert client.get(f"/api/telemetry/trace/{trace_id}").status_code == 200
    assert client.get("/api/telemetry/trace/" + "0" * 32).status_code == 404
    bad = client.post(f"/api/incidents/{iid}/decision", json={"decision": "approve", "fix_action": "not_an_action"})
    assert bad.status_code == 200  # accepted, then reported as human.error without closing
    wait_for(client, lambda: any(e["type"] == "human.error" for e in client.get(f"/api/incidents/{iid}").json()["events"]))
    entry = {"key": "learned_bad_deploy", "title": "Bad deploy", "symptoms": top["symptoms"], "fix_action": top["fix_action"], "steps": top["fix_steps"]}
    ok = client.post(f"/api/incidents/{iid}/decision", json={"decision": "approve", "add_to_runbook": entry})
    assert ok.status_code == 200
    wait_for(client, lambda: client.get(f"/api/incidents/{iid}").json()["state"] == "CLOSED")
    rb = {e["key"]: e for e in client.get("/api/runbook").json()}
    assert rb["learned_bad_deploy"]["added_by"] == "human"
    assert client.post(f"/api/incidents/{iid}/decision", json={"decision": "reject"}).status_code == 409
    # CRUD
    e = {**entry, "key": "tmp", "title": "Tmp"}
    assert client.put("/api/runbook/other", json=e).status_code == 422
    assert client.put("/api/runbook/tmp", json=e).status_code == 200
    assert client.delete("/api/runbook/tmp").status_code == 200 and client.delete("/api/runbook/tmp").status_code == 404
    assert {x["key"] for x in client.post("/api/runbook/reset").json()} == {"db_pool", "memory_pressure", "disk_full"}
    assert "rollback_deploy" in client.get("/api/actions").json()


def test_telemetry_overview_serves_live_synthetic_otel_signals(client):
    """The Telemetry tab's data: golden signals per service, correlated traces/logs, and no secrets or ground truth."""
    o = wait_for(client, lambda: (lambda d: d if d["services"] and d["traces"] and d["logs"] else None)(
        client.get("/api/telemetry/overview").json()))
    assert {s["service"] for s in o["services"]} >= {"checkout-api", "payment-svc", "postgres", "redis"}
    checkout = next(s for s in o["services"] if s["service"] == "checkout-api")
    assert checkout["version"] and "http.server.error_ratio" in checkout["metrics"]
    lat = checkout["metrics"]["http.server.request.duration"]
    assert lat["points"] and lat["threshold"]["op"] == ">" and lat["breached"] is False
    assert o["dependencies"] and [l["id"] for l in o["logs"]] == sorted(l["id"] for l in o["logs"])
    assert client.get(f"/api/telemetry/trace/{o['traces'][0]['trace_id']}").status_code == 200
    assert "scenario" not in str(o).lower()


def test_telemetry_overview_flags_breach_while_fault_is_active(client):
    client.post("/api/scenarios/bad_deploy/inject")  # not in the runbook: the fault stays until a human acts
    o = wait_for(client, lambda: (lambda d: d if any(s["breached"] for s in d["services"]) else None)(
        client.get("/api/telemetry/overview").json()), timeout=30)
    co = next(s for s in o["services"] if s["service"] == "checkout-api")
    assert co["breached"] and co["metrics"]["http.server.error_ratio"]["breached"]


def test_dashboard_snapshot_reflects_whole_app_state(client):
    d = wait_for(client, lambda: (lambda x: x if len(x["services"]) >= 6 else None)(client.get("/api/dashboard").json()))
    assert d["mode"]["mock"] is True and d["incidents"]["total"] == 0 and d["incidents"]["open"] is None
    assert d["runbook"] == {"entries": 3, "learned": 0} and set(d["agents"]) == {"observability", "sre", "rca", "human"}
    assert all(a["status"] == "idle" for a in d["agents"].values()) and d["llm"]["calls"] == 0

    client.post("/api/scenarios/bad_deploy/inject")
    inc = first_incident(client, {"AWAITING_HUMAN"})
    d = client.get("/api/dashboard").json()
    assert d["incidents"]["open"]["incident_id"] == inc["incident_id"] and d["incidents"]["awaiting_human"] == 1
    assert d["agents"]["human"]["status"] == "waiting" and d["agents"]["rca"]["runs"] == 1
    assert d["llm"]["calls"] >= 3 and d["llm"]["all_mock"] and d["llm"]["by_agent"]["rca"]["calls"] >= 1
    assert d["sim"]["active"]["scenario_id"] == "bad_deploy"
    assert any(s["breached"] for s in d["services"])
    assert "scenario_id" not in str(d["incidents"]) and "sk-" not in str(d)


def test_autopilot_generates_incident_and_acts_as_human_within_budget(client):
    """Autopilot injects a fault, the real pipeline escalates to RCA, autopilot approves, then it stops at its budget."""
    ap = client.app.state.autopilot
    ap.pool = ["bad_deploy"]  # not in the runbook, so the incident must reach the human
    s = client.post("/api/autopilot", json={"enabled": True, "interval_s": 5, "human_delay_s": 3, "limit": 1}).json()
    assert s["enabled"] and s["phase"] in ("waiting", "incident") and s["remaining"] == 1
    ap.cfg.update(interval_s=0.2, human_delay_s=0.2)  # the API enforces sane minimums; speed up for the test
    inc = wait_for(client, lambda: next((i for i in client.get("/api/incidents").json() if i["state"] == "CLOSED"), None), timeout=40)
    assert inc["resolved_by"] == "human" and inc["resolution"] == "human_fix"
    detail = client.get(f"/api/incidents/{inc['incident_id']}").json()
    assert any(e["type"] == "human.decision" and "autopilot" in e["data"]["notes"] for e in detail["events"])
    wait_for(client, lambda: not client.get("/api/autopilot").json()["enabled"], timeout=40)  # budget exhausted -> stops itself
    assert client.get("/api/autopilot").json()["injected"] == 1 and len(client.get("/api/incidents").json()) == 1


def test_autopilot_config_is_validated_and_never_leaks_ground_truth(client):
    assert client.post("/api/autopilot", json={"interval_s": 1}).status_code == 422
    s = client.get("/api/autopilot").json()
    assert s["enabled"] is False and s["phase"] == "off"
    assert client.get("/api/dashboard").json()["autopilot"]["phase"] == "off"
