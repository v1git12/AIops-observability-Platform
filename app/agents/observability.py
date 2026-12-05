"""Observability agent: confirms a threshold breach, picks the suspected service, hands off to SRE (or dismisses)."""
from __future__ import annotations

import asyncio
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..llm import register_mock
from ..otel.query import TelemetryQuery
from ..schemas import EvidenceRef, Handoff, Incident
from ..thresholds import evaluate
from .base import AgentContext, BaseAgent, ToolBox
from .prompts import SHARED_CONTEXT, compact, costar

SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


class ObsOut(BaseModel):
    summary: str
    severity: Literal["low", "medium", "high", "critical"]
    suspected_service: str
    confidence: float = Field(ge=0, le=1)


def pick_suspect(breaches: list[dict[str, Any]], deps: list[dict[str, Any]]) -> str:
    """Most likely origin: a breached service that does not itself call another breached service."""
    breached = {b["service"] for b in breaches}
    if not breached:
        return ""
    callers = {d["from"] for d in deps if d["from"] in breached and d["to"] in breached}
    candidates = [b for b in breaches if b["service"] in (breached - callers or breached)]
    return min(candidates, key=lambda b: (SEVERITY_RANK.get(b["severity"], 9), b["since_ns"]))["service"]


class ObservabilityAgent(BaseAgent):
    name = "observability"
    output_schema = ObsOut

    def __init__(self, ctx: AgentContext, q: TelemetryQuery, rules: list[dict[str, Any]], confirm_seconds: float) -> None:
        super().__init__(ctx)
        self.q, self.rules, self.confirm_seconds = q, rules, confirm_seconds

    def _compare(self, min_consecutive: int | None = None) -> list[dict[str, Any]]:
        return [b.to_dict() for b in evaluate(self.q, self.rules, min_consecutive=min_consecutive)]

    async def _confirm(self) -> dict[str, Any]:
        await asyncio.sleep(self.confirm_seconds)
        b = self._compare(min_consecutive=2)  # looser than detection so borderline metrics do not flap into a dismissal
        return {"still_breaching": bool(b), "breaches": b}

    async def gather(self, incident: Incident, handoff_in: Handoff | None, tools: ToolBox) -> dict[str, Any]:
        breaches = await tools.call("compare_threshold", self._compare)
        trends, seen = [], set()
        for b in breaches[:4]:
            key = (b["service"], b["metric"], b["stat"])
            if key in seen:
                continue
            seen.add(key)
            t = await tools.call("query_metrics", self.q.query_metrics, service=b["service"], metric=b["metric"],
                                 window_s=90, stat=b["stat"])
            trends.append({k: t[k] for k in ("service", "metric", "stat", "latest", "avg", "max", "slope_per_min", "unit")})
        deps = await tools.call("dependency_map", self.q.dependency_map, window_s=120)
        confirm = await tools.call("confirm_breach", self._confirm)
        return {"compare_threshold": breaches, "trends": trends, "dependency_map": deps, "confirm_breach": confirm}

    def system_prompt(self) -> str:
        return costar(
            context=SHARED_CONTEXT + " You are the Observability agent: the first responder that watches metrics against "
                    "thresholds. A deterministic detector has already flagged breaches and re-checked them after a short wait.",
            objective="Summarise what is breaching, rate severity, and name the single service most likely to be the origin "
                      "(prefer a breached service that is a dependency of other breached services, not a caller).",
            style="Senior SRE incident note: terse, concrete, cite metric names and values from the tool data.",
            tone="Calm, precise, incident-commander. State facts only; do not speculate about root cause.",
            audience="The SRE agent, who will look for a runbook fix, and the on-call human.",
            response="JSON with: summary (2-3 sentences), severity (low|medium|high|critical), suspected_service (must be "
                     "one of the breached services), confidence (0-1).")

    def user_prompt(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any]) -> str:
        return (f"Incident {incident.incident_id} opened {incident.opened_at}.\n"
                f"Breaches after re-check (still_breaching={results['confirm_breach']['still_breaching']}):\n"
                f"{compact(results['confirm_breach']['breaches'] or results['compare_threshold'])}\n"
                f"Metric trends: {compact(results['trends'])}\nService dependency map: {compact(results['dependency_map'], 1200)}")

    def build_handoff(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any], out: BaseModel) -> Handoff:
        assert isinstance(out, ObsOut)
        still = results["confirm_breach"]["still_breaching"]
        breaches = results["confirm_breach"]["breaches"] if still else results["compare_threshold"]
        services = {b["service"] for b in breaches}
        suspect = out.suspected_service if out.suspected_service in services else pick_suspect(breaches, results["dependency_map"])
        evidence = [EvidenceRef(kind="metric", ref=f"{b['service']}/{b['metric']}", detail=b["text"]) for b in breaches[:6]]
        base = dict(incident_id=incident.incident_id, from_agent="observability", summary=out.summary, evidence=evidence,
                    confidence=out.confidence)
        if not still:  # deterministic: a breach that cleared during the confirmation wait is a false alarm
            return Handoff(**base, to_agent="human",
                           actions_taken=["detected threshold breach", "re-checked after confirmation wait: recovered"],
                           reason_for_escalation=None,
                           payload={"dismissed": True, "reason": "breach cleared during confirmation window",
                                    "breaches": breaches, "suspected_service": suspect, "severity": out.severity})
        return Handoff(**base, to_agent="sre",
                       actions_taken=["detected threshold breach", "confirmed breach persists", f"suspected service: {suspect}"],
                       reason_for_escalation="breach confirmed; needs remediation",
                       payload={"breaches": breaches, "suspected_service": suspect, "severity": out.severity,
                                "window_s": 90, "dismissed": False})


@register_mock("observability")
def _mock(ctx: dict[str, Any]) -> dict[str, Any]:
    r = ctx["results"]
    still = r["confirm_breach"]["still_breaching"]
    breaches = r["confirm_breach"]["breaches"] if still else r["compare_threshold"]
    if not breaches:
        return {"summary": "A breach was flagged but metrics are back to normal; no action needed.",
                "severity": "low", "suspected_service": "unknown", "confidence": 0.6}
    suspect = pick_suspect(breaches, r["dependency_map"])
    worst = min(breaches, key=lambda b: SEVERITY_RANK.get(b["severity"], 9))
    top = "; ".join(b["text"] for b in breaches[:3])
    summary = (f"{len(breaches)} threshold breach(es) across {len({b['service'] for b in breaches})} service(s). {top}. "
               f"Most likely origin: {suspect}.")
    if not still:
        summary = "Transient breach that cleared during the confirmation window. " + summary
    return {"summary": summary, "severity": worst["severity"], "suspected_service": suspect,
            "confidence": 0.85 if still else 0.6}
