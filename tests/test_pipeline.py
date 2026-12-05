"""End-to-end pipeline tests in mock-LLM mode with a fast wall-clock simulator."""
import asyncio

import pytest

from app.agents.base import AgentContext
from app.config import ROOT, Settings
from app.db import Database, loads
from app.evidence import resolves
from app.events import EventBus
from app.llm import LLMClient
from app.orchestrator import HumanDecision, Orchestrator, Runtime
from app.otel.instrument import AgentTelemetry
from app.otel.query import TelemetryQuery
from app.otel.store import TelemetryStore
from app.runbook import Runbook
from app.scenarios import score_hypothesis
from app.schemas import EvidenceRef, Incident, IncidentState, RunbookEntry
from app.simulator import Simulator
from app.thresholds import load_rules

DONE = {"RESOLVED", "CLOSED", "DISMISSED", "FAILED"}


class Rig:
    def __init__(self, tmp_path, tick=0.02, verify_ticks=60, monitor=True):
        self.settings = Settings(openrouter_api_key="", db_path=":memory:", sim_tick_seconds=tick, mock_delay_seconds=0,
                                 runbook_path=str(tmp_path / "rb.json"), verify_max_ticks=verify_ticks, sim_autostart=False)
        self.db = Database(":memory:")
        self.bus = EventBus(self.db)
        self.store = TelemetryStore(self.db)
        self.sim = Simulator(self.store, self.settings, seed=3, on_event=lambda t, d: self.bus.publish(f"sim.{t}", data=d))
        self.q = TelemetryQuery(self.db)
        self.telemetry = AgentTelemetry(self.db)
        self.runbook = Runbook(self.settings.runbook_path, ROOT / "data" / "runbook.json")
        ctx = AgentContext(LLMClient(self.settings, self.db), self.bus, self.db, self.telemetry)
        self.orch = Orchestrator(ctx, self.sim, self.q, self.runbook, self.settings,
                                 load_rules(self.settings.data_dir / "thresholds.json"))
        self.monitor = monitor

    async def __aenter__(self):
        self.sim.warmup(20)
        self.sim_task = asyncio.create_task(self.sim.run())
        if self.monitor:
            self.orch.start()
        return self

    async def __aexit__(self, *exc):
        await self.orch.stop()
        self.sim_task.cancel()
        await asyncio.gather(self.sim_task, return_exceptions=True)
        self.sim.shutdown()
        self.telemetry.shutdown()
        self.db.close()

    async def wait(self, pred, timeout=20.0, what="condition"):
        end = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < end:
            v = pred()
            if v:
                return v
            await asyncio.sleep(0.01)
        raise AssertionError(f"timed out waiting for {what}; incidents={self.orch.list_incidents()}")

    async def incident(self, states, n=0, what=None):
        """Wait until the n-th (0 = oldest) incident is in `states`; return its full record."""
        def pred():
            incs = sorted(self.orch.list_incidents(), key=lambda i: i["opened_at"])
            return incs[n] if len(incs) > n and incs[n]["state"] in states else None
        inc = await self.wait(pred, what=what or f"incident #{n} in {states}")
        return self.orch.get_incident(inc["incident_id"])

    def pipeline(self, inc):
        return [(h["from_agent"], h["to_agent"]) for h in inc["handoffs"]]

    def agents_run(self, inc):
        return {e["agent"] for e in inc["events"] if e["type"] == "step.started"}


@pytest.mark.anyio
@pytest.mark.parametrize("sid,service", [("db_pool_exhaustion", "inventory-svc"), ("memory_leak", "payment-svc"),
                                         ("disk_full", "postgres")])
async def test_runbook_covered_scenario_resolved_by_sre_without_rca(tmp_path, sid, service):
    async with Rig(tmp_path) as rig:
        rig.sim.inject(sid)
        inc = await rig.incident(DONE)
        assert inc["state"] == "RESOLVED" and inc["resolved_by"] == "sre" and inc["resolution"] == "runbook_fix"
        assert rig.pipeline(inc) == [("observability", "sre"), ("sre", "human")]
        assert "rca" not in rig.agents_run(inc)
        assert inc["handoffs"][0]["payload"]["suspected_service"] == service
        assert inc["handoffs"][1]["payload"]["verify"]["recovered"] is True
        await rig.wait(lambda: rig.sim.active is None, what="scenario cleared")


@pytest.mark.anyio
@pytest.mark.parametrize("sid", ["bad_deploy", "upstream_timeout", "cache_stampede"])
async def test_uncovered_scenario_escalates_to_rca_and_waits_for_human(tmp_path, sid):
    async with Rig(tmp_path) as rig:
        sc = rig.sim.scenarios[sid]
        rig.sim.inject(sid)
        inc = await rig.incident({"AWAITING_HUMAN"} | DONE)
        assert inc["state"] == "AWAITING_HUMAN"
        assert rig.pipeline(inc) == [("observability", "sre"), ("sre", "rca"), ("rca", "human")]
        sre, rca = inc["handoffs"][1], inc["handoffs"][2]
        assert "No runbook entry matched" in sre["reason_for_escalation"]
        hyps = rca["payload"]["hypotheses"]
        assert 1 <= len(hyps) <= 3 and [h["rank"] for h in hyps] == list(range(1, len(hyps) + 1))
        assert score_hypothesis(sc, hyps[0]["root_cause"]), hyps[0]["root_cause"]   # top-1 matches ground truth
        assert hyps[0]["fix_action"] == sc.correct_fix and hyps[0]["symptoms"] and hyps[0]["fix_steps"]
        assert rca["payload"]["dropped_evidence"] == 0 and rca["evidence"]
        assert all(resolves(EvidenceRef(**e), rig.db, rig.runbook) for e in rca["evidence"])
        assert rca["payload"]["timeline"] and rca["payload"]["timeline"][0]["t_plus_s"] == 0
        assert not rig.orch.public(rig.orch.runtimes[inc["incident_id"]].incident).get("scenario_id")


@pytest.mark.anyio
@pytest.mark.parametrize("sid", ["bad_deploy", "upstream_timeout", "cache_stampede"])
async def test_human_adds_runbook_entry_then_same_scenario_auto_resolves(tmp_path, sid):
    """The success criterion of the whole system: the loop closes and the repeat is handled by SRE alone."""
    async with Rig(tmp_path) as rig:
        rig.sim.inject(sid)
        first = await rig.incident({"AWAITING_HUMAN"} | DONE)
        assert first["state"] == "AWAITING_HUMAN"
        top = first["handoffs"][-1]["payload"]["hypotheses"][0]
        entry = RunbookEntry(key=f"learned_{sid}", title=top["root_cause"][:60], symptoms=top["symptoms"],
                             fix_action=top["fix_action"], steps=top["fix_steps"])
        rig.orch.decide(first["incident_id"], HumanDecision(decision="approve", hypothesis_rank=1, add_to_runbook=entry))
        closed = await rig.incident({"CLOSED"}, 0)
        assert closed["resolved_by"] == "human" and closed["resolution"] == "human_fix"
        assert rig.runbook.get(entry.key).added_by == "human"
        await rig.wait(lambda: rig.sim.active is None, what="scenario cleared")
        await asyncio.sleep(rig.settings.cooldown_ticks * rig.settings.sim_tick_seconds + 0.1)

        rig.sim.inject(sid)
        second = await rig.incident(DONE | {"AWAITING_HUMAN"}, 1, what="second incident")
        assert second["state"] == "RESOLVED" and second["resolved_by"] == "sre"
        assert "rca" not in rig.agents_run(second)
        assert second["handoffs"][1]["payload"]["runbook_key"] == entry.key


@pytest.mark.anyio
async def test_false_alarm_is_dismissed_without_escalation(tmp_path):
    async with Rig(tmp_path, tick=0.05, monitor=False) as rig:
        rig.sim.inject("false_alarm_spike")
        await rig.wait(lambda: rig.orch.monitor_once() or rig.orch.list_incidents(), timeout=10, what="breach detected")
        inc = await rig.incident(DONE)
        assert inc["state"] == "DISMISSED" and inc["resolution"] == "false_alarm_dismissed"
        assert rig.pipeline(inc) == [("observability", "human")] and inc["handoffs"][0]["payload"]["dismissed"] is True
        assert rig.agents_run(inc) == {"observability"}


@pytest.mark.anyio
async def test_failed_runbook_fix_escalates_to_rca_with_what_was_tried(tmp_path):
    async with Rig(tmp_path, verify_ticks=15) as rig:
        e = rig.runbook.get("memory_pressure")
        rig.runbook.upsert(e.model_copy(update={"fix_action": "warm_cache"}))  # wrong fix on purpose
        rig.sim.inject("memory_leak")
        inc = await rig.incident({"AWAITING_HUMAN"} | DONE)
        assert inc["state"] == "AWAITING_HUMAN"
        sre = inc["handoffs"][1]
        assert sre["to_agent"] == "rca" and "persists" in sre["reason_for_escalation"]
        assert any("warm_cache" in a for a in sre["actions_taken"])
        assert sre["payload"]["fix"]["effective"] is False
        rca = inc["handoffs"][2]
        assert any("Remediation 'warm_cache'" in t["text"] for t in rca["payload"]["timeline"])  # RCA sees the failed attempt
        assert "memory leak" in rca["payload"]["hypotheses"][0]["root_cause"].lower()


@pytest.mark.anyio
async def test_reject_closes_incident_and_does_not_reopen_while_scenario_active(tmp_path):
    async with Rig(tmp_path) as rig:
        rig.sim.inject("bad_deploy")
        inc = await rig.incident({"AWAITING_HUMAN"})
        rig.orch.decide(inc["incident_id"], HumanDecision(decision="reject", notes="not now"))
        closed = await rig.incident({"CLOSED"})
        assert closed["resolution"] == "rejected" and closed["resolved_by"] is None
        await asyncio.sleep(0.6)
        assert len(rig.orch.list_incidents()) == 1 and rig.sim.active is not None  # still broken, no duplicate incident
        rig.sim.clear()
        await asyncio.sleep(0.3)


@pytest.mark.anyio
async def test_more_analysis_loops_once_then_hits_limit_and_wrong_fix_keeps_waiting(tmp_path):
    async with Rig(tmp_path, verify_ticks=12) as rig:
        rig.sim.inject("upstream_timeout")
        inc = await rig.incident({"AWAITING_HUMAN"})
        iid = inc["incident_id"]
        rig.orch.decide(iid, HumanDecision(decision="more_analysis", notes="check the gateway dependency"))
        again = await rig.wait(lambda: (lambda i: i if i["state"] == "AWAITING_HUMAN" and len(i["handoffs"]) == 5 else None)(
            rig.orch.get_incident(iid)), what="second RCA round")
        assert rig.pipeline(again)[-2:] == [("human", "rca"), ("rca", "human")]
        assert again["handoffs"][-1]["payload"]["analysis_round"] == 2
        assert "check the gateway dependency" in again["handoffs"][-1]["summary"]
        rig.orch.decide(iid, HumanDecision(decision="more_analysis"))
        await rig.wait(lambda: any(e["type"] == "human.limit" for e in rig.orch.get_incident(iid)["events"]), what="round limit")
        # approving a wrong fix must not close the incident
        rig.orch.decide(iid, HumanDecision(decision="approve", fix_action="restart_service"))
        await rig.wait(lambda: any(e["type"] == "human.fix_failed" for e in rig.orch.get_incident(iid)["events"]), what="failed fix")
        assert rig.orch.get_incident(iid)["state"] == "AWAITING_HUMAN"
        rig.orch.decide(iid, HumanDecision(decision="approve", hypothesis_rank=1))
        assert (await rig.incident({"CLOSED"}))["resolved_by"] == "human"


@pytest.mark.anyio
async def test_decide_guards(tmp_path):
    async with Rig(tmp_path) as rig:
        with pytest.raises(KeyError):
            rig.orch.decide("inc_nope", HumanDecision(decision="reject"))
        rig.sim.inject("db_pool_exhaustion")
        inc = await rig.incident(DONE)
        with pytest.raises(ValueError, match="not awaiting"):
            rig.orch.decide(inc["incident_id"], HumanDecision(decision="reject"))


@pytest.mark.anyio
async def test_agent_failure_is_a_visible_failed_state(tmp_path, monkeypatch):
    from app import llm as llm_module
    monkeypatch.delitem(llm_module._MOCK_HANDLERS, "sre")
    async with Rig(tmp_path) as rig:
        rig.sim.inject("db_pool_exhaustion")
        inc = await rig.incident(DONE)
        assert inc["state"] == "FAILED" and inc["resolution"] == "agent_error"
        types = [e["type"] for e in inc["events"]]
        assert "agent.error" in types and "incident.failed" in types
        assert rig.agents_run(inc) == {"observability", "sre"}


@pytest.mark.anyio
async def test_sre_never_applies_a_fix_without_a_matched_runbook_entry(tmp_path, monkeypatch):
    from app import llm as llm_module
    monkeypatch.setitem(llm_module._MOCK_HANDLERS, "sre", lambda ctx: {
        "decision": "apply_fix", "runbook_key": "memory_pressure", "summary": "hallucinated match", "confidence": 0.9})
    async with Rig(tmp_path) as rig:
        rig.sim.inject("bad_deploy")  # nothing in the runbook matches this
        inc = await rig.incident({"AWAITING_HUMAN"} | DONE)
        assert inc["state"] == "AWAITING_HUMAN"
        assert "did not match" in inc["handoffs"][1]["reason_for_escalation"]
        assert rig.q.remediation_events(300) == []  # nothing was applied


@pytest.mark.anyio
async def test_one_trace_per_incident_and_single_open_incident(tmp_path):
    async with Rig(tmp_path) as rig:
        rig.sim.inject("bad_deploy")
        inc = await rig.incident({"AWAITING_HUMAN"})
        spans = rig.db.query("SELECT DISTINCT trace_id FROM otel_spans WHERE service='aiops-agents'")
        assert len(spans) == 1
        assert len([i for i in rig.orch.list_incidents() if i["state"] not in DONE]) == 1
        rig.orch.decide(inc["incident_id"], HumanDecision(decision="approve"))
        await rig.incident({"CLOSED"})
        names = {r["name"] for r in rig.db.query("SELECT name FROM otel_spans WHERE service='aiops-agents'")}
        assert {"incident", "agent.observability", "agent.sre", "agent.rca"} <= names  # root span closed and exported
        assert any(n.startswith("chat ") for n in names) and any(n.startswith("execute_tool ") for n in names)


@pytest.mark.anyio
async def test_restart_restores_awaiting_human_and_fails_interrupted(tmp_path):
    """A new Orchestrator on the same DB resumes the human wait; incidents cut off mid-run become FAILED."""
    async with Rig(tmp_path) as rig:
        rig.sim.inject("bad_deploy")
        first = await rig.incident({"AWAITING_HUMAN"} | DONE)
        assert first["state"] == "AWAITING_HUMAN"
        old = rig.orch
        await old.stop()  # the "crash": all runtime tasks are gone, only the DB survives
        interrupted = Incident(state=IncidentState.TRIAGING, service="postgres", title="cut off")
        old._save(Runtime(interrupted))

        new = Orchestrator(old.ctx, rig.sim, rig.q, rig.runbook, rig.settings, old.rules)
        restored = new.recover()
        assert restored == [first["incident_id"]]
        assert new.get_incident(interrupted.incident_id)["state"] == "FAILED"
        assert new.get_incident(interrupted.incident_id)["resolution"] == "interrupted_by_restart"
        assert new.get_incident(first["incident_id"])["state"] == "AWAITING_HUMAN"

        new.decide(first["incident_id"], HumanDecision(decision="approve", hypothesis_rank=1))
        await rig.wait(lambda: new.get_incident(first["incident_id"])["state"] == "CLOSED", what="restored incident closed")
        assert new.get_incident(first["incident_id"])["resolved_by"] == "human"
        await new.stop()
