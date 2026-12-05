"""Demo seeder: runs a mixed sequence of scenarios end to end, acting as the human, to populate the KPIs quickly."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .orchestrator import DONE_STATES, HumanDecision, Orchestrator
from .schemas import RunbookEntry
from .simulator import Simulator

log = logging.getLogger("aiops.demo")

# (scenario, learn?) - `learn` makes the demo human add the RCA hypothesis to the runbook, so the repeat auto-resolves.
SEQUENCE: list[tuple[str, bool]] = [
    ("db_pool_exhaustion", False), ("false_alarm_spike", False), ("bad_deploy", True), ("memory_leak", False),
    ("upstream_timeout", False), ("cache_stampede", True), ("disk_full", False), ("bad_deploy", False),
    ("cache_stampede", False)]


class DemoSeeder:
    def __init__(self, orch: Orchestrator, sim: Simulator, sequence: list[tuple[str, bool]] | None = None) -> None:
        self.orch, self.sim, self.sequence = orch, sim, sequence or SEQUENCE
        self.task: asyncio.Task | None = None
        self.progress: dict[str, Any] = {"running": False, "step": 0, "total": len(self.sequence), "current": None, "error": None}

    def start(self) -> bool:
        if self.task and not self.task.done():
            return False
        self.progress = {"running": True, "step": 0, "total": len(self.sequence), "current": None, "error": None}
        self.task = asyncio.create_task(self._run())
        return True

    async def stop(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.progress["running"] = False

    async def _wait(self, pred, timeout: float) -> Any:
        end = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < end:
            v = pred()
            if v:
                return v
            await asyncio.sleep(self.orch.tick / 2)
        raise TimeoutError("demo step timed out")

    def _incident(self, since: set[str]):
        return next((i for i in self.orch.list_incidents() if i["incident_id"] not in since), None)

    async def _run(self) -> None:
        bus = self.orch.ctx.bus
        try:
            for n, (sid, learn) in enumerate(self.sequence, 1):
                self.progress.update(step=n, current=sid)
                bus.publish("demo.progress", data={**self.progress})
                await self._wait(lambda: self.sim.active is None and not self.orch.open_incident_id(), 120)
                await asyncio.sleep(self.orch.settings.cooldown_ticks * self.orch.tick)  # let the monitor cooldown pass
                seen = {i["incident_id"] for i in self.orch.list_incidents()}
                self.sim.inject(sid)
                inc = await self._wait(lambda: self._incident(seen), 120)
                iid = inc["incident_id"]
                state = await self._wait(lambda: (s := self.orch.get_incident(iid)["state"]) in DONE_STATES | {"AWAITING_HUMAN"} and s, 300)
                if state == "AWAITING_HUMAN":
                    self._act_as_human(iid, sid, learn)
                    await self._wait(lambda: self.orch.get_incident(iid)["state"] in DONE_STATES, 300)
            self.progress.update(running=False, current=None)
        except asyncio.CancelledError:
            self.progress["running"] = False
            raise
        except Exception as e:
            log.exception("demo seeding failed")
            self.progress.update(running=False, error=str(e))
        bus.publish("demo.progress", data={**self.progress, "finished": True})

    def _act_as_human(self, iid: str, sid: str, learn: bool) -> None:
        inc = self.orch.get_incident(iid)
        top = inc["handoffs"][-1]["payload"]["hypotheses"][0]
        entry = None
        if learn and top.get("fix_action") and top.get("symptoms"):
            entry = RunbookEntry(key=f"learned_{sid}", title=top["root_cause"][:70], symptoms=top["symptoms"],
                                 fix_action=top["fix_action"], steps=top["fix_steps"])
        self.orch.decide(iid, HumanDecision(decision="approve", hypothesis_rank=1, add_to_runbook=entry))
