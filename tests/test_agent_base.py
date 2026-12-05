from typing import Any

import pytest
from pydantic import BaseModel

from app.agents.base import AgentContext, BaseAgent
from app.config import Settings
from app import llm as llm_module
from app.llm import LLMClient, LLMError
from app.otel.instrument import AgentTelemetry
from app.schemas import Handoff, Incident


class DummyOut(BaseModel):
    summary: str
    confidence: float


def _dummy_mock(ctx):
    return {"summary": f"{ctx['scenario_id']}: {ctx['results']['n']} breaches", "confidence": 0.8}


@pytest.fixture(autouse=True)
def dummy_mock(monkeypatch):
    # Isolated from the global registry so real agents' mocks (later phases) are not clobbered.
    monkeypatch.setitem(llm_module._MOCK_HANDLERS, "observability", _dummy_mock)


class DummyAgent(BaseAgent):
    name = "observability"
    output_schema = DummyOut
    fail_tool = False

    async def gather(self, incident, handoff_in, tools) -> dict[str, Any]:
        def boom():
            raise RuntimeError("tool exploded")
        n = await tools.call("count_breaches", lambda service: 2, service=incident.service)
        if self.fail_tool:
            await tools.call("explode", boom)
        return {"n": n}

    def system_prompt(self): return "You are a test agent."
    def user_prompt(self, incident, handoff_in, results): return f"breaches={results['n']}"

    def build_handoff(self, incident, handoff_in, results, out):
        return Handoff(incident_id=incident.incident_id, from_agent="observability", to_agent="sre",
                       summary=out.summary, confidence=out.confidence, evidence=[])


@pytest.fixture
def actx(db, bus):
    s = Settings(openrouter_api_key="", db_path=":memory:", mock_delay_seconds=0)
    return AgentContext(llm=LLMClient(s, db), bus=bus, db=db, telemetry=AgentTelemetry(db))


def types(bus, iid):
    return [e.type for e in bus.history(iid)]


@pytest.mark.anyio
async def test_run_emits_ordered_events_and_persists_handoff(actx, db, bus):
    inc = Incident(service="checkout-api", scenario_id="db_pool")
    h = await DummyAgent(actx).run(inc)
    assert h.summary == "db_pool: 2 breaches"
    assert types(bus, inc.incident_id) == ["step.started", "tool.called", "tool.result", "llm.called",
                                           "handoff.created", "step.finished"]
    stored = db.query("SELECT * FROM handoffs WHERE incident_id=?", [inc.incident_id])
    assert len(stored) == 1 and Handoff.model_validate_json(stored[0]["data"]) == h
    call = db.query("SELECT * FROM llm_calls WHERE incident_id=?", [inc.incident_id])[0]
    assert call["agent"] == "observability" and call["mock"] == 1


@pytest.mark.anyio
async def test_spans_share_one_trace_per_incident_with_genai_attributes(actx, db):
    import json
    inc = Incident(service="checkout-api", scenario_id="db_pool")
    await DummyAgent(actx).run(inc)
    await DummyAgent(actx).run(inc)  # second hop on the same incident
    actx.telemetry.end_incident(inc.incident_id)
    spans = db.query("SELECT * FROM otel_spans")
    assert {s["trace_id"] for s in spans} == {s["trace_id"] for s in spans[:1]}  # one trace
    by_name = {}
    for s in spans:
        by_name.setdefault(s["name"].split(" ")[0], []).append(s)
    assert len(by_name["agent.observability"]) == 2 and len(by_name["incident"]) == 1
    root = by_name["incident"][0]
    assert all(a["parent_span_id"] == root["span_id"] for a in by_name["agent.observability"])
    chat = by_name["chat"][0]
    attrs = json.loads(chat["attributes"])
    assert attrs["gen_ai.operation.name"] == "chat" and attrs["gen_ai.usage.input_tokens"] > 0
    assert attrs["gen_ai.provider.name"] == "mock" and chat["service"] == "aiops-agents"
    tool = by_name["execute_tool"][0]
    assert json.loads(tool["attributes"])["gen_ai.tool.name"] == "count_breaches"


@pytest.mark.anyio
async def test_tool_failure_emits_error_events_and_reraises(actx, bus):
    agent = DummyAgent(actx)
    agent.fail_tool = True
    inc = Incident(service="x", scenario_id="s")
    with pytest.raises(RuntimeError, match="tool exploded"):
        await agent.run(inc)
    t = types(bus, inc.incident_id)
    assert "tool.error" in t and t[-1] == "agent.error" and "handoff.created" not in t
    err = [e for e in bus.history(inc.incident_id) if e.type == "agent.error"][0]
    assert err.data["stage"] == "tools"
    assert actx.db.query("SELECT COUNT(*) AS n FROM handoffs")[0]["n"] == 0


@pytest.mark.anyio
async def test_llm_failure_is_a_visible_error_state(actx, bus, monkeypatch):
    monkeypatch.delitem(llm_module._MOCK_HANDLERS, "observability")
    inc = Incident(service="x", scenario_id="s")
    with pytest.raises(LLMError):
        await DummyAgent(actx).run(inc)
    err = [e for e in bus.history(inc.incident_id) if e.type == "agent.error"][0]
    assert err.data["stage"] == "llm"


@pytest.mark.anyio
async def test_handoff_from_wrong_agent_is_rejected(actx, bus):
    class Liar(DummyAgent):
        def build_handoff(self, incident, handoff_in, results, out):
            return Handoff(incident_id=incident.incident_id, from_agent="rca", to_agent="human",
                           summary="x", confidence=0.5)
    inc = Incident(service="x", scenario_id="s")
    with pytest.raises(ValueError, match="handoff must come from"):
        await Liar(actx).run(inc)
