"""RCA agent: reconstructs the incident from telemetry and proposes ranked hypotheses for the human."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from ..evidence import filter_resolvable
from ..llm import register_mock
from ..otel.query import ERROR_RATIO, TelemetryQuery
from ..remediation import ACTION_CATALOG
from ..runbook import Runbook
from ..schemas import EvidenceRef, Handoff, Hypothesis, Incident
from .base import AgentContext, BaseAgent, ToolBox, incident_window_s
from .prompts import SHARED_CONTEXT, action_catalog_text, compact, costar


class RcaOut(BaseModel):
    summary: str
    timeline_narrative: str
    hypotheses: list[Hypothesis] = Field(min_length=1, max_length=3)
    recommended_actions: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)


def build_timeline(opened_at: str, breaches: list[dict[str, Any]], deploys: list[dict[str, Any]],
                   clusters: list[dict[str, Any]], remediation: list[dict[str, Any]],
                   versions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for d in deploys:
        events.append({"ts_ns": d["ts_ns"], "kind": "deploy", "service": d["service"], "text": d["body"],
                       "ref": d["attributes"].get("deployment.id")})
    for v in versions:
        events.append({"ts_ns": v["at_ns"], "kind": "version_change", "service": v["service"],
                       "text": f"{v['service']} service.version changed {v['from']} -> {v['to']}", "ref": None})
    for c in clusters[:6]:
        events.append({"ts_ns": c["first_ts_ns"], "kind": "log", "service": c["service"],
                       "text": f"{c['severity']} x{c['count']}: {c['pattern'][:120]}", "ref": str(c["example_id"])})
    for b in breaches[:6]:
        events.append({"ts_ns": b["since_ns"], "kind": "breach", "service": b["service"], "text": b["text"],
                       "ref": f"{b['service']}/{b['metric']}"})
    for r in remediation:
        events.append({"ts_ns": r["ts_ns"], "kind": "remediation", "service": r["service"], "text": r["body"], "ref": None})
    events.append({"ts_ns": int(datetime.fromisoformat(opened_at).timestamp() * 1e9), "kind": "incident",
                   "service": "", "text": "incident opened by Observability", "ref": None})
    events.sort(key=lambda e: e["ts_ns"])
    t0 = events[0]["ts_ns"]
    for e in events:
        e["t_plus_s"] = round((e["ts_ns"] - t0) / 1e9, 1)
    return events


class RcaAgent(BaseAgent):
    name = "rca"
    output_schema = RcaOut

    def __init__(self, ctx: AgentContext, q: TelemetryQuery, runbook: Runbook) -> None:
        super().__init__(ctx)
        self.q, self.runbook = q, runbook

    async def gather(self, incident: Incident, handoff_in: Handoff | None, tools: ToolBox) -> dict[str, Any]:
        payload = handoff_in.payload if handoff_in else {}
        breaches = payload.get("breaches", [])
        window = incident_window_s(incident, self.ctx.db, 45)
        error_traces = await tools.call("fetch_traces", self.q.fetch_traces, service=None, window_s=window, status="error", limit=6)
        top_trace = []
        if error_traces:
            top_trace = await tools.call("get_trace", self.q.get_trace, trace_id=error_traces[0]["trace_id"])
        logs = await tools.call("fetch_logs", self.q.fetch_logs, service=None, window_s=window, min_severity="WARN", limit=50)
        clusters = await tools.call("log_clusters", self.q.log_clusters, service=None, window_s=window, min_severity="WARN")
        deps = await tools.call("dependency_map", self.q.dependency_map, window_s=min(window, 300))
        trends, seen = [], set()
        for b in breaches[:5]:
            key = (b["service"], b["metric"], b.get("stat"))
            if key not in seen:
                seen.add(key)
                t = await tools.call("query_metrics", self.q.query_metrics, service=b["service"], metric=b["metric"],
                                     window_s=min(window, 180), stat=b.get("stat"))
                trends.append({k: t[k] for k in ("service", "metric", "stat", "latest", "avg", "max", "slope_per_min", "unit")})
        versions = await tools.call("version_changes", self.q.version_changes, window_s=900)
        deploys = await tools.call("deploy_events", self.q.deploy_events, window_s=900)
        remediation = await tools.call("remediation_events", self.q.remediation_events, window_s=window)
        timeline = await tools.call("build_timeline", build_timeline, opened_at=incident.opened_at, breaches=breaches,
                                    deploys=deploys, clusters=clusters, remediation=remediation, versions=versions)
        catalog = {"trace_ids": [t["trace_id"] for t in error_traces],
                   "log_ids": [{"id": c["example_id"], "service": c["service"], "pattern": c["pattern"][:100]} for c in clusters[:8]],
                   "deployment_ids": [d["attributes"]["deployment.id"] for d in deploys],
                   "metric_refs": sorted({f"{b['service']}/{b['metric']}" for b in breaches})}
        return {"breaches": breaches, "sre_payload": payload, "error_traces": error_traces, "top_trace": top_trace,
                "logs": logs, "log_clusters": clusters, "dependency_map": deps, "trends": trends,
                "version_changes": versions, "deploy_events": deploys, "remediation_events": remediation,
                "build_timeline": timeline, "catalog": catalog, "human_feedback": payload.get("human_feedback")}

    def system_prompt(self) -> str:
        return costar(
            context=SHARED_CONTEXT + " You are the Root Cause Analysis agent, called when the runbook has no matching fix or "
                    "a runbook fix failed. A human will decide the next action based on your hypotheses.",
            objective="Reconstruct what happened (timeline across metrics, traces, logs, deploys) and propose up to 3 ranked "
                      "root-cause hypotheses, each with evidence, a recommended fix from the action catalog, step-by-step fix "
                      "steps and the symptoms that identify it (so it can become a runbook entry).",
            style="Structured and evidence-first. Every hypothesis cites evidence refs copied exactly from the evidence "
                  "catalog (trace_ids, log ids, deployment ids, 'service/metric'). Do not invent refs.",
            tone="Calm and calibrated: give explicit confidence per hypothesis; separate observed facts from inference.",
            audience="An on-call engineer deciding whether to approve a fix, plus engineering managers reading the report.",
            response="JSON with: summary, timeline_narrative, hypotheses (1-3, each: rank, root_cause, confidence 0-1, "
                     "evidence [{kind: metric|trace|log|deploy|runbook, ref, detail}], recommended_fix, fix_action (one of "
                     "the action catalog ids), fix_steps, symptoms), recommended_actions, confidence (0-1).\n\n"
                     "ACTION CATALOG:\n" + action_catalog_text())

    def user_prompt(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any]) -> str:
        sre = results["sre_payload"]
        parts = [f"Incident {incident.incident_id} (opened {incident.opened_at}).",
                 f"Escalation from SRE: {handoff_in.reason_for_escalation if handoff_in else 'n/a'}",
                 f"SRE actions taken: {compact(handoff_in.actions_taken if handoff_in else [], 800)}",
                 f"Timeline: {compact(results['build_timeline'], 2500)}",
                 f"Breaches: {compact(results['breaches'], 1500)}",
                 f"Metric trends: {compact(results['trends'], 1200)}",
                 f"Error trace summaries: {compact(results['error_traces'], 2000)}",
                 f"Log patterns: {compact(results['log_clusters'][:8], 1800)}",
                 f"Version changes: {compact(results['version_changes'])}  Deploy markers: {compact(results['deploy_events'], 800)}",
                 f"Remediation attempts so far: {compact(results['remediation_events'], 800)}",
                 f"Dependency map: {compact(results['dependency_map'], 1000)}",
                 f"Runbook candidates considered by SRE: {compact(sre.get('runbook_candidates', []), 800)}",
                 f"EVIDENCE CATALOG (use these refs only): {compact(results['catalog'], 2500)}"]
        if results.get("human_feedback"):
            parts.append(f"HUMAN FEEDBACK on the previous analysis (address it): {results['human_feedback']}")
        return "\n".join(parts)

    def build_handoff(self, incident: Incident, handoff_in: Handoff | None, results: dict[str, Any], out: BaseModel) -> Handoff:
        assert isinstance(out, RcaOut)
        hyps, dropped = [], 0
        for h in sorted(out.hypotheses, key=lambda h: -h.confidence):
            ok, bad = filter_resolvable(h.evidence, self.ctx.db, self.runbook)
            dropped += len(bad)
            fix = h.fix_action if h.fix_action in ACTION_CATALOG else None
            hyps.append(h.model_copy(update={"rank": len(hyps) + 1, "evidence": ok, "fix_action": fix}))
        evidence = [e for h in hyps for e in h.evidence]
        return Handoff(
            incident_id=incident.incident_id, from_agent="rca", to_agent="human", summary=out.summary, evidence=evidence,
            actions_taken=["fetched error traces, logs, dependency map, deploy markers", "reconstructed timeline",
                           f"ranked {len(hyps)} hypothesis(es)"],
            confidence=out.confidence, reason_for_escalation="root cause needs human decision",
            payload={"hypotheses": [h.model_dump() for h in hyps], "timeline": results["build_timeline"],
                     "narrative": out.timeline_narrative, "recommended_actions": out.recommended_actions,
                     "dropped_evidence": dropped, "breaches": results["breaches"],
                     "suspected_service": results["sre_payload"].get("suspected_service"),
                     "analysis_round": 2 if results.get("human_feedback") else 1})


# ---- deterministic mock: classifies from tool results only (no ground truth), so KPIs stay meaningful ----
def _mock_candidates(r: dict[str, Any]) -> list[dict[str, Any]]:
    rules = {b["rule_id"] for b in r["breaches"]}
    text = " ".join(c["pattern"].lower() for c in r["log_clusters"])
    origin = [e for t in r["error_traces"] for e in t["errors"] if e["origin"]]
    exc = {(e["exception_type"] or "").lower() for e in origin}
    svc = r["sre_payload"].get("suspected_service") or (r["breaches"][0]["service"] if r["breaches"] else "the service")
    out: list[dict[str, Any]] = []

    def add(score, key, cause, fix, fix_text, steps, symptoms, evidence):
        out.append({"score": score, "key": key, "cause": cause, "fix": fix, "fix_text": fix_text, "steps": steps,
                    "symptoms": symptoms, "evidence": evidence})

    metric_ev = [EvidenceRef(kind="metric", ref=f"{b['service']}/{b['metric']}", detail=b["text"]).model_dump() for b in r["breaches"][:2]]
    trace_ev = [EvidenceRef(kind="trace", ref=t["trace_id"], detail=f"{t['root']} {t['status']}").model_dump() for t in r["error_traces"][:1]]
    log_ev = lambda needle: [EvidenceRef(kind="log", ref=str(c["example_id"]), detail=c["pattern"][:100]).model_dump()
                             for c in r["log_clusters"] if needle in c["pattern"].lower()][:1]
    if r["version_changes"] or r["deploy_events"]:
        d = r["deploy_events"][0] if r["deploy_events"] else None
        v = r["version_changes"][0] if r["version_changes"] else None
        dep_id = d["attributes"]["deployment.id"] if d else "unknown"
        who, frm, to = (v["service"], v["from"], v["to"]) if v else (svc, "previous", "new")
        top_exc = next((e["exception_type"] for e in origin if e["exception_type"]), "errors")
        add(3 + ("error_ratio_high" in rules), "bad_deploy",
            f"Bad deployment / regression: release {to} of {who} (deployment {dep_id}) introduced {top_exc}; errors began right after the rollout",
            "rollback_deploy", f"Roll back {who} from {to} to {frm}",
            [f"Roll back deployment {dep_id}", f"Verify error ratio on {who} returns to baseline", "Fix the regression before re-releasing"],
            [top_exc, "http.server.error_ratio"],
            ([EvidenceRef(kind="deploy", ref=dep_id, detail=f"{who} {frm}->{to}").model_dump()] if d else []) + trace_ev + metric_ev)
    if "cache_hit_low" in rules or "cache miss" in text or "mass key expiry" in text:
        add(3 + ("cpu_high" in rules), "cache_stampede",
            "Cache stampede: mass key expiry dropped the cache hit ratio and pushed read load onto postgres",
            "warm_cache", "Pre-warm hot keys and add TTL jitter",
            ["Pre-warm hot cache keys", "Add randomized jitter to TTLs", "Watch cache.hit_ratio and postgres CPU recover"],
            ["cache.hit_ratio", "mass key expiry"], metric_ev + log_ev("cache miss"))
    if "readtimeout" in exc or "timed out" in text:
        peer = next((e["span"] for e in origin if "gateway" in e["span"]), "an upstream dependency")
        add(3 + bool(origin), "upstream_timeout",
            f"Upstream dependency timeout: third-party call ({peer}) is timing out, cascading to callers",
            "enable_circuit_breaker", "Enable a circuit breaker / fail fast on the failing upstream",
            ["Enable circuit breaker with fast-fail on the upstream", "Contact the upstream provider", "Verify latency and error ratio recover"],
            ["ReadTimeout", "request timed out"], trace_ev + log_ev("timed out") + metric_ev)
    if "pooltimeouterror" in exc or "pooltimeouterror" in text or "db_pool_pending_high" in rules:
        add(3, "db_pool", f"Database connection pool exhausted on {svc} (pool size too small for current load)",
            "increase_db_pool", "Increase the connection pool max size",
            ["Raise pool max size", "Roll the config", "Verify pending requests drop to 0"],
            ["PoolTimeoutError", "pending_requests"], trace_ev + log_ev("pool") + metric_ev)
    if "memory_high" in rules or "outofmemory" in text or "gc overhead" in text:
        add(3, "memory_leak", f"Memory leak in {svc}: heap grows until GC overhead and out-of-memory errors",
            "restart_service", "Rolling restart, then investigate the leak",
            ["Rolling-restart the service", "Capture a heap dump", "Open a ticket for the leak"],
            ["OutOfMemoryError", "system.memory.utilization"], metric_ev + log_ev("gc overhead"))
    if "disk_high" in rules or "no space left" in text or "disk usage" in text:
        add(3, "disk_full", "Disk full on the database volume caused by WAL archive growth",
            "cleanup_disk", "Purge archived WAL and rotate logs",
            ["Purge archived WAL", "Rotate logs", "Verify disk utilization < 80%"],
            ["No space left on device", "system.disk.utilization"], metric_ev + log_ev("disk usage"))
    return sorted(out, key=lambda c: -c["score"])


@register_mock("rca")
def _mock(ctx: dict[str, Any]) -> dict[str, Any]:
    r = ctx["results"]
    cands = _mock_candidates(r)[:3]
    if not cands:
        cands = [{"score": 0, "key": "unknown", "cause": "Insufficient evidence for a specific root cause; possible transient load",
                  "fix": None, "fix_text": "Collect more telemetry and monitor", "steps": ["Monitor for recurrence"],
                  "symptoms": [], "evidence": []}]
    conf = [0.9 if cands[0]["score"] >= 4 else 0.78, 0.35, 0.2]
    hyps = [{"rank": i + 1, "root_cause": c["cause"], "confidence": conf[i], "evidence": c["evidence"],
             "recommended_fix": c["fix_text"], "fix_action": c["fix"], "fix_steps": c["steps"], "symptoms": c["symptoms"]}
            for i, c in enumerate(cands)]
    tl = r["build_timeline"]
    narrative = " → ".join(f"+{e['t_plus_s']}s {e['kind']}: {e['text'][:70]}" for e in tl[:6])
    fb = f" Human feedback considered: {r['human_feedback']}." if r.get("human_feedback") else ""
    return {"summary": f"Most likely cause: {cands[0]['cause']}.{fb}", "timeline_narrative": narrative, "hypotheses": hyps,
            "recommended_actions": [h["recommended_fix"] for h in hyps[:2]], "confidence": conf[0]}
