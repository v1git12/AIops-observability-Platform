import asyncio
from contextlib import aclosing

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.events import format_sse
from app.main import create_app
from app.schemas import Handoff


def test_publish_persists_and_assigns_ids(bus, db):
    a = bus.publish("tool.called", agent="sre", incident_id="inc_1", data={"tool": "search_runbook"})
    b = bus.publish("handoff.created", agent="sre", incident_id="inc_1")
    assert b.id > a.id
    assert [e.type for e in bus.history("inc_1")] == ["tool.called", "handoff.created"]
    assert db.query("SELECT COUNT(*) AS n FROM events")[0]["n"] == 2


@pytest.mark.anyio
async def test_subscribe_replays_then_streams_live(bus):
    first = bus.publish("a")
    got = []

    async def consume():
        async with aclosing(bus.subscribe(last_event_id=0)) as events:
            async for ev in events:
                got.append(ev.type)
                if len(got) == 2:
                    return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    bus.publish("b")
    await asyncio.wait_for(task, 1)
    assert got == ["a", "b"] and first.id == 1
    assert not bus._subscribers  # unsubscribed on exit


@pytest.mark.anyio
async def test_subscribe_respects_last_event_id(bus):
    e1 = bus.publish("old")
    bus.publish("new")
    agen = bus.subscribe(last_event_id=e1.id)
    ev = await asyncio.wait_for(agen.__anext__(), 1)
    assert ev.type == "new"
    await agen.aclose()


def test_format_sse(bus):
    ev = bus.publish("x", data={"k": 1})
    out = format_sse(ev)
    assert out.startswith(f"id: {ev.id}\ndata: ") and out.endswith("\n\n") and '"type":"x"' in out


def test_config_endpoint_never_leaks_key(tmp_path):
    s = Settings(openrouter_api_key="sk-secret-123", db_path=":memory:", sim_autostart=False, runbook_path=str(tmp_path / "rb.json"))
    with TestClient(create_app(s)) as c:
        assert c.get("/api/health").json() == {"status": "ok"}
        r = c.get("/api/config")
        assert r.json() == {"mock": False, "model": s.model}
        assert "sk-secret-123" not in r.text


def test_mock_mode_when_no_key(settings):
    assert settings.mock_mode is True
    with TestClient(create_app(settings)) as c:
        assert c.get("/api/config").json()["mock"] is True
        assert c.get("/").status_code == 200  # static UI mounted


def test_handoff_schema_validation():
    h = Handoff(incident_id="inc_1", from_agent="observability", to_agent="sre", summary="s", confidence=0.9)
    assert h.handoff_id.startswith("hnd_")
    with pytest.raises(Exception):
        Handoff(incident_id="inc_1", from_agent="observability", to_agent="sre", summary="s", confidence=1.5)


def test_scenarios_endpoint_hides_ground_truth(settings):
    with TestClient(create_app(settings)) as c:
        r = c.get("/api/scenarios")
        assert r.status_code == 200 and len(r.json()) == 7
        text = r.text
        assert "root_cause" not in text and "correct_fix" not in text and "runbook_key" not in text


def test_sim_autostart_emits_telemetry():
    import time
    s = Settings(openrouter_api_key="", db_path=":memory:", sim_tick_seconds=0.05, mock_delay_seconds=0, runbook_path=str(__import__("tempfile").mkdtemp()+"/rb.json"))
    with TestClient(create_app(s)) as c:
        time.sleep(0.4)
        assert c.app.state.sim.tick_no > 20  # warmup (20) + live ticks
        assert c.app.state.db.query("SELECT COUNT(*) AS n FROM otel_metrics")[0]["n"] > 0
