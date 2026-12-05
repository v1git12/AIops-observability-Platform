"""SRE agent: matches symptoms against the runbook, applies the known fix and verifies recovery; else escalates to RCA."""
from __future__ import annotations

from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from ..llm import register_mock
from ..otel.query import TelemetryQuery
from ..remediation import verify_recovery
from ..runbook import Runbook
from ..schemas import EvidenceRef, Handoff, Incident, IncidentState
from ..simulator import Simulator
from .base import AgentContext, BaseAgent, ToolBox, incident_window_s
from .prompts import SHARED_CONTEXT, compact, costar


class SreOut(BaseModel):
    decision: Literal["apply_fix", "escalate"]
    runbook_key: str | None = None
    summary: str
    confidence: float = Field(ge=0, le=1)
    reason: str = ""


class SreAgent(BaseAgent):
    name = "sre"
    output_schema = SreOut

    def __init__(self, ctx: AgentContext, q: TelemetryQuery, rules: list[dict[str, Any]], runbook: Runbook,
                 sim: Simulator, tick_seconds: float, verify_max_ticks: int,
                 state_cb: Callable[[str, IncidentState], None] | None = None) -> None:
        super().__init__(ctx)
        self.q, self.rules, self.runbook, self.sim = q, rules, runbook, sim
        self.tick_seconds, self.verify_max_ticks, self.state_cb = tick_seconds, verify_max_ticks, state_cb

    async def gather(self, incident: Incident, handoff_in: Handoff | None, tools: ToolBox) -> dict[str, Any]:
        payload = handoff_in.payload if handoff_in else {}
        window = incident_window_s(incident, self.ctx.db)
        logs = await tools.call("fetch_logs", self.q.fetch_logs, service=None, window_s=window, min_severity="WARN", limit=40)
        clusters = await tools.call("log_clusters", self.q.log_clusters, service=None, window_s=window, min_severity="WARN")
        errors = await tools.call("fetch_traces", self.q.fetch_traces, service=None, window_s=min(window, 90), status="error", limit=3)
        signals = [b["metric"] for b in payload.get("breaches", [])] + [c["pattern"] for c in clusters[:15]]
        signals += [lg["body"] for lg in logs[-15:]]
        signals += [lg["attributes"].get("exception.type", "") for lg in logs]
        signals += [f"{e['exception_type']} {e['message'] or ''}" for t in errors for e in t["errors"]]
        matches = await tools.call("search_runbook", self.runbook.search, signals=signals)
        return {"breaches": payload.get("breaches", []), "suspected_service": payload.get("suspected_service") or incident.service,
                "logs": logs, "clusters": clusters, "error_traces": errors, "search_runbook": matches}

    def system_prompt(self) -> str:
        return costar(
            context=SHARED_CONTEXT + " You are the SRE agent. The runbook lists known failure modes with symptoms and a fix "
                    "action. Runbook matching has been scored deterministically (hits = symptoms found in telemetry).",
            objective="Decide whether a runbook entry clearly matches this incident. If yes, choose it so its fix is applied "
                      "and verified. If no entry clearly matches, escalate to the RCA agent.",
            style="Operational and evidence-based; reference runbook keys and observed symptoms.",
            tone="Calm and decisive. Never apply a fix without a matched entry; always say why you escalate.",
            audience="The on-call human and the RCA agent (if you escalate).",
            response="JSON with: decision ('apply_fix' or 'escalate'), runbook_key (a key from the candidates marked "
                     "matched=true, else null), summary, confidence (0-1), reason (why, especially for escalation).")

    def user_prompt(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any]) -> str:
        return (f"Incident {incident.incident_id}. Observability handoff: {handoff_in.summary if handoff_in else 'n/a'}\n"
                f"Suspected service: {results['suspected_service']}\nBreaches: {compact(results['breaches'], 1500)}\n"
                f"Dominant warn/error log patterns: {compact(results['clusters'][:8], 1500)}\n"
                f"Error traces: {compact(results['error_traces'], 1500)}\n"
                f"Runbook candidates (matched=true means enough symptoms were found): {compact(results['search_runbook'], 2000)}")

    # ---- actions after the LLM decision -------------------------------------------------------
    def _apply(self, action: str, service: str) -> dict[str, Any]:
        return self.sim.apply_fix(action, service)

    async def act(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any], out: BaseModel,
                  tools: ToolBox) -> dict[str, Any]:
        assert isinstance(out, SreOut)
        entry = next((m for m in results["search_runbook"] if m["key"] == out.runbook_key and m["matched"]), None)
        if out.decision != "apply_fix" or entry is None:  # guard: never apply without a matched runbook entry
            return {"applied_entry": None}
        if self.state_cb:
            self.state_cb(incident.incident_id, IncidentState.FIXING)
        fix = await tools.call("apply_fix", self._apply, action=entry["fix_action"], service=results["suspected_service"])
        services = sorted({b["service"] for b in results["breaches"]}) or [results["suspected_service"]]
        verify = await tools.call("verify_recovery", verify_recovery, q=self.q, rules=self.rules, services=services,
                                  tick_seconds=self.tick_seconds, max_ticks=self.verify_max_ticks)
        return {"applied_entry": entry, "fix": fix, "verify": verify}

    def build_handoff(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any], out: BaseModel) -> Handoff:
        assert isinstance(out, SreOut)
        entry, fix, verify = results.get("applied_entry"), results.get("fix"), results.get("verify")
        matches = results["search_runbook"]
        resolved = bool(entry and fix and fix["applied"] and verify and verify["recovered"])
        evidence = [EvidenceRef(kind="log", ref=str(c["example_id"]), detail=c["pattern"][:140]) for c in results["clusters"][:3]]
        evidence += [EvidenceRef(kind="trace", ref=t["trace_id"], detail=f"{t['root']} {t['duration_ms']}ms {t['status']}")
                     for t in results["error_traces"][:2]]
        evidence += [EvidenceRef(kind="runbook", ref=m["key"], detail=f"score={m['score']} hits={m['hits']}") for m in matches[:2] if m["hits"]]
        actions = [f"searched runbook: {sum(m['matched'] for m in matches)} matching of {len(matches)} entries"]
        if entry:
            actions.append(f"applied runbook fix '{entry['fix_action']}' ({entry['key']})")
            actions.append("verification: " + ("recovered" if verify and verify["recovered"] else "NOT recovered"))
        base = dict(incident_id=incident.incident_id, from_agent="sre", summary=out.summary, evidence=evidence,
                    actions_taken=actions, confidence=out.confidence)
        payload = {"breaches": results["breaches"], "suspected_service": results["suspected_service"],
                   "runbook_candidates": matches[:3], "log_clusters": results["clusters"][:6],
                   "error_traces": results["error_traces"], "fix": fix, "verify": verify, "resolved": resolved}
        if resolved:
            return Handoff(**base, to_agent="human", payload={**payload, "runbook_key": entry["key"], "fix_action": entry["fix_action"]})
        if entry:
            reason = f"Runbook fix '{entry['fix_action']}' was applied but the breach persists: {verify['remaining'][:2] if verify else 'n/a'}"
        elif out.decision == "apply_fix":
            reason = "SRE chose a runbook entry that did not match the observed symptoms"
        else:
            best = matches[0] if matches else None
            reason = out.reason or (f"No runbook entry matched (best: {best['key']} score {best['score']})" if best else "Runbook is empty")
        return Handoff(**base, to_agent="rca", reason_for_escalation=reason, payload=payload)


@register_mock("sre")
def _mock(ctx: dict[str, Any]) -> dict[str, Any]:
    matches = ctx["results"]["search_runbook"]
    best = next((m for m in matches if m["matched"]), None)
    if best:
        return {"decision": "apply_fix", "runbook_key": best["key"], "confidence": min(0.95, 0.5 + best["score"] / 2),
                "summary": f"Runbook '{best['title']}' matches ({', '.join(best['hits'])}). Applying '{best['fix_action']}' and verifying recovery.",
                "reason": ""}
    top = matches[0] if matches else None
    return {"decision": "escalate", "runbook_key": None, "confidence": 0.7,
            "summary": "No runbook entry clearly matches the observed symptoms; escalating to RCA for root-cause analysis.",
            "reason": (f"No runbook entry matched (best candidate '{top['key']}' scored {top['score']} with hits {top['hits']})"
                       if top else "Runbook is empty")}
