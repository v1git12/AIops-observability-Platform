"""Shared agent template: tools (deterministic, in code) -> one LLM call -> validated Handoff.

Subclasses implement the hooks; `run()` owns events, tracing, validation and persistence.
Agents are stateless so one instance can serve concurrent incidents.
"""
from __future__ import annotations

import inspect
import time
from datetime import datetime
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, ClassVar

from pydantic import BaseModel

from ..db import Database, dumps
from ..events import EventBus
from ..llm import LLMClient
from ..otel.instrument import AgentTelemetry
from ..schemas import AgentName, Handoff, Incident


@dataclass
class AgentContext:
    llm: LLMClient
    bus: EventBus
    db: Database
    telemetry: AgentTelemetry


class ToolBox:
    """Runs agent tools, emitting tool.called / tool.result / tool.error events and a span per call."""

    def __init__(self, ctx: AgentContext, agent: str, incident_id: str) -> None:
        self._ctx, self._agent, self._incident_id = ctx, agent, incident_id

    async def call(self, name: str, fn: Callable[..., Any], **args: Any) -> Any:
        bus, iid = self._ctx.bus, self._incident_id
        bus.publish("tool.called", agent=self._agent, incident_id=iid, data={"tool": name, "args": _short(args)})
        t0 = time.perf_counter()
        with self._ctx.telemetry.child_span(f"execute_tool {name}", {
                "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name}):
            try:
                result = fn(**args)
                if inspect.isawaitable(result):
                    result = await result
            except Exception as e:
                bus.publish("tool.error", agent=self._agent, incident_id=iid, data={"tool": name, "error": str(e)[:300]})
                raise
        bus.publish("tool.result", agent=self._agent, incident_id=iid, data={
            "tool": name, "duration_ms": round((time.perf_counter() - t0) * 1000, 1), "summary": _short(result)})
        return result


def incident_window_s(incident: Incident, db: Database, lead_s: float = 30.0) -> float:
    """Seconds back to look for this incident's telemetry: since it opened (plus lead time for the onset), but never
    reaching back before the previous incident closed, so stale errors from an earlier fault cannot mislead agents."""
    opened = datetime.fromisoformat(incident.opened_at).timestamp()
    start = opened - lead_s
    prev = db.query("SELECT MAX(resolved_at) AS t FROM incidents WHERE incident_id != ? AND resolved_at IS NOT NULL"
                    " AND resolved_at < ?", (incident.incident_id, incident.opened_at))[0]["t"]
    if prev:
        start = max(start, datetime.fromisoformat(prev).timestamp())
    return max(5.0, time.time() - start)


def _short(obj: Any, limit: int = 400) -> str:
    text = dumps(obj.model_dump() if isinstance(obj, BaseModel) else obj)
    return text if len(text) <= limit else text[:limit] + "…"


class BaseAgent(ABC):
    name: ClassVar[AgentName]
    output_schema: ClassVar[type[BaseModel]]

    def __init__(self, ctx: AgentContext) -> None:
        self.ctx = ctx

    # ---- hooks --------------------------------------------------------------------------------
    @abstractmethod
    async def gather(self, incident: Incident, handoff_in: Handoff | None, tools: ToolBox) -> dict[str, Any]:
        """Run the fixed tool sequence via `tools.call(...)` and return the results by name."""

    @abstractmethod
    def system_prompt(self) -> str: ...

    @abstractmethod
    def user_prompt(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any]) -> str:
        """Real prompt content. Must not contain scenario ground truth."""

    @abstractmethod
    def build_handoff(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any],
                      out: BaseModel) -> Handoff: ...

    async def act(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any],
                  out: BaseModel, tools: ToolBox) -> dict[str, Any]:
        """Optional actions that depend on the LLM decision (e.g. SRE applying a fix). Results merge into `results`."""
        return {}

    def mock_context(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any]) -> dict[str, Any]:
        """Input for the deterministic mock handler only. May include ground truth; never sent to a real LLM."""
        return {"scenario_id": incident.scenario_id, "results": results,
                "handoff_in": handoff_in.model_dump() if handoff_in else None}

    # ---- template -----------------------------------------------------------------------------
    async def run(self, incident: Incident, handoff_in: Handoff | None = None) -> Handoff:
        ctx, iid = self.ctx, incident.incident_id
        t0 = time.perf_counter()
        stage = "start"
        with ctx.telemetry.agent_span(f"agent.{self.name}", iid, {
                "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": self.name, "incident.id": iid}):
            ctx.bus.publish("step.started", agent=self.name, incident_id=iid,
                            data={"input_handoff": handoff_in.handoff_id if handoff_in else None})
            try:
                stage = "tools"
                toolbox = ToolBox(ctx, self.name, iid)
                results = await self.gather(incident, handoff_in, toolbox)
                stage = "llm"
                with ctx.telemetry.child_span(f"chat {ctx.llm.model}", {
                        "gen_ai.operation.name": "chat", "gen_ai.request.model": ctx.llm.model,
                        "gen_ai.provider.name": "mock" if ctx.llm.settings.mock_mode else "openrouter"}) as span:
                    out, usage = await ctx.llm.complete_json(
                        self.name, self.system_prompt(), self.user_prompt(incident, handoff_in, results),
                        self.output_schema, incident_id=iid,
                        mock_context=self.mock_context(incident, handoff_in, results))
                    span.set_attributes({"gen_ai.usage.input_tokens": usage.input_tokens,
                                         "gen_ai.usage.output_tokens": usage.output_tokens})
                ctx.bus.publish("llm.called", agent=self.name, incident_id=iid, data={
                    "model": usage.model, "mock": usage.mock, "latency_ms": round(usage.latency_ms, 1),
                    "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                    "retries": usage.retries})
                stage = "act"
                results.update(await self.act(incident, handoff_in, results, out, toolbox))
                stage = "handoff"
                handoff = self.build_handoff(incident, handoff_in, results, out)
                if handoff.from_agent != self.name or handoff.incident_id != iid:
                    raise ValueError(f"handoff must come from '{self.name}' for incident {iid}")
            except Exception as e:
                ctx.bus.publish("agent.error", agent=self.name, incident_id=iid,
                                data={"stage": stage, "error": str(e)[:300]})
                raise
            self._persist(handoff)
            ctx.bus.publish("handoff.created", agent=self.name, incident_id=iid, data=handoff.model_dump())
            ctx.bus.publish("step.finished", agent=self.name, incident_id=iid,
                            data={"duration_ms": round((time.perf_counter() - t0) * 1000, 1)})
        return handoff

    def _persist(self, h: Handoff) -> None:
        self.ctx.db.execute(
            "INSERT INTO handoffs (handoff_id, incident_id, from_agent, to_agent, created_at, valid, data)"
            " VALUES (?,?,?,?,?,1,?)",
            (h.handoff_id, h.incident_id, h.from_agent, h.to_agent, h.created_at, h.model_dump_json()))
