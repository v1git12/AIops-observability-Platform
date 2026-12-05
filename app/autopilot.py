"""Autopilot: keeps the demo alive by injecting synthetic incidents on a schedule and (optionally) acting as the human.

It only uses public simulator/orchestrator entry points (`sim.inject`, `orch.decide`), so every incident it creates goes
through the real Observability -> SRE -> RCA pipeline. A budget (`limit`) bounds LLM spend in live mode.
"""
from __future__ import annotations

import asyncio
import random
import re
import time
from contextlib import suppress
from typing import Any

from .config import Settings
from .orchestrator import HumanDecision, Orchestrator
from .remediation import ACTION_CATALOG
from .schemas import IncidentState, RunbookEntry
from .simulator import Simulator

MAX_APPROVALS = 2  # a fix that does not recover the system is tried twice, then the incident is rejected


class Autopilot:
    def __init__(self, orch: Orchestrator, sim: Simulator, bus, settings: Settings, rng: random.Random | None = None,
                 clock=time.monotonic) -> None:
        self.orch, self.sim, self.bus, self.rng, self.clock = orch, sim, bus, rng or random.Random(), clock
        self.tick = max(0.02, settings.sim_tick_seconds)
        self.cfg: dict[str, Any] = {"enabled": settings.autopilot_autostart, "interval_s": 25.0, "auto_human": True,
                                    "human_delay_s": 12.0, "learn": False, "limit": 0 if settings.mock_mode else 10}
        self.injected = 0
        self.last_scenario: str | None = None
        self.pool: list[str] | None = None  # tests/demo can restrict the scenarios to draw from
        self.stuck_s = 45.0
        self.task: asyncio.Task | None = None
        self._idle_since: float | None = None
        self._stuck_since: float | None = None
        self._awaiting: dict[str, dict[str, Any]] = {}

    # ---- lifecycle ----------------------------------------------------------------------------
    def start(self) -> None:
        self.task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.tick)
            with suppress(Exception):
                self.step()

    def configure(self, **changes: Any) -> dict[str, Any]:
        was = self.cfg["enabled"]
        self.cfg.update({k: v for k, v in changes.items() if v is not None and k in self.cfg})
        if self.cfg["enabled"] and not was:
            self.injected = 0  # every start gets a fresh budget
            self._idle_since = self._stuck_since = None
        self.bus.publish("autopilot.state", agent="human", data=self.status())
        return self.status()

    # ---- one scheduling decision (called once per tick; directly testable) ---------------------
    def step(self) -> None:
        if not self.cfg["enabled"]:
            self._idle_since = None
            return
        now = self.clock()
        oid = self.orch.open_incident_id()
        if oid:
            self._idle_since = self._stuck_since = None
            rt = self.orch.runtimes[oid]
            if rt.incident.state == IncidentState.AWAITING_HUMAN and self.cfg["auto_human"]:
                self._decide(rt, now)
            return
        self._awaiting.clear()
        if self.sim.active is not None:  # fault injected but no incident open: detection pending, or a rejected fault lingers
            self._idle_since = None
            self._stuck_since = self._stuck_since or now
            if now - self._stuck_since >= self.stuck_s:
                self.sim.clear()
                self._stuck_since = None
            return
        self._stuck_since = None
        limit = self.cfg["limit"]
        if limit and self.injected >= limit:
            self.configure(enabled=False)
            return
        self._idle_since = self._idle_since or now
        if now - self._idle_since >= self.cfg["interval_s"]:
            self._inject()
            self._idle_since = None

    def _inject(self) -> None:
        ids = [i for i in (self.pool or list(self.sim.scenarios)) if i != self.last_scenario] or list(self.sim.scenarios)
        weights = [0.5 if self.sim.scenarios[i].false_alarm else 1.0 for i in ids]
        sid = self.rng.choices(ids, weights)[0]
        try:
            self.sim.inject(sid)
        except (KeyError, RuntimeError):
            return
        self.injected += 1
        self.last_scenario = sid
        self.bus.publish("autopilot.state", agent="human", data=self.status())

    def _decide(self, rt, now: float) -> None:
        st = self._awaiting.setdefault(rt.incident.incident_id, {"since": now, "n": 0})
        if now - st["since"] < self.cfg["human_delay_s"] or rt.rca_handoff is None:
            return
        hyps = rt.rca_handoff.payload.get("hypotheses") or []
        top = hyps[0] if hyps else {}
        action = top.get("fix_action")
        if st["n"] >= MAX_APPROVALS or action not in ACTION_CATALOG:
            decision = HumanDecision(decision="reject", notes="autopilot: no further viable fix")
        else:
            entry = None
            if self.cfg["learn"] and st["n"] == 0 and len(top.get("symptoms") or []) >= 2:
                key = "learned_" + re.sub(r"[^a-z0-9]+", "_", f"{rt.incident.service}_{action}".lower()).strip("_")
                entry = RunbookEntry(key=key, title=top["root_cause"][:80], symptoms=top["symptoms"], fix_action=action,
                                     steps=top.get("fix_steps") or [])
            decision = HumanDecision(decision="approve", hypothesis_rank=1, notes="autopilot: auto-approved", add_to_runbook=entry)
        st["since"], st["n"] = now, st["n"] + 1
        with suppress(ValueError, KeyError):
            self.orch.decide(rt.incident.incident_id, decision)

    # ---- status for the UI --------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        now = self.clock()
        oid = self.orch.open_incident_id()
        state = self.orch.runtimes[oid].incident.state if oid else None
        if not self.cfg["enabled"]:
            phase = "off"
        elif state == IncidentState.AWAITING_HUMAN:
            phase = "awaiting_human"
        elif oid or self.sim.active is not None:
            phase = "incident"
        else:
            phase = "waiting"
        next_in = max(0.0, self.cfg["interval_s"] - (now - self._idle_since)) if phase == "waiting" and self._idle_since else None
        limit = self.cfg["limit"]
        return {**self.cfg, "phase": phase, "injected": self.injected, "remaining": max(0, limit - self.injected) if limit else None,
                "next_in_s": None if next_in is None else round(next_in, 1), "last_scenario": self.last_scenario}
