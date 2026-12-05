"""Incident pipeline: monitor -> Observability -> SRE -> (RCA -> human) with persisted state and events.

States: DETECTED -> TRIAGING -> FIXING -> RESOLVED  |  ... -> ESCALATED_RCA -> AWAITING_HUMAN -> CLOSED
(DISMISSED for self-healed false alarms, FAILED if an agent errors). Exactly one incident is open at a time.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel

from .agents.base import AgentContext
from .agents.observability import ObservabilityAgent
from .agents.rca import RcaAgent
from .agents.sre import SreAgent
from .db import dumps, loads
from .config import Settings
from .otel.query import TelemetryQuery
from .remediation import ACTION_CATALOG, verify_recovery
from .runbook import Runbook
from .schemas import Handoff, Incident, IncidentState, RunbookEntry, now_iso
from .simulator import Simulator
from .thresholds import Breach, evaluate

log = logging.getLogger("aiops.orchestrator")
OPEN_STATES = {IncidentState.DETECTED, IncidentState.TRIAGING, IncidentState.FIXING,
               IncidentState.ESCALATED_RCA, IncidentState.AWAITING_HUMAN}
DONE_STATES = {i.value for i in (IncidentState.RESOLVED, IncidentState.CLOSED, IncidentState.DISMISSED, IncidentState.FAILED)}
MAX_RCA_ROUNDS = 2


class HumanDecision(BaseModel):
    decision: Literal["approve", "reject", "more_analysis"]
    hypothesis_rank: int = 1
    fix_action: str | None = None  # human may override the hypothesis' fix
    notes: str = ""
    add_to_runbook: RunbookEntry | None = None


@dataclass
class Runtime:
    incident: Incident
    decisions: asyncio.Queue = field(default_factory=asyncio.Queue)
    task: asyncio.Task | None = None
    rca_handoff: Handoff | None = None
    rounds: int = 1
    extra: dict[str, Any] = field(default_factory=dict)


class Orchestrator:
    def __init__(self, ctx: AgentContext, sim: Simulator, q: TelemetryQuery, runbook: Runbook,
                 settings: Settings, rules: list[dict[str, Any]]) -> None:
        self.ctx, self.sim, self.q, self.runbook, self.settings, self.rules = ctx, sim, q, runbook, settings, rules
        self.tick = settings.sim_tick_seconds
        self.obs = ObservabilityAgent(ctx, q, rules, settings.confirm_ticks * self.tick)
        self.sre = SreAgent(ctx, q, rules, runbook, sim, self.tick, settings.verify_max_ticks, state_cb=self._state_by_id)
        self.rca = RcaAgent(ctx, q, runbook)
        self.runtimes: dict[str, Runtime] = {}
        self._monitor_task: asyncio.Task | None = None
        self._cooldown_until = 0.0
        self._suppressed: Any = None  # the ActiveScenario object we gave up on (rejected / failed)

    # ---- lifecycle ----------------------------------------------------------------------------
    def start(self) -> None:
        self._monitor_task = asyncio.create_task(self._monitor())

    def recover(self) -> list[str]:
        """After a restart: resume incidents that were waiting for a human; fail the ones whose agents were cut off mid-run.

        Only AWAITING_HUMAN is resumable because every input of the human loop (the RCA handoff) is persisted. The
        simulator's fault state is in memory and is gone, so an approved fix is verified against a healthy system.
        """
        restored: list[str] = []
        for r in self.ctx.db.query("SELECT * FROM incidents WHERE resolved_at IS NULL ORDER BY opened_at"):
            if r["incident_id"] in self.runtimes:
                continue
            data = loads(r["data"]) or {}
            inc = Incident(incident_id=r["incident_id"], state=IncidentState(r["state"]), severity=r["severity"], service=r["service"],
                           title=r["title"], scenario_id=r["scenario_id"], opened_at=r["opened_at"])
            rt = Runtime(inc, rounds=data.pop("rounds", 1), extra=data)
            self.runtimes[inc.incident_id] = rt
            row = self.ctx.db.query("SELECT data FROM handoffs WHERE incident_id=? AND from_agent='rca' ORDER BY created_at DESC LIMIT 1",
                                    (inc.incident_id,))
            if inc.state == IncidentState.AWAITING_HUMAN and row:
                rt.rca_handoff = Handoff.model_validate_json(row[0]["data"])
                rt.task = asyncio.create_task(self._resume_human(rt))
                self.ctx.bus.publish("incident.restored", incident_id=inc.incident_id, data={"incident": self.public(inc)})
                restored.append(inc.incident_id)
            else:
                self._finish(rt, IncidentState.FAILED, None, "interrupted_by_restart")
        return restored

    async def _resume_human(self, rt: Runtime) -> None:
        try:
            await self._human_loop(rt)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("restored incident %s failed", rt.incident.incident_id)
            self.ctx.bus.publish("incident.failed", incident_id=rt.incident.incident_id, data={"error": str(e)[:300]})
            self._finish(rt, IncidentState.FAILED, None, "agent_error")

    async def stop(self) -> None:
        for t in [self._monitor_task, *[r.task for r in self.runtimes.values()]]:
            if t and not t.done():
                t.cancel()
                with suppress(asyncio.CancelledError):
                    await t

    # ---- monitoring ---------------------------------------------------------------------------
    async def _monitor(self) -> None:
        while True:
            await asyncio.sleep(self.tick)
            try:
                self.monitor_once()
            except Exception:  # keep the monitor alive
                log.exception("monitor error")

    def open_incident_id(self) -> str | None:
        return next((i for i, r in self.runtimes.items() if r.incident.state in OPEN_STATES), None)

    def monitor_once(self) -> Incident | None:
        if self.open_incident_id() or time.monotonic() < self._cooldown_until:
            return None
        if self._suppressed is not None:
            if self._suppressed is self.sim.active:
                return None
            self._suppressed = None
        breaches = evaluate(self.q, self.rules)
        return self.open_incident(breaches) if breaches else None

    def open_incident(self, breaches: list[Breach]) -> Incident:
        active = self.sim.status()["active"]
        top = breaches[0]
        inc = Incident(service=top.service, severity=top.severity, title=f"{top.service}: {top.metric} breach",  # type: ignore[arg-type]
                       scenario_id=active["scenario_id"] if active else None)  # ground truth, KPI/mock only
        rt = Runtime(inc)
        self.runtimes[inc.incident_id] = rt
        self._save(rt)
        self.ctx.bus.publish("incident.opened", incident_id=inc.incident_id, data={
            "incident": self.public(inc), "breaches": [b.to_dict() for b in breaches[:6]]})
        rt.task = asyncio.create_task(self._run(rt))
        return inc

    # ---- pipeline -----------------------------------------------------------------------------
    async def _run(self, rt: Runtime) -> None:
        inc = rt.incident
        try:
            h = await self.obs.run(inc)
            inc.service = h.payload.get("suspected_service") or inc.service
            inc.severity = h.payload.get("severity", inc.severity)
            if h.payload.get("dismissed"):
                return self._finish(rt, IncidentState.DISMISSED, None, "false_alarm_dismissed")
            self._state(rt, IncidentState.TRIAGING)
            h = await self.sre.run(inc, h)
            if h.payload.get("resolved"):
                return self._finish(rt, IncidentState.RESOLVED, "sre", "runbook_fix")
            self._state(rt, IncidentState.ESCALATED_RCA)
            rt.rca_handoff = await self.rca.run(inc, h)
            self._state(rt, IncidentState.AWAITING_HUMAN)
            await self._human_loop(rt)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("incident %s failed", inc.incident_id)
            self._suppressed = self.sim.active
            self.ctx.bus.publish("incident.failed", incident_id=inc.incident_id, data={"error": str(e)[:300]})
            self._finish(rt, IncidentState.FAILED, None, "agent_error")

    async def _human_loop(self, rt: Runtime) -> None:
        inc = rt.incident
        while True:
            d: HumanDecision = await rt.decisions.get()
            rt.extra.setdefault("decisions", []).append({**d.model_dump(exclude={"add_to_runbook"}), "at": now_iso(),
                                                         "added_runbook": d.add_to_runbook.key if d.add_to_runbook else None})
            self.ctx.bus.publish("human.decision", agent="human", incident_id=inc.incident_id,
                                 data=d.model_dump(exclude={"add_to_runbook"}))
            if d.add_to_runbook:
                entry = d.add_to_runbook.model_copy(update={"added_by": "human"})
                self.runbook.upsert(entry)
                self.ctx.bus.publish("runbook.updated", agent="human", incident_id=inc.incident_id,
                                     data={"key": entry.key, "fix_action": entry.fix_action})
            if d.decision == "reject":
                self._suppressed = self.sim.active
                return self._finish(rt, IncidentState.CLOSED, None, "rejected")
            if d.decision == "more_analysis":
                if rt.rounds >= MAX_RCA_ROUNDS:
                    self.ctx.bus.publish("human.limit", agent="human", incident_id=inc.incident_id,
                                         data={"message": f"max {MAX_RCA_ROUNDS} analysis rounds reached"})
                    continue
                rt.rounds += 1
                self._state(rt, IncidentState.ESCALATED_RCA)
                prev = rt.rca_handoff
                fb = Handoff(incident_id=inc.incident_id, from_agent="human", to_agent="rca",
                             summary="Human requested more analysis", confidence=1.0, actions_taken=["requested more analysis"],
                             payload={**(prev.payload if prev else {}), "human_feedback": d.notes or "please dig deeper"})
                self._persist_handoff(fb)
                rt.rca_handoff = await self.rca.run(inc, fb)
                self._state(rt, IncidentState.AWAITING_HUMAN)
                continue
            # approve: execute the chosen hypothesis' fix (or the human's override) and verify
            hyps = (rt.rca_handoff.payload.get("hypotheses", []) if rt.rca_handoff else [])
            hyp = next((h for h in hyps if h["rank"] == d.hypothesis_rank), None)
            action = d.fix_action or (hyp or {}).get("fix_action")
            if not action or action not in ACTION_CATALOG:
                self.ctx.bus.publish("human.error", agent="human", incident_id=inc.incident_id,
                                     data={"message": f"no valid fix action to apply (got {action!r})"})
                continue
            self._state(rt, IncidentState.FIXING)
            fix = self.sim.apply_fix(action, inc.service)
            self.ctx.bus.publish("human.fix_applied", agent="human", incident_id=inc.incident_id, data=fix)
            services = sorted({b["service"] for b in (rt.rca_handoff.payload.get("breaches", []) if rt.rca_handoff else [])}) or [inc.service]
            ver = await verify_recovery(self.q, self.rules, services, self.tick, self.settings.verify_max_ticks)
            if ver["recovered"]:
                return self._finish(rt, IncidentState.CLOSED, "human", "human_fix")
            self.ctx.bus.publish("human.fix_failed", agent="human", incident_id=inc.incident_id,
                                 data={"action": action, "remaining": ver["remaining"]})
            self._state(rt, IncidentState.AWAITING_HUMAN)

    def decide(self, incident_id: str, d: HumanDecision) -> None:
        rt = self.runtimes.get(incident_id)
        if rt is None:
            raise KeyError(incident_id)
        if rt.incident.state != IncidentState.AWAITING_HUMAN:
            raise ValueError(f"incident is {rt.incident.state.value}, not awaiting a human decision")
        rt.decisions.put_nowait(d)

    # ---- state & persistence ------------------------------------------------------------------
    def _state_by_id(self, incident_id: str, state: IncidentState) -> None:
        self._state(self.runtimes[incident_id], state)

    def _state(self, rt: Runtime, state: IncidentState) -> None:
        prev, rt.incident.state = rt.incident.state, state
        self._save(rt)
        self.ctx.bus.publish("incident.state", incident_id=rt.incident.incident_id,
                             data={"state": state.value, "previous": prev.value})

    def _finish(self, rt: Runtime, state: IncidentState, resolved_by: str | None, resolution: str) -> None:
        inc = rt.incident
        inc.resolved_at = now_iso()
        inc.resolved_by = resolved_by  # type: ignore[assignment]
        rt.extra["resolution"] = resolution
        self._state(rt, state)
        self.ctx.bus.publish("incident.closed", incident_id=inc.incident_id,
                             data={"state": state.value, "resolution": resolution, "resolved_by": resolved_by,
                                   "incident": self.public(inc)})
        self.ctx.telemetry.end_incident(inc.incident_id)
        self._cooldown_until = time.monotonic() + self.settings.cooldown_ticks * self.tick

    def _save(self, rt: Runtime) -> None:
        i = rt.incident
        self.ctx.db.execute(
            "INSERT OR REPLACE INTO incidents (incident_id, state, severity, service, title, scenario_id, opened_at,"
            " resolved_at, resolved_by, data) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (i.incident_id, i.state.value, i.severity, i.service, i.title, i.scenario_id, i.opened_at, i.resolved_at,
             i.resolved_by, dumps({**rt.extra, "rounds": rt.rounds})))

    def _persist_handoff(self, h: Handoff) -> None:
        self.ctx.db.execute(
            "INSERT INTO handoffs (handoff_id, incident_id, from_agent, to_agent, created_at, valid, data) VALUES (?,?,?,?,?,1,?)",
            (h.handoff_id, h.incident_id, h.from_agent, h.to_agent, h.created_at, h.model_dump_json()))
        self.ctx.bus.publish("handoff.created", agent=h.from_agent, incident_id=h.incident_id, data=h.model_dump())

    # ---- read API -----------------------------------------------------------------------------
    @staticmethod
    def public(i: Incident) -> dict[str, Any]:
        """Incident as exposed to the UI. Ground truth (scenario_id) is deliberately excluded."""
        return i.model_dump(exclude={"scenario_id"}) | {"state": i.state.value}

    def list_incidents(self) -> list[dict[str, Any]]:
        rows = self.ctx.db.query("SELECT * FROM incidents ORDER BY opened_at DESC")
        return [self._row(r) for r in rows]

    def get_incident(self, incident_id: str) -> dict[str, Any] | None:
        rows = self.ctx.db.query("SELECT * FROM incidents WHERE incident_id=?", (incident_id,))
        if not rows:
            return None
        handoffs = [loads(h["data"]) for h in self.ctx.db.query(
            "SELECT data FROM handoffs WHERE incident_id=? ORDER BY created_at", (incident_id,))]
        return {**self._row(rows[0]), "handoffs": handoffs,
                "events": [e.model_dump() for e in self.ctx.bus.history(incident_id, 800)]}

    @staticmethod
    def _row(r: dict[str, Any]) -> dict[str, Any]:
        d = loads(r["data"]) or {}
        return {k: r[k] for k in ("incident_id", "state", "severity", "service", "title", "opened_at", "resolved_at",
                                  "resolved_by")} | {"resolution": d.get("resolution"), "rounds": d.get("rounds", 1)}
