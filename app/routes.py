"""HTTP API for scenarios, incidents, human decisions, runbook and telemetry drill-down."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import kpi
from .llm import LLMError

from .orchestrator import HumanDecision
from .schemas import RunbookEntry

router = APIRouter(prefix="/api")


def _orch(request: Request):
    return request.app.state.orch


@router.get("/scenarios")
async def list_scenarios(request: Request):
    # Ground truth fields (root cause, fix, runbook coverage) are deliberately not exposed.
    return [{"id": sc.id, "title": sc.title, "service": sc.service, "severity": sc.severity,
             "description": sc.description} for sc in request.app.state.sim.scenarios.values()]


@router.post("/scenarios/{scenario_id}/inject")
async def inject(scenario_id: str, request: Request):
    sim = request.app.state.sim
    try:
        sim.inject(scenario_id)
    except KeyError:
        raise HTTPException(404, f"unknown scenario '{scenario_id}'")
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return sim.status()


@router.get("/sim/status")
async def sim_status(request: Request):
    return request.app.state.sim.status()


@router.post("/sim/clear")
async def sim_clear(request: Request):
    request.app.state.sim.clear()
    return request.app.state.sim.status()


@router.get("/incidents")
async def incidents(request: Request):
    return _orch(request).list_incidents()


@router.get("/incidents/{incident_id}")
async def incident(incident_id: str, request: Request):
    inc = _orch(request).get_incident(incident_id)
    if inc is None:
        raise HTTPException(404, "incident not found")
    return inc


@router.post("/incidents/{incident_id}/decision")
async def decide(incident_id: str, body: HumanDecision, request: Request):
    try:
        _orch(request).decide(incident_id, body)
    except KeyError:
        raise HTTPException(404, "incident not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"accepted": True}


@router.get("/runbook")
async def runbook(request: Request):
    return [e.model_dump() for e in request.app.state.runbook.all()]


@router.put("/runbook/{key}")
async def upsert_runbook(key: str, entry: RunbookEntry, request: Request):
    if entry.key != key:
        raise HTTPException(422, "key in path and body must match")
    saved = request.app.state.runbook.upsert(entry)
    request.app.state.bus.publish("runbook.updated", agent="human", data={"key": key, "fix_action": entry.fix_action})
    return saved.model_dump()


@router.delete("/runbook/{key}")
async def delete_runbook(key: str, request: Request):
    if not request.app.state.runbook.delete(key):
        raise HTTPException(404, "runbook entry not found")
    request.app.state.bus.publish("runbook.updated", agent="human", data={"key": key, "deleted": True})
    return {"deleted": key}


@router.post("/runbook/reset")
async def reset_runbook(request: Request):
    request.app.state.runbook.reset()
    request.app.state.bus.publish("runbook.updated", agent="human", data={"reset": True})
    return [e.model_dump() for e in request.app.state.runbook.all()]


@router.get("/actions")
async def actions():
    from .remediation import ACTION_CATALOG
    return ACTION_CATALOG


class AutopilotConfig(BaseModel):
    enabled: bool | None = None
    interval_s: float | None = Field(default=None, ge=5, le=600)
    auto_human: bool | None = None
    human_delay_s: float | None = Field(default=None, ge=3, le=300)
    learn: bool | None = None
    limit: int | None = Field(default=None, ge=0, le=500)


@router.get("/autopilot")
async def autopilot_status(request: Request):
    return request.app.state.autopilot.status()


@router.post("/autopilot")
async def autopilot_configure(body: AutopilotConfig, request: Request):
    return request.app.state.autopilot.configure(**body.model_dump())


@router.get("/dashboard")
async def dashboard(request: Request):
    from . import dashboard as dash
    st = request.app.state
    return dash.snapshot(st.db, st.orch, st.sim, st.runbook, st.query, st.settings) | {"autopilot": st.autopilot.status()}


@router.get("/telemetry/overview")
async def telemetry_overview(request: Request, window_s: float = 90):
    return request.app.state.query.live_overview(request.app.state.orch.rules, min(max(window_s, 20), 280))


@router.get("/telemetry/trace/{trace_id}")
async def trace(trace_id: str, request: Request):
    spans = request.app.state.query.get_trace(trace_id)
    if not spans:
        raise HTTPException(404, "trace not found")
    return spans


@router.get("/telemetry/log/{log_id}")
async def log_record(log_id: int, request: Request):
    rows = request.app.state.db.query("SELECT * FROM otel_logs WHERE id=?", (log_id,))
    if not rows:
        raise HTTPException(404, "log not found")
    return rows[0]


class ChatTurn(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    history: list[ChatTurn] = Field(default_factory=list, max_length=20)


@router.post("/chat")
async def chat(body: ChatRequest, request: Request):
    try:
        reply = await request.app.state.chatbot.reply(body.message, [t.model_dump() for t in body.history])
    except LLMError as e:
        raise HTTPException(502, f"LLM unavailable: {e}")
    return reply.model_dump()


@router.get("/kpis")
async def kpis(request: Request, agent: str | None = None):
    if agent and agent not in kpi.AGENTS:
        raise HTTPException(404, f"unknown agent '{agent}'")
    data = kpi.compute(request.app.state.db, request.app.state.sim.scenarios)
    if agent:
        data["agents"] = {agent: data["agents"][agent]}
    return data


@router.post("/demo/seed")
async def demo_seed(request: Request, force: bool = False):
    if not request.app.state.settings.mock_mode and not force:
        raise HTTPException(409, "demo seeding runs ~9 incidents and would spend LLM tokens; pass ?force=true to run it with the live model")
    if request.app.state.orch.open_incident_id() or request.app.state.sim.active:
        raise HTTPException(409, "an incident or scenario is already active")
    if not request.app.state.demo.start():
        raise HTTPException(409, "demo seeding is already running")
    return request.app.state.demo.progress


@router.get("/demo/status")
async def demo_status(request: Request):
    return request.app.state.demo.progress


@router.post("/demo/stop")
async def demo_stop(request: Request):
    await request.app.state.demo.stop()
    return request.app.state.demo.progress
